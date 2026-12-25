"""План ТО: регламент машины, когда работы делали и когда делать снова.

Когда работу делали, узнаём только из журнала — из записей, где она отмечена
(поле works). Нет такой записи — «нет данных», а не «просрочено». Срок — по
пробегу и по времени, что наступит раньше; километры переводим в дату по
среднему пробегу в день (app/services/mileage.py).
"""

import calendar
import math
import re
from datetime import date, timedelta
from urllib.parse import urlencode

from app.models import Car, ServiceRecord
from app.services import catalog
from app.services.mileage import last_reading

# Статусы работ в порядке показа
OVERDUE = "overdue"
SOON = "soon"
OK = "ok"
NO_DATA = "no_data"
STATUSES = {
    OVERDUE: "Просрочено",
    SOON: "Скоро",
    OK: "В норме",
    NO_DATA: "Нет данных",
}

# Порог «скоро», если в анкете не указано, за сколько напоминать
DEFAULT_REMINDER_KM = 1000
DEFAULT_REMINDER_MONTHS = 1

# Коробки, у которых меняют масло АКПП; у механики — масло МКПП
ATF_GEARBOXES = ("automatic", "cvt", "robot")
MTF_GEARBOXES = ("manual",)

# Дизель: буква d сразу после объёма, как «1.5d (110 л.с.)»
DIESEL = re.compile(r"^\d+(\.\d+)?d\b", re.IGNORECASE)


def add_months(value: date, months: int) -> date:
    """Дата через months месяцев; 31 января + 1 месяц → последний день февраля."""
    month = value.month - 1 + months
    year = value.year + month // 12
    month = month % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _fits_car(code: str, car: Car) -> bool:
    """Работа подходит машине: масло коробки — по типу коробки, свечи накала —
    только дизелю. Коробка или двигатель не указаны — работу оставляем."""
    if code == "atf" and car.gearbox:
        return car.gearbox in ATF_GEARBOXES
    if code == "mtf" and car.gearbox:
        return car.gearbox in MTF_GEARBOXES
    if code == "glow_plugs" and car.engine:
        return bool(DIESEL.match(car.engine.strip()))
    return True


def car_regulation(car: Car) -> dict:
    """Регламент машины из справочника; модели нет — общий регламент.

    Работы, которые машине не подходят (масло другой коробки, свечи накала
    у бензинового двигателя), убраны.
    """
    regulation = catalog.get_regulation(
        car.make, car.model, car.generation or "", car.engine or ""
    )
    regulation["works"] = [w for w in regulation["works"] if _fits_car(w["code"], car)]
    return regulation


def known_works(car: Car) -> dict[str, dict]:
    """Все работы, которые можно отметить в записи: код → работа.

    Сначала работы регламента машины, затем остальные из общего регламента —
    чтобы отметка не потерялась, если машину исправили и регламент сменился.
    """
    works = {w["code"]: w for w in car_regulation(car)["works"]}
    for work in catalog.default_regulation():
        works.setdefault(work["code"], work)
    return works


def _norm(text: str) -> str:
    return text.casefold().replace("ё", "е")


def _has(text: str, *parts: str) -> bool:
    return any(part in text for part in parts)


GEARBOX_WORDS = ("акпп", "мкпп", "кпп", "коробк", "вариатор", "редуктор", "dsg")
ORDER_WORK_ALIASES = {
    "atf": ("Замена масла АКПП", "Масло в АКПП — замена", "Замена ATF"),
}

