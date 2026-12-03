"""Поля визита из распознанных областей заказ-наряда."""

import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from math import floor
from pathlib import Path
from time import monotonic

from PIL import Image
from pypdf.errors import PyPdfError
from pypdf.filters import FlateDecode
from pypdf.generic import DictionaryObject, NameObject, NumberObject

from app.services.cars import MAX_MILEAGE
from app.services.documents import JPEG_SIGNATURE, DocumentError, read_text_pdf
from app.services.records import (
    MAX_AMOUNT,
    MAX_NOTE,
    MAX_SERVICE,
    MAX_TITLE,
    MAX_WORK_ITEMS,
)
from app.services.vehicle_reports import MONTHS
from app.services.vin import normalize_vin

# Координаты полей в макете заказ-наряда 616 × 896, пропорциональные размеру PNG.
# Строки списка работ заканчиваются перед разделом запчастей.
WORK_ROWS = ((221, 236), (235, 250), (249, 265))
ROW_HEIGHT = 14
ROW_COUNT_BOX = (315, 203, 448, 221)
TOTAL_BOX = (509, 340, 597, 364)
AMOUNT_DIGITS = "0123456789,."
FIELDS = {
    "date": ((224, 61, 422, 79), "rus+eng", "7", ""),
    "service": ((529, 38, 602, 48), "eng", "7", ""),
    "vin": ((138, 159, 254, 173), "eng", "7", "ABCDEFGHJKLMNPRSTUVWXYZ0123456789"),
    "mileage": ((535, 158, 598, 184), "eng", "7", "0123456789"),
    "works_heading": ((35, 205, 105, 221), "rus", "7", ""),
}
PNG_ERROR = "Не удалось прочитать PNG. Проверьте файл."
ORDER_CATEGORY_WORDS = (
    ("diagnostic", ("диагност",)),
    ("brakes", ("тормоз", "колодк", "суппорт")),
    ("tires", ("шиномонтаж", "балансиров", "шины", "шина", "покрыш", "колес")),
    ("other", ("маслоотделител",)),
    ("oil", ("масл",)),
    ("filters", ("фильтр",)),
)
LABELED_WORKS = re.compile(
    r"^(?:список работ|выполненные работы(?: по заказ-наряду[^\n]*)?|"
    r"перечень (?:выполненных )?работ|наименование работ)[ \t]*:?$",
    re.IGNORECASE | re.MULTILINE,
)
LABELED_END = re.compile(
    r"^(?:запчасти|запасные части|материалы|расходная накладная|рекомендации|"
    r"примечание|итого|итог визита)\b",
    re.IGNORECASE | re.MULTILINE,
)
MONEY_TEXT = r"[0-9]+(?:[ \u00a0\u202f][0-9]{3})*(?:[,.][0-9]{2})?"
ROW_PRICE = re.compile(rf"(?:\s|\|)({MONEY_TEXT})\s*(?:₽|руб\.?)?\s*$")
VIN_LETTERS = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")
ORDER_DATE = r"(?:\d{2}\.\d{2}\.\d{4}|\d{1,2} (?:" + "|".join(MONTHS) + r") \d{4})"
NUMBERED_WORK_ROW = re.compile(
    r"^\d+[.)]?[ \t]+[|\[]?[ \t]*(.+?)[ \t]+"
    r"(?=[OО0-9][0-9]|[0-9][,.][0-9])(.*)$",
    re.IGNORECASE,
)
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


def _interpolation_points(length: int, scale: int) -> list[tuple[int, int, float]]:
    points = []
    for pixel in range(length * scale):
        source = min(length - 1, max(0, (pixel + 0.5) / scale - 0.5))
        low = floor(source)
        points.append((low, min(low + 1, length - 1), source - low))
    return points


def _enlarge(rows: list[bytes], scale: int) -> list[bytes]:
    if scale == 1:
        return rows
    columns = _interpolation_points(len(rows[0]), scale)
    horizontal = [
        [
            row[left] * (1 - weight) + row[right] * weight
            for left, right, weight in columns
        ]
        for row in rows
    ]
    return [
        bytes(
            round(a * (1 - weight) + b * weight)
            for a, b in zip(horizontal[top], horizontal[bottom], strict=True)
        )
        for top, bottom, weight in _interpolation_points(len(rows), scale)
    ]


