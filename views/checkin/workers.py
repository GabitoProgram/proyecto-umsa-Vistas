import base64
import logging
import threading
import time

import requests
from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal, QThread
from desktop.biometria import (
    crear_lector,
    detectar_formato_plantilla,
    quitar_prefijo_plantilla,
    FormatoIncompatibleError,
)
from desktop.views.checkin import cache_plantillas

log = logging.getLogger(__name__)

# Cada cuánto se pregunta al lector «¿ya hay un dedo?». Es una consulta
# instantánea, así que la interfaz queda libre entre una y otra.
INTERVALO_SONDEO_MS = 60
# Cuánto trabajo de comparación se hace seguido antes de devolver el control
# a la interfaz para que siga pintando.
PRESUPUESTO_COMPARACION_MS = 15
PRESUPUESTO_CARGA_MS = 20

_ERROR_SIN_DEDO = "No se pudo capturar la huella"

# Con cerca de 6000 plantillas el servidor también acepta este límite ampliado.
LIMITE_PLANTILLAS = 20000

# Cuántas plantillas se agregan a la base 1:N por paso interno.
LOTE_CARGA_BASE_HUELLAS = 25

# Las peticiones al servidor salen por aquí, fuera del hilo de la interfaz.
_pool_red = QThreadPool()
_pool_red.setMaxThreadCount(2)

_local_sesion = threading.local()


def _sesion():
    sesion = getattr(_local_sesion, "actual", None)
    if sesion is None:
        sesion = requests.Session()
        _local_sesion.actual = sesion
    return sesion


# ══════════════════════ UTILIDADES DE SEGUNDO PLANO ══════════════════════
def _preparar_plantillas(datos):
    """Decodifica y clasifica las plantillas fuera del hilo de la interfaz.

    Con miles de huellas, hacer este trabajo en la UI la congelaría varios
    segundos. Se ejecuta en el mismo hilo de red y el resultado ya listo se
    entrega al hilo principal.
    """
    candidatos = datos.get("candidatos") or []
    plantillas = []
    formatos = []
    for candidato in candidatos:
        cruda = base64.b64decode(candidato["plantilla_b64"])
        formatos.append(detectar_formato_plantilla(cruda))
        plantillas.append(quitar_prefijo_plantilla(cruda))
    if formatos:
        formato = max(set(formatos), key=formatos.count)
        indices = [i for i, f in enumerate(formatos) if f == formato]
    else:
        formato = None
        indices = []
    return plantillas, indices, formato


class _Entrega(QObject):
    """Recibe en el hilo principal el resultado de una tarea de red."""

    listo = Signal(object, object)  # resultado, error

    def __init__(self, callback):
        super().__init__()
        self._callback = callback
        # Conexión a un método de este mismo QObject: Qt la encola sola hacia
        # el hilo principal aunque la señal se emita desde otro hilo.
        self.listo.connect(self._entregar)

    def _entregar(self, resultado, error):
        self._callback(resultado, error)


class _TareaRed(QRunnable):
    def __init__(self, funcion, entrega):
        super().__init__()
        self._funcion = funcion
        self._entrega = entrega

    def run(self):
        try:
            resultado, error = self._funcion(), None
        except Exception as excepcion:  # se informa en el hilo principal
            resultado, error = None, excepcion
        self._entrega.listo.emit(resultado, error)


def _ejecutar_en_hilo(funcion, callback):
    """Ejecuta ``funcion`` fuera de la interfaz y llama a ``callback(resultado, error)``
    en el hilo principal. Devuelve el objeto de entrega: hay que conservarlo
    hasta que llegue la respuesta."""
    entrega = _Entrega(callback)
    _pool_red.start(_TareaRed(funcion, entrega))
    return entrega


def liberar_lector_compartido(vista):
    """Cierra el lector que se deja abierto entre identificaciones.

    Hay que llamarlo al salir de la estación de registro: así el panel de
    administración (enrolamiento de huellas) puede usar el lector.
    """
    lector = getattr(vista, "_lector_abierto", None)
    vista._lector_abierto = None
    if lector is not None:
        try:
            lector.cerrar()
        except Exception:  # pragma: no cover
            log.debug("Error cerrando el lector compartido", exc_info=True)