# Подсказка галочек по названию работы: код → проверка нормализованного названия.
# Только коды, которые есть в справочнике моделей
SUGGEST_RULES = {
    "engine_oil": lambda t: (
        _has(t, "масл") and not _has(t, *GEARBOX_WORDS, "гур", "автомат")
    ),
    "atf": lambda t: (
        _has(t, "акпп", "вариатор", "dsg")
        or (_has(t, "масл") and _has(t, "автомат", "коробк"))
    ),
    "mtf": lambda t: _has(t, "мкпп", "редуктор"),
    "air_filter": lambda t: _has(t, "воздушн"),
    "cabin_filter": lambda t: _has(t, "салонн"),
    "fuel_filter": lambda t: _has(t, "топливн") and _has(t, "фильтр"),
    "ac_filter": lambda t: _has(t, "кондиционер") and _has(t, "фильтр"),
    "spark_plugs": lambda t: _has(t, "свеч") and not _has(t, "накал"),
    "glow_plugs": lambda t: _has(t, "свеч") and _has(t, "накал"),
    "timing_belt": lambda t: (
        _has(t, "грм") and _has(t, "ремен", "ремн") and not _has(t, "комплект")
    ),
    "timing_belt_kit": lambda t: _has(t, "грм") and _has(t, "комплект"),
    "timing_chain": lambda t: _has(t, "цеп"),
    "drive_belt": lambda t: (
        _has(t, "ремен", "ремн") and _has(t, "приводн", "генератор", "навесн")
    ),
    "coolant": lambda t: _has(t, "антифриз", "тосол", "охлажда"),
    "power_steering_fluid": lambda t: _has(t, "гур"),
    "brake_fluid": lambda t: _has(t, "тормозн") and _has(t, "жидк"),
    "brake_pads": lambda t: _has(t, "колодк"),
    "brake_discs": lambda t: _has(t, "диск") and _has(t, "тормоз"),
}


def suggest_works(title: str, codes: list[str]) -> list[str]:
    """Работы из codes, которые по названию записи, скорее всего, сделаны.

    Только подсказка: галочки человек проверяет сам.
    """
    text = _norm(title)
    return [
        code for code in codes if code in SUGGEST_RULES and SUGGEST_RULES[code](text)
    ]


def matching_order_works(car: Car, titles: list[str]) -> list[str]:
    """В заказ-наряде нужна выполненная операция, одного названия детали мало."""
    works = car_regulation(car)["works"]
    codes = [w["code"] for w in works]
    matches = set()
    for title in titles:
        text = " ".join(re.findall(r"\w+", _norm(title)))
        if re.search(
            r"\b(не|без|отказ\w*|рекоменд\w*|осмотр\w*|проверк\w*|проверить|"
            r"диагност\w*|долив\w*|треб\w*|планируется|к замене)\b",
            text,
        ):
            continue
        for work in works:
            code = work["code"]
            names = (work["title"], *ORDER_WORK_ALIASES.get(code, ()))
            if any(text == " ".join(re.findall(r"\w+", _norm(n))) for n in names):
                matches.add(code)
        if not re.search(r"\b(замена|заменен[аыо]?|зам)\b", text):
            continue
        if re.search(r"\b(atf|атф)\b", text) and "atf" in codes:
            matches.add("atf")
        for code in suggest_works(text, codes):
            if code in {"engine_oil", "atf", "mtf"} and not re.search(
                r"\b(масло|масла|масел|жидкости|жидкость)\b", text
            ):
                continue
            if code == "engine_oil" and not re.search(r"\bмасл[ао]\b", text):
                continue
            if code.endswith("_filter") and "фильтр" not in text:
                continue
            if code == "timing_chain" and "грм" not in text:
                continue
            if code == "power_steering_fluid" and not _has(text, "жидк", "масл"):
                continue
            matches.add(code)
    return [code for code in codes if code in matches]


def _last_done(code: str, records: list[ServiceRecord]) -> ServiceRecord | None:
    """Последняя запись журнала, где работа отмечена."""
    marked = [r for r in records if code in (r.works or [])]
    return max(marked, key=lambda r: (r.date, r.mileage, r.id or 0), default=None)


def _reminders(car: Car) -> tuple[int, int]:
    """За сколько км и месяцев считать работу «скоро»: из анкеты или по умолчанию."""
    survey = car.survey
    km = survey.reminder_km if survey and survey.reminder_km else DEFAULT_REMINDER_KM
    months = (
        survey.reminder_months
        if survey and survey.reminder_months
        else DEFAULT_REMINDER_MONTHS
    )
    return km, months


def mark_done_url(car: Car, work: dict, today: date) -> str:
    """Форма новой записи: работа отмечена, сегодняшняя дата и текущий пробег."""
    query = urlencode(
        {
            "date": today.isoformat(),
            "mileage": car.mileage,
            "category": work["category"],
            "title": work["title"],
            "works": work["code"],
        }
    )
    return f"/cars/{car.id}/records/new?{query}"


