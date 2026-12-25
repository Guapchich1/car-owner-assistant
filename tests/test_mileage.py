"""Показания пробега, средний пробег в день, оценка и вопрос о пробеге на главной."""

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.main import app
from app.models import Car, CarSurvey, MileageReading, ServiceRecord, msk_today
from app.routers.pages import get_today
from app.services import catalog
from app.services.cars import format_km
from app.services.mileage import (
    RATE_READINGS,
    RATE_SURVEY,
    daily_rate,
    estimate,
    last_reading,
    set_mileage,
    validate_new_mileage,
)

ADDED = date(2026, 11, 1)  # день, когда указан пробег машины в тестах


@pytest.fixture(autouse=True)
def sample_catalog(tmp_path, monkeypatch):
    """Справочник — выборка из git, а не полный файл с компьютера разработчика."""
    monkeypatch.setattr(catalog, "FULL_PATH", tmp_path / "нет.json")


@pytest.fixture
def set_today(client):
    """Подменяет сегодняшнюю дату для страниц."""

    def change(value: date) -> None:
        app.dependency_overrides[get_today] = lambda: value

    return change


@pytest.fixture
def tracked_car(session, car):
    """Машина с показанием 84 500 км на 01.11.2026 и анкетой: 900 км в месяц."""
    car.readings.clear()
    set_mileage(car, 84500, ADDED, "car_added")
    session.add(CarSurvey(car=car, monthly_km=900))
    session.commit()
    return car


def readings_of(session, car) -> list[tuple]:
    session.expire_all()
    query = (
        select(MileageReading)
        .where(MileageReading.car_id == car.id)
        .order_by(MileageReading.date, MileageReading.id)
    )
    return [(r.date, r.mileage, r.source) for r in session.scalars(query)]


def reading(day: date, mileage: int, id_: int = 0) -> MileageReading:
    return MileageReading(date=day, mileage=mileage, source="manual", id=id_ or None)


# --- Каждое изменение пробега — показание ---


def test_add_car_adds_reading(client, session):
    response = client.post(
        "/cars/new",
        data={
            "by": "manual",
            "brand": "Lada",
            "model": "Vesta",
            "generation": "I 2015-2022",
            "engine": "1.8 (122 л.с.)",
            "year": "2017",
            "mileage": "120000",
            "gearbox": "robot",
        },
    )

    assert response.status_code == 200
    car = session.scalars(select(Car)).one()
    assert readings_of(session, car) == [(msk_today(), 120000, "car_added")]
    assert car.mileage_date == msk_today()


def test_edit_car_mileage_adds_manual_reading(client, session, tracked_car, set_today):
    set_today(date(2026, 11, 10))
    values = {
        "brand": "Lada",
        "model": "Granta",
        "generation": "I Рестайлинг 2018-2026",
        "engine": "1.6 (90 л.с.)",
        "year": "2020",
        "gearbox": "automatic",
    }

    client.post(f"/cars/{tracked_car.id}/edit", data={**values, "mileage": "84500"})
    assert len(readings_of(session, tracked_car)) == 1  # пробег не изменился

    client.post(f"/cars/{tracked_car.id}/edit", data={**values, "mileage": "85000"})
    assert readings_of(session, tracked_car)[-1] == (
        date(2026, 11, 10),
        85000,
        "manual",
    )
    assert tracked_car.mileage_date == date(2026, 11, 10)


def test_update_mileage_from_record_adds_journal_reading(client, session, tracked_car):
    record = ServiceRecord(
        car=tracked_car,
        date=date(2026, 11, 5),
        mileage=85200,
        category="oil",
        title="Масло",
        amount=1,
    )
    session.add(record)
    session.commit()

    client.post(f"/records/{record.id}/update-mileage")

    assert readings_of(session, tracked_car)[-1] == (
        date(2026, 11, 5),
        85200,
        "journal",
    )


