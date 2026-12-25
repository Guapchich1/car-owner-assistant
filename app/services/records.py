"""Журнал работ: проверка формы записи, пробег машины и сводка расходов."""

import re
from collections.abc import Iterable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CATEGORIES, Car, ServiceRecord, User, msk_today
from app.services.cars import MAX_MILEAGE, _whole_number, format_km

MAX_AMOUNT = 100_000_000
MAX_TITLE = 200
MAX_SERVICE = 200
MAX_NOTE = 2000
MAX_WORK_ITEMS = 20
MATERIAL_KINDS = {"part": "Запчасть", "consumable": "Расходник", "material": "Материал"}

# Поля формы записи: добавление и изменение. Кроме них — список галочек works
FORM_FIELDS = ("date", "mileage", "category", "title", "amount", "service", "note")
WORKS_ERROR = "Выберите работы из списка"


def ru_date(value: date) -> str:
    """2026-10-05 → 05.10.2026."""
    return value.strftime("%d.%m.%Y")


def car_records(car: Car | None) -> list[ServiceRecord]:
    """Записи машины от новых к старым; нет машины — пустой список."""
    if car is None:
        return []
    return sorted(car.records, key=lambda r: (r.date, r.mileage, r.id), reverse=True)


def user_record(session: Session, user: User, record_id: int) -> ServiceRecord | None:
    """Запись журнала, если она принадлежит машине пользователя; иначе None."""
    query = (
        select(ServiceRecord)
        .join(Car)
        .where(ServiceRecord.id == record_id, Car.owner_id == user.id)
    )
    return session.scalars(query).first()


def top_record(car: Car) -> ServiceRecord | None:
    """Запись с наибольшим пробегом: пробег машины не может быть меньше."""
    return max(car.records, key=lambda r: (r.mileage, r.date), default=None)


def values_from_record(record: ServiceRecord) -> dict[str, str]:
    """Значения формы из сохранённой записи."""
    amount = record.amount
    if amount is not None and amount == int(amount):
        amount = int(amount)
    return {
        "date": record.date.isoformat(),
        "mileage": str(record.mileage),
        "category": record.category,
        "title": record.title,
        "amount": str(amount) if amount is not None else "",
        "service": record.service or "",
        "note": record.note or "",
        "works": list(record.works or []),
    }


def _parse_date(value: str) -> date | None:
    """Дата из поля формы (ГГГГ-ММ-ДД); иначе None."""
    value = value.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _validate_date(value: str, car: Car, today: date, errors: dict) -> date | None:
    """Дата работы: не в будущем и не раньше 1 января года перед выпуском."""
    work_date = _parse_date(value)
    earliest = date(car.year - 1, 1, 1)
    if work_date is None:
        errors["date"] = "Укажите дату работы"
    elif work_date > today:
        errors["date"] = "Дата работы не может быть в будущем"
    elif work_date < earliest:
        errors["date"] = (
            f"Машина {car.year} года выпуска: дата работы — не раньше {ru_date(earliest)}"
        )
    else:
        return work_date
    return None


def _mileage_conflict(
    work_date: date, mileage: int, car: Car, record: ServiceRecord | None
) -> str | None:
    """Противоречие пробега записи с машиной и другими записями; нет — None.

    Изменяемую запись не учитываем. Записи с той же датой между собой
    и с датой пробега машины не сравниваем: порядок за один день неизвестен.
    """
    if work_date < car.mileage_date and mileage > car.mileage:
        return (
            f"На {ru_date(car.mileage_date)} у машины было {format_km(car.mileage)}, "
            "работа раньше — пробег не может быть больше"
        )
    if work_date > car.mileage_date and mileage < car.mileage:
        return (
            f"На {ru_date(car.mileage_date)} у машины было {format_km(car.mileage)}, "
            "работа позже — пробег не может быть меньше"
        )
    others = [r for r in car.records if record is None or r.id != record.id]
    earlier = [r for r in others if r.date < work_date and r.mileage > mileage]
    if earlier:
        other = max(earlier, key=lambda r: (r.mileage, r.date))
        return (
            "Пробег меньше, чем в более ранней работе. "
            f"В записи от {ru_date(other.date)} пробег {format_km(other.mileage)}"
        )
    later = [r for r in others if r.date > work_date and r.mileage < mileage]
    if later:
        other = min(later, key=lambda r: (r.mileage, r.date))
        return (
            "Пробег больше, чем в более поздней работе. "
            f"В записи от {ru_date(other.date)} пробег {format_km(other.mileage)}"
        )
    return None


