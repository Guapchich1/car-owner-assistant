"""Пробег машины: показания, средний пробег в день и оценка на сегодня.

Любое изменение пробега машины идёт через set_mileage: оно же сохраняет показание.
"""

from datetime import date, timedelta

from app.models import Car, MileageReading
from app.services.cars import MAX_MILEAGE, _whole_number, below_record_error, format_km
from app.services.records import top_record

# Показания для среднего — за последние полгода, между первым и последним —
# не меньше двух недель; иначе среднее — по анкете
RATE_PERIOD_DAYS = 182
MIN_SPAN_DAYS = 14
DAYS_IN_MONTH = 365.25 / 12

# Через сколько дней после последнего показания спрашиваем о пробеге
PROMPT_AFTER_DAYS = 7

# Откуда взято среднее
RATE_READINGS = "readings"
RATE_SURVEY = "survey"


def set_mileage(car: Car, mileage: int, on_date: date, source: str) -> MileageReading:
    """Новый пробег машины на дату и показание к нему. Сохраняет вызывающий."""
    car.mileage = mileage
    car.mileage_date = on_date
    reading = MileageReading(date=on_date, mileage=mileage, source=source)
    car.readings.append(reading)
    return reading


def last_reading(car: Car) -> MileageReading | None:
    """Последнее показание: по дате, при равной — добавленное позже.

    Показаний нет (машину сохранили в обход set_mileage) — пробег машины
    на дату пробега как показание, без сохранения в базу.
    """
    reading = max(car.readings, key=lambda r: (r.date, r.id or 0), default=None)
    if reading is None and car.mileage_date is not None:
        reading = MileageReading(
            date=car.mileage_date, mileage=car.mileage, source="car_added"
        )
    return reading


def daily_rate(
    readings: list[MileageReading], monthly_km: int | None, today: date
) -> tuple[float | None, str | None]:
    """Средний пробег в день и откуда он: по показаниям, по анкете или нет оценки.

    По показаниям — если за последние полгода их два и больше, а между первым
    и последним не меньше 14 дней. Отрицательное среднее (пробег исправляли
    вниз) не годится — тогда по анкете.
    """
    since = today - timedelta(days=RATE_PERIOD_DAYS)
    recent = sorted(
        (r for r in readings if since <= r.date <= today),
        key=lambda r: (r.date, r.id or 0),
    )
    if len(recent) >= 2:
        first, last = recent[0], recent[-1]
        days = (last.date - first.date).days
        if days >= MIN_SPAN_DAYS and last.mileage >= first.mileage:
            return (last.mileage - first.mileage) / days, RATE_READINGS
    if monthly_km is not None:
        return monthly_km / DAYS_IN_MONTH, RATE_SURVEY
    return None, None


def car_rate(car: Car, today: date) -> tuple[float | None, str | None]:
    """Средний пробег машины в день: показания и анкета."""
    monthly_km = car.survey.monthly_km if car.survey else None
    return daily_rate(car.readings, monthly_km, today)


def estimate(
    reading: MileageReading | None, rate: float | None, today: date
) -> int | None:
    """Пробег на сегодня: последнее показание + среднее × прошедшие дни."""
    if reading is None or rate is None:
        return None
    days = max((today - reading.date).days, 0)
    return reading.mileage + round(rate * days)


def needs_prompt(car: Car, estimated: int | None, today: date) -> bool:
    """Спросить «У вас сейчас примерно N км?»: с последнего показания прошла
    неделя, оценка есть и сегодня не отвечали «Позже»."""
    reading = last_reading(car)
    if reading is None or estimated is None:
        return False
    if car.mileage_prompt_hidden_on == today:
        return False
    return (today - reading.date).days >= PROMPT_AFTER_DAYS


def validate_new_mileage(raw: str, car: Car) -> tuple[int | None, str | None]:
    """Пробег, введённый в ответ на вопрос: число, не меньше последнего показания
    и не меньше пробега в записи журнала. Возвращает пробег или текст ошибки."""
    mileage = _whole_number(raw)
    if mileage is None or mileage > MAX_MILEAGE:
        return None, "Пробег — целое число от 0 до 2 000 000 км"
    reading = last_reading(car)
    if reading is not None and mileage < reading.mileage:
        return None, (
            f"Пробег не может быть меньше последнего показания: "
            f"{format_km(reading.mileage)} на {reading.date:%d.%m.%Y}"
        )
    record = top_record(car)
    if record is not None and mileage < record.mileage:
        return None, below_record_error(record)
    return mileage, None
