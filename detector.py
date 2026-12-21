import hashlib
import re
import requests

from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit, urldefrag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


DOCUMENT_EXTENSIONS = (
    ".pdf",
    ".xlsx",
    ".xls",
    ".doc",
    ".docx",
    ".zip",
    ".rar",
    ".csv",
    ".odt",
    ".ods",
    ".7z",
    ".txt"
)


class Detector:

    def __init__(self, timeout=30, retries=3):

        self.timeout = timeout
        self.session = requests.Session()

        retry = Retry(
            total=retries,
            backoff_factor=2,
            status_forcelist=[
                429, 500, 502, 503, 504
            ],
            allowed_methods=["GET", "HEAD"]
        )

        adapter = HTTPAdapter(max_retries=retry)

        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

        self.session.headers.update({
            "User-Agent": "OpoBrujulaMonitor/1.0",
            "Accept": "*/*"
        })

    @staticmethod
    def normalize(text):
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def hash_content(content):

        if isinstance(content, str):
            content = content.encode("utf-8")

        return hashlib.sha256(content).hexdigest()

    def scan(self, monitor):

        url = monitor["url"]

        response = self.session.get(
            url,
            timeout=self.timeout
        )

        response.raise_for_status()

        soup = BeautifulSoup(
            response.content,
            "lxml"
        )

        selector = monitor.get("selector", "main")
        container = soup.select_one(selector)

        if container is None:
            raise RuntimeError(
                f"No se encuentra el selector: {selector}"
            )

        ignored = monitor.get(
            "ignore_selectors",
            [
                "script",
                "style",
                "nav",
                "footer",
                "header",
                "noscript"
            ]
        )

        for element in container.select(
            ", ".join(ignored)
        ) if ignored else []:
            element.decompose()

        documents = {}
        links = {}

        patterns = monitor.get(
            "document_url_patterns",
            []
        )

        for anchor in container.find_all(
            "a", href=True
        ):

            href = anchor["href"].strip()

            absolute_url = urldefrag(
                urljoin(response.url, href)
            )[0]

            if urlsplit(absolute_url).scheme not in (
                "http", "https"
            ):
                continue

            title = self.normalize(
                anchor.get_text(" ", strip=True)
            )

            if not title:
                title = absolute_url

            links[absolute_url] = title

            path = urlsplit(
                absolute_url
            ).path.lower()

            is_document = path.endswith(
                DOCUMENT_EXTENSIONS
            )

            if not is_document:
                is_document = any(
                    re.search(
                        pattern,
                        absolute_url,
                        re.IGNORECASE
                    )
                    for pattern in patterns
                )

            if is_document:

                documents[absolute_url] = {
                    "title": title,
                    "url": absolute_url
                }

        text = self.normalize(
            container.get_text(" ", strip=True)
        )

        if not text and not links:
            raise RuntimeError(
                "La página no contiene datos válidos"
            )

        # Copia de texto para comparar versiones, sin cambiar el hash antiguo,
        # los documentos ni los enlaces que utiliza el descubrimiento DGFP.
        if urlsplit(response.url).hostname == "digital.gob.es":
            for control in container.select("span.dnt-open, span.dnt-close"):
                if self.normalize(control.get_text(" ", strip=True)) in (
                    "Mostrar secciones", "Ocultar secciones"
                ):
                    control.decompose()

        text_blocks = [
            self.normalize(part) for part in container.stripped_strings
            if self.normalize(part)
        ]

        return {
            "text": text,
            "text_hash": self.hash_content(text),
            "text_blocks": text_blocks,
            "documents": documents,
            "links": links
        }

    def download_document(
        self,
        url,
        max_size_mb=49
    ):

        max_bytes = max_size_mb * 1024 * 1024

        with self.session.get(
            url,
            stream=True,
            timeout=self.timeout
        ) as response:

            response.raise_for_status()

            content_type = response.headers.get(
                "Content-Type", ""
            ).lower()

            if "text/html" in content_type:
                raise RuntimeError(
                    "El documento devuelve una página HTML"
                )

            content_length = response.headers.get(
                "Content-Length"
            )

            if content_length:
                if int(content_length) > max_bytes:
                    raise RuntimeError(
                        "Documento demasiado grande"
                    )

            content = bytearray()

            for chunk in response.iter_content(
                chunk_size=65536
            ):

                content.extend(chunk)

                if len(content) > max_bytes:
                    raise RuntimeError(
                        "Documento demasiado grande"
                    )

            if not content:
                raise RuntimeError(
                    "Documento vacío"
                )

            return {
                "content": bytes(content),
                "hash": self.hash_content(content),
                "content_type": content_type
            }