def _optional_text(
    values: dict, name: str, limit: int, message: str, errors: dict
) -> str | None:
    """Необязательный текст: пустой — None, длиннее limit — ошибка."""
    text = values.get(name, "").strip()
    if len(text) > limit:
        errors[name] = message
    return text or None


def work_item_form_values(items: list[dict]) -> list[dict[str, str]]:
    values = []
    for item in items:
        amount = item["amount_cents"]
        price = "" if amount is None else f"{amount // 100}.{amount % 100:02d}"
        values.append(
            {"title": item["title"], "category": item["category"], "price": price}
        )
    return values


def _validate_work_items(items: list[dict], errors: dict[str, str]) -> list[dict]:
    if not 1 <= len(items) <= MAX_WORK_ITEMS:
        errors["work_items"] = "Проверьте количество строк заказ-наряда."
        return []
    result = []
    for index, item in enumerate(items, start=1):
        title = item["title"].strip()
        category = item["category"]
        price = item["price"].strip()
        match = re.fullmatch(r"([0-9]{1,9})(?:[,.]([0-9]{1,2}))?", price)
        if not title or len(title) > MAX_TITLE or category not in CATEGORIES:
            errors["work_items"] = (
                f"Строка {index}. Проверьте название и категорию работы."
            )
            return []
        if price and not match:
            errors["work_items"] = f"Строка {index}. Проверьте стоимость работы."
            return []
        amount = None
        if match:
            amount = int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))
            if amount > MAX_AMOUNT * 100:
                errors["work_items"] = (
                    f"Строка {index}. Стоимость работы слишком велика."
                )
                return []
        result.append({"title": title, "category": category, "amount_cents": amount})
    return result


def material_cost_cents(quantity: str, unit_cents: int) -> int:
    """Стоимость всей позиции, округлённая до копейки после умножения."""
    return int((Decimal(quantity) * unit_cents).quantize(1, rounding=ROUND_HALF_UP))


def _validate_supplies(values, errors):
    rows = values.get("materials", [])
    if len(rows) > MAX_WORK_ITEMS:
        errors["materials"] = "Слишком много строк материалов."
        return []
    result = []
    for index, row in enumerate(rows, 1):
        title = row["title"].strip()
        quantity = row["quantity"].strip().replace(",", ".")
        if (
            not title
            or len(title) > MAX_TITLE
            or len(row["sku"]) > 64
            or row["kind"] not in MATERIAL_KINDS
            or (
                quantity
                and (
                    not re.fullmatch(r"\d{1,6}(?:\.\d{1,3})?", quantity)
                    or Decimal(quantity) <= 0
                )
            )
        ):
            errors["materials"] = f"Проверьте материал в строке {index}."
            return []
        item = {
            "title": title,
            "kind": row["kind"],
            "sku": row["sku"].strip(),
            "quantity": quantity,
            "category": "other",
        }
        for field, key in (("unit_price", "unit_cents"), ("price", "amount_cents")):
            price = row[field].strip().replace(",", ".")
            if price and (
                not re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", price)
                or Decimal(price) > MAX_AMOUNT
            ):
                errors["materials"] = f"Проверьте цену материала в строке {index}."
                return []
            item[key] = int(Decimal(price) * 100) if price else None
        # Указанная вручную сумма может уже включать скидку на позицию.
        if quantity and item["unit_cents"] is not None and item["amount_cents"] is None:
            amount = material_cost_cents(quantity, item["unit_cents"])
            if amount > MAX_AMOUNT * 100:
                errors["materials"] = (
                    f"Слишком большая сумма материала в строке {index}."
                )
                return []
            item["amount_cents"] = amount
        result.append(item)
    discount = values.get("discount", "").strip().replace(",", ".")
    if discount:
        if (
            not re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", discount)
            or Decimal(discount) > MAX_AMOUNT
        ):
            errors["materials"] = "Проверьте сумму скидки."
            return []
        result.append(
            {
                "kind": "discount",
                "title": "Скидка",
                "category": "other",
                "amount_cents": int(Decimal(discount) * 100),
            }
        )
    return result


