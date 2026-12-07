import json
import os
import logging
import tempfile
import re
import sys

from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit, unquote

from detector import Detector
from detector_boe import BOEDetector
from notificador import TelegramNotifier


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

    message = (
        "🧭 OPOBRÚJULA MONITOR\n\n"
        f"🔔 {event['type']}\n\n"
        f"🏛 {monitor['name']}\n\n"
        f"📄 {event['title'][:1500]}\n\n"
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

                                telegram.send_document(
                                    chat_id,
                                    path,
                                    caption=caption,
                                    thread_id=thread_id
                                )

                    delivery["file_sent"] = True

                    save_state(state)

            except Exception as error:

                log.error(
                    "Error de envio en %s: %s",
                    monitor["id"],
                    type(error).__name__
                )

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

    current = detector.scan(monitor)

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

                    log.warning(
                        "No se pudo verificar: %s",
                        url
                    )

                    continue

            except Exception:

                download_errors += 1

                log.warning(
                    "No se pudo descargar: %s",
                    url
                )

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

        raise RuntimeError(
            "Inicializacion incompleta: "
            "hay documentos sin verificar"
        )

    # ========================================================
    # DETECCION DE CAMBIOS DE TEXTO Y ENLACES
    # ========================================================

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

        raise RuntimeError(
            "Comprobacion o notificacion incompleta"
        )

    memory["last_success"] = now(config)

    memory["errors"] = 0

    memory.pop("last_error", None)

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

    memory["last_error"] = type(error).__name__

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
