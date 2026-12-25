"""Автомобиль и события обслуживания из PDF-отчёта или его скана."""

import re
from datetime import date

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
from app.services.documents import DocumentError, document_vin, read_text_pdf
from app.services.vin import PETROL, match_vehicle_reports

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
    r"(?:(\d{1,2}) ("
    + "|".join(MONTHS)
    + r") (\d{4})|(\d{1,2}[./-]\d{1,2}[./-]\d{4}))\b",
    re.IGNORECASE,
)
MILEAGE_VALUE = re.compile(r"([0-9][0-9 ]*)\s*км\b", re.IGNORECASE)
SERVICE_EVENTS = {
    "регламентное то",
    "техническое обслуживание",
    "установка доп. оборудования",
    "визит на сервис",
    "ремонт автомобиля",
    "посещение сервиса",
    "обслуживание у дилера",
    "сервисное обслуживание",
    "замена масла",
    "плановое то",
    "прохождение то",
    "техническое обслуживание автомобиля",
}
INSPECTIONS = {"прохождение технического осмотра", "технический осмотр", "техосмотр"}
EVENT_PATTERN = re.compile(
    r"\b(?:"
    + "|".join(
        re.escape(t)
        for t in sorted(SERVICE_EVENTS | INSPECTIONS, key=len, reverse=True)
    )
    + r")\b",
    re.IGNORECASE,
)
PHOTO_SECTION = re.compile(
    r"^[ \t]*(?:\+\d+\s+)?(?:фотографии|фото)(?=\s|$)",
    re.IGNORECASE | re.MULTILINE,
)


def _label(text: str, label: str) -> str:
    match = re.search(
        rf"(?im)^[ \t]*(?:{label})(?:[ \t]*[:—–-][ \t]*|[ \t]+|\n)\s*([^\n|;:]+)", text
    )
    return " ".join(match[1].split()) if match else ""


