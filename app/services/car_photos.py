"""Подготовка снимков из отчёта и хранение снимков до подтверждения."""

import secrets
from io import BytesIO
from threading import Lock
from time import monotonic

from PIL import Image, ImageOps

MAX_PIXELS = 24_000_000
MAX_REPORT_PHOTOS = 8
MAX_REPORT_PHOTO_BYTES = 4 * 1024 * 1024
DRAFT_LIFETIME = 30 * 60
MAX_PHOTO_DRAFTS = 8
_drafts: dict[str, tuple[float, list[bytes]]] = {}
_draft_lock = Lock()


def prepare_photo(source: Image.Image) -> bytes:
    image = ImageOps.exif_transpose(source)
    image.thumbnail((1600, 1600))
    image = image.convert("RGB")
    image.info.clear()
    output = BytesIO()
    image.save(output, "JPEG", quality=86, optimize=True)
    return output.getvalue()


def remember_report_photos(photos: list[bytes]) -> str:
    """Ключ передаётся только внутри подписанного черновика отчёта."""
    now = monotonic()
    key = secrets.token_urlsafe(24)
    with _draft_lock:
        for expired in [item for item, (until, _) in _drafts.items() if until <= now]:
            _drafts.pop(expired)
        if len(_drafts) == MAX_PHOTO_DRAFTS:
            _drafts.pop(next(iter(_drafts)))
        _drafts[key] = (now + DRAFT_LIFETIME, photos)
    return key


def report_draft_photos(key: str) -> list[bytes] | None:
    with _draft_lock:
        draft = _drafts.get(key)
        if draft and draft[0] > monotonic():
            return draft[1]
        _drafts.pop(key, None)
    return None


def forget_report_photos(key: str) -> None:
    with _draft_lock:
        _drafts.pop(key, None)