def _plan_work(
    work: dict,
    car: Car,
    records: list[ServiceRecord],
    rate: float | None,
    today: date,
    reminder_km: int,
    reminder_months: int,
) -> dict:
    """Одна работа плана: когда делали, срок и статус."""
    item = {
        **work,
        "last": _last_done(work["code"], records),
        "due_km": None,
        "km_left": None,
        "due_date_time": None,
        "date_by_km": None,
        "due_date": None,
        "status": NO_DATA,
        "mark_done_url": mark_done_url(car, work, today),
    }
    last = item["last"]
    if last is None:
        return item

    if work.get("interval_km"):
        item["due_km"] = last.mileage + work["interval_km"]
        item["km_left"] = item["due_km"] - car.mileage
        reading = last_reading(car)
        if rate and rate > 0 and reading is not None:
            days = math.ceil(max(item["due_km"] - reading.mileage, 0) / rate)
            item["date_by_km"] = reading.date + timedelta(days=days)
    if work.get("interval_months"):
        item["due_date_time"] = add_months(last.date, work["interval_months"])
    dates = [d for d in (item["date_by_km"], item["due_date_time"]) if d]
    item["due_date"] = min(dates, default=None)

    # «Просрочено» — только по фактам: пробегу машины и календарю.
    # Расчётная дата по среднему пробегу — оценка, по ней не больше чем «скоро»
    km_passed = item["km_left"] is not None and item["km_left"] < 0
    time_passed = item["due_date_time"] is not None and today > item["due_date_time"]
    km_soon = item["km_left"] is not None and item["km_left"] <= reminder_km
    date_soon = item["due_date"] is not None and item["due_date"] <= add_months(
        today, reminder_months
    )
    if km_passed or time_passed:
        item["status"] = OVERDUE
    elif km_soon or date_soon:
        item["status"] = SOON
    else:
        item["status"] = OK
    return item


def _sort_key(item: dict) -> tuple:
    order = list(STATUSES).index(item["status"])
    km_left = item["km_left"] if item["km_left"] is not None else math.inf
    return (order, item["due_date"] or date.max, km_left)


def _survey_last_service(car: Car, records: list[ServiceRecord]) -> dict | None:
    """Последнее ТО из анкеты, если в журнале ещё нет записей с отмеченными работами.

    Анкета работы не закрывает — только подсказка и ссылка на форму записи.
    """
    survey = car.survey
    if survey is None or any(r.works for r in records):
        return None
    if survey.last_service_date is None and survey.last_service_mileage is None:
        return None
    query = {}
    if survey.last_service_date is not None:
        query["date"] = survey.last_service_date.isoformat()
    if survey.last_service_mileage is not None:
        query["mileage"] = survey.last_service_mileage
    query.update(category="oil", title="ТО")
    return {
        "date": survey.last_service_date,
        "mileage": survey.last_service_mileage,
        "url": f"/cars/{car.id}/records/new?{urlencode(query)}",
    }


def build_plan(
    car: Car, records: list[ServiceRecord], rate: float | None, today: date
) -> dict:
    """План ТО машины: работы со сроками и статусами и подсказки для страницы."""
    regulation = car_regulation(car)
    reminder_km, reminder_months = _reminders(car)
    works = [
        _plan_work(w, car, records, rate, today, reminder_km, reminder_months)
        for w in regulation["works"]
    ]
    works.sort(key=_sort_key)
    return {
        "works": works,
        "is_default": regulation["is_default"],
        "source": regulation["source"],
        "no_rate": rate is None,
        "untagged_records": any(not r.works for r in records),
        "survey_last_service": _survey_last_service(car, records),
    }


def next_service(plan: dict) -> dict | None:
    """Ближайшая работа, о которой есть данные; нет таких — None."""
    return next((w for w in plan["works"] if w["status"] != NO_DATA), None)


def upcoming(plan: dict, limit: int = 3) -> list[dict]:
    """Несколько ближайших работ с данными — для главной."""
    return [w for w in plan["works"] if w["status"] != NO_DATA][:limit]


def oil_work(plan: dict) -> dict | None:
    """Замена моторного масла из плана, если она есть в регламенте."""
    return next((w for w in plan["works"] if w["code"] == "engine_oil"), None)
