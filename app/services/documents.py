"""Локальное чтение документов и подпись черновиков импорта."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from threading import Lock
from time import monotonic

import cv2
import numpy as np
import pypdfium2 as pdfium
from fastapi import UploadFile
from PIL import Image, ImageOps
from pypdf import PdfReader

from app.services.vin import normalize_vin

MAX_UPLOAD = 8 * 1024 * 1024
MAX_DRAFT = 32_000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
INVALID_DRAFT = "Черновик недоступен. Загрузите документ заново."
_DRAFT_KEY = secrets.token_bytes(32)


class DocumentError(ValueError):
    """Ошибка документа, которую можно показать в форме."""


def document_vin(text: str) -> str:
    letters = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")
    candidates = re.findall(
        r"\b(?:VIN(?:-код)?|вин(?:-код)?|идентификационный номер(?: \(VIN\))?)[\s:;!№–—-]*([A-Z0-9АВЕКМНОРСТУХ]{17})\b",
        text,
        re.IGNORECASE,
    )
    vins = {
        vin
        for raw in candidates
        if (vin := normalize_vin(raw.upper().translate(letters)))
    }
    if len(vins) > 1:
        raise DocumentError("Найдено несколько VIN. Загрузите документ одной машины.")
    return next(iter(vins), "")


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


LOCAL_TESSERACT = (
    Path(__file__).resolve().parents[2]
    / ".venv"
    / "ocr-download"
    / "tesseract"
    / ("tesseract.exe" if os.name == "nt" else "tesseract")
)


def _tesseract_command() -> str:
    configured = os.getenv("TESSERACT_CMD") or shutil.which("tesseract")
    if configured:
        return configured
    if LOCAL_TESSERACT.is_file():
        return str(LOCAL_TESSERACT)
    raise DocumentError(
        "Tesseract не найден. Добавьте его в PATH или задайте TESSERACT_CMD."
    )


def _ocr_field(
    executable: str,
    image: bytes,
    language: str,
    mode: str,
    whitelist: str,
    timeout: float,
    *,
    tsv: bool = False,
) -> str:
    command = [
        executable,
        "stdin",
        "stdout",
        "-l",
        language,
        "--psm",
        mode,
    ]
    if tsv:
        command.extend(["-c", "tessedit_create_tsv=1"])
    if whitelist:
        command.extend(["-c", f"tessedit_char_whitelist={whitelist}"])
    try:
        result = subprocess.run(
            command, input=image, capture_output=True, check=False, timeout=timeout
        )
    except OSError as exc:
        raise DocumentError(
            "Не удалось запустить Tesseract. Проверьте путь в TESSERACT_CMD или PATH."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DocumentError("Распознавание заняло слишком много времени.") from exc
    if result.returncode:
        raise DocumentError(
            "Не удалось распознать изображение. Проверьте файл и языки Tesseract."
        )
    return result.stdout.decode("utf-8", errors="replace").strip()


def _prepare_scan(image: Image.Image) -> np.ndarray:
    gray = np.asarray(
        ImageOps.autocontrast(ImageOps.exif_transpose(image).convert("L"))
    )
    height, width = gray.shape
    scale = min(2300 / width, 3300 / height, 3)
    gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    height, width = gray.shape
    edges = cv2.Canny(gray, 60, 150)
    lines = cv2.HoughLinesP(
        edges, 1, np.pi / 720, 100, minLineLength=width // 4, maxLineGap=15
    )
    if lines is not None:
        angles = [
            np.degrees(np.arctan2(y2 - y1, x2 - x1))
            for x1, y1, x2, y2 in lines.reshape(-1, 4)
            if abs(x2 - x1) > 4 * abs(y2 - y1)
        ]
        if angles:
            matrix = cv2.getRotationMatrix2D(
                (width / 2, height / 2), float(np.median(angles)), 1
            )
            gray = cv2.warpAffine(gray, matrix, (width, height), borderValue=255)
    # Убираем длинные линии таблицы, которые OCR принимает за буквы.
    ink = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 41, 12
    )
    for kernel in ((max(width // 20, 40), 1), (1, max(height // 40, 40))):
        rules = cv2.morphologyEx(
            ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, kernel)
        )
        gray[cv2.dilate(rules, np.ones((3, 3), np.uint8)) > 0] = 255
    return gray


def _layout(tsv: str) -> str:
    lines = {}
    for line in tsv.splitlines():
        parts = line.split("\t", 11)
        if len(parts) != 12 or parts[0] != "5" or not parts[-1].strip():
            continue
        x, y, w, h = map(int, parts[6:10])
        lines.setdefault(tuple(parts[1:5]), []).append((x, y, w, h, parts[-1]))
    result = []
    for words in sorted(
        lines.values(), key=lambda row: np.median([w[1] + w[3] / 2 for w in row])
    ):
        end = 0
        row = ""
        for x, y, w, h, word in sorted(words):
            row += ("    " if x - end > h * 1.6 else " ") + word
            end = x + w
        result.append(row.strip())
    return "\n".join(result)


def scan_text(image: Image.Image, deadline: float, language="rus+eng") -> str:
    gray = _prepare_scan(image)
    data = cv2.imencode(".png", gray)[1].tobytes()
    return _layout(
        _ocr_field(
            _tesseract_command(),
            data,
            language,
            "6",
            "",
            max(0, deadline - monotonic()),
            tsv=True,
        )
    )


_PDF_LOCK = Lock()


def order_images(content: bytes) -> list[bytes]:
    """Готовим страницы для модели без OCR, вложений и метаданных исходника."""
    pages = []

    def encode(image):
        image.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
        if image.has_transparency_data:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        output = BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=92)
        pages.append(output.getvalue())
        if sum(map(len, pages)) > MAX_UPLOAD:
            raise DocumentError(
                "Слишком большой объём изображений. Оставьте страницы с работами и материалами."
            )

    try:
        if content.startswith(b"%PDF-"):
            with _PDF_LOCK, pdfium.PdfDocument(content) as pdf:
                if not 1 <= len(pdf) <= 6:
                    raise DocumentError(
                        "Выберите от 1 до 6 страниц одного заказ-наряда."
                    )
                for index in range(len(pdf)):
                    page = pdf[index]
                    try:
                        scale = min(4, 2400 / max(page.get_size()))
                        encode(page.render(scale=scale).to_pil().copy())
                    finally:
                        page.close()
        else:
            with Image.open(BytesIO(content), formats=("PNG", "JPEG")) as image:
                if (
                    image.width * image.height > 24_000_000
                    or getattr(image, "n_frames", 1) != 1
                ):
                    raise DocumentError("Выберите одно фото до 24 мегапикселей.")
                encode(ImageOps.exif_transpose(image))
    except DocumentError:
        raise
    except (
        OSError,
        ValueError,
        pdfium.PdfiumError,
        Image.DecompressionBombError,
        ZeroDivisionError,
    ) as exc:
        raise DocumentError(
            "Не удалось открыть документ. Проверьте изображение или PDF без пароля."
        ) from exc
    return pages


def _scan_page(content: bytes, index: int, deadline: float) -> str:
    # PDFium не допускает параллельные вызовы даже для разных документов.
    with _PDF_LOCK, pdfium.PdfDocument(content) as pdf:
        page = pdf[index]
        width, height = page.get_size()
        scale = min(2300 / width, 3300 / height, 4)
        image = page.render(scale=scale, grayscale=True).to_pil().copy()
        page.close()
    return scan_text(image, deadline)


def read_text_pdf(content: bytes) -> tuple[PdfReader, list[str], set[int]]:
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
    scanned = set()
    deadline = monotonic() + 60
    for index, page in enumerate(pages):
        if len(re.sub(r"\s", "", page)) < 24 and reader.pages[index].images.keys():
            try:
                scanned.add(index)
                pages[index] = _scan_page(content, index, deadline)
            except Exception as exc:
                if not any(p.strip() for p in pages):
                    raise DocumentError(
                        "Не удалось распознать скан PDF. Проверьте файл и Tesseract."
                    ) from exc
            if monotonic() >= deadline:
                break
    return reader, pages, scanned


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