def validate_record_form(
    values: dict[str, str],
    car: Car,
    record: ServiceRecord | None = None,
    today: date | None = None,
    allowed_works: Iterable[str] = (),
    *,
    amount_optional: bool = False,
    amount_fractional: bool = False,
) -> tuple[dict, dict[str, str]]:
    """Проверяет форму записи журнала.

    record — изменяемая запись (при добавлении None). values["works"] — отмеченные
    работы регламента; допустимы только коды из allowed_works, сохраняются в их
    порядке. Возвращает данные для ServiceRecord и ошибки по полям; если ошибок
    нет, словарь пустой.
    """
    today = today or msk_today()
    errors: dict[str, str] = {}

    work_date = _validate_date(values.get("date", ""), car, today, errors)

    mileage = _whole_number(values.get("mileage", ""))
    if mileage is None or mileage > MAX_MILEAGE:
        errors["mileage"] = "Пробег — целое число от 0 до 2 000 000 км"
    elif work_date is not None:
        conflict = _mileage_conflict(work_date, mileage, car, record)
        if conflict:
            errors["mileage"] = conflict

    category = values.get("category", "")
    if category not in CATEGORIES:
        errors["category"] = "Выберите категорию из списка"

    title = values.get("title", "").strip()
    if not title:
        errors["title"] = "Укажите название работы"
    elif len(title) > MAX_TITLE:
        errors["title"] = f"Название — не длиннее {MAX_TITLE} символов"

    raw_amount = values.get("amount", "").strip()
    if amount_fractional:
        amount = (
            Decimal(raw_amount.replace(",", "."))
            if re.fullmatch(r"[0-9]{1,9}(?:[,.][0-9]{1,2})?", raw_amount)
            else None
        )
    else:
        amount = _whole_number(raw_amount)
    if (amount is None and (raw_amount or not amount_optional)) or (
        amount is not None and amount > MAX_AMOUNT
    ):
        errors["amount"] = (
            "Стоимость — от 0 до 100 000 000 ₽ с точностью до копейки"
            if amount_fractional
            else "Стоимость — целое число от 0 до 100 000 000 ₽"
        )

    service = _optional_text(
        values,
        "service",
        MAX_SERVICE,
        f"Место — не длиннее {MAX_SERVICE} символов",
        errors,
    )
    note = _optional_text(
        values, "note", MAX_NOTE, f"Примечание — не длиннее {MAX_NOTE} символов", errors
    )

    allowed = list(allowed_works)
    chosen = values.get("works") or []
    if any(code not in allowed for code in chosen):
        errors["works"] = WORKS_ERROR
    works = [code for code in allowed if code in chosen] or None
    work_items = (
        _validate_work_items(values["work_items"], errors)
        if "work_items" in values
        else None
    )
    if work_items is not None:
        work_items.extend(_validate_supplies(values, errors))

    if errors:
        return {}, errors
    data = {
        "works": works,
        "work_items": work_items,
        "date": work_date,
        "mileage": mileage,
        "category": category,
        "title": title,
        "amount": amount,
        "service": service,
        "note": note,
    }
    return data, {}


def offers_mileage_update(record: ServiceRecord, car: Car) -> bool:
    """Запись не раньше даты пробега машины и с бо́льшим пробегом:
    предлагаем обновить пробег машины."""
    return record.date >= car.mileage_date and record.mileage > car.mileage


def spent_total(records: list[ServiceRecord]) -> Decimal:
    return sum((r.amount for r in records if r.amount is not None), Decimal(0))


def spent_month(records: list[ServiceRecord], today: date | None = None) -> Decimal:
    """Расходы за текущий месяц по Москве."""
    today = today or msk_today()
    return sum(
        (
            r.amount
            for r in records
            if r.amount is not None
            and (r.date.year, r.date.month) == (today.year, today.month)
        ),
        Decimal(0),
    )


def spent_by_category(records: list[ServiceRecord]) -> dict[str, Decimal]:
    """Суммы по категориям, без пустых."""
    totals = {key: Decimal(0) for key in CATEGORIES}
    for r in records:
        if r.amount is not None:
            totals[r.category] += r.amount
    return {key: amount for key, amount in totals.items() if amount}
