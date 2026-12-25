"""План ТО: регламент машины, отметки работ в журнале, сроки и статусы."""

from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.main import app
from app.models import CarSurvey, MileageReading, ServiceRecord
from app.routers.pages import get_today
from app.services import catalog
from app.services.cars import format_km
from app.services.maintenance import (
    NO_DATA,
    OK,
    OVERDUE,
    SOON,
    _plan_work,
    add_months,
    build_plan,
    car_regulation,
    next_service,
    suggest_works,
)
from tests.conftest import make_test_car

TODAY = date(2026, 11, 19)

# Форма записи; машина из conftest: Lada Granta 2020, АКПП, 84 500 км
FORM = {
    "date": "2026-11-01",
    "mileage": "84000",
    "category": "oil",
    "title": "Замена масла и фильтра",
    "amount": "6500",
}


@pytest.fixture(autouse=True)
def sample_catalog(tmp_path, monkeypatch):
    """Справочник — выборка из git, а не полный файл с компьютера разработчика."""
    monkeypatch.setattr(catalog, "FULL_PATH", tmp_path / "нет.json")


@pytest.fixture
def today(client):
    """Страницы считают, что сегодня TODAY."""
    app.dependency_overrides[get_today] = lambda: TODAY
    return TODAY


def add_record(session, car, works=None, **fields) -> ServiceRecord:
    data = {
        "date": date(2026, 6, 1),
        "mileage": 80000,
        "category": "oil",
        "title": "Масло",
        "amount": 5000,
        "works": works,
        **fields,
    }
    record = ServiceRecord(car=car, **data)
    session.add(record)
    session.commit()
    return record


def plan_of(session, car, rate=None, today=TODAY) -> dict:
    session.refresh(car)
    return build_plan(car, list(car.records), rate, today)


def work_of(plan: dict, code: str) -> dict:
    return next(w for w in plan["works"] if w["code"] == code)


def codes(plan: dict) -> set[str]:
    return {w["code"] for w in plan["works"]}


def main_block(html: str) -> str:
    return html.split('<main class="workspace">', 1)[1].split("</main>", 1)[0]


# --- Регламент машины ---


def test_regulation_from_catalog(car):
    """Регламент модели из справочника; масло МКПП у машины с АКПП не показываем."""
    regulation = car_regulation(car)

    assert regulation["is_default"] is False
    assert {"engine_oil", "atf", "cabin_filter"} <= {
        w["code"] for w in regulation["works"]
    }
    assert "mtf" not in {w["code"] for w in regulation["works"]}


def test_manual_gearbox_has_mtf_not_atf(session, car):
    car.gearbox = "manual"
    session.commit()

    found = {w["code"] for w in car_regulation(car)["works"]}

    assert "mtf" in found
    assert "atf" not in found


def test_no_gearbox_keeps_both(session, car):
    """Старая машина без коробки — показываем масло и АКПП, и МКПП."""
    car.gearbox = None
    session.commit()

    found = {w["code"] for w in car_regulation(car)["works"]}

    assert {"atf", "mtf"} <= found


def test_unknown_model_gets_default_regulation(session, user):
    """Модели нет в справочнике — общий регламент, с фильтром по машине."""
    car = make_test_car(session, user, make="Москвич", model="412", generation=None)

    regulation = car_regulation(car)
    found = {w["code"] for w in regulation["works"]}

    assert regulation["is_default"] is True
    assert {"engine_oil", "atf", "timing_belt"} <= found
    assert "mtf" not in found
    assert "glow_plugs" not in found  # двигатель 1.6 — не дизель


def test_glow_plugs_only_for_diesel(session, user):
    car = make_test_car(
        session, user, make="Москвич", model="412", engine="1.5d (110 л.с.)"
    )

    assert "glow_plugs" in {w["code"] for w in car_regulation(car)["works"]}


# --- Когда делали и срок ---