def _report_car(text: str) -> dict:
    vin = document_vin(text)
    brand = _label(text, r"марка(?: автомобиля| тс)?|бренд")
    model = _label(text, r"модель(?: автомобиля| тс)?")
    year = _label(
        text, r"год(?: выпуска| производства| изготовления(?: тс)?)?|модельный год"
    )
    combined = _label(text, r"марка(?: и|,|/)\s*модель(?: тс)?")
    if not combined and not model:
        combined = _label(text, "автомобиль")
    if combined:
        brand, _, model = combined.partition(" ")
    title = re.search(
        r"(?im)^(?:автомобиль:\s*)?([\w-]+) +([\w() .+-]{1,45}?)\s*[,·(]\s*((?:19|20)\d{2})\)?(?: г\.?)?$",
        text,
    )
    if title and (not model or not year or combined):
        brand, model, year = title.groups()
    year = year[:4] if re.match(r"(?:19|20)\d{2}\b", year) else ""
    if not (
        (brand and model)
        or (
            vin
            and (
                brand
                or year
                or re.search(r"(?i)отч[её]т|история (?:авто|эксплуатации)|пробег", text)
            )
        )
    ):
        raise DocumentError(
            "Не удалось определить автомобиль. Загрузите отчёт с данными машины."
        )
    report = {"Brand": brand, "Model": model, "ModelYear": int(year) if year else None}
    gear = _label(text, r"коробка(?: передач)?|кпп|трансмиссия").casefold()
    report["Gear"] = {
        "акпп": "at",
        "автомат": "at",
        "автоматическая": "at",
        "механическая": "mt",
        "мкпп": "mt",
        "вариатор": "cvt",
        "робот": "robot",
    }.get(gear, gear)
    details = re.search(
        r"(?i)\b(\d ?\d{3}|\d{3}|\d{1,2}[.,]\d{1,2})\s*(см[³3]|л\b|куб\.?\s*см)", text
    )
    power = re.search(r"(?i)\b(\d{2,4})\s*л\.?\s*с\b", text)
    engine = []
    if details:
        volume = float(details[1].replace(" ", "").replace(",", "."))
        if details[2].casefold() != "л":
            volume /= 1000
        if 0.3 <= volume <= 15:
            report["EngineVolume"] = {"L": volume}
            engine.append(f"{round(volume * 1000)} см³")
    if power:
        report["EnginePower"] = {"PS": int(power[1])}
        engine.append(f"{power[1]} л.с.")
    engine_details = " / ".join(engine)
    # Обозначение CFNA из раздела расшифровки отличает бензиновый 1.6 от дизельного.
    if brand.casefold() == "volkswagen" and re.search(
        r"^\s*Двигатель[ \t]+CFNA\b", text, re.MULTILINE
    ):
        report["FuelType"] = PETROL
        engine_details = " · ".join(filter(None, (engine_details, "CFNA")))
    matched = match_vehicle_reports([report])
    if (
        not vin
        and not matched["values"]["brand"]
        and not re.search(r"(?i)\b(?:марка|отч[её]т|автомобиль)\b", text)
    ):
        raise DocumentError("Не удалось определить автомобиль в отчёте.")
    decoded_power = re.search(
        r"^[ \t]*Двигатель[ \t]+\d+\s*CC\s*/\s*(\d{2,4})\s*hp\b",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    if not matched["values"]["engine"] and details and decoded_power:
        report["EnginePower"] = {"PS": int(decoded_power[1])}
        matched = match_vehicle_reports([report])
    values = matched["values"]
    values["vin"] = vin or ""
    return {
        "values": values,
        "car_label": " ".join(filter(None, (values["brand"], values["model"], year)))
        or "Проверьте характеристики",
        "engine_details": engine_details,
    }


def _dated_events(text: str) -> tuple[list[dict], list[dict]]:
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    readings = []
    events = []
    for index, line in enumerate(lines):
        prefix = DATE_PREFIX.search(line)
        if not prefix:
            continue
        block = [line[: prefix.start()] + " " + line[prefix.end() :]]
        for following in lines[index + 1 : index + 4]:
            if DATE_PREFIX.search(following) or re.search(
                r"\b(?:дтп|страховка|продажа|смена владельца|расч[её]т ремонта)\b",
                following,
                re.IGNORECASE,
            ):
                break
            block.append(following)
        context = " ".join(block)
        if re.search(
            r"\b(?:дтп|страховая|рекомендации|расч[её]т|планируется)\b",
            context,
            re.IGNORECASE,
        ):
            continue
        mileage_match = MILEAGE_VALUE.search(context)
        event = EVENT_PATTERN.search(context)
        if not event or not mileage_match:
            continue
        title = event[0]
        is_inspection = title.casefold() in INSPECTIONS
        day, month, year, numeric = prefix.groups()
        try:
            if numeric:
                num_day, num_month, num_year = map(int, re.split(r"[./-]", numeric))
                on_date = date(num_year, num_month, num_day)
            else:
                on_date = date(int(year), MONTHS.index(month.casefold()) + 1, int(day))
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


def _report_columns(text: str) -> str:
    """Преобразует шапку таблицы с характеристиками и строку значений в пары."""
    names = {
        "марка",
        "модель",
        "год выпуска",
        "год",
        "vin",
        "пробег",
        "кпп",
        "двигатель",
        "марка и модель",
    }
    lines = [line for line in text.splitlines() if line.strip()]
    result = []
    for i, line in enumerate(lines):
        labels = [
            v.strip().casefold()
            for v in re.split(r"\s*\|\s*|\s{2,}|\t", line.strip(" |"))
        ]
        if i + 1 < len(lines) and len(names.intersection(labels)) >= 2:
            values = re.split(r"\s*\|\s*|\s{2,}|\t", lines[i + 1].strip(" |"))
            if len(values) == len(labels):
                result.extend(
                    f"{label}: {value}"
                    for label, value in zip(labels, values, strict=True)
                    if label in names
                )
                continue
        result.append(line)
    return "\n".join(result)


def parse_vehicle_report(text: str) -> dict:
    if re.search(r"(?im)^\s*заказ[-–— ]наряд\b", text) and not re.search(
        r"(?i)отч[её]т|история эксплуатации", text
    ):
        raise DocumentError("Это заказ-наряд. Загрузите отчёт об автомобиле.")
    text = _report_columns(text.replace("\u00a0", " ").replace("\u202f", " "))
    text = re.sub(
        r"(?i)(?<!марка и)(?<!марка,)[ \t|;]+(?=(?:VIN|марка|модель|год выпуска|пробег|кпп|двигатель)\s*:)",
        "\n",
        text,
    )
    text = "\n".join(line.strip(" \t|") for line in text.splitlines() if line.strip())
    car = _report_car(text)
    readings, events = _dated_events(text)
    if len(events) > 100:
        raise DocumentError("В отчёте слишком много событий обслуживания.")
    if readings:
        reading = max(readings, key=lambda value: (value["date"], value["inspection"]))
    else:
        summary = re.search(
            rf"^[ \t]*(?:(?:последний|текущий|зафиксированный) )?(?:пробег|одометр)\s*:?\s*{MILEAGE_VALUE.pattern}",
            text,
            re.IGNORECASE | re.MULTILINE,
        )
        digits = summary[1].replace(" ", "") if summary else ""
        mileage = int(digits) if 0 < len(digits) <= 7 else None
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
    reader, pages_text, scanned = read_text_pdf(content)
    report = parse_vehicle_report("\n".join(pages_text))
    return report, _report_photos(
        reader, ["" if i in scanned else page for i, page in enumerate(pages_text)]
    )
