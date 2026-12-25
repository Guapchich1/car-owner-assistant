import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.models import CarSurvey, ServiceRecord
from app.services import documents, llm
from app.services.work_orders import order_warnings
from tests.conftest import make_test_car


def test_cloud_token_limit(monkeypatch):
    sdk = MagicMock()
    monkeypatch.setattr(llm, "OpenAI", sdk)
    create = sdk.return_value.__enter__.return_value.chat.completions.create
    choice = create.return_value.choices[0]
    choice.finish_reason = "length"
    choice.message.content = '{"text":"Неполный ответ"}'
    assert "error" in llm._request(1, "Проверка", {})
    assert create.call_args.kwargs["max_tokens"] == 2048


def test_vision_rejects_truncated_result_and_access_denied(monkeypatch):
    sdk = MagicMock()
    monkeypatch.setattr(llm, "OpenAI", sdk)
    create = sdk.return_value.__enter__.return_value.chat.completions.create
    choice = create.return_value.choices[0]
    choice.finish_reason = "length"
    choice.message.content = '{"is_order":true}'
    with pytest.raises(documents.DocumentError, match="полный ответ"):
        llm.extract_order(1, [b"page"])
    create.side_effect = llm.APIStatusError(
        "закрыто", response=MagicMock(status_code=403), body=None
    )
    with pytest.raises(documents.DocumentError, match="доступ к модели"):
        llm.extract_order(1, [b"page"])
    assert create.call_count == 2


def test_local_mode_never_sends_pages_to_cloud(client, car, monkeypatch):
    monkeypatch.setenv("KOLESYCH_PROVIDER", "local")
    assert 'value="cloud" disabled' in client.get(f"/cars/{car.id}/records/order").text
    with pytest.raises(documents.DocumentError, match="не настроено"):
        llm.extract_order(1, [b"page"])


def test_local_answer(client, car, monkeypatch):
    monkeypatch.setenv("KOLESYCH_PROVIDER", "local")

    def send(url, key, model, prompt, payload):
        assert url == "http://127.0.0.1:11434/v1"
        assert "84500" in payload and "Granta" in payload
        assert "масл" in payload.lower()
        return '{"text":"Сверьте <срок>","sources":["plan"]}'

    monkeypatch.setattr(llm, "_send", send)
    html = client.post("/assistant", data={"q": "Когда менять масло?"}).text
    assert "Сверьте &lt;срок&gt;" in html and 'href="/maintenance">План ТО' in html


def test_cloud_disabled_without_key(client, car, monkeypatch):
    monkeypatch.delenv("CLOUDRU_API_KEY")
    url = f"/cars/{car.id}/records/order"
    assert 'name="ai_review"' not in client.get(url).text
    assert "пока не подключён" in client.get("/").text
    assert "не настроен" in client.post("/assistant", data={"q": "ТО?"}).text


def test_cloud_assistant_default(client, car, monkeypatch):
    def send(url, key, model, prompt, payload):
        assert model == "GigaChat/GigaChat-4-37B-A3"
        assert "84500" in payload
        return '{"text":"Пробег 84500 км","sources":["car"]}'

    assert "Cloud.ru" in client.get("/").text
    order = client.get(f"/cars/{car.id}/records/order").text
    assert 'name="ai_review"' not in order and "Qwen" in order and "Cloud.ru" in order
    monkeypatch.setattr(llm, "_send", send)
    html = client.post("/assistant", data={"q": "Какой пробег?"}).text
    assert "Пробег 84500 км" in html and 'href="/">Карточка машины' in html
    assert "fake-cloud-key" not in html


def test_limits_and_sources(client, car, monkeypatch):
    monkeypatch.setattr(
        llm,
        "_send",
        lambda *args: '{"text":"неверный ответ","sources":["https://example.org"]}',
    )
    for _ in range(5):
        html = client.post("/assistant", data={"q": "ТО?"}).text
        assert "Не удалось проверить" in html and "неверный ответ" not in html
    assert "через минуту" in client.post("/assistant", data={"q": "ТО?"}).text