def test_new_user_no_overdue(session, car):
    """Без журнала и анкеты — у всех работ «нет данных», ничего не просрочено."""
    plan = plan_of(session, car)

    assert {w["status"] for w in plan["works"]} == {NO_DATA}
    assert next_service(plan) is None
    assert plan["no_rate"] is True


def test_record_closes_only_marked_work(session, car):
    """Запись «Замена масла» с отметкой engine_oil не закрывает масло АКПП."""
    add_record(session, car, works=["engine_oil"], date=date(2026, 6, 1))

    plan = plan_of(session, car)
    oil = work_of(plan, "engine_oil")

    assert oil["last"].date == date(2026, 6, 1)
    assert oil["due_km"] == 95000
    assert oil["due_date_time"] == date(2027, 6, 1)
    assert oil["status"] == OK
    assert work_of(plan, "atf")["status"] == NO_DATA


def test_record_with_two_works(session, car):
    add_record(session, car, works=["engine_oil", "cabin_filter"])

    plan = plan_of(session, car)

    assert work_of(plan, "engine_oil")["last"] is not None
    assert work_of(plan, "cabin_filter")["last"] is not None
    assert work_of(plan, "air_filter")["status"] == NO_DATA


def test_latest_record_counts(session, car):
    add_record(session, car, works=["engine_oil"], date=date(2025, 6, 1), mileage=70000)
    add_record(session, car, works=["engine_oil"], date=date(2026, 6, 1), mileage=80000)

    assert work_of(plan_of(session, car), "engine_oil")["due_km"] == 95000


def test_record_without_works_ignored(session, car):
    """Старая запись без отметок в плане не учитывается — и есть подсказка."""
    add_record(session, car, works=None)

    plan = plan_of(session, car)

    assert work_of(plan, "engine_oil")["status"] == NO_DATA
    assert plan["untagged_records"] is True


def test_exactly_on_km_is_soon_not_overdue(session, car):
    """Ровно на сроке по пробегу — «скоро»; на километр больше — «просрочено»."""
    add_record(
        session, car, works=["engine_oil"], mileage=69500, date=date(2026, 10, 1)
    )

    assert work_of(plan_of(session, car), "engine_oil")["status"] == SOON
    car.mileage = 84501
    session.commit()
    assert work_of(plan_of(session, car), "engine_oil")["status"] == OVERDUE


def test_exactly_on_date_is_soon_not_overdue(session, car):
    """Ровно в день срока по времени — «скоро»; на следующий день — «просрочено»."""
    add_record(
        session, car, works=["engine_oil"], mileage=84000, date=date(2025, 11, 19)
    )

    oil = work_of(plan_of(session, car), "engine_oil")
    assert oil["due_date_time"] == TODAY
    assert oil["status"] == SOON
    later = work_of(
        plan_of(session, car, today=TODAY + timedelta(days=1)), "engine_oil"
    )
    assert later["status"] == OVERDUE


def test_threshold_1000_km_and_month(session, car):
    """Без анкеты «скоро» — за 1000 км; 1001 км и срок дальше месяца — «в норме»."""
    add_record(session, car, works=["engine_oil"], mileage=70501, date=TODAY)
    assert work_of(plan_of(session, car), "engine_oil")["status"] == OK  # 1001 км

    car.mileage = 84501
    session.commit()
    assert work_of(plan_of(session, car), "engine_oil")["status"] == SOON  # 1000 км


def test_threshold_from_survey(session, car):
    """Порог «скоро» — из анкеты: за 3000 км."""
    add_record(session, car, works=["engine_oil"], mileage=72000, date=TODAY)
    session.add(CarSurvey(car=car, reminder_km=3000, reminder_months=3))
    session.commit()

    assert work_of(plan_of(session, car), "engine_oil")["status"] == SOON  # 2500 км


