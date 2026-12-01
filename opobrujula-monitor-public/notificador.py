import os
import time
import requests


class TelegramError(Exception):
    pass


class TelegramNotifier:

    def __init__(self):
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

        if not self.token:
            raise TelegramError(
                "No se ha configurado TELEGRAM_BOT_TOKEN"
            )

        self.base_url = (
            f"https://api.telegram.org/bot{self.token}"
        )

    def _send(self, method, data, files=None):

        for attempt in range(3):

            try:
                if files:
                    for item in files.values():
                        item[1].seek(0)

                response = requests.post(
                    f"{self.base_url}/{method}",
                    data=data,
                    files=files,
                    timeout=(15, 120)
                )

                result = response.json()

            except (requests.RequestException, ValueError):
                if attempt == 2:
                    raise TelegramError(
                        "Error de conexión con Telegram"
                    ) from None

                time.sleep(5 * (attempt + 1))
                continue

            if result.get("ok"):
                return result["result"]

            if response.status_code == 429:
                wait = result.get(
                    "parameters", {}
                ).get("retry_after", 10)

                if attempt == 2:
                    raise TelegramError(
                        "Límite de envíos de Telegram"
                    )

                time.sleep(wait + 1)
                continue

            if response.status_code >= 500 and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue

            raise TelegramError(
                f"Telegram HTTP {response.status_code}: "
                f"{result.get('description', 'Error desconocido')}"
            )

        raise TelegramError("Envío no completado")

    def send_message(self, chat_id, text, thread_id=None):

        data = {
            "chat_id": str(chat_id),
            "text": text,
            "disable_web_page_preview": True
        }

        if thread_id:
            data["message_thread_id"] = int(thread_id)

        return self._send("sendMessage", data)

    def send_document(
        self,
        chat_id,
        file_path,
        caption="",
        thread_id=None
    ):

        data = {
            "chat_id": str(chat_id),
            "caption": caption[:1024]
        }

        if thread_id:
            data["message_thread_id"] = int(thread_id)

        with open(file_path, "rb") as document:

            files = {
                "document": (
                    os.path.basename(file_path),
                    document
                )
            }

            return self._send(
                "sendDocument",
                data,
                files
            )