def _gray_row(row: bytes, channels: int) -> bytes:
    if channels == 1:
        return row
    gray = row[::channels]
    if channels >= 3:
        gray = bytes(
            (19595 * red + 38470 * green + 7471 * blue + 32768) >> 16
            for red, green, blue in zip(
                gray, row[1::channels], row[2::channels], strict=True
            )
        )
    if channels in (2, 4):
        return bytes(
            255 - ((255 - value) * alpha + 127) // 255
            for value, alpha in zip(gray, row[channels - 1 :: channels], strict=True)
        )
    return gray


@dataclass(frozen=True)
class Scan:
    width: int
    height: int
    channels: int
    pixels: bytes

    def region(self, box: tuple[int, int, int, int]) -> bytes:
        """Увеличенная область в PGM, чтобы OCR не захватывал соседние поля."""
        left, top, right, bottom = (
            round(box[0] * self.width / 616),
            round(box[1] * self.height / 896),
            round(box[2] * self.width / 616),
            round(box[3] * self.height / 896),
        )
        scale = max(1, round(2464 / self.width))
        padding = b"\xff" * 20
        rows = [
            _gray_row(
                self.pixels[
                    (line * self.width + left) * self.channels : (
                        line * self.width + right
                    )
                    * self.channels
                ],
                self.channels,
            )
            for line in range(top, bottom)
        ]
        rows = _enlarge(rows, scale)
        low, high = min(map(min, rows)), max(map(max, rows))
        if high > low:
            contrast = bytes(
                min(255, max(0, (pixel - low) * 255 // (high - low)))
                for pixel in range(256)
            )
            rows = [row.translate(contrast) for row in rows]
        width = len(rows[0]) + 2 * len(padding)
        height = len(rows) + 2 * len(padding)
        border = b"\xff" * (width * len(padding))
        parts = [f"P5\n{width} {height}\n255\n".encode(), border]
        parts.extend(padding + row + padding for row in rows)
        parts.append(border)
        return b"".join(parts)


def _image_data(content: bytes) -> bytes:
    """Собирает байты IDAT из PNG без чтения необязательных метаданных."""
    data = bytearray()
    offset = 8
    while offset + 12 <= len(content):
        length, chunk = struct.unpack_from(">I4s", content, offset)
        end = offset + length + 12
        if end > len(content):
            break
        if chunk == b"IDAT":
            data.extend(content[offset + 8 : end - 4])
        elif chunk == b"IEND" and data:
            return bytes(data)
        offset = end
    raise DocumentError(PNG_ERROR)


def _read_scan(content: bytes) -> Scan:
    if len(content) < 33 or content[8:16] != b"\x00\x00\x00\rIHDR":
        raise DocumentError(PNG_ERROR)
    width, height, depth, color, compression, filtering, interlace = struct.unpack_from(
        ">IIBBBBB", content, 16
    )
    if not (
        300 <= width <= 6000 and 430 <= height <= 9000 and width * height <= 8_000_000
    ):
        raise DocumentError(
            "Загрузите PNG размером от 300 × 430 пикселей и до 8 мегапикселей."
        )
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color)
    if depth != 8 or compression or filtering or interlace or not channels:
        raise DocumentError(
            "Загрузите обычный PNG с 8 битами на канал без чересстрочной развёртки."
        )
    # PDF использует те же фильтры строк PNG для FlateDecode с предиктором 15.
    parameters = DictionaryObject(
        {
            NameObject("/Predictor"): NumberObject(15),
            NameObject("/Columns"): NumberObject(width),
            NameObject("/Colors"): NumberObject(channels),
        }
    )
    try:
        raw = FlateDecode.decode(_image_data(content), parameters)
    except (PyPdfError, ValueError) as exc:
        raise DocumentError(PNG_ERROR) from exc
    if len(raw) != width * height * channels:
        raise DocumentError(PNG_ERROR)
    return Scan(width, height, channels, raw)


def _ocr_field(
    executable: str,
    image: bytes,
    language: str,
    mode: str,
    whitelist: str,
    timeout: float,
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
            "Не удалось распознать PNG. Проверьте файл и языки Tesseract."
        )
    return result.stdout.decode("utf-8", errors="replace").strip()


def read_work_order(content: bytes) -> tuple[str, dict]:
    if content.startswith(b"%PDF-"):
        _, pages = read_text_pdf(content)
        return parse_labeled_work_order("\n".join(pages))
    if content.startswith(JPEG_SIGNATURE):
        try:
            with Image.open(BytesIO(content), formats=("JPEG",)) as image:
                if image.width * image.height > 8_000_000:
                    raise DocumentError("Загрузите фото размером до 8 мегапикселей.")
                image.verify()
        except (OSError, Image.DecompressionBombError) as exc:
            raise DocumentError("Не удалось прочитать JPEG. Проверьте файл.") from exc
        return _read_labeled_image(
            content, _tesseract_command(), monotonic() + 30, ("3", "6")
        )
    scan = _read_scan(content)
    executable = _tesseract_command()
    deadline = monotonic() + 30
    try:
        return _read_positioned_order(scan, executable, deadline)
    except DocumentError as exc:
        try:
            return _read_labeled_image(content, executable, deadline, ("3", "6"))
        except DocumentError:
            raise exc from None


def _read_labeled_image(
    content: bytes, executable: str, deadline: float, modes: tuple[str, ...]
) -> tuple[str, dict]:
    error = DocumentError(
        "Не удалось разобрать реквизиты и работы на фото заказ-наряда."
    )
    for mode in modes:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            text = _ocr_field(executable, content, "rus+eng", mode, "", remaining)
            return parse_labeled_work_order(text)
        except DocumentError as exc:
            error = exc
    raise error


def _read_positioned_order(
    scan: Scan, executable: str, deadline: float
) -> tuple[str, dict]:
    def recognize(box, lang, mode, whitelist=""):
        return _ocr_field(
            executable, scan.region(box), lang, mode, whitelist, deadline - monotonic()
        )

    fields = {key: recognize(*field) for key, field in FIELDS.items()}
    count_text = recognize(ROW_COUNT_BOX, "rus", "7")
    count_match = re.search(r"позици[йи]\s*:?\s*([0-9]+)", count_text, re.IGNORECASE)
    if count_match:
        count = int(count_match[1])
        if not 1 <= count <= MAX_WORK_ITEMS:
            raise DocumentError("Проверьте количество позиций в заказ-наряде.")
    else:
        count = len(WORK_ROWS)
    row_ranges = (
        WORK_ROWS
        if count == len(WORK_ROWS)
        else [(221 + ROW_HEIGHT * i, 237 + ROW_HEIGHT * i) for i in range(count)]
    )
    x1, y1, x2, y2 = TOTAL_BOX
    shift = (count - len(WORK_ROWS)) * ROW_HEIGHT
    fields["amount"] = recognize(
        (x1, y1 + shift, x2, y2 + shift), "eng", "7", AMOUNT_DIGITS
    )
    rows = [
        (
            recognize((38, top, 446, bottom), "rus+eng", "7"),
            recognize((535, top, 596, bottom), "eng", "7", AMOUNT_DIGITS),
        )
        for top, bottom in row_ranges
    ]
    if count_match and any(not title.strip(" |[]\t") for title, _ in rows):
        raise DocumentError("Не удалось прочитать все позиции заказ-наряда.")
    return parse_work_order(fields, rows)


def _amount_text(value: str) -> str:
    value = re.sub(r"\s", "", value)
    return value if re.search(r"[,.]\d{2}$", value) else f"{value},00"


def _order_date_text(value: str) -> str:
    if "." in value:
        return value
    day, month, year = value.casefold().split()
    try:
        return datetime(int(year), MONTHS.index(month) + 1, int(day)).strftime(
            "%d.%m.%Y"
        )
    except ValueError as exc:
        raise DocumentError("Проверьте дату закрытия заказ-наряда.") from exc


def _numbered_work_rows(block: str) -> list[tuple[str, str]]:
    rows = []
    for line in block.splitlines():
        match = NUMBERED_WORK_ROW.match(line)
        if not match or not re.search(r"[А-Яа-яЁёA-Za-z]", match[1]):
            continue
        amounts = re.findall(
            r"(?<![0-9.,])[0-9]+(?:[ \u00a0\u202f][0-9]{3})*[,.][0-9]{2}(?![0-9])",
            match[2],
        )
        # После суммы работ в таблице с НДС напечатана сумма самого налога.
        amount = amounts[-2] if len(amounts) >= 3 else (amounts[-1] if amounts else "")
        rows.append((match[1].strip(" |[]"), amount))
    return rows


def parse_labeled_work_order(text: str) -> tuple[str, dict]:
    """Читает заказ-наряд по подписям полей и границам разделов."""
    text = "\n".join(
        line.strip(" \t\"'`") for line in text.splitlines() if line.strip()
    )
    header = LABELED_WORKS.search(text)
    if not header:
        raise DocumentError("Не удалось найти раздел выполненных работ в заказ-наряде.")
    service = re.search(
        r"^(?:автосервис|сервис|сто|исполнитель)\s*:[ \t]*(.+)$",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    brand = re.search(r"белый\s+сервис", text, re.IGNORECASE)
    date_match = re.search(
        rf"(?:дата выполнения(?: работ)?|дата закрытия|дата ремонта|работы выполнены)"
        rf"[:; \t]+({ORDER_DATE})",
        text,
        re.IGNORECASE,
    )
    vin = re.search(
        r"\bVIN[ \t:№]*([0-9A-ZАВЕКМНОРСТУХ]{17})(?!\w)", text, re.IGNORECASE
    )
    mileage = re.search(
        r"\b(?:пробег|одометр)(?:,\s*км)?[ \t:]+([0-9][0-9 \u00a0\u202f]*)",
        text,
        re.IGNORECASE,
    )
    # Рекомендации часто содержат отдельный расчёт. Итог ищем только до них.
    before_recommendations = re.split(
        r"^рекомендации\b", text, maxsplit=1, flags=re.IGNORECASE | re.MULTILINE
    )[0]
    totals = re.findall(
        rf"^(?:итого(?: к оплате| (?:по|no) заказ(?:у)?-наряду)?|итог визита|к оплате)"
        rf"[ \t:]+({MONEY_TEXT})(?:[ \t]+{MONEY_TEXT})?[ \t]*(?:₽|руб\.?)?[ \t]*$",
        before_recommendations,
        re.IGNORECASE | re.MULTILINE,
    )
    if not all((service or brand, date_match, vin, mileage, totals)):
        raise DocumentError(
            "Не удалось найти в заказ-наряде сервис, дату, VIN, пробег или итог визита."
        )
    block = LABELED_END.split(text[header.end() :].strip(), maxsplit=1)[0]
    has_numbered_table = "по заказ-наряду" in header[0].casefold()
    rows = _numbered_work_rows(block) if has_numbered_table else []
    for line in [] if has_numbered_table else block.splitlines():
        line = re.sub(r"^\d+[.)][ \t]+", "", line.strip(" |"))
        if re.match(
            r"^(?:№|номер|наименование|количество|цена)\b", line, re.IGNORECASE
        ):
            continue
        price = ROW_PRICE.search(line)
        title = line[: price.start()].strip(" |—-") if price else line
        if re.search(r"[А-Яа-яЁёA-Za-z]", title):
            rows.append((title, _amount_text(price[1]) if price else ""))
    fields = {
        "date": f"Дата выполнения работ {_order_date_text(date_match[1])}",
        "vin": vin[1].upper().translate(VIN_LETTERS),
        "mileage": re.sub(r"\s", "", mileage[1]),
        "service": service[1] if service else "Белый Сервис",
        "works_heading": "Список работ",
        "amount": _amount_text(totals[-1]),
    }
    return parse_work_order(fields, rows)


def suggest_work_category(title: str) -> str:
    """Подсказка категории журнала по названию строки заказ-наряда."""
    normalized = title.casefold().replace("ё", "е")
    return next(
        (
            category
            for category, words in ORDER_CATEGORY_WORDS
            if any(word in normalized for word in words)
        ),
        "other",
    )


def _read_work_item(title: str, amount: str) -> dict:
    title = title.strip(" |[]\t")
    price = re.fullmatch(r"([0-9][0-9 .]*)[,.]([0-9]{2})", amount.strip())
    cents = (
        int(re.sub(r"[ .\u00a0\u202f]", "", price[1])) * 100 + int(price[2])
        if price
        else None
    )
    return {
        "title": title,
        "category": suggest_work_category(title),
        "amount_cents": cents,
    }


def legacy_work_items(note: str) -> list[dict]:
    """Распознаёт старый формат списка, сохранённый в примечании заказ-наряда."""
    lines = [line.strip() for line in note.splitlines() if line.strip()]
    if not 1 <= len(lines) <= MAX_WORK_ITEMS:
        return []
    if all(" — " not in line and len(line) <= MAX_TITLE for line in lines):
        return [_read_work_item(line, "") for line in lines]
    items = []
    for line in lines:
        title, delimiter, raw = line.rpartition(" — ")
        if not delimiter or not title or len(title) > MAX_TITLE:
            return []
        if raw == "стоимость не распознана":
            items.append(_read_work_item(title, ""))
            continue
        amount = re.fullmatch(r"([0-9][0-9 \u00a0\u202f]*)(?:,(\d{2}))?\s*₽", raw)
        if not amount:
            return []
        rubles = re.sub(r"\s", "", amount[1])
        items.append(_read_work_item(title, f"{rubles},{amount[2] or '00'}"))
    return items


def parse_work_order(
    fields: dict[str, str], rows: list[tuple[str, str]]
) -> tuple[str, dict]:
    date_match = re.search(
        r"Дата\s*выполнения\s*работ\s*[:.]?\s*(\d{2}\.\d{2}\.\d{4})",
        fields["date"],
        re.IGNORECASE,
    )
    vin = normalize_vin("".join(fields["vin"].split()))
    mileage = "".join(fields["mileage"].split())
    service = " ".join(fields["service"].split())
    work_items = [
        _read_work_item(title, price) for title, price in rows if title.strip()
    ]
    amount = re.fullmatch(r"([0-9 .]+)[,.]([0-9]{2})", fields["amount"].strip())
    if not vin:
        raise DocumentError(
            "Не удалось прочитать VIN в заказ-наряде. Проверьте изображение."
        )
    if not date_match or not mileage.isascii() or not mileage.isdigit() or not amount:
        raise DocumentError("Не удалось прочитать дату, пробег или итог визита.")
    try:
        work_date = datetime.strptime(date_match[1], "%d.%m.%Y").date()
        rubles = int(re.sub(r"[ .]", "", amount[1]))
        kopecks = int(amount[2])
        km = int(mileage)
    except ValueError as exc:
        raise DocumentError("Проверьте дату, пробег и сумму в заказ-наряде.") from exc
    if km > MAX_MILEAGE or rubles * 100 + kopecks > MAX_AMOUNT * 100:
        raise DocumentError(
            "Пробег или сумма в заказ-наряде вне допустимого диапазона."
        )
    if not service or len(service) > MAX_SERVICE:
        raise DocumentError("Не удалось прочитать название сервиса в заказ-наряде.")
    if not re.fullmatch(
        r"список\s+работ\s*[:.]?",
        fields["works_heading"].strip(" |[]"),
        re.IGNORECASE,
    ):
        raise DocumentError("Не удалось найти раздел «Список работ» в заказ-наряде.")
    if not work_items or sum(len(item["title"]) for item in work_items) > MAX_NOTE:
        raise DocumentError("Не удалось прочитать список выполненных работ.")
    return vin, {
        "date": work_date.isoformat(),
        "mileage": str(km),
        "category": (
            work_items[0]["category"]
            if len({item["category"] for item in work_items}) == 1
            else "other"
        ),
        "title": "Работы по заказ-наряду",
        "amount": f"{rubles}.{kopecks:02d}" if kopecks else str(rubles),
        "service": service,
        "note": "",
        "work_items": work_items,
        "works": [],
    }
