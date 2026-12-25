"""Подготовка к поездке, граничные сроки и независимость двух списков."""

import json
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.main import app
from app.models import MileageReading, ServiceRecord, Trip
from app.routers.pages import get_today
from app.services import llm
from app.services.cars import format_km
from app.services.trips import CHECKS, calculate_budget, trip_plan
from tests.conftest import make_test_car

TODAY = date(2026, 11, 19)
START = date(2026, 12, 1)
END = date(2026, 12, 10)
FORM = {
    "start_date": START.isoformat(),
    "return_date": END.isoformat(),
    "distance_km": "2500",
    "mileage": "84500",
}


@pytest.fixture
def base(client, car):
    app.dependency_overrides[get_today] = lambda: TODAY
    return f"/cars/{car.id}/trips"


def create(client, base, **changes):
    response = client.post(
        f"{base}/new", data={**FORM, **changes}, follow_redirects=False
    )
    assert response.status_code == 303, response.text
    return response.headers["location"]


@pytest.mark.parametrize(
    "km, day, group",
    [
        (84499, END, "overdue"),
        (86000, date(2026, 11, 18), "overdue"),
        (84500, END, "before"),
        (87000, START, "before"),
        (None, TODAY, "before"),
        (84501, None, "during"),
        (87000, None, "during"),
        (87001, END, "during"),
        (None, date(2026, 12, 2), "during"),
        (87001, date(2026, 12, 11), None),
        (None, None, None),
    ],
)
def test_first_deadline_wins(km, day, group):
    trip = Trip(start_date=START, return_date=END, distance_km=2500)
    work = {"due_km": km, "due_date_time": day, "date_by_km": TODAY}
    result = trip_plan({"works": [work]}, trip, 84500, TODAY)
    assert result["end_km"] == 87000
    assert [key for key, items in result["groups"].items() if items] == (
        [group] if group else []
    )
    assert result["has_due"] == bool(group)
    assert bool(result["unknown"]) == (km is None and day is None)


def test_no_return_date_checks_only_distance_in_transit():
    trip = Trip(start_date=START, distance_km=2500)
    works = [
        {"due_km": None, "due_date_time": START},
        {"due_km": 88000, "due_date_time": END},
        {"due_km": 87000, "due_date_time": END},
    ]
    groups = trip_plan({"works": works}, trip, 84500, TODAY)["groups"]
    assert groups == {"overdue": [], "before": works[:1], "during": works[2:]}


@pytest.mark.parametrize(
    "key, value",
    [
        ("start_date", ""),
        ("start_date", "2026-02-29"),
        ("return_date", "2026-11-30"),
        ("return_date", "ошибка"),
        ("distance_km", ""),
        ("distance_km", "0"),
        ("distance_km", "-1"),
        ("distance_km", "2.5"),
        ("mileage", ""),
        ("mileage", "-1"),
        ("mileage", "12.5"),
        ("mileage", "84499"),
    ],
)
def test_invalid_form_does_not_change_car(client, session, car, base, key, value):
    data = {**FORM, "mileage": "85000", key: value}
    response = client.post(f"{base}/new", data=data)
    assert response.status_code == 422
    assert key in response.context["errors"]
    assert f'id="{key}-error"' in response.text
    assert session.scalar(select(Trip)) is None
    assert session.scalar(select(MileageReading)) is None
    session.refresh(car)
    assert car.mileage == 84500


def test_new_trip_from_both_pages_no_history(client, session, car, base):
    for page in ["/", "/maintenance"]:
        assert f'href="{base}/new"' in client.get(page).text
    form = client.get(f"{base}/new")
    assert 'value="84500"' in form.text and "обратный путь" in form.text
    url = create(client, base, return_date="", mileage="85000")
    page = client.get(url)
    assert page.status_code == 200
    assert format_km(87500) in page.text
    assert "Календарные сроки в пути не проверены" in page.text
    assert "Недостаточно данных" in page.text and 'href="/history"' in page.text
    assert 'href="#trip-unknown"' in page.text
    assert "Осталось проверить <b>7</b>" in page.text
    assert 'href="#trip-during"' not in page.text
    assert "ТО до конца поездки не требуется" not in page.text
    assert page.text.count('name="checked"') == len(CHECKS) == 7
    session.refresh(car)
    assert car.mileage == 85000 and car.mileage_date == TODAY
    assert [r.mileage for r in car.readings] == [85000]
    assert car.trips[0].return_date is None
    assert car.trips[0].mileage == 85000


