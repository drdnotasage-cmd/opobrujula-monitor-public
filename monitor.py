import json
import os
import logging
import tempfile
import re
import sys
from requests import exceptions as request_errors

from pathlib import Path
from difflib import SequenceMatcher
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit, unquote

from detector import Detector
from detector_boe import BOEDetector
from notificador import TelegramNotifier, TelegramError


# ============================================================
# OPOBRUJULA MONITOR
# Motor principal de monitorizacion
# ============================================================

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
STATE_FILE = BASE / "state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("OpoBrujula")


# ============================================================
# DIAGNOSTICOS SEGUROS (el repositorio y sus registros son publicos)
# ============================================================

class MonitorDiagnosticError(RuntimeError):
    def __init__(self, stage, detail, original_type="RuntimeError"):
        super().__init__(detail)
        self.stage = stage
        self.detail = detail
        self.original_type = original_type


def safe_error_reason(error):
    # Nunca publicar str(error), respuestas HTTP o URLs de Telegram sin filtrar.
    if isinstance(error, MonitorDiagnosticError):
        return error.detail
    if isinstance(error, request_errors.HTTPError):
        response = error.response
        code = response.status_code if response is not None else None
        return f"HTTP {code}" if isinstance(code, int) else "Error HTTP"
    if isinstance(error, request_errors.ConnectTimeout):
        return "Tiempo de espera agotado al conectar"
    if isinstance(error, request_errors.ReadTimeout):
        return "Tiempo de espera agotado al recibir datos"
    if isinstance(error, request_errors.Timeout):
        return "Tiempo de espera agotado"
    if isinstance(error, request_errors.SSLError):
        return "Error de certificado SSL/TLS"
    if isinstance(error, request_errors.ConnectionError):
        return "Error de conexión"
    if isinstance(error, request_errors.JSONDecodeError):
        return "Respuesta JSON no válida"
    if isinstance(error, TelegramError):
        msg = str(error)
        match = re.match(r"Telegram HTTP (\d{3}):", msg)
        if match:
            code = int(match.group(1))
            known = {400: "solicitud o tema inválido", 401: "autenticación inválida",
                     403: "acceso denegado o permisos insuficientes", 429: "límite de envíos"}
            return f"Telegram HTTP {code}" + (f" ({known[code]})" if code in known else "")
        if "Límite de envíos" in msg:
            return "Telegram: límite de envíos"
        if "conexión con Telegram" in msg:
            return "Telegram: error de conexión"
        return "Telegram: envío no completado"
    if isinstance(error, RuntimeError):
        msg = str(error)
        if msg.startswith("No se encuentra el selector:"):
            return "No se encuentra el selector de contenido"
        for reason in ("La página no contiene datos válidos", "El documento devuelve una página HTML",
                       "Documento demasiado grande", "Documento vacío", "Respuesta inesperada de la API BOE"):
            if msg == reason:
                return reason
    return type(error).__name__


def safe_document_reference(url):
    # Solo host y ruta pública, sin credenciales, parámetros ni fragmentos.
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if parsed.scheme not in ("http", "https") or not host or host == "api.telegram.org":
            return "Documento"
        path = re.sub(r"[\x00-\x1f\x7f]", "", parsed.path)
        # Un enlace ajeno a las fuentes oficiales podría incluir datos privados.
        if not (host == "boe.es" or host.endswith(".boe.es") or host.endswith(".gob.es") or host == "gob.es"):
            return host + " (ruta omitida)"
        return (host + path)[:360]
    except (ValueError, TypeError):
        return "Documento"


def diagnostic_detail(error):
    if isinstance(error, MonitorDiagnosticError):
        return error.stage, error.detail, error.original_type
    return "Monitorización", safe_error_reason(error), type(error).__name__


# ============================================================
# CONFIGURACION Y ESTADO
# ============================================================

def load_json(path):

    with open(path, encoding="utf-8") as file:
        return json.load(file)