def test_time_threshold_from_survey(session, car):
    """Срок по времени через 2 месяца: с порогом в 3 месяца — «скоро»."""
    add_record(
        session, car, works=["engine_oil"], mileage=84000, date=date(2026, 1, 19)
    )
    assert work_of(plan_of(session, car), "engine_oil")["status"] == OK

    session.add(CarSurvey(car=car, reminder_months=3))
    session.commit()
    assert work_of(plan_of(session, car), "engine_oil")["status"] == SOON


def test_no_survey_only_km(session, car):
    """Без среднего пробега дата по пробегу не считается, только километры."""
    add_record(session, car, works=["engine_oil"], mileage=80000, date=TODAY)

    oil = work_of(plan_of(session, car), "engine_oil")

    assert oil["date_by_km"] is None
    assert oil["km_left"] == 10500
    assert oil["due_date"] == oil["due_date_time"]


def test_km_to_date_by_rate(session, car):
    """С средним 100 км в день до срока 10 500 км — 105 дней от показания."""
    car.mileage_date = TODAY
    session.commit()
    add_record(session, car, works=["engine_oil"], mileage=80000, date=TODAY)

    oil = work_of(plan_of(session, car, rate=100), "engine_oil")

    assert oil["date_by_km"] == TODAY + timedelta(days=105)
    assert oil["due_date"] == oil["date_by_km"]  # раньше, чем через 12 месяцев


def test_estimated_date_in_past_is_not_overdue(session, car):
    """Расчётная дата по среднему уже прошла, но пробег не превышен — «скоро»."""
    car.mileage_date = TODAY - timedelta(days=100)
    session.commit()
    add_record(session, car, works=["engine_oil"], mileage=84000, date=TODAY)

    oil = work_of(plan_of(session, car, rate=1000), "engine_oil")

    assert oil["date_by_km"] < TODAY
    assert oil["status"] == SOON


def test_interval_only_km_or_only_months(car):
    """В регламенте может не быть одного из интервалов — берём тот, что есть."""
    record = ServiceRecord(
        date=date(2026, 1, 1), mileage=80000, category="oil", title="x", amount=0
    )
    record.works = ["x"]
    work_km = {"code": "x", "title": "X", "category": "oil", "interval_km": 10000}
    work_months = {"code": "x", "title": "X", "category": "oil", "interval_months": 6}

    by_km = _plan_work(work_km, car, [record], None, TODAY, 1000, 1)
    by_months = _plan_work(work_months, car, [record], None, TODAY, 1000, 1)

    assert (by_km["due_km"], by_km["due_date_time"], by_km["status"]) == (
        90000,
        None,
        OK,
    )
    assert (by_months["due_km"], by_months["due_date_time"], by_months["status"]) == (
        None,
        date(2026, 7, 1),
        OVERDUE,
    )


def test_add_months_end_of_month():
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert add_months(date(2026, 11, 19), 14) == date(2028, 1, 19)


def test_sorted_by_status(session, car):
    add_record(session, car, works=["engine_oil"], mileage=60000, date=date(2026, 6, 1))
    add_record(session, car, works=["cabin_filter"], mileage=84000, date=TODAY)

    statuses = [w["status"] for w in plan_of(session, car)["works"]]

    assert statuses[0] == OVERDUE
    assert statuses[1] == OK
    assert set(statuses[2:]) == {NO_DATA}


# --- Подсказка галочек по названию ---


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Замена масла и фильтра", ["engine_oil"]),
        ("Масло АКПП", ["atf"]),
        ("Замена масла в коробке-автомате", ["atf"]),
        ("Масло МКПП", ["mtf"]),
        ("Ремень ГРМ", ["timing_belt"]),
        ("Комплект ГРМ с роликами", ["timing_belt_kit"]),
        (
            "ТО: масло, воздушный и салонный фильтры",
            ["engine_oil", "air_filter", "cabin_filter"],
        ),
        ("Свечи зажигания", ["spark_plugs"]),
        ("Свечи накала", ["glow_plugs"]),
        ("Передние тормозные колодки", ["brake_pads"]),
        ("Замена тормозной жидкости", ["brake_fluid"]),
        ("Антифриз", ["coolant"]),
        ("Замена дворников", []),
    ],
)
def test_suggest_works(title, expected):
    all_codes = [w["code"] for w in catalog.default_regulation()]

    assert suggest_works(title, all_codes) == [c for c in all_codes if c in expected]


