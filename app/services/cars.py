"""Машина пользователя: списки формы по справочнику и проверка введённых данных."""

import re
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import GEARBOXES, MSK, Car, ServiceRecord, User
from app.services import catalog
from app.services.vin import FORMAT_ERROR, normalize_vin

MAX_MILEAGE = 2_000_000

NBSP = " "  # неразрывный пробел


def format_number(value: float) -> str:
    """Число с разделителем разрядов: 84 500."""
    if value == int(value):
        return f"{int(value):,}".replace(",", NBSP)
    return f"{value:,.2f}".replace(",", NBSP).replace(".", ",")


def format_km(value: float) -> str:
    return f"{format_number(value)}{NBSP}км"


# Поля формы машины: добавление и редактирование
FORM_FIELDS = (
    "vin",
    "brand",
    "model",
    "generation",
    "engine",
    "year",
    "mileage",
    "gearbox",
)


def get_car(session: Session, user: User) -> Car | None:
    """Машина пользователя; пока у него может быть только одна."""
    return session.scalars(select(Car).where(Car.owner_id == user.id)).first()


def to_msk(value: datetime) -> datetime:
    """Время из базы (UTC без часового пояса) → московское."""
    return value.replace(tzinfo=UTC).astimezone(MSK)


def _match(names: list[str], value: str) -> str:
    """Название из списка без учёта регистра; не нашли — пустая строка."""
    value = value.strip().casefold()
    return next((n for n in names if n.casefold() == value), "")


def form_options(
    brand: str = "", model: str = "", generation: str = "", engine: str = ""
) -> dict:
    """Списки формы по выбору пользователя: марка → модель → поколение → двигатель.

    Каждый список зависит от значения выше. Если значение не подходит
    (например, сменили марку, а модель от прежней), оно и все ниже сбрасываются.
    Выбранные значения возвращаются в написании справочника.
    """
    brands = catalog.list_brands()
    brand = _match(brands, brand)
    models = catalog.list_models(brand) if brand else []
    model = _match(models, model)
    generations = catalog.list_generations(brand, model) if model else []
    selected = _match([g["name"] for g in generations], generation)
    found = next((g for g in generations if g["name"] == selected), None)
    engines = catalog.list_engines(brand, model, selected) if found else []
    return {
        "brands": brands,
        "models": models,
        "generations": generations,
        "engines": engines,
        "brand": brand,
        "model": model,
        "generation": found,  # поколение целиком: название и годы выпуска
        "engine": _match(engines, engine),
    }


def values_from_car(car: Car) -> dict[str, str]:
    """Значения формы из машины. У старых записей нет поколения и коробки."""
    return {
        "vin": car.vin or "",
        "brand": car.make,
        "model": car.model,
        "generation": car.generation or "",
        "engine": car.engine or "",
        "year": str(car.year),
        "mileage": str(car.mileage),
        "gearbox": car.gearbox or "",
    }


def catalog_mismatches(car: Car) -> list[dict[str, str]]:
    """Сохранённые значения, которые форма сбросит: их нет в справочнике."""
    options = form_options(car.make, car.model, car.generation or "", car.engine or "")
    fields = (
        ("Марка", car.make, options["brand"]),
        ("Модель", car.model, options["model"]),
        ("Поколение", car.generation, options["generation"]),
        ("Двигатель", car.engine, options["engine"]),
    )
    return [
        {"title": title, "value": saved}
        for title, saved, matched in fields
        if saved and not matched
    ]


def _whole_number(value: str) -> int | None:
    """Целое неотрицательное число из строки; иначе None."""
    value = value.strip()
    return int(value) if re.fullmatch(r"\d{1,9}", value) else None


def below_record_error(record: ServiceRecord) -> str:
    """Пробег машины меньше, чем в записи журнала с наибольшим пробегом."""
    return (
        f"В записи от {record.date:%d.%m.%Y} пробег "
        f"{format_km(record.mileage)} — пробег машины не может быть меньше"
    )


def validate_car_form(
    values: dict[str, str], top_record: ServiceRecord | None = None
) -> tuple[dict, dict[str, str]]:
    """Проверяет форму машины.

    top_record — запись журнала с наибольшим пробегом: пробег машины
    не может быть меньше. Возвращает данные для Car и ошибки по полям.
    Если ошибок нет, словарь ошибок пустой.
    """
    options = form_options(
        values.get("brand", ""),
        values.get("model", ""),
        values.get("generation", ""),
        values.get("engine", ""),
    )
    generation = options["generation"]
    errors = {}
    if not options["brand"]:
        errors["brand"] = "Выберите марку из списка"
    elif not options["model"]:
        errors["model"] = "Выберите модель из списка"
    elif generation is None:
        errors["generation"] = "Выберите поколение из списка"
    elif not options["engine"]:
        errors["engine"] = "Выберите двигатель из списка"

    year = _whole_number(values.get("year", ""))
    if year is None:
        errors["year"] = "Укажите год выпуска числом"
    elif generation and not generation["year_from"] <= year <= generation["year_to"]:
        errors["year"] = (
            f"Это поколение выпускали с {generation['year_from']} "
            f"по {generation['year_to']} год"
        )

    mileage = _whole_number(values.get("mileage", ""))
    if mileage is None or mileage > MAX_MILEAGE:
        errors["mileage"] = "Пробег — целое число от 0 до 2 000 000 км"
    elif top_record and mileage < top_record.mileage:
        errors["mileage"] = below_record_error(top_record)

    gearbox = values.get("gearbox", "")
    if gearbox not in GEARBOXES:
        errors["gearbox"] = "Выберите коробку передач из списка"

    # VIN необязательный; если введён — тот же формат, что для расшифровки
    raw_vin = values.get("vin", "").strip()
    vin = normalize_vin(raw_vin) if raw_vin else None
    if raw_vin and vin is None:
        errors["vin"] = FORMAT_ERROR

    if errors:
        return {}, errors
    car = {
        "make": options["brand"],
        "model": options["model"],
        "generation": generation["name"],
        "engine": options["engine"],
        "year": year,
        "mileage": mileage,
        "gearbox": gearbox,
        "vin": vin,
    }
    return car, {}