def test_deleting_car_deletes_readings(client, session, tracked_car):
    client.post(f"/cars/{tracked_car.id}/delete")

    assert session.scalars(select(MileageReading)).all() == []


# --- Среднее в день и оценка ---


def test_rate_by_two_readings_30_days_apart():
    """Два показания с разницей 30 дней — среднее по ним, а не по анкете."""
    readings = [
        reading(date(2026, 10, 1), 80000, 1),
        reading(date(2026, 10, 31), 81500, 2),
    ]

    rate, source = daily_rate(readings, monthly_km=3000, today=date(2026, 11, 19))

    assert (rate, source) == (50, RATE_READINGS)


def test_rate_less_than_14_days_uses_survey():
    readings = [
        reading(date(2026, 11, 1), 80000, 1),
        reading(date(2026, 11, 14), 81000, 2),
    ]

    rate, source = daily_rate(readings, monthly_km=913, today=date(2026, 11, 19))

    assert source == RATE_SURVEY
    assert rate == pytest.approx(913 * 12 / 365.25)


def test_rate_exactly_14_days_by_readings():
    readings = [
        reading(date(2026, 11, 1), 80000, 1),
        reading(date(2026, 11, 15), 81400, 2),
    ]

    assert daily_rate(readings, None, date(2026, 11, 19)) == (100, RATE_READINGS)


def test_rate_old_readings_use_survey():
    """Показания старше полугода не считаются."""
    readings = [
        reading(date(2025, 1, 1), 50000, 1),
        reading(date(2026, 11, 1), 80000, 2),
    ]

    assert daily_rate(readings, 1000, date(2026, 11, 19))[1] == RATE_SURVEY


def test_rate_without_survey_is_none():
    readings = [reading(date(2026, 11, 1), 80000, 1)]

    assert daily_rate(readings, None, date(2026, 11, 19)) == (None, None)


def test_rate_negative_uses_survey():
    """Пробег исправили вниз — по показаниям среднее не считаем."""
    readings = [
        reading(date(2026, 10, 1), 81000, 1),
        reading(date(2026, 10, 31), 80000, 2),
    ]

    assert daily_rate(readings, 1000, date(2026, 11, 19))[1] == RATE_SURVEY


def test_estimate():
    last = reading(date(2026, 11, 1), 80000)

    assert estimate(last, 50, date(2026, 11, 11)) == 80500
    assert estimate(last, None, date(2026, 11, 11)) is None
    assert estimate(None, 50, date(2026, 11, 11)) is None


def test_last_reading_falls_back_to_car(car):
    """Показаний нет — пробег машины на дату пробега."""
    found = last_reading(car)

    assert (found.date, found.mileage) == (car.mileage_date, car.mileage)


# --- Ввод пробега ---


def test_new_mileage_not_below_last_reading(session, tracked_car):
    value, error = validate_new_mileage("84000", tracked_car)

    assert value is None
    assert error == (
        f"Пробег не может быть меньше последнего показания: {format_km(84500)} "
        "на 01.11.2026"
    )
    assert validate_new_mileage("84500", tracked_car) == (84500, None)
    assert validate_new_mileage("abc", tracked_car)[1].startswith("Пробег — целое")


def test_new_mileage_not_below_top_record(session, tracked_car):
    """Не меньше пробега в записи журнала — та же ошибка, что в форме машины."""
    session.add(
        ServiceRecord(
            car=tracked_car,
            date=date(2026, 11, 5),
            mileage=86000,
            category="oil",
            title="Масло",
            amount=1,
        )
    )
    session.commit()

    value, error = validate_new_mileage("85000", tracked_car)

    assert value is None
    assert error == (
        f"В записи от 05.11.2026 пробег {format_km(86000)} — "
        "пробег машины не может быть меньше"
    )


# --- Вопрос на главной ---


def prompt_shown(html: str) -> bool:
    return "У вас сейчас примерно" in html


