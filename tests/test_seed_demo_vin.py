"""Скрипт демо-VIN: расшифровка без запроса к apipoint."""

import pytest
from sqlalchemy import select

from app.models import VinDecode
from app.services import catalog
from scripts import seed_demo_vin
from tests.test_vin import selected


@pytest.fixture(autouse=True)
def sample_catalog(tmp_path, monkeypatch):
    """Справочник — выборка из git, а не полный файл с компьютера разработчика."""
    monkeypatch.setattr(catalog, "FULL_PATH", tmp_path / "нет.json")


def test_seed_creates_once_then_fills_by_vin(client, session, db_url):
    """Скрипт создаёт запись один раз; «Заполнить по VIN» берёт её без _send.

    Настоящий _send в тестах подменён фикстурой, которая валит тест при вызове.
    """
    assert seed_demo_vin.seed(db_url) is True
    assert seed_demo_vin.seed(db_url) is False

    saved = session.scalars(select(VinDecode)).all()
    assert [(d.vin, d.found) for d in saved] == [(seed_demo_vin.DEMO_VIN, True)]
    assert "price" not in saved[0].response
    assert "balance" not in saved[0].response
    assert saved[0].response == seed_demo_vin.demo_vindecode()

    response = client.post(
        "/cars/new/vin",
        data={"by": "vin", "vin": seed_demo_vin.DEMO_VIN, "mileage": "1000"},
    )

    assert response.status_code == 200
    html = response.text
    assert selected(html, "brand") == "Volkswagen"
    assert selected(html, "model") == "Polo"
    assert selected(html, "generation") == "V 2009-2015"
    assert selected(html, "engine") == "1.6 (105 л.с.)"


def test_seed_without_tables(tmp_path):
    """Без миграций — понятная ошибка, а не падение."""
    url = f"sqlite:///{(tmp_path / 'empty.db').as_posix()}"

    with pytest.raises(seed_demo_vin.NoTables):
        seed_demo_vin.seed(url)


def test_main_reports(monkeypatch, capsys, session, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)

    assert seed_demo_vin.main() == 0
    assert "Добавлено" in capsys.readouterr().out
    assert seed_demo_vin.main() == 0
    assert "Уже есть" in capsys.readouterr().out
