"""Локальное чтение документов и подпись черновиков импорта."""

import base64
import hashlib
import hmac
import json
import secrets
from io import BytesIO

from fastapi import UploadFile
from pypdf import PdfReader

MAX_UPLOAD = 8 * 1024 * 1024
MAX_DRAFT = 32_000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
INVALID_DRAFT = "Черновик недоступен. Загрузите документ заново."
_DRAFT_KEY = secrets.token_bytes(32)


class DocumentError(ValueError):
    """Ошибка документа, которую можно показать в форме."""


def read_upload(
    file: UploadFile | None, signature: bytes | tuple[bytes, ...], kind: str
) -> bytes:
    if not file or not file.filename:
        raise DocumentError(f"Выберите файл {kind}.")
    content = file.file.read(MAX_UPLOAD + 1)
    if len(content) > MAX_UPLOAD:
        raise DocumentError("Максимальный размер файла — 8 МБ.")
    if not content.startswith(signature):
        raise DocumentError(f"Файл не распознан. Загрузите {kind}.")
    return content


def read_text_pdf(content: bytes) -> tuple[PdfReader, list[str]]:
    try:
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 30:
            raise DocumentError("Нужен PDF без пароля и не длиннее 30 страниц.")
        pages = [page.extract_text(extraction_mode="layout") for page in reader.pages]
    except DocumentError:
        raise
    except Exception as exc:
        # Повреждённые PDF вызывают также ошибки разбора объектов и потоков.
        raise DocumentError("Не удалось прочитать PDF. Проверьте файл.") from exc
    return reader, pages


def _draft_signature(payload: str, session_token: str, purpose: str) -> str:
    message = f"{session_token}:{purpose}:{payload}".encode()
    return hmac.new(_DRAFT_KEY, message, hashlib.sha256).hexdigest()


def sign_draft(data: dict, session_token: str, purpose: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    ).decode()
    return f"{payload}.{_draft_signature(payload, session_token, purpose)}"


def load_draft(token: str, session_token: str, purpose: str) -> dict:
    payload, _, signature = token.partition(".")
    if (
        len(token) > MAX_DRAFT
        or not signature.isascii()
        or not hmac.compare_digest(
            signature, _draft_signature(payload, session_token, purpose)
        )
    ):
        raise DocumentError(INVALID_DRAFT)
    try:
        return json.loads(base64.urlsafe_b64decode(payload))
    except ValueError as exc:
        raise DocumentError(INVALID_DRAFT) from exc