def save_state(state):

    temporary = STATE_FILE.with_suffix(".tmp")

    with open(temporary, "w", encoding="utf-8") as file:

        json.dump(
            state,
            file,
            ensure_ascii=False,
            indent=2,
            sort_keys=True
        )

    temporary.replace(STATE_FILE)


def get_settings(config, monitor):

    return {
        **config.get("settings", {}),
        **monitor.get("settings", {})
    }


def now(config):

    timezone = config.get(
        "timezone",
        "Europe/Madrid"
    )

    return datetime.now(
        ZoneInfo(timezone)
    ).strftime("%d/%m/%Y %H:%M:%S")


def destinations(monitor):

    return monitor.get("destinations", [])


def filename_from_url(url):

    name = unquote(
        Path(urlsplit(url).path).name
    )

    name = re.sub(
        r'[\\/:*?"<>|\x00-\x1f]',
        "_",
        name
    )

    name = name.strip(". ")

    return name[:180] or "documento"


def get_memory(state, monitor_id):

    memory = state["monitors"].setdefault(
        monitor_id, {}
    )

    defaults = {
        "initialized": False,
        "documents": {},
        "pending": [],
        "text_hash": "",
        "links": {},
        "errors": 0
    }

    for key, value in defaults.items():
        memory.setdefault(key, value)

    return memory


# ============================================================
# VALIDACION DE CONFIGURACION
# ============================================================

def resolve_destination(destination):
    alias = destination.get("destination")
    if not isinstance(alias, str) or not alias:
        raise ValueError("Destino sin alias")
    try:
        mapping = json.loads(os.environ.get("TELEGRAM_DESTINATIONS", "{}"))
        target = mapping[alias]
        chat_id = str(target["chat_id"])
        thread_id = target.get("thread_id")
        if not (re.fullmatch(r"-?\d+", chat_id) or re.fullmatch(r"@[A-Za-z0-9_]+", chat_id)):
            raise ValueError()
        if thread_id is not None:
            thread_id = int(thread_id)
            if thread_id <= 0:
                raise ValueError()
        return chat_id, thread_id
    except (ValueError, KeyError, TypeError):
        raise ValueError("Destino secreto ausente o incorrecto") from None


def validate_destination(destination):
    resolve_destination(destination)


def validate_monitors(monitors):

    ids = set()

    for monitor in monitors:

        monitor_id = monitor.get("id")

        if not monitor_id:
            raise ValueError(
                "Existe un monitor sin identificador"
            )

        if monitor_id in ids:
            raise ValueError(
                f"Identificador duplicado: {monitor_id}"
            )

        ids.add(monitor_id)

        if not monitor.get("name"):
            raise ValueError(
                f"Monitor sin nombre: {monitor_id}"
            )

        url = monitor.get("url", "")

        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(
                f"URL incorrecta: {monitor_id}"
            )

        monitor_type = monitor.get("type", "web")

        if monitor_type not in ("web", "boe"):
            raise ValueError(
                f"Tipo de monitor incorrecto: {monitor_id}"
            )

        if monitor_type == "boe":

            if not monitor.get("keywords"):
                raise ValueError(
                    "El monitor BOE requiere palabras clave"
                )

        if not destinations(monitor):
            raise ValueError(
                f"Monitor sin destinos: {monitor_id}"
            )

        for destination in destinations(monitor):
            validate_destination(destination)


# ============================================================
# COLA DE NOTIFICACIONES
# ============================================================

def queue_event(memory, monitor, event):
    event["deliveries"] = []
    registered = set()
    for destination in destinations(monitor):
        alias = destination["destination"]
        if alias in registered:
            continue
        registered.add(alias)
        event["deliveries"].append({
            "destination": alias,
            "message_sent": False,
            "file_sent": False
        })
    memory.setdefault("pending", []).append(event)


# ============================================================
# ENVIO DE NOTIFICACIONES
# ============================================================