def test_estimate_on_home_marked_approximate(client, tracked_car, set_today):
    set_today(ADDED + timedelta(days=3))

    stats = client.get("/").text.split('class="odometer"', 1)[1].split("</div>", 1)[0]

    # 900 км в месяц ≈ 29,6 км в день; за 3 дня ≈ 89 км
    assert f"≈ {format_km(84589)}" in stats
    assert "Примерно" in stats


def test_no_prompt_before_week(client, tracked_car, set_today):
    set_today(ADDED + timedelta(days=6))

    assert not prompt_shown(client.get("/").text)


def test_prompt_after_week_yes_updates_mileage(client, session, tracked_car, set_today):
    """Через неделю — вопрос; «Да» сохраняет оценку, и вопрос пропадает."""
    today = ADDED + timedelta(days=7)
    set_today(today)

    html = client.get("/").text
    assert prompt_shown(html)
    assert f"У вас сейчас примерно {format_km(84707)}?" in html

    response = client.post(f"/cars/{tracked_car.id}/mileage/confirm")

    assert response.status_code == 200
    assert not prompt_shown(response.text)
    assert readings_of(session, tracked_car)[-1] == (today, 84707, "confirmed")
    assert (tracked_car.mileage, tracked_car.mileage_date) == (84707, today)


def test_prompt_no_without_survey(client, session, car, set_today):
    """Без анкеты и с одним показанием оценки нет — и вопроса нет."""
    set_today(car.mileage_date + timedelta(days=30))

    assert not prompt_shown(client.get("/").text)


def test_prompt_no_saves_entered(client, session, tracked_car, set_today):
    today = ADDED + timedelta(days=8)
    set_today(today)

    client.post(f"/cars/{tracked_car.id}/mileage", data={"mileage": "85100"})

    assert readings_of(session, tracked_car)[-1] == (today, 85100, "manual")
    assert tracked_car.mileage == 85100


def test_prompt_no_below_last_is_error(client, session, tracked_car, set_today):
    set_today(ADDED + timedelta(days=8))

    response = client.post(f"/cars/{tracked_car.id}/mileage", data={"mileage": "84000"})

    assert response.status_code == 422
    assert "Пробег не может быть меньше последнего показания" in response.text
    assert 'value="84000"' in response.text
    assert len(readings_of(session, tracked_car)) == 1


def test_prompt_no_below_record_is_error(client, session, tracked_car, set_today):
    set_today(ADDED + timedelta(days=8))
    session.add(
        ServiceRecord(
            car=tracked_car,
            date=date(2026, 11, 5),
            mileage=86000,
            category="oil",
            title="Масло",
            amount=1,
        )
    )
    session.commit()

    response = client.post(f"/cars/{tracked_car.id}/mileage", data={"mileage": "85000"})

    assert response.status_code == 422
    assert "пробег машины не может быть меньше" in response.text
    assert len(readings_of(session, tracked_car)) == 1


def test_prompt_later_hides_until_next_day(client, session, tracked_car, set_today):
    today = ADDED + timedelta(days=9)
    set_today(today)

    response = client.post(f"/cars/{tracked_car.id}/mileage/later")

    assert not prompt_shown(response.text)
    assert len(readings_of(session, tracked_car)) == 1
    set_today(today + timedelta(days=1))
    assert prompt_shown(client.get("/").text)


def test_plan_uses_rate_from_readings(client, session, tracked_car, set_today):
    """План переводит км в даты по среднему из показаний, а не по анкете."""
    set_mileage(tracked_car, 87500, date(2026, 12, 1), "manual")  # 100 км в день
    session.add(
        ServiceRecord(
            car=tracked_car,
            date=date(2026, 12, 1),
            mileage=87500,
            category="oil",
            title="Масло",
            amount=1,
            works=["engine_oil"],
        )
    )
    session.commit()
    set_today(date(2026, 12, 1))

    html = client.get("/maintenance").text

    # 15 000 км по 100 км в день — 150 дней
    assert "Планируйте ТО примерно 30.04.2027" in html
