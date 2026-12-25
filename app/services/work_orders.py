"""Поля визита из распознанных областей заказ-наряда."""

import re
from datetime import datetime
from decimal import Decimal

from app.services.cars import MAX_MILEAGE
from app.services.documents import DocumentError
from app.services.records import (
    MATERIAL_KINDS,
    MAX_AMOUNT,
    MAX_NOTE,
    MAX_SERVICE,
    MAX_TITLE,
    MAX_WORK_ITEMS,
    material_cost_cents,
)
from app.services.vehicle_reports import MONTHS
from app.services.vin import normalize_vin

ORDER_CATEGORY_WORDS = (
    ("diagnostic", ("диагност",)),
    ("brakes", ("тормоз", "колодк", "суппорт")),
    ("tires", ("шиномонтаж", "балансиров", "шины", "шина", "покрыш", "колес")),
    ("other", ("маслоотделител",)),
    ("oil", ("масл",)),
    ("filters", ("фильтр",)),
)
MONEY_TEXT = r"[0-9]+(?:[ \u00a0\u202f][0-9]{3})*(?:[,.][0-9]{2})?"
ORDER_DATE = (
    r"(?:\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{1,2} (?:" + "|".join(MONTHS) + r") \d{4})"
)
CONTACT = re.compile(
    r"@|\b(?:инн|телефон|адрес|заказчик|владелец|клиент|мастер|подпись|фио|плательщик|контакты|паспорт|менеджер|водитель)\b|"
    r"\bтел\.|(?:\+7|8)[ ()-]*\d{3}[ ()-]*\d{3}[ -]*\d{2}[ -]*\d{2}|(?:ович|евич|овна|евна)\b|\b[А-ЯЁ][а-яё]+ [А-ЯЁ]\.\s*[А-ЯЁ]\.",
    re.IGNORECASE,
)


def _order_date_text(value: str) -> str:
    if " " not in value:
        return re.sub(r"[/-]", ".", value)
    day, month, year = value.casefold().split()
    try:
        return datetime(int(year), MONTHS.index(month) + 1, int(day)).strftime(
            "%d.%m.%Y"
        )
    except ValueError as exc:
        raise DocumentError("Проверьте дату закрытия заказ-наряда.") from exc


def _money(value):
    value = value.strip().rstrip("₽").strip()
    if not re.fullmatch(MONEY_TEXT, value):
        return ""
    number = Decimal(re.sub(r"\s", "", value).replace(",", "."))
    return f"{number:.2f}" if number <= MAX_AMOUNT else ""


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
    price = re.fullmatch(r"([0-9][0-9 .]{0,13})[,.]([0-9]{2})", amount.strip())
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


def parse_model_order(data: dict) -> tuple[str, dict]:
    """Проверяем поля модели до формирования подписанного черновика."""
    if data.get("is_order") is False:
        raise DocumentError("Нужен один заказ-наряд со страницей выполненных работ.")
    works = data.get("works")
    materials = data.get("materials", [])
    if (
        data.get("is_order") is not True
        or not isinstance(works, list)
        or not isinstance(materials, list)
        or not all(isinstance(row, dict) for row in works + materials)
    ):
        raise DocumentError("Не удалось разобрать позиции в ответе модели.")
    if max(len(works), len(materials)) > MAX_WORK_ITEMS:
        raise DocumentError(
            f"Допустимо до {MAX_WORK_ITEMS} работ и столько же материалов."
        )

    incomplete = data.get("incomplete") is not False

    def field(row, name, limit=MAX_TITLE):
        nonlocal incomplete
        value = row.get(name)
        if value is None:
            return ""
        if type(value) not in (str, int, float) or len(str(value)) > limit:
            incomplete = True
            return ""
        return " ".join(str(value).split())

    def money(row, name):
        nonlocal incomplete
        raw = field(row, name, 32)
        if re.fullmatch(r"\d+[.,]\d", raw):
            raw += "0"
        result = _money(raw)
        if raw and not result:
            incomplete = True
        return result

    rows = []
    for work in works:
        title = field(work, "title")
        if not title or CONTACT.search(title):
            incomplete = True
            continue
        rows.append((title, money(work, "price")))
    if not rows:
        raise DocumentError(
            "Не удалось прочитать работы. Проверьте, что видна таблица с работами."
        )
    date_text = field(data, "date", 32)
    if re.fullmatch(r"\d{4}-\d\d-\d\d", date_text):
        date_text = ".".join(reversed(date_text.split("-")))
    vin, values = parse_work_order(
        {
            "vin": field(data, "vin", 32),
            "date": "Дата выполнения работ " + date_text,
            "mileage": field(data, "mileage", 16),
            "service": field(data, "service", MAX_SERVICE),
            "amount": money(data, "amount"),
        },
        rows,
    )
    values["discount"] = money(data, "discount")
    values["materials"] = []
    for row in materials:
        title = field(row, "title")
        if not title or CONTACT.search(title):
            incomplete = True
            continue
        quantity = field(row, "quantity", 16).replace(",", ".")
        if quantity and (
            not re.fullmatch(r"\d{1,6}(?:\.\d{1,3})?", quantity)
            or Decimal(quantity) <= 0
        ):
            incomplete = True
            quantity = ""
        unit = money(row, "unit_price")
        price = money(row, "price")
        if unit and quantity and not price:
            cents = material_cost_cents(quantity, int(Decimal(unit) * 100))
            if cents <= MAX_AMOUNT * 100:
                price = f"{cents // 100}.{cents % 100:02d}"
            incomplete = True
        kind = field(row, "kind")
        values["materials"].append(
            {
                "title": title,
                "sku": field(row, "sku", 64),
                "kind": kind if kind in MATERIAL_KINDS else "material",
                "quantity": quantity,
                "unit_price": unit,
                "price": price,
            }
        )
    # В одной строке часто соседствуют сумма визита и НДС. При расхождении
    # меняем выбор модели только при независимом совпадении со всеми позициями.
    line = field(data, "amount_line", 256)
    if re.search(r"рекомендац|предстоящ|планируем", line, re.IGNORECASE):
        values["amount"] = ""
        incomplete = True
    elif line:
        amounts = {
            Decimal(value)
            for token in re.findall(r"(?<![\d.,])\d+(?: \d{3})*[.,]\d{2}(?!\d)", line)
            if (value := _money(token))
        }
        subtotal = _subtotal(values)
        if subtotal is not None and not incomplete:
            expected = subtotal - Decimal(values["discount"] or "0")
            if expected in amounts and Decimal(values["amount"] or "-1") not in (
                expected,
                subtotal,
            ):
                values["amount"] = (
                    f"{expected:.2f}" if expected % 1 else str(int(expected))
                )
        if amounts and Decimal(values["amount"] or "-1") not in amounts:
            values["amount"] = ""
            incomplete = True
    values["incomplete"] = incomplete
    return vin, values


