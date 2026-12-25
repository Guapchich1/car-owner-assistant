"""Подтверждение импорта на вымышленных документах."""

import base64
import json
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from sqlalchemy import select

from app.models import Car, CarPhoto, ServiceRecord
from app.services import documents, llm, work_orders
from app.services.catalog import default_regulation
from app.services.maintenance import matching_order_works
from app.services.records import spent_total
from app.services.vehicle_reports import parse_vehicle_report, read_vehicle_report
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
    monkeypatch.setattr(documents, "LOCAL_TESSERACT", executable)
    monkeypatch.delenv("TESSERACT_CMD", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert documents._tesseract_command() == str(executable)

    monkeypatch.setenv("TESSERACT_CMD", "custom-tesseract")
    assert documents._tesseract_command() == "custom-tesseract"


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


def test_order_matches_replacements_only(client, car):
    titles = [
        "Фильтр салонный — замена (1 шт.)",
        "Замена моторного масла ДВС",
        "Свечи зажигания заменены",
        "Замена маслоотделителя",
        "Рекомендована замена воздушного фильтра",
        "Замена тормозной жидкости не выполнена",
        "Проверка уровня масла в АКПП",
        "Замена прокладки АКПП",
    ]
    response = client.post(
        f"/cars/{car.id}/records/works", data={"item_titles": titles}
    )
    assert set(response.context["works_checked"]) == {
        "engine_oil",
        "spark_plugs",
        "cabin_filter",
    }
    assert response.text.count(" checked") == 3
    assert 'value="engine_oil" checked' in response.text
    assert matching_order_works(car, ["Замена маслоотделителя"]) == []


def upload(client, url, filename, content_type):
    path = FIXTURES / filename
    files = {"document": (path.name, path.read_bytes(), content_type)}
    if not url.endswith("/order"):
        return client.post(url, files=files)
    result = order_response(path.name)
    result.update(is_order=True, amount_line=f"К оплате {result['amount']}")
    with patch.object(llm, "_send", return_value=json.dumps(result)) as send:
        response = client.post(url, files=files, data={"recognition": "cloud"})
        send.assert_called_once()
        return response


def order_response(name):
    if name.startswith("work_order_labeled"):
        return {
            "vin": "JHMABC12345678901",
            "date": "07.06.2021",
            "mileage": "100000",
            "amount": "1750",
            "works": [
                {"title": "Замена масла в АКПП", "price": "1200"},
                {"title": "Диагностика", "price": "300"},
            ],
            "materials": [
                {"title": "Уплотнительное кольцо", "price": "250", "kind": "part"}
            ],
            "incomplete": False,
        }
    if name == "work_order.png":
        return {
            "vin": WORK_ORDER_VIN,
            "date": "25.05.2021",
            "mileage": "156000",
            "amount": "3670",
            "service": "Demo Auto",
            "works": [
                {"title": t, "price": p}
                for t, p in zip(
                    WORK_ORDER_TITLES, ("800", "830.25", "500"), strict=True
                )
            ],
            "materials": [
                {"title": "Свеча накаливания", "kind": "part"},
                {"title": "Масло трансмиссионное", "kind": "material"},
            ],
            "incomplete": True,
        }
    if name == "work_order_photographed.jpg":
        return {
            "vin": "WVWABC12345678901",
            "date": "19.01.2026",
            "mileage": "172758",
            "amount": "6186.30",
            "works": [{"title": "Замена маслоотделителя", "price": "1187.50"}],
            "materials": [
                {"title": "Маслоотделитель", "price": "4998.80", "kind": "part"}
            ],
            "incomplete": False,
        }
    assert name == "service-order.png"
    return {
        "vin": "WVWABC12345678901",
        "date": "25.11.2026",
        "mileage": "156000",
        "amount": "26600",
        "works": [
            {"title": row["title"], "price": str(950 + 50 * i)}
            for i, row in enumerate(default_regulation())
        ],
        "incomplete": False,
    }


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
    assert "data-event-count" in preview.text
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
    assert 'name="save_photos"' not in preview.text
    assert session.scalar(select(CarPhoto)) is None

    data = report_form(preview, save_photos="1")
    invalid = client.post("/cars/new", data={**data, "year": ""})
    assert invalid.status_code == 422
    assert 'name="save_photos"' not in invalid.text
    assert session.scalar(select(CarPhoto)) is None

    saved = client.post("/cars/new", data=data, follow_redirects=False)
    assert saved.status_code == 303
    car = session.scalars(select(Car)).one()
    photos = session.scalars(select(CarPhoto).order_by(CarPhoto.id)).all()
    assert len(photos) == 2
    assert {photo.car_id for photo in photos} == {car.id}
    assert f"/cars/{car.id}/photos/" not in client.get("/").text


def test_report_skips_photos_by_default(client, session):
    preview = upload(
        client, "/cars/new/report", "vehicle_report_photos.pdf", "application/pdf"
    )
    saved = client.post("/cars/new", data=report_form(preview), follow_redirects=False)
    assert saved.status_code == 303
    assert session.scalar(select(CarPhoto)) is None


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


def test_vehicle_table_with_reordered_columns():
    report = parse_vehicle_report(
        "Модель | VIN | Год выпуска | Марка\n\nPolo | WVWABC12345678901 | 2016 | Volkswagen"
    )
    assert report["values"]["model"] == "Polo"
    assert report["values"]["vin"] == "WVWABC12345678901"
    assert report["values"]["year"] == "2016"


def test_multiple_vehicles_cannot_be_merged():
    with pytest.raises(documents.DocumentError, match="несколько VIN"):
        parse_vehicle_report(
            "Volkswagen Polo, 2016\nVIN: WVWABC12345678901\nVIN: WVWABC12345678902"
        )


def test_report_columns_and_multiline_history():
    report = parse_vehicle_report("""История авто
Марка и модель: Volkswagen Polo | Год выпуска: 2016
Коробка передач: АКПП
Объём двигателя: 1,6 л
Мощность: 105 л.с.
Владелец: Примеров Пётр
12/03/2022
Сервисное обслуживание
Пробег: 40 012 км
03.05.2023 ДТП
Расчёт ремонта 48 000 км
Техосмотр | 04.06.2024 | 65 000 км""")
    values = report["values"]
    assert values["vin"] == ""
    assert (values["brand"], values["model"], values["year"]) == (
        "Volkswagen",
        "Polo",
        "2016",
    )
    assert values["gearbox"] == "automatic"
    assert report["reading"] == {
        "date": "2024-06-04",
        "mileage": 65000,
        "inspection": True,
    }
    assert [event["title"] for event in report["events"]] == ["Сервисное обслуживание"]
    assert "Примеров" not in str(report)


def test_image_pdf_uses_ocr_without_saving_page_as_car_photo(monkeypatch):
    pdf = BytesIO()
    Image.new("RGB", (640, 900), "white").save(pdf, "PDF")

    def recognize(image, deadline):
        assert image.height > image.width
        return "Марка: Volkswagen\nМодель: Polo\nГод выпуска: 2016\nФотографии"

    monkeypatch.setattr(documents, "scan_text", recognize)
    report, photos = read_vehicle_report(pdf.getvalue())
    assert report["values"]["model"] == "Polo"
    assert photos == []


@pytest.mark.parametrize(
    "filename",
    ["work_order.png", "work_order_photographed.jpg", "work_order_labeled.pdf"],
)
def test_vision_order_without_ocr(filename, client, session, car, monkeypatch):
    def forbidden(*args):
        pytest.fail("Облачное распознавание не должно обращаться к Tesseract")

    def send(url, key, model, prompt, payload):
        assert model == "Qwen/Qwen3.6-35B-A3B"
        assert len(payload) == 2 and payload[1]["type"] == "image_url"
        uri = payload[1]["image_url"]["url"]
        assert uri.startswith("data:image/jpeg;base64,")
        with Image.open(BytesIO(base64.b64decode(uri.split(",")[1]))) as page:
            assert max(page.size) <= 2400 and not page.getexif()
        return json.dumps(
            {
                "is_order": True,
                "date": "2025-02-01",
                "mileage": "54 321",
                "service": "Тест",
                "amount": "1 000,00",
                "discount": "50",
                "vin": WORK_ORDER_VIN,
                "incomplete": False,
                "works": [{"title": "Замена масла", "price": "500"}],
                "materials": [
                    {
                        "title": "Масло",
                        "sku": "AB123",
                        "kind": "consumable",
                        "quantity": "2,5",
                        "unit_price": "220",
                        "price": "550",
                    }
                ],
            }
        )

    monkeypatch.setattr(documents, "_tesseract_command", forbidden)
    monkeypatch.setattr(llm, "_send", send)
    url = f"/cars/{car.id}/records/order"
    form = client.get(url).text
    assert "изображения всех страниц" in form
    assert 'name="recognition" value="cloud"' in form
    assert 'name="recognition" value="local"' not in form
    assert "ai_review" not in form
    response = client.post(
        url,
        data={"recognition": "cloud"},
        files={"document": (filename, (FIXTURES / filename).read_bytes())},
    )
    assert response.status_code == 200
    values = response.context["values"]
    assert response.context["order_vin"] == WORK_ORDER_VIN
    assert values["date"] == "2025-02-01" and values["mileage"] == "54321"
    assert values["materials"][0]["price"] == "550.00"
    assert values["work_items"][0]["price"] == "500.00"
    assert values["warnings"] == []
    assert session.scalar(select(ServiceRecord)) is None
    data = {k: values[k] for k in ("date", "title", "amount", "category", "mileage")}
    data["document_draft"] = response.context["document_draft"]
    assert (
        client.post(
            f"/cars/{car.id}/records/new", data=data, follow_redirects=False
        ).status_code
        == 303
    )
    record = session.scalars(select(ServiceRecord)).one()
    assert record.amount == 1000 and record.work_items[1]["amount_cents"] == 55000


def test_vision_total_must_match_document_line():
    data = {
        "is_order": True,
        "incomplete": False,
        "amount_line": "Итого по заказ-наряду: 6 186,30 294,59",
        "amount": "294.59",
        "works": [{"title": "Замена", "price": "1187.50"}],
        "materials": [{"title": "Маслоотделитель", "price": "4998.80"}],
    }
    _, draft = work_orders.parse_model_order(data)
    assert draft["amount"] == "6186.30"
    assert not work_orders.order_warnings(draft, [], date.today())
    _, draft = work_orders.parse_model_order(
        data | {"amount_line": "Рекомендации: к оплате 9999,00", "amount": "9999"}
    )
    assert not draft["amount"] and draft["incomplete"]
    _, draft = work_orders.parse_model_order(data | {"amount_line": "Итого 1000,00"})
    assert not draft["amount"] and draft["incomplete"]


def test_vision_multi_page_limit():
    def pdf(count):
        out = BytesIO()
        page = Image.new("RGB", (80, 100), "white")
        page.save(out, "PDF", save_all=True, append_images=[page] * (count - 1))
        return out.getvalue()

    assert len(documents.order_images(pdf(2))) == 2
    with pytest.raises(documents.DocumentError):
        documents.order_images(pdf(7))
    with pytest.raises(documents.DocumentError):
        documents.order_images(b"%PDF-broken")


def test_vision_partial_amounts_and_limits():
    data = {
        "is_order": True,
        "incomplete": False,
        "date": "31.02.2025",
        "works": [{"title": "Диагностика", "price": "500.00"}],
        "materials": [
            {
                "title": "Смазка",
                "unit_price": "10.01",
                "quantity": "2.5",
                "kind": "unknown",
            }
        ],
    }
    _, draft = work_orders.parse_model_order(data)
    assert not draft["date"] and not draft["amount"]
    assert draft["materials"][0]["price"] == "25.03"
    assert draft["materials"][0]["kind"] == "material"
    assert work_orders.order_warnings(draft, [], date.today())
    with pytest.raises(documents.DocumentError):
        work_orders.parse_model_order(data | {"works": data["works"] * 21})


@pytest.mark.parametrize(
    "raw", ["не JSON", '{"is_order":false}', '{"is_order":true,"works":[null]}']
)
def test_vision_bad_response_is_not_saved(raw, client, car, session, monkeypatch):
    monkeypatch.setattr(llm, "_send", lambda *args: raw)
    url = f"/cars/{car.id}/records/order"
    response = client.post(
        url,
        data={"recognition": "cloud"},
        files={
            "document": (
                "order.pdf",
                (FIXTURES / "work_order_labeled.pdf").read_bytes(),
            )
        },
    )
    assert response.status_code == 422 and "document_draft" not in response.text
    assert session.scalar(select(ServiceRecord)) is None


def test_scanned_order_rotated_by_exif():
    image = Image.open(FIXTURES / "work_order_labeled.png").transpose(
        Image.Transpose.ROTATE_90
    )
    data = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    image.save(data, "JPEG", quality=95, exif=exif)
    (page,) = documents.order_images(data.getvalue())
    with Image.open(BytesIO(page)) as rotated:
        assert rotated.width / rotated.height == pytest.approx(
            image.height / image.width, abs=0.01
        )


@pytest.mark.parametrize("mode", ["local", ""])
def test_order_requires_explicit_cloud_submission(client, car, monkeypatch, mode):
    monkeypatch.setattr(
        llm, "_send", lambda *args: pytest.fail("Документ отправлен без согласия")
    )
    response = client.post(
        f"/cars/{car.id}/records/order",
        data={"recognition": mode},
        files={"document": ("order.png", (FIXTURES / "work_order.png").read_bytes())},
    )
    assert response.status_code == 422


@pytest.mark.parametrize("count", [1, 3])
def test_draft_accepts_changed_row_count(client, session, user, count):
    car = make_test_car(session, user, mileage=110_000)
    preview = upload(
        client,
        f"/cars/{car.id}/records/order",
        "work_order_labeled.pdf",
        "application/pdf",
    )
    assert "data-add" in preview.text and "data-remove" in preview.text
    data = {
        k: v
        for k, v in preview.context["values"].items()
        if k not in ("work_items", "works")
    }
    data.update(
        document_draft=preview.context["document_draft"],
        item_titles=["Замена масла"] * count,
        item_categories=["oil"] * count,
        item_prices=["120"] * count,
    )
    response = client.post(
        f"/cars/{car.id}/records/new", data=data, follow_redirects=False
    )
    assert response.status_code == 303
    items = session.scalars(select(ServiceRecord)).one().work_items
    assert len([item for item in items if not item.get("kind")]) == count
    assert items[-1]["kind"] == "part" and items[-1]["amount_cents"] == 25000


def test_materials_save_edit_and_find(client, session, user):
    car = make_test_car(session, user, mileage=110_000)
    preview = upload(
        client,
        f"/cars/{car.id}/records/order",
        "work_order_labeled.pdf",
        "application/pdf",
    )
    data = {
        key: preview.context["values"][key]
        for key in ("date", "title", "amount", "category", "mileage")
    }
    data.update(
        document_draft=preview.context["document_draft"],
        supplies_present="1",
        material_titles=["Кольцо", "Смазка"],
        material_kinds=["part", "consumable"],
        material_skus=["AB123", ""],
        material_quantities=["2", "0.5"],
        material_units=["125", "20"],
        material_prices=["250", "10"],
        discount="10",
    )
    url = f"/cars/{car.id}/records/new"
    invalid = client.post(url, data=data | {"material_quantities": ["-1", "1"]})
    assert invalid.status_code == 422 and "AB123" in invalid.text
    assert client.post(url, data=data, follow_redirects=False).status_code == 303
    record = session.scalars(select(ServiceRecord)).one()
    assert record.amount == 1750
    assert record.work_items[-1]["kind"] == "discount"
    assert record.work_items[-1]["amount_cents"] == 1000
    assert record.work_items[-2]["unit_cents"] == 2000
    assert record.work_items[-3]["sku"] == "AB123"
    history = client.get("/history", params={"q": "ab123"})
    assert "Кольцо" in history.text and "Смазка" in history.text
    edit = f"/records/{record.id}/edit"
    form = client.get(edit).context["values"]
    assert len(form["work_items"]) == 2 and len(form["materials"]) == 2
    assert form["discount"] == "10.00"
    data.pop("document_draft")
    data["material_skus"] = ["XY456", ""]
    assert client.post(edit, data=data, follow_redirects=False).status_code == 303
    session.refresh(record)
    assert record.work_items[-3]["sku"] == "XY456"


def test_materials_calculated_on_save_and_edit(client, session, user):
    car = make_test_car(session, user, mileage=110_000)
    preview = upload(
        client,
        f"/cars/{car.id}/records/order",
        "work_order_labeled.pdf",
        "application/pdf",
    )
    data = {
        key: preview.context["values"][key]
        for key in ("date", "title", "amount", "category", "mileage")
    }
    data.update(
        document_draft=preview.context["document_draft"],
        supplies_present="1",
        material_titles=["Масло", "Фильтр", "Кольцо"],
        material_kinds=["consumable", "part", "part"],
        material_quantities=["2,5", "2", "1"],
        material_units=["10,01", "300", "0"],
        material_prices=["", "550", ""],
    )
    url = f"/cars/{car.id}/records/new"
    invalid = data | {"material_units": ["100000000", "300", "0"]}
    assert client.post(url, data=invalid).status_code == 422
    assert client.post(url, data=data, follow_redirects=False).status_code == 303
    record = session.scalars(select(ServiceRecord)).one()
    assert [i["amount_cents"] for i in record.work_items[-3:]] == [2503, 55000, 0]
    edit = f"/records/{record.id}/edit"
    data.pop("document_draft")
    data["material_quantities"][0] = "0.125"
    assert client.post(edit, data=data, follow_redirects=False).status_code == 303
    rows = client.get(edit).context["values"]["materials"]
    assert [i["price"] for i in rows] == ["1.25", "550.00", "0.00"]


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
    assert [row["title"] for row in values["materials"]] == [
        "Свеча накаливания",
        "Масло трансмиссионное",
    ]
    assert "Сверка неполная" in preview.text
    assert "Отметьте, если свечи заменили" in preview.text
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
    for code in preview.context["works_checked"]:
        assert f'name="works" value="{code}" checked' in preview.text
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
    assert len(record.work_items) == 3
    assert record.work_items[-1]["title"] == "Уплотнительное кольцо"
    assert record.work_items[-1]["amount_cents"] == 25000
    assert not values["warnings"]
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
    assert values["materials"][0]["price"] == "4998.80"
    assert not values["warnings"]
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
    check = preview.text.split('class="draft-check"', 1)[1]
    assert 'required id="confirm-car"' in check
    assert "Выбрать другой файл" in check and "Сохранить запись" in check
    assert "…000002" in check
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
    assert 'id="confirm-car"' in invalid.text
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
        data={"recognition": "cloud"},
        files={"document": ("broken.png", b"\x89PNG\r\n\x1a\n")},
    )
    assert response.status_code == 422
    assert "Не удалось открыть документ" in response.text
    assert session.scalar(select(ServiceRecord)) is None
