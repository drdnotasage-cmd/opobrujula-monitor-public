import logging
import re
import unicodedata

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urljoin

from detector import Detector


log = logging.getLogger("OpoBrujula")


class BOEDetector(Detector):

    BASE_URL = "https://www.boe.es"

    @staticmethod
    def normalize_search(text):

        text = unicodedata.normalize("NFKD", text)

        text = "".join(
            c for c in text
            if not unicodedata.combining(c)
        )

        return re.sub(
            r"\s+", " ", text
        ).strip().lower()

    def matches(self, text, keywords):

        normalized = self.normalize_search(text)

        return any(
            self.normalize_search(keyword) in normalized
            for keyword in keywords
            if keyword.strip()
        )

    def extract_items(self, node):

        if isinstance(node, dict):

            if "titulo" in node and "url_pdf" in node:
                yield node

            for value in node.values():
                yield from self.extract_items(value)

        elif isinstance(node, list):

            for element in node:
                yield from self.extract_items(element)

    def scan(self, monitor):

        keywords = monitor.get("keywords", [])

        if not keywords:
            raise ValueError(
                "El monitor BOE requiere palabras clave"
            )

        days = int(monitor.get("lookback_days", 3))

        documents = {}
        links = {}

        today = datetime.now(
            ZoneInfo("Europe/Madrid")
        ).date()

        for offset in range(days):

            date = today - timedelta(days=offset)
            date_string = date.strftime("%Y%m%d")

            api_url = (
                self.BASE_URL
                + "/datosabiertos/api/boe/sumario/"
                + date_string
            )

            response = self.session.get(
                api_url,
                headers={"Accept": "application/json"},
                timeout=self.timeout
            )

            if response.status_code == 404:
                log.info(
                    "BOE sin sumario: %s", date_string
                )
                continue

            response.raise_for_status()

            data = response.json()

            if "sumario" not in data.get("data", {}):
                raise RuntimeError(
                    "Respuesta inesperada de la API BOE"
                )

            for item in self.extract_items(data):

                title = item.get("titulo", "")

                if not self.matches(title, keywords):
                    continue

                pdf = item.get("url_pdf", {})

                if isinstance(pdf, dict):
                    pdf = pdf.get("texto", "")

                if not pdf:
                    continue

                pdf_url = urljoin(
                    self.BASE_URL, pdf
                )

                documents[pdf_url] = {
                    "title": title,
                    "url": pdf_url
                }

                links[pdf_url] = title

        text = "\n".join(
            documents[url]["title"]
            for url in sorted(documents)
        )

        return {
            "text": text,
            "text_hash": self.hash_content(text),
            "documents": documents,
            "links": links
        }
      