def _subtotal(values):
    prices = [item["amount_cents"] for item in values["work_items"]]
    materials = values.get("materials", [])
    if None in prices or any(not item["price"] for item in materials):
        return None
    return Decimal(sum(prices)) / 100 + sum(Decimal(i["price"]) for i in materials)


def order_warnings(values, records, today):
    """Сверяем распознанные поля без исправления черновика."""
    warnings = []
    subtotal = _subtotal(values)
    materials = values.get("materials", [])
    if (
        not values["amount"]
        or subtotal is None
        or values.get("incomplete")
        or values.get("review_message")
    ):
        warnings.append(
            "Сверка неполная. Проверьте позиции, цены и скидку по оригиналу."
        )
    else:
        total = Decimal(values["amount"])
        discount = Decimal(values.get("discount") or "0")
        delta = subtotal - discount - total
        if delta and subtotal != total:
            if not materials and not discount:
                warnings.append(
                    "Сверка неполная. Проверьте, есть ли отдельная страница с материалами или скидками."
                )
            else:
                warnings.append(
                    f"Сумма позиций с учётом скидки отличается от итога на {abs(delta):.2f} ₽."
                )
    if values["date"]:
        visit = datetime.fromisoformat(values["date"]).date()
        if visit > today:
            warnings.append("Дата работ в будущем. Сверьте её с оригиналом.")
        if values["mileage"]:
            mileage = int(values["mileage"])
            for record in records:
                if (record.date < visit and record.mileage > mileage) or (
                    record.date > visit and record.mileage < mileage
                ):
                    warnings.append(
                        f"Пробег расходится с журналом. {record.date:%d.%m.%Y} "
                        f"было записано {record.mileage} км."
                    )
                    break
    return warnings


def parse_work_order(
    fields: dict[str, str], rows: list[tuple[str, str]]
) -> tuple[str, dict]:
    vin = normalize_vin("".join(fields["vin"].split())) or ""
    mileage = "".join(fields["mileage"].split())
    service = " ".join(fields["service"].split())
    if len(service) > MAX_SERVICE or CONTACT.search(service):
        service = ""
    if not re.fullmatch(r"[0-9]{1,7}", mileage) or int(mileage) > MAX_MILEAGE:
        mileage = ""
    work_date = ""
    date_match = re.search(
        rf"Дата\s*выполнения\s*работ\s*[:.]?\s*({ORDER_DATE})",
        fields["date"],
        re.IGNORECASE,
    )
    if date_match:
        try:
            work_date = (
                datetime.strptime(_order_date_text(date_match[1]), "%d.%m.%Y")
                .date()
                .isoformat()
            )
        except ValueError:
            pass
    amount = re.fullmatch(r"([0-9 .]{1,14})[,.]([0-9]{2})", fields["amount"].strip())
    total = ""
    if amount and (digits := re.sub(r"[ .]", "", amount[1])):
        rubles, kopecks = int(digits), int(amount[2])
        if rubles * 100 + kopecks <= MAX_AMOUNT * 100:
            total = f"{rubles}.{kopecks:02d}" if kopecks else str(rubles)
    work_items = [
        _read_work_item(title, price)
        for title, price in rows
        if title.strip() and not CONTACT.search(title)
    ]
    if (
        len(work_items) > MAX_WORK_ITEMS
        or sum(len(item["title"]) for item in work_items) > MAX_NOTE
    ):
        raise DocumentError("Слишком много работ для одного визита.")
    if not work_items:
        work_items = [_read_work_item("", "")]
    return vin, {
        "date": work_date,
        "mileage": mileage,
        "category": (
            work_items[0]["category"]
            if len({item["category"] for item in work_items}) == 1
            else "other"
        ),
        "title": "Работы по заказ-наряду",
        "amount": total,
        "service": service,
        "note": "",
        "work_items": work_items,
        "works": [],
    }