def test_suggest_only_regulation_codes():
    """Подсказываем только работы регламента машины."""
    assert suggest_works("Масло АКПП", ["engine_oil", "mtf"]) == []


# --- Страницы ---


def test_plan_page_new_user(client, car, today):
    """Новый пользователь без журнала и анкеты: «нет данных», без «просрочено»."""
    html = main_block(client.get("/maintenance").text)

    assert "Просрочено" not in html
    assert "Нет данных, рекомендуем проверить" in html
    assert 'class="dial"' not in html
    assert "Регламент ориентировочный, сверяйтесь с сервисной книжкой" in html
    assert "Заполнить анкету" in html
    assert "Замена масла и масляного фильтра" in html
    assert "Пример" not in html


def test_oil_recalculated_after_record(client, session, car, today):
    """После записи «замена масла» с отмеченной работой срок масла пересчитан."""
    response = client.post(
        f"/cars/{car.id}/records/new", data={**FORM, "works": ["engine_oil"]}
    )
    assert response.status_code == 200  # после перехода на журнал
    [record] = session.scalars(select(ServiceRecord)).all()
    assert record.works == ["engine_oil"]

    html = main_block(client.get("/maintenance").text)

    assert f"Делали 01.11.2026 на {format_km(84000)}" in html
    assert f"Срок на {format_km(99000)}" in html
    assert html.count(format_km(14500)) == 1
    assert 'class="dial"' in html
    assert f"Пройдено {format_km(500)} из {format_km(15000)}" in html
    home = client.get("/").text
    banner = home.split('class="service-banner"', 1)[1].split("</section>", 1)[0]
    assert "Замена масла и масляного фильтра" in banner
    assert f"Через {format_km(14500)}" in banner
    assert f"На {format_km(99000)}" in banner
    assert home.count(format_km(14500)) == 1


def test_unknown_work_code_rejected(client, session, car):
    response = client.post(
        f"/cars/{car.id}/records/new", data={**FORM, "works": ["oil_change"]}
    )

    assert response.status_code == 422
    assert "Выберите работы из списка" in response.text
    assert session.scalars(select(ServiceRecord)).all() == []


def test_form_shows_work_checkboxes(client, car):
    html = client.get(f"/cars/{car.id}/records/new").text

    assert "Что сделано по регламенту" in html
    assert 'name="works" value="engine_oil"' in html
    assert 'name="works" value="mtf"' not in html  # у машины АКПП


def test_works_suggestion_endpoint(client, car):
    """HTMX: пока галочки не трогали — отмечаем по названию; потом — как отметил."""
    url = f"/cars/{car.id}/records/works"

    html = client.get(url, params={"title": "Замена масла АКПП"}).text
    assert 'value="atf" checked' in html
    assert 'value="engine_oil" checked' not in html

    html = client.get(
        url,
        params={
            "title": "Замена масла АКПП",
            "works": ["coolant"],
            "works_touched": "1",
        },
    ).text
    assert 'value="coolant" checked' in html
    assert 'value="atf" checked' not in html


def test_edit_keeps_works(client, session, car):
    record = add_record(session, car, works=["engine_oil", "cabin_filter"])

    html = client.get(f"/records/{record.id}/edit").text

    assert 'value="engine_oil" checked' in html
    assert 'value="cabin_filter" checked' in html
    assert 'id="works-touched" name="works_touched" value="1"' in html