def build_message(event, monitor):

    document = event.get("document")
    title_limit = 2600 if event["type"] == "Actualización de la página" else 1500

    message = (
        "🧭 OPOBRÚJULA MONITOR\n\n"
        f"🔔 {event['type']}\n\n"
        f"🏛 {monitor['name']}\n\n"
        f"📄 {event['title'][:title_limit]}\n\n"
        f"🕒 {event['date']}\n\n"
        f"🔗 Fuente oficial:\n{monitor['url']}"
    )

    if document:

        message += (
            "\n\n📥 Enlace directo al documento:\n"
            + document["url"]
        )

    return message[:4096]


def process_pending(
    memory,
    monitor,
    config,
    detector,
    telegram,
    state
):

    settings = get_settings(config, monitor)

    remaining = []

    for event in memory.get("pending", []):

        document = event.get("document")

        message = build_message(event, monitor)

        downloaded = None

        for delivery in event["deliveries"]:

            chat_id, thread_id = resolve_destination(delivery)

            stage = "Envío de mensaje a Telegram"
            try:

                # Enviar mensaje y enlace oficial

                if not delivery["message_sent"]:

                    if settings.get("send_links", True):

                        telegram.send_message(
                            chat_id,
                            message,
                            thread_id
                        )

                    delivery["message_sent"] = True

                    save_state(state)

                # Enviar documento adjunto

                if not delivery["file_sent"]:

                    if (
                        document
                        and settings.get("send_files", True)
                    ):

                        try:

                            if downloaded is None:

                                stage = "Descarga de adjunto"
                                downloaded = (
                                    detector.download_document(
                                        document["url"],
                                        settings.get(
                                            "max_file_size_mb",
                                            49
                                        )
                                    )
                                )

                        except RuntimeError as error:

                            if (
                                "demasiado grande"
                                not in str(error)
                            ):
                                raise

                            stage = "Envío de aviso de tamaño a Telegram"
                            telegram.send_message(
                                chat_id,
                                (
                                    "⚠️ El archivo supera "
                                    "el límite de tamaño.\n\n"
                                    "Descarga oficial:\n"
                                    + document["url"]
                                ),
                                thread_id
                            )

                        else:

                            expected = document.get("hash")

                            if (
                                expected
                                and downloaded["hash"]
                                != expected
                            ):

                                log.warning(
                                    "El documento ha cambiado "
                                    "desde su deteccion"
                                )

                            stage = "Preparación de adjunto"
                            with tempfile.TemporaryDirectory() as tmp:

                                path = (
                                    Path(tmp)
                                    / filename_from_url(
                                        document["url"]
                                    )
                                )

                                path.write_bytes(
                                    downloaded["content"]
                                )

                                caption = (
                                    "🧭 OpoBrújula Monitor\n\n"
                                    + event["title"][:300]
                                    + "\n\n"
                                    + document["url"]
                                )

                                stage = "Envío de adjunto a Telegram"
                                telegram.send_document(
                                    chat_id,
                                    path,
                                    caption=caption,
                                    thread_id=thread_id
                                )

                    delivery["file_sent"] = True

                    save_state(state)

                if delivery.pop("last_error_detail", None):
                    save_state(state)

            except Exception as error:

                detail = f"{stage}: {safe_error_reason(error)}"
                if document and stage == "Descarga de adjunto":
                    detail += f" | {safe_document_reference(document['url'])}"
                delivery["last_error_detail"] = detail
                log.error("Error de envio en %s | Destino: %s | %s",
                          monitor["id"], delivery["destination"], detail)

        completed = all(
            delivery["message_sent"]
            and delivery["file_sent"]
            for delivery in event["deliveries"]
        )

        if not completed:
            remaining.append(event)

    memory["pending"] = remaining

    save_state(state)

    return not remaining


# ============================================================
# CAMBIOS DE TEXTO: COMPARACION Y CONTROL DE VERSIONES
# ============================================================

# Una version de texto ya observada no es una novedad, aunque el servidor
# la devuelva durante muchas consultas consecutivas. Guardamos sus huellas
# en state.json; solo los contenidos realmente desconocidos generan aviso.
def remember_variant(history, value):
    if value and value not in history:
        history.append(value)


