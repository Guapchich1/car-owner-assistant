"""Подготовка к дальней поездке по подтверждённому пробегу и срокам из плана ТО."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from app.models import Car, Trip
from app.services.cars import MAX_MILEAGE, _whole_number
from app.services.mileage import validate_new_mileage
from app.services.records import MAX_AMOUNT

CHECKS = {
    "tires": "Шины и давление",
    "fluids": "Уровни технических жидкостей",
    "lights": "Освещение",
    "brakes": "Тормоза",
    "battery": "Аккумулятор",
    "spare": "Запасное колесо или ремкомплект",
    "emergency": "Аварийный комплект",
}

BUDGET_FIELDS = {
    "fuel_rate": "Расход топлива, л/100 км",
    "fuel_price": "Цена топлива, ₽/л",
    "tolls": "Платные дороги, ₽",
    "lodging": "Проживание, ₽",
    "reserve": "Непредвиденные расходы, ₽",
}


def validate_budget(values: dict[str, str]) -> tuple[dict, dict]:
    """Пустые поля пропускаем. Для топлива нужны и расход, и цена."""
    budget, errors = {}, {}
    for key in BUDGET_FIELDS:
        raw = values.get(key, "").strip().replace(",", ".")
        if not raw:
            continue
        if (
            not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", raw)
            or Decimal(raw) > MAX_AMOUNT
        ):
            errors[key] = "Введите число от 0 до 100 000 000 с точностью до сотых."
        elif key in ("fuel_rate", "fuel_price") and not Decimal(raw):
            errors[key] = "Укажите число больше нуля."
        else:
            budget[key] = raw
    if "fuel_rate" in budget and "fuel_price" not in budget:
        errors.setdefault("fuel_price", "Укажите цену литра топлива.")
    if "fuel_price" in budget and "fuel_rate" not in budget:
        errors.setdefault("fuel_rate", "Укажите расход на 100 км.")
    return budget, errors


def calculate_budget(distance_km: int, budget: dict[str, str]) -> dict | None:
    """Расстояние уже включает обратный путь. Стоимость округляем до копейки."""
    if not budget:
        return None
    items = {}
    liters = None
    if "fuel_rate" in budget:
        liters = distance_km * Decimal(budget["fuel_rate"]) / 100
        items["Топливо"] = (liters * Decimal(budget["fuel_price"])).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    for key in ("tolls", "lodging", "reserve"):
        if key in budget:
            items[BUDGET_FIELDS[key].removesuffix(", ₽")] = Decimal(budget[key])
    return {"items": items, "liters": liters, "total": sum(items.values())}


def add_check(trip: Trip, title: str) -> str | None:
    """У названия может меняться регистр, а отметки связаны с постоянным кодом."""
    title = " ".join(title.split())
    if not title or len(title) > 120:
        return "Введите название от 1 до 120 символов."
    if any(
        title.casefold() == label.casefold()
        for label in (*CHECKS.values(), *trip.custom_checks.values())
    ):
        return "Такой пункт уже есть в списке."
    trip.custom_checks = {**trip.custom_checks, uuid4().hex: title}
    return None


def validate_completion(
    values: dict, trip: Trip, car: Car, today: date
) -> tuple[dict, dict]:
    """Факт поездки вводится отдельно от прогноза и текущего пробега машины."""
    errors = {}
    try:
        completed_on = date.fromisoformat(values["completed_on"])
    except ValueError:
        completed_on = None
    if not completed_on or not trip.start_date <= completed_on <= today:
        errors["completed_on"] = "Укажите дату от дня выезда до сегодняшнего дня."

    start = _whole_number(values["start_km"])
    end = _whole_number(values["end_km"])
    if start is None or start > MAX_MILEAGE:
        errors["start_km"] = "Укажите пробег при выезде от 0 до 2 000 000 км."
    if end is None or end > MAX_MILEAGE:
        errors["end_km"] = "Укажите пробег по возвращении от 0 до 2 000 000 км."
    elif start is not None and end < start:
        errors["end_km"] = "Пробег по возвращении не может быть меньше начального."
    elif values["update_car"]:
        if completed_on != today:
            errors["update_car"] = (
                "В карточку можно перенести только сегодняшнее показание."
            )
        elif error := validate_new_mileage(values["end_km"], car)[1]:
            errors["end_km"] = error

    raw = values["expenses"].strip().replace(",", ".")
    expenses = None
    if raw:
        if not re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", raw) or Decimal(raw) > MAX_AMOUNT:
            errors["expenses"] = (
                "Укажите сумму от 0 до 100 000 000 ₽ с точностью до копейки."
            )
        else:
            expenses = Decimal(raw)
    return {
        "completed_on": completed_on,
        "start_km": start,
        "end_km": end,
        "expenses": expenses,
    }, errors


def validate_trip(values: dict[str, str], car: Car) -> tuple[dict, dict]:
    errors = {}
    fields = {}
    for key in ("start_date", "return_date"):
        raw = values[key].strip()
        if not raw and key == "return_date":
            fields[key] = None
            continue
        try:
            fields[key] = date.fromisoformat(raw)
        except ValueError:
            errors[key] = "Укажите дату выезда" if not raw else "Проверьте дату"
    if (
        not errors
        and fields["return_date"]
        and fields["return_date"] < fields["start_date"]
    ):
        errors["return_date"] = "Дата возвращения не может быть раньше даты выезда"

    fields["distance_km"] = _whole_number(values["distance_km"])
    if not fields["distance_km"]:
        errors["distance_km"] = "Укажите расстояние целым числом больше нуля"
    fields["mileage"], error = validate_new_mileage(values["mileage"], car)
    if error:
        errors["mileage"] = error
    fields["budget"], budget_errors = validate_budget(values)
    errors.update(budget_errors)
    return fields, errors


def trip_plan(plan: dict, trip: Trip, mileage: int, today: date) -> dict:
    """Первый подходящий срок определяет группу. Прогноз по среднему не используем."""
    end_km = mileage + trip.distance_km
    groups = {"overdue": [], "before": [], "during": []}
    unknown = []
    for work in plan["works"]:
        km, day = work["due_km"], work["due_date_time"]
        if km is None and day is None:
            unknown.append(work)
        elif (km is not None and km < mileage) or (day and day < today):
            groups["overdue"].append(work)
        elif km == mileage or (day and day <= trip.start_date):
            groups["before"].append(work)
        elif (km is not None and km <= end_km) or (
            day and trip.return_date and day <= trip.return_date
        ):
            groups["during"].append(work)

    return {
        "end_km": end_km,
        "groups": groups,
        "unknown": unknown,
        "has_due": any(groups.values()),
    }
