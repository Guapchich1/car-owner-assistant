"""Подтверждение импорта на вымышленных документах."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Car, CarPhoto, ServiceRecord
from app.services import work_orders
from app.services.catalog import default_regulation
from app.services.maintenance import matching_order_works
from app.services.records import spent_total
from app.services.vehicle_reports import parse_vehicle_report
from tests.conftest import make_test_car

FIXTURES = Path(__file__).with_name("fixtures")
WORK_ORDER_VIN = "JHMABC00000000001"
WORK_ORDER_LINES = [
    "Диагностика электронных блоков управления — 800 ₽",
    "Свечи зажигания с/у — 830,25 ₽",
    "Масло в АКПП проверка, корректировка — 500 ₽",
]
WORK_ORDER_TITLES = [line.rsplit(" — ", 1)[0] for line in WORK_ORDER_LINES]


def test_tesseract_discovery(monkeypatch, tmp_path):
    executable = tmp_path / "tesseract.exe"
    executable.touch()
    monkeypatch.setattr(work_orders, "LOCAL_TESSERACT", executable)
    monkeypatch.delenv("TESSERACT_CMD", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert work_orders._tesseract_command() == str(executable)

    monkeypatch.setenv("TESSERACT_CMD", "custom-tesseract")
    assert work_orders._tesseract_command() == "custom-tesseract"


@pytest.mark.parametrize(
    ("title", "category"),
    [
        ("Диагностика электронных блоков управления", "diagnostic"),
        ("Свечи зажигания с/у", "other"),
        ("Масло в АКПП проверка, корректировка", "oil"),
        ("Замена масла и масляного фильтра", "oil"),
        ("Замена воздушного фильтра", "filters"),
        ("Замена тормозных колодок", "brakes"),
        ("Шиномонтаж", "tires"),
    ],
)
def test_suggest_category_for_work_order_item(title, category):
    assert work_orders.suggest_work_category(title) == category


def test_order_matches_replacement_alias_without_marking_an_inspection(car):
    assert matching_order_works(car, ["Замена ATF"]) == ["atf"]
    assert matching_order_works(car, ["Проверка уровня масла в АКПП"]) == []


def upload(client, url, filename, content_type):
    path = FIXTURES / filename
    return client.post(
        url, files={"document": (path.name, path.read_bytes(), content_type)}
    )


def report_form(preview, **updates):
    review = preview.context["report_review"]
    return {
        **preview.context["values"],
        "by": "pdf",
        "gearbox": "automatic",
        "document_draft": review["token"],
        "mileage_date": review["mileage_date"],
        **updates,
    }


@pytest.mark.parametrize("selected", [[], ["1"], ["0", "1"]])
def test_report_saves_only_selected_events(client, session, user, selected):
    assert "Загрузить PDF-отчёт" in client.get("/cars/new").text
    preview = upload(
        client, "/cars/new/report", "vehicle_report.pdf", "application/pdf"
    )
    assert preview.status_code == 200
    assert "11.09.2025" in preview.text
    assert preview.text.count("22.03.2019") == 2
    values = preview.context["values"]
    assert (values["vin"], values["brand"], values["model"], values["year"]) == (
        "WVWZZZ00000000001",
        "Volkswagen",
        "Polo",
        "2012",
    )
    assert values["engine"] == "1.6 (105 л.с.)"
    assert session.scalars(select(Car)).first() is None
    assert session.scalars(select(ServiceRecord)).first() is None

    data = report_form(preview, selected_events=selected)
    if not selected:
        data.update(mileage_date="2025-12-01", mileage="155000")
    response = client.post("/cars/new", data=data, follow_redirects=False)
    assert response.status_code == 303
    car = session.scalar(select(Car).where(Car.owner_id == user.id))
    expected_titles = ["Регламентное ТО", "Установка доп. оборудования"]
    assert [r.title for r in car.records] == [expected_titles[int(i)] for i in selected]
    assert all(r.date == date(2019, 3, 22) and r.mileage == 94_041 for r in car.records)
    assert all(r.amount is None and not r.works for r in car.records)
    assert spent_total(car.records) == 0
    assert (car.readings[0].date, car.readings[0].mileage) == (
        date(2025, 9, 11),
        151_600,
    )
    assert (car.mileage_date.isoformat(), car.mileage) == (
        data["mileage_date"],
        int(data["mileage"]),
    )
    assert client.get("/history").status_code == 200
    assert client.get("/").status_code == 200
    assert all(
        work["last"] is None
        for work in client.get("/maintenance").context["plan"]["works"]
    )


def test_report_rejects_bad_reading_without_partial_save(client, session):
    preview = upload(
        client, "/cars/new/report", "vehicle_report.pdf", "application/pdf"
    )
    data = report_form(
        preview, mileage_date="2025-12-01", mileage="110000", selected_events=["0"]
    )
    response = client.post("/cars/new", data=data)
    assert response.status_code == 422
    assert "не может быть меньше показания из отчёта" in response.text
    assert response.context["report_review"]["selected"] == ["0"]
    assert session.scalar(select(Car)) is None
    assert session.scalar(select(ServiceRecord)) is None


def test_report_saves_photos_only_after_confirmation(client, session):
    preview = upload(
        client, "/cars/new/report", "vehicle_report_photos.pdf", "application/pdf"
    )
    assert preview.status_code == 200
    assert "Фото из PDF — 2" in preview.text
    assert session.scalar(select(CarPhoto)) is None

    data = report_form(preview)
    invalid = client.post("/cars/new", data={**data, "year": ""})
    assert invalid.status_code == 422
    assert "Фото из PDF — 2" in invalid.text
    assert session.scalar(select(CarPhoto)) is None

    saved = client.post("/cars/new", data=data, follow_redirects=False)
    assert saved.status_code == 303
    car = session.scalars(select(Car)).one()
    photos = session.scalars(select(CarPhoto).order_by(CarPhoto.id)).all()
    assert len(photos) == 2
    assert {photo.car_id for photo in photos} == {car.id}
    assert f"/cars/{car.id}/photos/{photos[0].id}" in client.get("/").text


def test_report_uses_last_service_mileage_without_an_inspection(client, session):
    preview = upload(
        client, "/cars/new/report", "vehicle_report_history.pdf", "application/pdf"
    )
    assert preview.status_code == 200
    assert "Из истории обслуживания 04.06.2021" in preview.text
    values = preview.context["values"]
    assert (values["year"], values["mileage"], values["engine"]) == (
        "2016",
        "86658",
        "1.6 (105 л.с.)",
    )
    data = report_form(preview, selected_events=["0", "1"])
    assert (
        client.post("/cars/new", data=data, follow_redirects=False).status_code == 303
    )
    car = session.scalars(select(Car)).one()
    assert (car.mileage, car.mileage_date) == (86_658, date(2021, 6, 4))
    assert [r.mileage for r in car.records] == [71_370, 86_658]


def test_report_without_a_reading_date_does_not_invent_a_date():
    report = parse_vehicle_report(
        "Volkswagen Polo, 2016\nVIN: WVWABC12345678901\nПробег: 86 658 км"
    )
    assert report["values"]["mileage"] == "86658"
    assert report["reading"]["date"] == ""


def test_report_rejects_a_modified_draft(client, session):
    preview = upload(
        client, "/cars/new/report", "vehicle_report.pdf", "application/pdf"
    )
    data = report_form(
        preview, document_draft="x" + preview.context["report_review"]["token"]
    )
    response = client.post("/cars/new", data=data)
    assert response.status_code == 422
    assert "Загрузите документ заново" in response.text
    assert session.scalar(select(Car)) is None


def test_work_order_one_visit_with_only_confirmed_works(client, session, user):
    car = make_test_car(session, user, vin=WORK_ORDER_VIN, mileage=160_000)
    assert "Загрузить заказ-наряд" in client.get("/history").text
    preview = upload(
        client, f"/cars/{car.id}/records/order", "work_order.png", "image/png"
    )
    assert preview.status_code == 200, preview.context.get("error")
    assert not preview.context["order_vin_mismatch"]
    values = preview.context["values"]
    assert values["date"] == "2021-05-25"
    assert values["mileage"] == "156000"
    assert values["amount"] == "3670"
    assert values["service"] == "Demo Auto"
    assert values["work_items"] == [
        {"title": title, "category": category, "price": price}
        for title, category, price in zip(
            WORK_ORDER_TITLES,
            ("diagnostic", "other", "oil"),
            ("800.00", "830.25", "500.00"),
            strict=True,
        )
    ]
    assert not values["works"] and preview.context["works_touched"]
    assert session.scalar(select(ServiceRecord)) is None
    data = {
        **{key: value for key, value in values.items() if key != "work_items"},
        "service": "Проверенный сервис",
        "works": ["spark_plugs"],
        "works_touched": "1",
        "document_draft": preview.context["document_draft"],
        "item_titles": WORK_ORDER_TITLES,
        "item_categories": ["diagnostic", "filters", "oil"],
        "item_prices": ["800", "830.25", "500"],
    }
    url = f"/cars/{car.id}/records/new"
    saved = client.post(url, data=data, follow_redirects=False)
    repeated = client.post(url, data=data, follow_redirects=False)
    assert saved.status_code == repeated.status_code == 303
    assert saved.headers["location"] == repeated.headers["location"]
    records = list(session.scalars(select(ServiceRecord)))
    assert len(records) == 1
    assert records[0].service == "Проверенный сервис"
    assert records[0].works == ["spark_plugs"]
    assert records[0].work_items[1] == {
        "title": WORK_ORDER_TITLES[1],
        "category": "filters",
        "amount_cents": 83025,
    }
    filtered = client.get("/history", params={"type": "filters", "q": "свечи"})
    assert WORK_ORDER_TITLES[1] in filtered.text
    assert "830,25" in filtered.text
    assert [r.id for r in filtered.context["found"]] == [records[0].id]
    assert client.get("/history", params={"type": "brakes"}).context["found"] == []
    assert spent_total(records) == 3670
    plan = client.get("/maintenance").context["plan"]
    works = {work["code"]: work["last"] for work in plan["works"]}
    assert works["spark_plugs"].id == records[0].id
    assert works["atf"] is None


def test_demo_order_recalculates_maintenance_plan(client, session, user, monkeypatch):
    monkeypatch.setattr("app.services.records.msk_today", lambda: date(2026, 12, 3))
    car = make_test_car(
        session,
        user,
        make="Volkswagen",
        model="Polo",
        generation="V 2009-2015",
        engine="1.6 (105 л.с.)",
        year=2012,
        mileage=156_000,
        vin="WVWABC12345678901",
    )
    path = FIXTURES.parents[1] / "docs" / "demo-work-order" / "service-order.png"
    preview = upload(client, f"/cars/{car.id}/records/order", path, "image/png")
    assert preview.status_code == 200
    expected = default_regulation()
    values = preview.context["values"]
    assert [item["title"] for item in values["work_items"]] == [
        item["title"] for item in expected
    ]
    assert values["amount"] == "26600"
    assert not preview.context["order_vin_mismatch"]
    assert set(preview.context["works_checked"]) == {
        code for code, _ in preview.context["work_options"]
    }
    assert all(
        work["last"] is None
        for work in client.get("/maintenance").context["plan"]["works"]
    )

    data = {key: value for key, value in values.items() if key != "work_items"}
    data.update(
        document_draft=preview.context["document_draft"],
        works=preview.context["works_checked"],
        works_touched="1",
    )
    saved = client.post(
        f"/cars/{car.id}/records/new", data=data, follow_redirects=False
    )
    assert saved.status_code == 303
    record = session.scalars(select(ServiceRecord)).one()
    assert len(record.work_items) == len(expected)
    assert spent_total([record]) == 26_600
    plan = client.get("/maintenance").context["plan"]
    assert all(work["last"].id == record.id for work in plan["works"])
    atf = next(work for work in plan["works"] if work["code"] == "atf")
    assert atf["due_km"] == 246_000
    assert atf["due_date_time"] == date(2032, 11, 25)


@pytest.mark.parametrize(
    ("name", "mime"),
    [
        ("work_order_labeled.png", "image/png"),
        ("work_order_labeled.pdf", "application/pdf"),
    ],
)
def test_labeled_work_order_can_be_reviewed_and_all_marks_removed(
    client, session, user, name, mime
):
    car = make_test_car(session, user, vin="JHMABC12345678901", mileage=110_000)
    preview = upload(client, f"/cars/{car.id}/records/order", name, mime)
    assert preview.status_code == 200, preview.context.get("error")
    values = preview.context["values"]
    assert values["date"] == "2021-06-07"
    assert values["mileage"] == "100000"
    assert values["amount"] == "1750"
    assert len(values["work_items"]) == 2
    assert [item["price"] for item in values["work_items"]] == ["1200.00", "300.00"]
    assert preview.context["works_checked"] == ["atf"]
    assert session.scalar(select(ServiceRecord)) is None

    data = {
        key: value
        for key, value in values.items()
        if key not in {"work_items", "works"}
    }
    data.update(document_draft=preview.context["document_draft"], works_touched="1")
    assert (
        client.post(
            f"/cars/{car.id}/records/new", data=data, follow_redirects=False
        ).status_code
        == 303
    )
    record = session.scalars(select(ServiceRecord)).one()
    assert record.works is None
    assert len(record.work_items) == 2
    assert record.amount == 1750

    edit = client.get(f"/records/{record.id}/edit")
    assert not edit.context["works_checked"]
    suggestions = edit.context["order_suggestions_url"]
    assert suggestions
    assert client.get(suggestions).context["works_checked"] == ["atf"]
    session.refresh(record)
    assert record.works is None


def test_photographed_order_reads_vin_and_amount_before_tax_column(
    client, session, user
):
    car = make_test_car(session, user, vin="WVWABC12345678901", mileage=180_000)
    preview = upload(
        client,
        f"/cars/{car.id}/records/order",
        "work_order_photographed.jpg",
        "image/jpeg",
    )
    assert preview.status_code == 200, preview.context.get("error")
    assert not preview.context["order_vin_mismatch"]
    values = preview.context["values"]
    assert values["date"] == "2026-01-19"
    assert values["mileage"] == "172758"
    assert values["amount"] == "6186.30"
    assert values["work_items"] == [
        {"title": "Замена маслоотделителя", "category": "other", "price": "1187.50"}
    ]
    data = {key: value for key, value in values.items() if key != "work_items"}
    data["document_draft"] = preview.context["document_draft"]
    response = client.post(
        f"/cars/{car.id}/records/new", data=data, follow_redirects=False
    )
    assert response.status_code == 303
    record = session.scalars(select(ServiceRecord)).one()
    assert record.amount == Decimal("6186.30")
    assert spent_total([record]) == Decimal("6186.30")
    assert client.get("/expenses").context["groups"][0]["amount"] == Decimal("6186.30")
    assert (
        client.get(f"/records/{record.id}/edit").context["values"]["amount"]
        == "6186.30"
    )


def test_legacy_work_order_can_be_categorized(client, session, user):
    car = make_test_car(session, user, mileage=160_000)
    record = ServiceRecord(
        car=car,
        date=date(2021, 5, 25),
        mileage=156_000,
        title="Работы по заказ-наряду",
        category="other",
        amount=3670,
        source="work_order",
        note="\n".join(WORK_ORDER_LINES),
    )
    session.add(record)
    session.commit()
    url = f"/records/{record.id}/edit"
    values = client.get(url).context["values"]
    assert len(values["work_items"]) == 3
    assert values["note"] == ""

    data = {
        **{key: value for key, value in values.items() if key != "work_items"},
        "item_titles": WORK_ORDER_TITLES,
        "item_categories": ["diagnostic", "invalid", "oil"],
        "item_prices": ["800", "830.25", ""],
    }
    invalid = client.post(url, data=data)
    assert invalid.status_code == 422
    assert "Проверьте название и категорию работы" in invalid.text
    assert record.work_items is None
    data["item_categories"][1] = "other"

    assert client.post(url, data=data, follow_redirects=False).status_code == 303
    session.refresh(record)
    assert [item["category"] for item in record.work_items] == [
        "diagnostic",
        "other",
        "oil",
    ]
    assert record.work_items[2]["amount_cents"] is None
    assert record.note is None
    assert record.amount == 3670


def test_work_order_with_another_vin_can_be_confirmed(client, session, car):
    car.vin = "JHMABC00000000002"
    car.mileage = 160_000
    session.commit()
    preview = upload(
        client, f"/cars/{car.id}/records/order", "work_order.png", "image/png"
    )
    assert preview.status_code == 200
    assert "VIN в заказ-наряде не совпадает" in preview.text
    assert session.scalar(select(ServiceRecord)) is None

    url = f"/cars/{car.id}/records/new"
    data = {
        **{
            key: value
            for key, value in preview.context["values"].items()
            if key != "work_items"
        },
        "document_draft": preview.context["document_draft"],
        "works_touched": "1",
    }
    invalid = client.post(url, data={**data, "amount": ""})
    assert invalid.status_code == 422
    assert "VIN в заказ-наряде не совпадает" in invalid.text
    assert session.scalar(select(ServiceRecord)) is None

    saved = client.post(url, data=data, follow_redirects=False)
    assert saved.status_code == 303
    record = session.scalars(select(ServiceRecord)).one()
    assert record.car_id == car.id
    assert record.amount == 3670
    session.refresh(car)
    assert car.vin == "JHMABC00000000002"


def test_wrong_or_unreadable_document(client, session, user):
    response = client.post(
        "/cars/new/report", files={"document": ("broken.pdf", b"%PDF-1.6\ninvalid")}
    )
    assert response.status_code == 422
    assert "Не удалось прочитать PDF" in response.text
    assert session.scalar(select(Car)) is None
    car = make_test_car(session, user)
    response = client.post(
        f"/cars/{car.id}/records/order", files={"document": ("other.png", b"%PDF")}
    )
    assert response.status_code == 422
    assert "Файл не распознан. Загрузите PNG" in response.text
    response = client.post(
        f"/cars/{car.id}/records/order",
        files={"document": ("broken.png", b"\x89PNG\r\n\x1a\n")},
    )
    assert response.status_code == 422
    assert "Не удалось прочитать PNG" in response.text
    assert session.scalar(select(ServiceRecord)) is None