# ══════════════════════ IDENTIFICACIÓN ══════════════════════
class IdentificacionHuellaController:
    """Identificación automática del postulante por huella (1:N).

    El postulante apoya el dedo y el sistema descubre quién es: no hace
    falta buscar su nombre antes.

    Secuencia:
        1. Obtiene las huellas **habilitadas** del examen (se descargan una
           vez, en segundo plano, y quedan en caché).
        2. Abre el lector (si ya está abierto de una vuelta anterior, lo
           reutiliza) y espera el dedo *sondeando*: consulta al lector cada
           ``INTERVALO_SONDEO_MS`` sin quedarse esperando.
        3. Carga una caché 1:N en el lector y resuelve la captura con una
           sola llamada nativa. Si el lector no la soporta, compara las
           plantillas por lotes pequeños como respaldo.
        4. Registra el ingreso en segundo plano y devuelve los datos del
           postulante (nombre, aula, materia, asiento).

    Los pasos del lector corren en el **hilo principal** encadenados con
    ``QTimer.singleShot`` (libfprint necesita el main context de GLib), pero
    ninguno espera: cada uno hace una consulta corta y devuelve el control a
    la interfaz. Las peticiones HTTP van en un hilo aparte.
    """

    def __init__(self, vista, app_key, id_examen, datos_cache=None):
        self.vista = vista
        self.app_key = app_key
        self.id_examen = id_examen
        self.datos_cache = datos_cache
        self.lector = None
        self.candidatos = []
        self.sin_habilitar = []
        self._plantillas = []   # bytes ya sin prefijo de formato
        self._indices = []      # candidatos compatibles con el lector
        self._posicion = 0
        self._formato = None
        self._captura_actual = None
        self._aviso_espera = False
        self._activo = False
        self._cancelado = False
        self._pendiente_red = False
        self._entrega = None
        self._version_plantillas = None
        self._usar_base_1n = False
        self._base_1n_clave = None
        self._base_1n_pos = 0
        self._base_1n_inicio = 0.0
        self._t_match = None

    @property
    def activo(self):
        # Mientras haya una petición en vuelo sigue «activo»: así la vista no
        # arranca otra identificación encima.
        return self._activo or self._pendiente_red

    # ── ciclo de vida ──────────────────────────────────────────────
    def iniciar(self):
        self._activo = True
        if self.datos_cache is not None:
            self.vista._estado_identificacion("Preparando lector de huella…")
            QTimer.singleShot(0, lambda: self._procesar_datos(self.datos_cache))
        else:
            self.vista._estado_identificacion("Descargando huellas del examen…")
            self._descargar()

    def detener(self):
        """Corta la identificación en curso (botón cancelar / cierre)."""
        if not self.activo:
            return
        self._activo = False
        self._cancelado = True
        self._pendiente_red = False
        self._cerrar_lector()

    # ── pasos ──────────────────────────────────────────────────────
    def _descargar(self):
        if not self._activo:
            return
        url = f"{self.vista.api_base_url}/marcaciones/plantillas-examen"
        url_version = f"{url}/version"
        params = {"limite": LIMITE_PLANTILLAS}
        if self.id_examen:
            params["id_examen"] = self.id_examen
        headers = {"X-App-Key": self.app_key}

        def pedir():
            version = None
            version_disponible = False
            try:
                respuesta_version = _sesion().get(
                    url_version, params=params, headers=headers, timeout=10
                )
                version_disponible = True
                if respuesta_version.status_code == 200:
                    try:
                        version = respuesta_version.json().get("version")
                    except ValueError:
                        version = None
            except requests.RequestException:
                pass

            if version:
                datos_cache = cache_plantillas.cargar(self.id_examen, version)
                if datos_cache is not None:
                    log.info("Huellas cargadas desde el caché local del examen")
                    return datos_cache, _preparar_plantillas(datos_cache)
            elif not version_disponible:
                datos_cache = cache_plantillas.cargar(self.id_examen)
                if datos_cache is not None:
                    log.warning(
                        "No se pudo consultar la versión de huellas; se usa el caché local"
                    )
                    return datos_cache, _preparar_plantillas(datos_cache)

            respuesta = _sesion().get(url, params=params, headers=headers, timeout=30)
            if respuesta.status_code != 200:
                raise RuntimeError(respuesta.text or "error del servidor")
            datos = respuesta.json()
            version_respuesta = datos.get("version") or version
            if version_respuesta:
                try:
                    cache_plantillas.guardar(self.id_examen, datos, version_respuesta)
                except Exception:
                    log.warning("No se pudo guardar el caché local de huellas", exc_info=True)
            return datos, _preparar_plantillas(datos)

        self._pendiente_red = True
        self._entrega = _ejecutar_en_hilo(pedir, self._descarga_lista)

    def _descarga_lista(self, resultado, error):
        self._pendiente_red = False
        if self._cancelado or not self._activo:
            return
        if error is not None:
            log.error("Error descargando las huellas del examen: %s", error)
            self._fallar(f"No se pudieron descargar las huellas: {error}")
            return
        datos, preparado = resultado
        self.vista._guardar_huellas_examen_cache(datos)
        self._procesar_datos(datos, preparado)

    def _procesar_datos(self, datos, preparado=None):
        if not self._activo:
            return
        self.candidatos = datos.get("candidatos") or []
        self.sin_habilitar = datos.get("sin_habilitar") or []
        self._version_plantillas = datos.get("version")
        self.vista._resumen_huellas(len(self.candidatos), len(self.sin_habilitar))

        if not self.candidatos:
            if self.sin_habilitar:
                self._fallar(
                    "Hay huellas registradas en este examen, pero ninguna "
                    "está habilitada para marcar asistencia."
                )
            else:
                self._fallar("Ningún postulante de este examen tiene huellas habilitadas.")
            return

        # Descodificar miles de plantillas es trabajo inútil si ya se hizo
        # para estos mismos datos: se reutiliza el resultado.
        if preparado is not None:
            self._plantillas, self._indices, self._formato = preparado
            self.vista._plantillas_procesadas = (datos, *preparado)
        else:
            procesado = getattr(self.vista, "_plantillas_procesadas", None)
            if procesado is not None and procesado[0] is datos:
                _, self._plantillas, self._indices, self._formato = procesado
            else:
                self._plantillas, self._indices, self._formato = _preparar_plantillas(datos)
                self.vista._plantillas_procesadas = (
                    datos, self._plantillas, self._indices, self._formato)
        self._posicion = 0
        self._captura_actual = None

        QTimer.singleShot(0, self._conectar)

    def _conectar(self):
        if not self._activo:
            return
        try:
            lector = getattr(self.vista, "_lector_abierto", None)
            if (lector is not None and getattr(lector, "conectado", False)
                    and getattr(lector, "tipo", None) == self._formato):
                # Ya estaba abierto de la vuelta anterior: no se vuelve a
                # escanear el USB ni a inicializar el SDK.
                self.lector = lector
            else:
                self.lector = crear_lector(self._formato)
                self.lector.conectar()
                if getattr(self.lector, "soporta_sondeo", False):
                    self.vista._lector_abierto = self.lector
        except Exception as error:
            log.exception("Error conectando el lector de huella")
            self.lector = None
            self._fallar(str(error))
            return
        self._usar_base_1n = self._soporta_base_1n()
        if self._usar_base_1n:
            QTimer.singleShot(0, self._preparar_base_1n)
        else:
            QTimer.singleShot(0, self._comparar)

    def _soporta_base_1n(self):
        """True si el lector puede identificar con una caché 1:N nativa."""
        metodos = (
            "iniciar_base_huellas",
            "agregar_lote_base_huellas",
            "terminar_base_huellas",
            "base_huellas_lista",
            "identificar_captura",
            "descartar_base_huellas",
        )
        if not all(callable(getattr(self.lector, nombre, None))
                   for nombre in metodos):
            return False
        disponible = getattr(self.lector, "base_huellas_disponible", None)
        return disponible() if callable(disponible) else True

    def _clave_base_1n(self):
        version = self._version_plantillas
        if version is None:
            # Sin versión del servidor, se usa la instancia preparada: es
            # preferible recargar la base antes que identificar con datos viejos.
            version = f"mem:{id(self._plantillas)}"
        return (self.id_examen, self._formato, version, len(self._indices))

    def _preparar_base_1n(self):
        """Carga la caché 1:N sin bloquear la interfaz."""
        if not self._activo:
            return
        if not self._usar_base_1n:
            QTimer.singleShot(0, self._comparar)
            return
        clave = self._clave_base_1n()
        try:
            if self.lector.base_huellas_lista(clave):
                QTimer.singleShot(0, self._comparar)
                return
            self.vista._estado_identificacion("Preparando huellas del examen…")
            self.lector.iniciar_base_huellas()
        except Exception as error:
            log.warning(
                "No se pudo preparar la base 1:N; se usará comparación "
                "individual: %s", error,
            )
            self._usar_base_1n = False
            try:
                self.lector.descartar_base_huellas()
            except Exception:  # pragma: no cover
                pass
            QTimer.singleShot(0, self._comparar)
            return
        self._base_1n_clave = clave
        self._base_1n_pos = 0
        self._base_1n_inicio = time.perf_counter()
        QTimer.singleShot(0, self._cargar_lote_base_1n)

    def _cargar_lote_base_1n(self):
        """Agrega plantillas durante un presupuesto corto y devuelve el control."""
        if not self._activo:
            return
        total = len(self._indices)
        inicio = time.perf_counter()
        try:
            while self._base_1n_pos < total:
                hasta = min(total, self._base_1n_pos + LOTE_CARGA_BASE_HUELLAS)
                nuevo_pos = self.lector.agregar_lote_base_huellas(
                    self._plantillas, self._indices, self._base_1n_pos, hasta)
                if nuevo_pos <= self._base_1n_pos:
                    raise RuntimeError("La carga de la base 1:N no avanzó")
                self._base_1n_pos = nuevo_pos
                if (time.perf_counter() - inicio) * 1000 >= PRESUPUESTO_CARGA_MS:
                    break
            if self._base_1n_pos < total:
                self.vista._estado_identificacion(
                    f"Preparando huellas… {self._base_1n_pos}/{total}")
                QTimer.singleShot(0, self._cargar_lote_base_1n)
                return
            self.lector.terminar_base_huellas(self._base_1n_clave)
        except Exception as error:
            log.warning(
                "No se pudo cargar la base 1:N; se usará comparación "
                "individual: %s", error,
            )
            self._usar_base_1n = False
            self._base_1n_clave = None
            try:
                self.lector.descartar_base_huellas()
            except Exception:  # pragma: no cover
                pass
            QTimer.singleShot(0, self._comparar)
            return
        gastado = time.perf_counter() - self._base_1n_inicio
        log.info("Base 1:N lista: %d plantillas en %.2f s", total, gastado)
        QTimer.singleShot(0, self._comparar)

    # ── captura y comparación ──────────────────────────────────────
    def _capturar_si_hay_dedo(self):
        """Devuelve la captura, o ``None`` si todavía no hay dedo."""
        sondeo = getattr(self.lector, "soporta_sondeo", False)
        try:
            if sondeo:
                return self.lector.capturar_plantilla_actual(timeout=0)
            return self.lector.capturar_plantilla_actual()
        except RuntimeError as error:
            if _ERROR_SIN_DEDO in str(error):
                return None
            raise

    def _comparar(self):
        """Espera el dedo sin bloquear y compara con las huellas habilitadas."""
        if not self._activo:
            return
        total = len(self._indices)
        try:
            if self._usar_base_1n:
                self._paso_base_1n()
            elif hasattr(self.lector, "comparar_captura_con_plantilla"):
                self._paso_con_captura(total)
            else:
                self._paso_por_plantilla(total)
        except RuntimeError as error:
            if _ERROR_SIN_DEDO in str(error):
                self._posicion = 0
                self._captura_actual = None
                QTimer.singleShot(250, self._comparar)
                return
            log.exception("Error comparando con el lector")
            self._fallar(f"Error del lector de huella: {error}")
        except Exception as error:
            log.exception("Error comparando con el lector")
            self._fallar(f"Error del lector de huella: {error}")

    def _paso_base_1n(self):
        """Identifica la captura con una sola llamada nativa 1:N."""
        if self._captura_actual is None:
            if not self._aviso_espera:
                self.vista._estado_identificacion("Apoya el dedo en el lector…")
                self._aviso_espera = True
            self._captura_actual = self._capturar_si_hay_dedo()
            if self._captura_actual is None:
                QTimer.singleShot(INTERVALO_SONDEO_MS, self._comparar)
                return
            self._aviso_espera = False

        inicio = time.perf_counter()
        try:
            resultado = self.lector.identificar_captura(self._captura_actual)
        except Exception as error:
            log.warning(
                "Falló la identificación 1:N; se usará comparación individual: %s",
                error,
            )
            self._usar_base_1n = False
            self._posicion = 0
            try:
                self.lector.descartar_base_huellas()
            except Exception:  # pragma: no cover
                pass
            self._paso_con_captura(len(self._indices))
            return

        gastado_ms = (time.perf_counter() - inicio) * 1000
        if resultado is None:
            log.info("Huella sin coincidencia en la base 1:N (%.0f ms)", gastado_ms)
            self._sin_coincidencia()
            return

        indice, score = resultado
        log.info(
            "Identificación 1:N en %.0f ms: coincidencia con %s",
            gastado_ms, self.candidatos[indice].get("nombre_completo"),
        )
        self._registrar(self.candidatos[indice], self._plantillas[indice], score)

    def _paso_con_captura(self, total):
        """Respaldo para lectores que capturan una sola vez (ZKTeco)."""
        if self._captura_actual is None:
            if not self._aviso_espera:
                self.vista._estado_identificacion("Apoya el dedo en el lector…")
                self._aviso_espera = True
            self._captura_actual = self._capturar_si_hay_dedo()
            if self._captura_actual is None:
                QTimer.singleShot(INTERVALO_SONDEO_MS, self._comparar)
                return
            self._aviso_espera = False

        inicio = time.perf_counter()
        while self._posicion < total:
            indice = self._indices[self._posicion]
            try:
                coincide, score = self.lector.comparar_captura_con_plantilla(
                    self._captura_actual, self._plantillas[indice]
                )
            except FormatoIncompatibleError:
                coincide, score = False, 0.0
            if coincide:
                log.info("Identificación automática: coincidencia con %s",
                         self.candidatos[indice].get("nombre_completo"))
                self._registrar(self.candidatos[indice], self._plantillas[indice], score)
                return
            self._posicion += 1
            gastado_ms = (time.perf_counter() - inicio) * 1000
            if gastado_ms >= PRESUPUESTO_COMPARACION_MS and self._posicion < total:
                self.vista._estado_identificacion(
                    f"Buscando coincidencia ({self._posicion}/{total})…")
                QTimer.singleShot(0, self._comparar)
                return
        self._sin_coincidencia()

    def _paso_por_plantilla(self, total):
        """Lectores que capturan en cada comparación (libfprint): como antes."""
        self.vista._estado_identificacion(
            f"Apoya el dedo en el lector — buscando ({self._posicion + 1}/{total})…"
        )
        indice = self._indices[self._posicion]
        try:
            coincide, score = self._comparar_una(self._plantillas[indice])
        except FormatoIncompatibleError:
            coincide, score = False, 0.0

        if coincide:
            log.info("Identificación automática: coincidencia con %s",
                     self.candidatos[indice].get("nombre_completo"))
            self._registrar(self.candidatos[indice], self._plantillas[indice], score)
            return
        self._posicion += 1
        if self._posicion >= total:
            self._sin_coincidencia()
            return
        QTimer.singleShot(0, self._comparar)

    def _comparar_una(self, plantilla):
        """Compara con un lector concreto (libfprint o ZKTeco)."""
        comparar = getattr(self.lector, "comparar_con_plantilla", None)
        if comparar is not None:
            # El dedo se declara desconocido: al identificar no sabemos qué
            # dedo ponds, y si la plantilla lo fija libfprint espera a ese
            # dedo concreto en vez de comparar.
            return comparar(plantilla, forzar_dedo_desconocido=True)
        return self.lector.verificar_plantilla(plantilla)

    # ── desenlaces ─────────────────────────────────────────────────
    def _registrar(self, candidato, plantilla, score):
        """Da de alta el ingreso con la huella que coincidió.

        Se reenvía la plantilla ya guardada: la comparación la hizo el
        lector localmente y el servidor confía en su veredicto. La petición
        sale en segundo plano para no congelar la pantalla.
        """
        self._activo = False
        self._t_match = time.perf_counter()
        self.vista._identificado_provisional(candidato)
        self._cerrar_lector()
        url = f"{self.vista.api_base_url}/marcaciones/verificar-huella"
        headers = {"X-App-Key": self.app_key}
        datos = {
            "id_examen": self.id_examen,
            "id_postulante": candidato["id_postulante"],
            "tipo_dedo": candidato["tipo_dedo"],
            "score_cliente": int(score),
        }

        def enviar():
            inicio = time.perf_counter()
            respuesta = _sesion().post(
                url, headers=headers, data=datos,
                files={"file": ("huella.bin", plantilla, "application/octet-stream")},
                timeout=15,
            )
            log.info(
                "Registro de ingreso: HTTP %.0f ms",
                (time.perf_counter() - inicio) * 1000,
            )
            try:
                return respuesta.json()
            except ValueError:
                return {"mensaje": respuesta.text or "Respuesta inválida del servidor"}

        self._pendiente_red = True
        self._entrega = _ejecutar_en_hilo(
            enviar, lambda payload, error: self._registro_listo(candidato, payload, error))

    def _registro_listo(self, candidato, payload, error):
        self._pendiente_red = False
        if self._t_match is not None:
            log.info(
                "Tiempo desde la coincidencia hasta la respuesta: %.0f ms",
                (time.perf_counter() - self._t_match) * 1000,
            )
            self._t_match = None
        if self._cancelado:
            return
        if error is not None:
            log.error("Error registrando el ingreso por huella: %s", error)
            self.vista._identificacion_error(f"No se pudo registrar el ingreso: {error}")
            return
        self.vista._identificacion_lista(payload, candidato)

    def _sin_coincidencia(self):
        self._activo = False
        self._cerrar_lector()
        self.vista._identificacion_error(
            "Tu huella no coincide con ningún registro habilitado. "
            "Verifica que hayas registrado tu huella en el panel admin."
        )

    def _fallar(self, mensaje):
        self._activo = False
        # Tras un fallo el lector puede haber quedado en mal estado: se
        # descarta para que la próxima vuelta lo abra de nuevo.
        self._cerrar_lector(descartar=True)
        self.vista._identificacion_error(mensaje)

    def _cerrar_lector(self, descartar=False):
        lector, self.lector = self.lector, None
        if lector is None:
            return
        compartido = getattr(self.vista, "_lector_abierto", None) is lector
        if compartido and not descartar:
            return  # se queda abierto para la siguiente identificación
        if compartido:
            self.vista._lector_abierto = None
        try:
            lector.cerrar()
        except Exception:  # pragma: no cover
            pass


class IdentifyWorker(QThread):
    """Envía una captura al reconocimiento facial 1:N del backend."""

    resultado = Signal(object, int, str)

    def __init__(self, url, headers, id_examen, image_bytes, parent=None):
        super().__init__(parent)
        self.url = url
        self.headers = headers
        self.id_examen = id_examen
        self.image_bytes = image_bytes

    def run(self):
        try:
            data = {}
            if self.id_examen is not None:
                data["id_examen"] = self.id_examen
            response = requests.post(
                self.url,
                headers=self.headers,
                data=data,
                files={"file": ("captura.jpg", self.image_bytes, "image/jpeg")},
                timeout=15
            )
            try:
                payload = response.json()
            except ValueError:
                payload = {"mensaje": response.text or "Respuesta inválida del servidor"}
            self.resultado.emit(payload, response.status_code, "")
        except requests.RequestException as error:
            self.resultado.emit({}, 0, str(error))