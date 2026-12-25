from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import documents, llm
from app.services.work_orders import order_warnings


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