def _short_changed_parts(before, after):
    """Si cambia una frase larga, mostrar la zona modificada con contexto."""
    if max(len(before), len(after)) <= 320:
        return before, after
    old, new = before.split(), after.split()
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while (suffix < min(len(old), len(new)) - prefix
           and old[-1 - suffix] == new[-1 - suffix]):
        suffix += 1

    def excerpt(words):
        start = max(0, prefix - 5)
        end = min(len(words), len(words) - suffix + 5)
        return (("… " if start else "") + " ".join(words[start:end])
                + (" …" if end < len(words) else ""))

    return excerpt(old), excerpt(new)


def _format_diff_section(label, fragments, limit):
    if not fragments:
        return ""
    # Reservar espacio para indicar explicitamente si hay mas diferencias.
    header = f"{label} ({len(fragments)}):"
    result = header
    shown = 0
    for fragment in fragments:
        remaining = limit - len(result) - 48
        if remaining < 35:
            break
        value = fragment[:min(420, remaining - 3)]
        result += "\n• " + value
        if len(value) < len(fragment):
            result += "…"
        shown += 1
    if shown < len(fragments):
        result += f"\n… y {len(fragments) - shown} fragmentos más."
    return result


def describe_text_change(previous, current):
    added, removed = [], []
    matcher = SequenceMatcher(None, previous, current, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old, new = previous[i1:i2], current[j1:j2]
        if tag == "replace" and len(old) == len(new) == 1:
            before, after = _short_changed_parts(old[0], new[0])
            removed.append(before)
            added.append(after)
        else:
            removed.extend(old)
            added.extend(new)
    budget = 650 if added and removed else 1250
    return "\n\n".join(part for part in (
        _format_diff_section("➕ Añadido / texto nuevo", added, budget),
        _format_diff_section("➖ Eliminado / texto anterior", removed, budget)
    ) if part)


def compare_web_text(memory, current, monitor_id):
    """Mantener la ultima version aceptada y evitar avisos por alternancia.

    El text_hash y los links originales siguen reflejando la consulta real.
    Se crea la primera copia sin inventar el texto historico que no existia.
    """
    blocks = current["text_blocks"]
    signature = Detector.hash_content(" ".join(blocks))
    raw_hash = current["text_hash"]
    snapshot = memory.get("page_text")
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        snapshot = {
            "version": 1,
            "blocks": blocks,
            "hash": signature,
            "recent": [signature],
            "legacy_raw": memory.get("text_hash", ""),
        }
        memory["page_text"] = snapshot
        if memory.get("initialized"):
            log.info("%s | Primera copia de texto: referencias antiguas conservadas", monitor_id)
            # Si ha cambiado justo durante la instalación, no silenciar
            # por completo una posible novedad que aun no podemos comparar.
            if snapshot["legacy_raw"] and snapshot["legacy_raw"] != raw_hash:
                return ("Se detectó una diferencia desde la consulta anterior. "
                        "Es la primera copia de texto de la nueva versión; "
                        "no existe una copia anterior para mostrar el detalle. "
                        "Consulta la fuente oficial. A partir de ahora se mostrarán las diferencias.")
        return ""

    recent = snapshot.setdefault("recent", [])
    # Migracion compatible con el estado de la version anterior. No borrar
    # las huellas ya aprendidas ni los avisos pendientes de cada destino.
    remember_variant(recent, snapshot.get("hash"))
    snapshot.pop("candidate", None)
    repeated = signature in recent or raw_hash == snapshot.get("legacy_raw")
    if repeated:
        if signature != snapshot["hash"]:
            log.info("%s | Version de texto ya conocida; sin repetir aviso", monitor_id)
        # La referencia pasa a la version realmente consultada, para que
        # el proximo contenido desconocido se compare con la pagina visible.
        snapshot["blocks"] = blocks
        snapshot["hash"] = signature
        remember_variant(recent, signature)
        return ""

    description = describe_text_change(snapshot["blocks"], blocks)
    snapshot["blocks"] = blocks
    snapshot["hash"] = signature
    remember_variant(recent, signature)
    return description


def describe_new_links(new_links):
    if not new_links:
        return ""
    result = "🔗 Nuevos enlaces:"
    shown = 0
    for item in new_links[:5]:
        # No cortar una URL a la mitad. El enlace oficial sigue en el mensaje.
        title, url = item.rsplit("\n", 1)
        line = "\n\n" + title[:180] + "\n" + url
        if len(result) + len(line) > 1050:
            break
        result += line
        shown += 1
    if shown < len(new_links):
        result += f"\n… y {len(new_links) - shown} enlaces más en la fuente oficial."
    return result


# ============================================================
# DETECCION DE DOCUMENTOS
# ============================================================

def scan_monitor(
    monitor,
    config,
    state,
    detector,
    telegram
):

    monitor_id = monitor["id"]

    settings = get_settings(config, monitor)

    log.info(
        "Consultando: %s",
        monitor["name"]
    )

    memory = get_memory(
        state,
        monitor_id
    )

    # Reintentar notificaciones pendientes

    process_pending(
        memory,
        monitor,
        config,
        detector,
        telegram,
        state
    )

    # Consultar pagina o API

    try:
        current = detector.scan(monitor)
    except Exception as error:
        stage = "Consulta de API BOE" if monitor.get("type") == "boe" else "Consulta o lectura de página"
        raise MonitorDiagnosticError(stage, safe_error_reason(error), type(error).__name__) from None

    first_run = not memory["initialized"]

    notify = (
        not first_run
        or settings.get(
            "notify_on_first_run",
            False
        )
    )

    document_changes = 0

    download_errors = 0
    download_details = []

    known = memory["documents"]

    for url, document in current["documents"].items():

        previous = known.get(url)

        new_document = previous is None

        current_hash = None

        verify_document = (
            new_document
            or settings.get(
                "detect_modified_documents",
                True
            )
        )

        if verify_document:

            try:

                downloaded = detector.download_document(
                    url,
                    settings.get(
                        "max_file_size_mb",
                        49
                    )
                )

                current_hash = downloaded["hash"]

            except RuntimeError as error:

                if "demasiado grande" not in str(error):

                    download_errors += 1

                    detail = f"{safe_error_reason(error)} | {safe_document_reference(url)}"
                    download_details.append(detail)
                    log.warning("No se pudo verificar: %s", detail)

                    continue

            except Exception as error:

                download_errors += 1
                detail = f"{safe_error_reason(error)} | {safe_document_reference(url)}"
                download_details.append(detail)
                log.warning("No se pudo descargar: %s", detail)

                continue

        elif previous:

            current_hash = previous.get("hash")

        modified = (
            previous is not None
            and previous.get("hash") is not None
            and current_hash is not None
            and previous["hash"] != current_hash
        )

        document["hash"] = current_hash

        event_type = None

        if (
            new_document
            and settings.get(
                "detect_new_documents",
                True
            )
        ):

            event_type = "Nueva publicación detectada"

        elif (
            modified
            and settings.get(
                "detect_modified_documents",
                True
            )
        ):

            event_type = "Documento actualizado"

        if event_type:

            document_changes += 1

            if notify:

                queue_event(
                    memory,
                    monitor,
                    {
                        "type": event_type,
                        "title": document["title"],
                        "date": now(config),
                        "document": document.copy()
                    }
                )

        known[url] = document

        save_state(state)

    # No completar la inicializacion si hay errores

    if first_run and download_errors:

        raise MonitorDiagnosticError("Inicialización / verificación documental",
                                     f"{download_errors} documento(s) sin verificar. {download_details[0]}")

    # ========================================================
    # DETECCION DE CAMBIOS DE TEXTO Y ENLACES
    # ========================================================

    # Solo los monitores web que detectan texto usan las nuevas copias.
    # BOE y los indices DGFP con deteccion de texto desactivada no cambian.
    detailed_text = (
        monitor.get("type", "web") == "web"
        and settings.get("detect_text_changes", True)
        and isinstance(current.get("text_blocks"), list)
    )

    if detailed_text:
        # Los enlaces ya vistos no vuelven a ser nuevos si una respuesta
        # del servidor desaparece momentaneamente y despues reaparece.
        seen = set(memory.get("seen_page_links", memory["links"]))
        new_links = [
            title + "\n" + url
            for url, title in current["links"].items()
            if url not in seen and url not in current["documents"]
        ]
        memory["seen_page_links"] = sorted(seen | set(current["links"]))
        text_details = compare_web_text(memory, current, monitor_id)
        if notify and (text_details or new_links) and (document_changes == 0 or new_links):
            description = "\n\n".join(part for part in (
                text_details, describe_new_links(new_links)
            ) if part)
            queue_event(memory, monitor, {
                "type": "Actualización de la página",
                "title": description,
                "date": now(config)
            })
        if text_details:
            log.info("%s | Cambio de texto con diferencias identificadas", monitor_id)
    else:
        # Compatibilidad si se instala monitor.py antes que detector.py,
        # y comportamiento original del BOE y otros detectores.
        text_changed = (
            memory["text_hash"]
            and memory["text_hash"]
            != current["text_hash"]
        )

        new_links = [
            title + "\n" + url

            for url, title in current["links"].items()

            if url not in memory["links"]

            and url not in current["documents"]
        ]

        if (
            notify

            and settings.get(
                "detect_text_changes",
                True
            )

            and (text_changed or new_links)

            and (
                document_changes == 0
                or new_links
            )
        ):

            description = (
                "Se han detectado cambios "
                "en el contenido de la página oficial."
            )

            if new_links:

                description += (
                    "\n\nNuevos enlaces:\n"
                    + "\n\n".join(new_links[:5])
                )

            queue_event(
                memory,
                monitor,
                {
                    "type": "Actualización de la página",
                    "title": description,
                    "date": now(config)
                }
            )

    # ========================================================
    # GUARDAR ESTADO
    # ========================================================

    memory["text_hash"] = current["text_hash"]

    memory["links"] = current["links"]

    memory["initialized"] = True

    memory["last_check"] = now(config)

    save_state(state)

    # Enviar las nuevas notificaciones

    delivered = process_pending(
        memory,
        monitor,
        config,
        detector,
        telegram,
        state
    )

    log.info(
        "%s | Documentos: %s | Cambios: %s | Pendientes: %s",
        monitor["name"],
        len(current["documents"]),
        document_changes,
        len(memory["pending"])
    )

    if download_errors or not delivered:

        causes = []
        if download_errors:
            causes.append(f"{download_errors} documento(s) sin verificar: {download_details[0]}")
        if not delivered:
            pending_errors = [f"{delivery['destination']}: {delivery.get('last_error_detail', 'entrega pendiente')}"
                              for event in memory.get("pending", []) for delivery in event.get("deliveries", [])
                              if not (delivery.get("message_sent") and delivery.get("file_sent"))]
            causes.append(f"{len(pending_errors)} entrega(s) pendiente(s): " + (pending_errors[0] if pending_errors else "sin detalle"))
        stage = "Verificación documental y entrega" if download_errors and not delivered else ("Verificación documental" if download_errors else "Entrega de avisos")
        raise MonitorDiagnosticError(stage, " | ".join(causes)[:1000])

    memory["last_success"] = now(config)

    memory["errors"] = 0

    memory.pop("last_error", None)
    memory.pop("last_error_stage", None)
    memory.pop("last_error_detail", None)

    save_state(state)


# ============================================================
# ALERTAS DE ERRORES
# ============================================================

def report_error(
    monitor,
    config,
    state,
    telegram,
    error
):

    settings = get_settings(config, monitor)

    memory = get_memory(
        state,
        monitor["id"]
    )

    memory["errors"] = (
        memory.get("errors", 0) + 1
    )

    stage, detail, original_type = diagnostic_detail(error)
    memory["last_error"] = original_type
    memory["last_error_stage"] = stage
    memory["last_error_detail"] = detail
    log.error("Diagnóstico %s | %s | %s", monitor["id"], stage, detail)

    memory["last_check"] = now(config)

    save_state(state)

    if not settings.get("notify_errors", True):
        return

    # Evitar enviar una alerta cada cinco minutos

    if memory["errors"] not in (3, 10, 50):
        return

    message = (
        "⚠️ OPOBRÚJULA MONITOR\n\n"
        "Error de monitorización\n\n"
        f"🏛 Página: {monitor['name']}\n\n"
        f"❌ Fallos consecutivos: {memory['errors']}\n"
        f"🔎 Fase: {stage}\n"
        f"Motivo: {detail}\n"
        f"Última comprobación correcta: {memory.get('last_success', 'Sin registro')}\n"
        f"🕒 Fecha: {now(config)}\n\n"
        f"🔗 {monitor['url']}"
    )

    for destination in config.get(
        "admin_destinations", []
    ):

        try:

            telegram.send_message(
                resolve_destination(destination)[0],
                message,
                resolve_destination(destination)[1]
            )

        except Exception:

            log.error(
                "No se pudo enviar la alerta "
                "al administrador"
            )


# ============================================================
# SELECCION AUTOMATICA DEL DETECTOR
# ============================================================

def create_detector(config, monitor):

    settings = get_settings(
        config,
        monitor
    )

    parameters = {
        "timeout": settings.get(
            "request_timeout",
            30
        ),
        "retries": settings.get(
            "max_retries",
            3
        )
    }

    monitor_type = monitor.get(
        "type",
        "web"
    )

    if monitor_type == "boe":

        log.info(
            "Utilizando detector especializado BOE"
        )

        return BOEDetector(**parameters)

    return Detector(**parameters)


# ============================================================
# MOTOR PRINCIPAL
# ============================================================

def main():

    log.info(
        "========================================"
    )

    log.info(
        "INICIANDO OPOBRUJULA MONITOR"
    )

    log.info(
        "========================================"
    )

    config = load_json(CONFIG_FILE)

    state = load_json(STATE_FILE)

    state.setdefault("version", 1)

    state.setdefault("monitors", {})

    monitors = [

        monitor

        for monitor in config.get(
            "monitors",
            []
        )

        if monitor.get("enabled", True)
    ]

    if not monitors:

        log.warning(
            "No hay monitores activos configurados"
        )

        return 0

    validate_monitors(monitors)
    for destination in config.get("admin_destinations", []):
        validate_destination(destination)
    for memory in state["monitors"].values():
        for event in memory.get("pending", []):
            for delivery in event.get("deliveries", []):
                if "chat_id" in delivery or "thread_id" in delivery:
                    raise ValueError("Hay destinos antiguos en state.json; migrarlos antes de continuar")

    telegram = TelegramNotifier()

    failures = 0

    log.info(
        "Monitores activos: %s",
        len(monitors)
    )

    # Ampliacion DGFP: conservar los enlaces de la consulta anterior.
    if config.get("discovery_administrativo", {}).get("enabled"):
        try:
            from descubrimiento import seed
            seed(config, state)
        except Exception as error:
            failures += 1
            log.error("Error preparando descubrimiento DGFP: %s", type(error).__name__)

    for monitor in monitors:

        detector = None

        try:

            detector = create_detector(
                config,
                monitor
            )

            scan_monitor(
                monitor,
                config,
                state,
                detector,
                telegram
            )

        except Exception as error:

            failures += 1

            log.error(
                "Error en %s: %s",
                monitor["id"],
                type(error).__name__
            )

            report_error(
                monitor,
                config,
                state,
                telegram,
                error
            )

        finally:
            if detector is not None:
                detector.session.close()

    # Ampliacion DGFP: seguir las paginas nuevas sin alterar los monitores originales.
    if config.get("discovery_administrativo", {}).get("enabled"):
        try:
            from descubrimiento import run
            failures += run(
                config, state, telegram,
                create_detector=create_detector,
                scan_monitor=scan_monitor,
                report_error=report_error,
                save_state=save_state
            )
        except Exception as error:
            failures += 1
            log.error("Error en descubrimiento DGFP: %s", type(error).__name__)

    save_state(state)

    log.info("MONITORIZACION FINALIZADA")
    log.info("Monitores consultados: %s", len(monitors))
    log.info("Monitores con errores: %s", failures)

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