def test_zero_mileage_same_day(client, session, car, base):
    car.mileage = 0
    session.commit()
    url = create(
        client, base, mileage="0", distance_km="1", return_date=START.isoformat()
    )
    assert client.get(url).context["end_km"] == 1


def test_edit_and_history_recalculate(client, session, car, base):
    old = ServiceRecord(
        car=car,
        date=date(2026, 9, 1),
        mileage=72000,
        category="oil",
        title="Замена масла",
        works=["engine_oil"],
    )
    session.add(old)
    session.commit()
    url = create(client, base, distance_km="2499")
    first = client.get(url)
    assert "ТО до конца поездки не требуется" in first.text
    assert "Проверки перед выездом" in first.text
    assert 'value="2499"' in client.get(url + "/edit").text
    bad = client.post(url + "/edit", data={**FORM, "distance_km": "0"})
    assert bad.status_code == 422
    assert client.get(url).context["end_km"] == 86999
    page = client.post(url + "/edit", data=FORM)
    assert page.status_code == 200
    assert [w["code"] for w in page.context["groups"]["during"]] == ["engine_oil"]
    assert 'href="#trip-during">ТО в пути <b>1</b>' in page.text
    assert format_km(87000) in page.text and "01.09.2027" in page.text
    assert "Внести в журнал" in page.text and "works=engine_oil" in page.text
    response = client.post(
        f"/cars/{car.id}/records/new",
        data={
            "title": "Замена масла",
            "date": "2026-11-18",
            "mileage": "84400",
            "category": "oil",
            "works": "engine_oil",
            "works_touched": "1",
            "amount": "1000",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert not client.get(url).context["has_due"]


def test_two_independent_lists_limit_and_delete(client, session, car, base):
    first = create(client, base)
    second = create(
        client, base, start_date="2027-01-03", return_date="", mileage="85000"
    )
    assert first != second
    assert client.get(first).context["end_km"] == 87500
    assert "Расчёт обновлён" in client.get(first).text
    assert "Уже сохранены две" in client.get(base + "/new").text
    third = client.post(base + "/new", data={**FORM, "mileage": "90000"})
    assert third.status_code == 422
    session.refresh(car)
    assert car.mileage == 85000 and len(car.trips) == 2

    response = client.post(
        first + "/checks",
        data={"checked": ["tires", "lights"]},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200 and "<html" not in response.text
    assert "Проверено 2 из 7" in response.text
    assert 'hx-swap-oob="true"' in response.text
    assert "Осталось проверить <b>5</b>" in response.text
    assert (
        client.post(first + "/checks", data={"checked": "unknown"}).status_code == 422
    )
    assert 'value="tires" checked' in client.get(first).text
    assert "Проверено 0 из 7" in client.get(second).text
    for page in ["/", "/maintenance"]:
        html = client.get(page).text
        assert first in html and second in html and f'href="{base}/new"' not in html
        assert "Проверено 2 из 7" in html
    edited = client.post(
        first + "/edit", data={**FORM, "mileage": "85000", "distance_km": "20"}
    )
    assert "Проверено 2 из 7" in edited.text
    assert edited.context["end_km"] == 85020
    assert "Проверено 0 из 7" in client.post(first + "/checks").text
    assert session.scalar(select(ServiceRecord)) is None
    assert client.post(first + "/delete", follow_redirects=False).status_code == 303
    assert client.get(first).status_code == 404
    assert client.get(second).status_code == 200
    assert create(client, base, mileage="85000") != first
    client.post(f"/cars/{car.id}/delete")
    session.expire_all()
    assert session.scalar(select(Trip)) is None


def test_cannot_use_another_cars_trip_id(client, session, base, make_user, make_client):
    url = create(client, base)
    other = make_user("other_driver")
    another = make_test_car(session, other)
    outsider = make_client(other)
    forged = f"/cars/{another.id}/trips/{url.split('/')[-1]}"
    assert outsider.get(forged).status_code == 404
    assert outsider.get(forged + "/edit").status_code == 404
    for action in (
        "/edit",
        "/advice",
        "/checks",
        "/checks/add",
        "/checks/remove",
        "/complete",
        "/delete",
    ):
        assert outsider.post(forged + action, data=FORM).status_code == 404
    assert client.get(url).status_code == 200


@pytest.mark.parametrize("slot", [1, 3])
def test_trip_slot_constraint(session, car, slot):
    fields = {
        "car_id": car.id,
        "start_date": START,
        "distance_km": 100,
        "mileage": 84500,
    }
    session.add(Trip(**fields, slot=1))
    session.commit()
    session.add(Trip(**fields, slot=slot))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_custom_checks_are_independent(client, base, car, session):
    first = create(client, base)
    second = create(client, base)
    add = first + "/checks/add"
    page = client.post(add, data={"title": "  Взять   <насос> "})
    assert "Взять &lt;насос&gt;" in page.text and "Проверено 0 из 8" in page.text
    assert "Осталось проверить <b>8</b>" in page.text
    key = next(iter(car.trips[0].custom_checks))
    for title in ["", "  ", "ф" * 121, "взять <НАСОС>", "Тормоза"]:
        assert client.post(add, data={"title": title}).status_code == 422
    assert client.post(second + "/checks", data={"checked": key}).status_code == 422
    assert "Взять &lt;насос&gt;" not in client.get(second).text
    page = client.post(
        first + "/checks",
        data={"checked": [key, "tires"]},
        headers={"HX-Request": "true"},
    )
    assert "Осталось проверить <b>6</b>" in page.text
    assert "Проверено 2 из 8" in client.get("/").text
    assert "Проверено 2 из 8" in client.post(first + "/edit", data=FORM).text
    assert (
        client.post(first + "/checks/remove", data={"key": "tires"}).status_code == 404
    )
    page = client.post(first + "/checks/remove", data={"key": key})
    assert "Проверено 1 из 7" in page.text and "Взять &lt;насос&gt;" not in page.text
    session.refresh(car)
    assert car.trips[0].checks == ["tires"]
    assert session.scalar(select(ServiceRecord)) is None


FINISH = {
    "completed_on": TODAY.isoformat(),
    "start_km": "84510",
    "end_km": "87020",
    "expenses": "2350,50",
}


def test_completion_saves_history_and_releases_slot(client, base, session, car):
    url = create(client, base, start_date="2026-11-16", return_date="")
    other = create(client, base)
    assert "Завершить поездку" in client.get(url).text
    assert 'id="finish"' not in client.get(other).text
    assert client.post(other + "/complete", data=FINISH).status_code == 422
    client.post(url + "/checks/add", data={"title": "Взять трос"})
    client.post(url + "/checks", data={"checked": "tires"})
    done = client.post(url + "/complete", data=FINISH)
    assert "Итоги поездки" in done.text and "Взять трос" in done.text
    assert "проверено 1 из 8" in done.text and "Изменить поездку" not in done.text
    assert format_km(2510) in done.text and "На 10 км больше" in done.text
    assert "2 350,50 ₽" in done.text
    session.refresh(car)
    assert car.mileage == 84500 and len(car.active_trips) == 1
    assert car.trips[0].expenses == Decimal("2350.50")
    assert session.scalar(select(ServiceRecord)) is None
    for path in ["/", "/maintenance"]:
        html = client.get(path).text
        assert "История поездок (1)" in html and f'href="{url}"' in html
    create(client, base)
    for action in [
        "/edit",
        "/advice",
        "/checks",
        "/checks/add",
        "/checks/remove",
        "/complete",
    ]:
        response = client.post(url + action, data={**FINISH, "update_car": "1"})
        assert response.status_code == 409
    assert client.get(url + "/edit").status_code == 409
    session.refresh(car)
    assert len(car.active_trips) == 2 and car.mileage == 84500
    assert client.post(url + "/delete", follow_redirects=False).status_code == 303
    assert "История поездок" not in client.get("/").text


@pytest.mark.parametrize(
    "changes",
    [
        {"start_km": "-1"},
        {"end_km": ""},
        {"end_km": "84500"},
        {"expenses": "-10"},
        {"expenses": "1.005"},
        {"expenses": "100000001"},
        {"completed_on": "2026-11-15"},
        {"completed_on": "2026-11-20"},
        {"completed_on": "2026-11-18", "update_car": "1"},
        {"start_km": "80000", "end_km": "84499", "update_car": "1"},
    ],
)
def test_failed_completion_is_atomic(client, base, car, session, changes):
    url = create(client, base, start_date="2026-11-16")
    response = client.post(url + "/complete", data={**FINISH, **changes})
    assert response.status_code == 422 and response.context["finish_errors"]
    session.refresh(car)
    assert car.mileage == 84500 and car.active_trips[0].completed_on is None


def test_completion_confirms_only_entered_odometer(client, base, car, session):
    url = create(client, base, start_date="2026-11-16")
    other = create(client, base)
    page = client.post(
        url + "/complete", data={**FINISH, "update_car": "1", "expenses": ""}
    )
    assert "Не указаны" in page.text
    session.refresh(car)
    assert car.mileage == car.readings[-1].mileage == 87020
    assert client.get(other).context["end_km"] == 89520
    assert client.get(url).context["actual_km"] == 2510


def test_budget_preview_edit_and_clear(client, base, car, session):
    values = {
        "fuel_rate": "8,5",
        "fuel_price": "60.10",
        "tolls": "1500",
        "lodging": "2000",
        "reserve": "500",
    }
    preview = client.post(base + "/budget", data={**FORM, **values})
    assert preview.status_code == 200 and "212,50 л" in preview.text
    assert "16 771,25 ₽" in preview.text
    assert session.scalar(select(Trip)) is None
    assert "Укажите расстояние" in client.post(base + "/budget", data=values).text
    url = create(client, base, **values)
    assert "16 771,25 ₽" in client.get(url).text
    assert 'name="fuel_rate" value="8.5"' in client.get(url + "/edit").text
    other = create(client, base)
    assert client.get(other).context["budget"] is None
    revised = client.post(url + "/edit", data={**FORM, **values, "distance_km": "1000"})
    assert revised.context["budget"]["total"] == Decimal("9108.50")
    assert client.post(url + "/edit", data=FORM).context["budget"] is None
    session.refresh(car)
    assert car.mileage == 84500


def test_fuel_rounds_total_once():
    budget = calculate_budget(1, {"fuel_rate": "6.5", "fuel_price": "61"})
    assert budget["liters"] == Decimal("0.065")
    assert budget["total"] == Decimal("3.97")


@pytest.mark.parametrize(
    "changes, key",
    [
        ({"fuel_rate": "8"}, "fuel_price"),
        ({"fuel_price": "50"}, "fuel_rate"),
        ({"fuel_price": "0", "fuel_rate": "7"}, "fuel_price"),
        ({"tolls": "-1"}, "tolls"),
        ({"reserve": "NaN"}, "reserve"),
        ({"lodging": "100000000.01"}, "lodging"),
        ({"lodging": "10.005"}, "lodging"),
    ],
)
def test_budget_validation_preserves_saved_data(client, base, changes, key):
    url = create(client, base, reserve="500")
    page = client.post(url + "/edit", data={**FORM, **changes, "mileage": "85000"})
    assert page.status_code == 422 and key in page.context["errors"]
    assert "trip-budget" in page.text and f'id="{key}-error"' in page.text
    saved = client.get(url)
    assert saved.context["budget"]["total"] == 500
    assert saved.context["end_km"] == 87000


@pytest.mark.parametrize(
    "expenses, label",
    [
        ("2350,50", "Потратили на 350,50 ₽ больше плана"),
        ("2000", "Расходы совпали с планом"),
        ("0", "Сэкономили 2 000 ₽"),
        ("", "Не указаны"),
    ],
)
def test_trip_compares_budget_with_expenses(client, base, expenses, label):
    url = create(client, base, start_date="2026-11-16", lodging="2000")
    page = client.post(url + "/complete", data={**FINISH, "expenses": expenses})
    assert "Плановый бюджет" in page.text and label in page.text
    assert label in client.get(url).text
    assert "Советы Колёсыча" not in page.text


def test_reminders_follow_both_trips_and_dates(client, base):
    first = create(client, base, start_date="2026-11-26")
    second = create(client, base, start_date="2026-11-20")
    client.post(second + "/checks", data={"checked": "tires"})
    client.post(first + "/checks", data={"checked": list(CHECKS)})
    for path in ["/", "/maintenance"]:
        html = client.get(path).text
        assert (
            "Выезд завтра, 20.11.2026" in html and "Осталось проверить 6 из 7" in html
        )
        assert (
            "Выезд через неделю, 26.11.2026" in html and "Все пункты отмечены" in html
        )
        assert f'href="{first}">Сверить пробег' in html
        assert f'href="{second}">Сверить пробег' in html
    app.dependency_overrides[get_today] = lambda: date(2026, 11, 20)
    assert "Сверить пробег и план ТО" not in client.get("/").text
    app.dependency_overrides[get_today] = lambda: date(2026, 11, 25)
    assert "Выезд завтра, 26.11.2026" in client.get("/maintenance").text


def test_trip_advice_only_on_request_and_only_selected_facts(
    client, base, car, session, monkeypatch
):
    calls = []

    def send(url, key, model, prompt, payload):
        calls.append(payload)
        return json.dumps(
            {"text": "Сверьте <масло>.", "sources": ["trip", "plan", "history", "plan"]}
        )

    monkeypatch.setattr(llm, "_send", send)
    car.vin = "XTA00000000000000"
    session.add(
        ServiceRecord(
            car=car,
            date=date(2026, 9, 1),
            mileage=72000,
            category="oil",
            title="Личная запись",
            works=["engine_oil"],
        )
    )
    session.commit()
    url = create(client, base, tolls="51987")
    create(client, base, distance_km="12345")
    client.post(url + "/checks/add", data={"title": "Личный пункт"})
    client.post(url + "/checks", data={"checked": "tires"})
    assert "Что проверить перед выездом?" in client.get(url).text
    assert calls == []
    page = client.post(url + "/advice", headers={"HX-Request": "true"})
    assert page.status_code == 200 and "Сверьте &lt;масло&gt;." in page.text
    assert len(page.context["advice_links"]) == 3
    assert 'hx-swap-oob="true"' not in page.text
    assert len(calls) == 1
    data = json.loads(calls[0])
    assert "Granta" in data["car"]["model"] and data["car"]["age_years"] == 6
    assert data["trip"]["end_km"] == 87000 and "В пути" in data["plan"]["due"][0]
    assert "72000" in data["history"][0]
    assert CHECKS["tires"] not in data["trip"]["unchecked"]
    assert CHECKS["brakes"] in data["trip"]["unchecked"]
    for private in [car.vin, "Личный пункт", "Личная запись", "51987", "12345"]:
        assert private not in calls[0]


def test_trip_advice_unavailable_or_invalid_sources(client, base, monkeypatch):
    url = create(client, base)
    monkeypatch.setattr(
        llm, "_send", lambda *args: '{"text":"Совет","sources":["https://example.org"]}'
    )
    page = client.post(url + "/advice")
    assert "Не удалось проверить источники" in page.text
    assert "https://example.org" not in page.text
    monkeypatch.delenv("CLOUDRU_API_KEY")
    page = client.get(url)
    assert "Колёсыч не настроен" in page.text and "/advice" not in page.text
    assert "Колёсыч не настроен" in client.post(url + "/advice").text