def test_time_overdue_has_priority_over_remaining_mileage(client, session, car, today):
    """Запас пробега не должен скрывать истёкший календарный срок."""
    add_record(
        session, car, works=["engine_oil"], date=date(2025, 10, 1), mileage=84000
    )
    html = main_block(client.get("/maintenance").text)
    panel = html.split('class="instrument"', 1)[1].split("</section>", 1)[0]
    assert "Срок по времени истёк" in panel
    assert "до 01.10.2026" in panel and format_km(99000) in panel
    assert 'class="dial"' not in panel
    assert "Осталось по пробегу" not in panel


def test_mark_done_opens_prefilled_form(client, session, car, today):
    """«Отметить выполненным» — форма с этой работой, сегодняшней датой и пробегом."""
    html = main_block(client.get("/maintenance").text)
    urls = [part.split('"', 1)[0] for part in html.split('href="')[1:]]
    oil = [u.replace("&amp;", "&") for u in urls if "works=engine_oil" in u]
    assert len(oil) == 2 and "Сделано сегодня" in html
    past, mark = oil
    assert "Внести прошлую работу" in html
    assert "date=" not in past and "mileage=" not in past
    past_form = client.get(past)
    assert past_form.context["values"]["date"] == ""
    assert past_form.context["values"]["mileage"] == ""
    assert 'value="engine_oil" checked' in past_form.text
    query = parse_qs(urlparse(mark).query)

    assert query["date"] == [TODAY.isoformat()]
    assert query["mileage"] == ["84500"]
    form = client.get(mark).text
    assert 'value="engine_oil" checked' in form
    assert f'value="{TODAY.isoformat()}"' in form
    assert 'value="84500"' in form


def test_survey_last_service_hint(client, session, car, today):
    """Последнее ТО из анкеты работы не закрывает, но есть подсказка и кнопка."""
    session.add(
        CarSurvey(
            car=car, last_service_date=date(2026, 5, 10), last_service_mileage=80000
        )
    )
    session.commit()

    html = main_block(client.get("/maintenance").text)

    assert "Просрочено" not in html
    assert f"По анкете последнее ТО было 10.05.2026 на {format_km(80000)}" in html
    url = html.split("По анкете", 1)[1].split('href="', 1)[1].split('"', 1)[0]
    form = client.get(url.replace("&amp;", "&")).text
    assert 'value="2026-05-10"' in form
    assert 'value="80000"' in form
    assert 'value="ТО"' in form


def test_survey_hint_hidden_when_works_marked(client, session, car, today):
    session.add(CarSurvey(car=car, last_service_date=date(2026, 5, 10)))
    session.commit()
    add_record(session, car, works=["engine_oil"])

    assert "По анкете последнее ТО" not in client.get("/maintenance").text


def test_untagged_records_hint(client, session, car, today):
    add_record(session, car, works=None)

    html = main_block(client.get("/maintenance").text)

    assert "Отметьте в записях журнала, какие работы сделаны" in html


def test_default_regulation_note(client, session, user, make_client):
    other = make_client(user)
    make_test_car(session, user, make="Москвич", model="412")

    html = other.get("/maintenance").text

    assert "Модели нет в справочнике — показан общий регламент" in html


def test_sidebar_shows_next_work(client, session, car, today):
    """«На контроле» — ближайшая работа из плана."""
    add_record(session, car, works=["engine_oil"], mileage=60000)

    html = client.get("/history").text
    watch = html.split("На контроле", 1)[1].split("</section>", 1)[0]

    assert "Замена масла и масляного фильтра" in watch
    assert "Просрочено" in watch


def test_plan_without_car(client):
    html = client.get("/maintenance").text

    assert "Добавьте машину" in html


def test_readings_not_required(session, car):
    """Без сохранённых показаний план берёт пробег машины на дату пробега."""
    assert session.scalars(select(MileageReading)).all() == []
    add_record(session, car, works=["engine_oil"], mileage=84000, date=TODAY)

    oil = work_of(plan_of(session, car, rate=100), "engine_oil")

    assert oil["date_by_km"] is not None