def test_repair_and_service_search(client, car, monkeypatch):
    def send(url, key, model, prompt, payload):
        assert "возможные причины" in prompt
        return json.dumps(
            {
                "text": "Обратитесь к автоэлектрику.",
                "sources": [],
                "specialty": "electric",
            }
        )

    monkeypatch.setattr(llm, "_send", send)
    home = client.get("/").text
    assert home.index('class="timeline"') < home.index('action="/#kolesych"')
    html = client.post("/assistant", data={"q": "Не заводится"}).text
    assert "Обратитесь к автоэлектрику." in html
    assert 'value="Автоэлектрик Lada Granta"' in html
    assert 'action="https://yandex.ru/maps/"' in html


def test_order_sequence():
    values = {
        "amount": "1.25",
        "work_items": [{"amount_cents": 125}],
        "date": "2026-03-01",
        "mileage": "500",
    }
    previous = SimpleNamespace(date=date(2025, 1, 1), mileage=5200)
    warnings = order_warnings(values, [previous], date(2026, 1, 1))
    assert len(warnings) == 2 and "5200" in warnings[1]


def test_inline_dialog(client, car, user, make_client, monkeypatch):
    requests = []

    def send(url, key, model, prompt, payload):
        requests.append(json.loads(payload))
        return '{"text":"А на холодную?"}'

    monkeypatch.setattr(llm, "_send", send)
    headers = {"HX-Request": "true"}
    home = client.get("/").text
    assert 'href="/assistant"' not in home
    banner = home.split('class="service-banner"')[1].split("</section>")[0]
    assert 'href="#kolesych"' in banner
    assert home.index("Cloud.ru") < home.index('id="chat-question"')
    assert 'hx-post="/assistant"' in home and "/assistant?q=" not in home
    for q in ["Стук слева", "Только утром", "Минуту", "Да"]:
        html = client.post("/assistant", headers=headers, data={"q": q}).text
        assert "<html" not in html and 'id="kolesych"' in html
    assert requests[1]["dialog"] == [
        {"question": "Стук слева", "answer": "А на холодную?"}
    ]
    assert "Стук слева" not in html and "Только утром" in client.get("/").text
    assert "Только утром" not in make_client(user).get("/").text
    client.post("/assistant", headers=headers, data={"reset": "true"})
    assert "Только утром" not in client.get("/").text
    assert len(requests) == 4


def test_chat_uses_selected_car_reports_and_order_items(
    client, car, session, make_user, monkeypatch
):
    other = make_test_car(session, make_user("another_owner"))
    session.add(
        CarSurvey(
            car_id=car.id,
            monthly_km=1357,
            road_mix="city_jams",
            purposes_other="Секрет",
        )
    )
    for vehicle, mileage in [(car, 41234), (other, 98765)]:
        session.add(
            ServiceRecord(
                car_id=vehicle.id,
                date=date(2023, 1, 1),
                mileage=mileage,
                category="other",
                title="Техническое обслуживание",
                source="pdf_report",
                note="Секрет",
            )
        )
    session.add(
        ServiceRecord(
            car_id=car.id,
            date=date(2025, 2, 1),
            mileage=70000,
            category="oil",
            title="Замена масла",
            source="work_order",
            amount=1234,
            work_items=[
                {
                    "kind": "part",
                    "title": "Масляный фильтр Секрет",
                    "sku": "Секрет",
                    "quantity": "1",
                    "amount_cents": 123400,
                    "unit_cents": 123400,
                }
            ],
        )
    )
    session.commit()

    def send(url, key, model, prompt, payload):
        assert model.startswith("GigaChat/")
        facts = json.loads(payload)["facts"]
        assert (
            "41234" in facts["reports"][0]
            and "Техническое обслуживание" in facts["reports"][0]
        )
        assert (
            "масляный фильтр" in facts["orders"][0] and "1234.00" in facts["orders"][0]
        )
        assert (
            facts["survey"]["monthly_km"] == "1357"
            and "пробки" in facts["survey"]["road_mix"]
        )
        assert "98765" not in payload and "Секрет" not in payload
        return '{"text":"Есть данные","sources":["reports","orders","survey"]}'

    monkeypatch.setattr(llm, "_send", send)
    html = client.post("/assistant", data={"q": "Что было в отчёте и заказе?"}).text
    assert (
        "Есть данные" in html
        and "События из отчётов" in html
        and f"/cars/{car.id}/survey" in html
    )
