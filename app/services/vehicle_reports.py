"""Автомобиль и события обслуживания из текстового PDF-отчёта."""

import re
from datetime import date
from itertools import pairwise

from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from app.services.car_photos import (
    MAX_PIXELS,
    MAX_REPORT_PHOTO_BYTES,
    MAX_REPORT_PHOTOS,
    prepare_photo,
)
from app.services.cars import MAX_MILEAGE
from app.services.documents import DocumentError, read_text_pdf
from app.services.vin import PETROL, match_vehicle_reports, normalize_vin

MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
DATE_PREFIX = re.compile(
    r"^(?:(\d{1,2}) (" + "|".join(MONTHS) + r") (\d{4})|(\d{2}\.\d{2}\.\d{4}))\s+"
)
MILEAGE_VALUE = re.compile(r"([0-9][0-9 ]*)\s*км\b", re.IGNORECASE)
SERVICE_EVENTS = {
    "регламентное то",
    "техническое обслуживание",
    "установка доп. оборудования",
    "визит на сервис",
    "ремонт автомобиля",
}
INSPECTIONS = {"прохождение технического осмотра", "технический осмотр", "техосмотр"}
PHOTO_SECTION = re.compile(
    r"^[ \t]*(?:\+\d+\s+)?(?:фотографии|фото)(?=\s|$)",
    re.IGNORECASE | re.MULTILINE,
)


def _label(text: str, label: str) -> str:
    match = re.search(
        rf"^[ \t]*(?:{label})(?:[ \t]*:[ \t]*|[ \t]{{2,}})([^\n]+)$",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    return " ".join(match[1].split()) if match else ""


def _report_car(text: str) -> dict:
    title = re.search(
        r"^\s*([\w-]+)\s+([^\n,]+?),\s*((?:19|20)\d{2})\s*$", text, re.MULTILINE
    )
    vin_line = re.search(r"^\s*VIN\s*:?\s*([A-Z0-9]{17})\b", text, re.MULTILINE)
    if not vin_line or not (vin := normalize_vin(vin_line[1])):
        raise DocumentError("Не удалось найти автомобиль в PDF-отчёте.")
    if title:
        brand, model, year = title.groups()
    else:
        brand, model, year = (
            _label(text, r"марка(?: автомобиля)?"),
            _label(text, r"модель(?: автомобиля)?"),
            _label(text, r"год выпуска"),
        )
        if not brand or not model or not re.fullmatch(r"(?:19|20)\d{2}", year):
            raise DocumentError(
                "Не удалось найти марку, модель или год выпуска в PDF-отчёте."
            )
    model = " ".join(model.split())
    report = {"Brand": brand, "Model": model, "ModelYear": int(year)}
    details = re.search(
        r"^\s*Двигатель[ \t]+([\d ]{3,8})\s*см[³3]\s*/\s*(\d{2,4})\s*л\.\s*с\.",
        text,
        re.MULTILINE,
    )
    engine_details = ""
    if details:
        cc = int(details[1].replace(" ", ""))
        power = int(details[2])
        report["EngineVolume"] = {"L": cc / 1000}
        report["EnginePower"] = {"PS": power}
        engine_details = f"{cc} см³ / {power} л.с."
    # Обозначение CFNA из раздела расшифровки отличает бензиновый 1.6 от дизельного.
    if brand.casefold() == "volkswagen" and re.search(
        r"^\s*Двигатель[ \t]+CFNA\b", text, re.MULTILINE
    ):
        report["FuelType"] = PETROL
        engine_details = " · ".join(filter(None, (engine_details, "CFNA")))
    matched = match_vehicle_reports([report])
    decoded_power = re.search(
        r"^[ \t]*Двигатель[ \t]+\d+\s*CC\s*/\s*(\d{2,4})\s*hp\b",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    if not matched["values"]["engine"] and details and decoded_power:
        report["EnginePower"] = {"PS": int(decoded_power[1])}
        matched = match_vehicle_reports([report])
    values = matched["values"]
    values["vin"] = vin
    return {
        "values": values,
        "car_label": f"{brand} {model}, {year}",
        "engine_details": engine_details,
    }


def _dated_events(text: str) -> tuple[list[dict], list[dict]]:
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    readings = []
    events = []
    for line, next_line in pairwise([*lines, ""]):
        prefix = DATE_PREFIX.match(line)
        if not prefix:
            continue
        title = line[prefix.end() :]
        inline_mileage = MILEAGE_VALUE.search(title)
        if inline_mileage:
            title = title[: inline_mileage.start()].rstrip(" ·;—-")
        is_inspection = title.casefold() in INSPECTIONS
        if not is_inspection and title.casefold() not in SERVICE_EVENTS:
            continue
        mileage_match = inline_mileage or MILEAGE_VALUE.match(
            re.sub(r"^пробег\s*:?\s*", "", next_line, flags=re.IGNORECASE)
        )
        if not mileage_match:
            continue
        day, month, year, numeric = prefix.groups()
        try:
            if numeric:
                num_day, num_month, num_year = map(int, numeric.split("."))
                on_date = date(num_year, num_month, num_day)
            else:
                on_date = date(int(year), MONTHS.index(month) + 1, int(day))
            mileage = int(mileage_match[1].replace(" ", ""))
        except ValueError:
            continue
        if mileage > MAX_MILEAGE:
            continue
        entry = {"date": on_date.isoformat(), "mileage": mileage}
        readings.append({**entry, "inspection": is_inspection})
        if not is_inspection:
            events.append({**entry, "title": title})
    return readings, events


def parse_vehicle_report(text: str) -> dict:
    car = _report_car(text)
    readings, events = _dated_events(text)
    if len(events) > 100:
        raise DocumentError("В отчёте слишком много событий обслуживания.")
    if readings:
        reading = max(readings, key=lambda value: (value["date"], value["inspection"]))
    else:
        summary = re.search(
            rf"^[ \t]*Пробег[ \t]*:?[ \t]+{MILEAGE_VALUE.pattern}",
            text,
            re.IGNORECASE | re.MULTILINE,
        )
        mileage = int(summary[1].replace(" ", "")) if summary else None
        reading = {
            "date": "",
            "mileage": mileage
            if mileage is not None and mileage <= MAX_MILEAGE
            else None,
            "inspection": False,
        }
    if reading["mileage"] is not None:
        car["values"]["mileage"] = str(reading["mileage"])
    return {**car, "reading": reading, "events": events}


def _report_photos(reader: PdfReader, pages_text: list[str]) -> list[bytes]:
    photos = []
    size = 0
    for index, text in enumerate(pages_text):
        if not PHOTO_SECTION.search(text):
            continue
        # В поддерживаемом отчёте на странице с фотографиями также есть QR-код.
        images = reader.pages[index].images
        for key in images.keys()[:30]:
            try:
                image = images[key].image
                if (
                    image is None
                    or image.width < 320
                    or image.height < 240
                    or image.width * image.height > MAX_PIXELS
                ):
                    continue
                jpeg = prepare_photo(image)
            except (OSError, ValueError, PyPdfError, Image.DecompressionBombError):
                continue
            if jpeg in photos:
                continue
            if (
                len(photos) == MAX_REPORT_PHOTOS
                or size + len(jpeg) > MAX_REPORT_PHOTO_BYTES
            ):
                return photos
            photos.append(jpeg)
            size += len(jpeg)
    return photos


def read_vehicle_report(content: bytes) -> tuple[dict, list[bytes]]:
    reader, pages_text = read_text_pdf(content)
    report = parse_vehicle_report("\n".join(pages_text))
    return report, _report_photos(reader, pages_text)
