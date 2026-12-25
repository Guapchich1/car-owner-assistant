import os

import pytest

from app.routers import pages
from app.routers.pages import format_km, format_money, static_version

# Страница, заголовок и пункт меню, который на ней подсвечен
PAGES = [
    ("/", "Сервисная книжка", "Мой автомобиль"),
    ("/history", "История обслуживания", "История"),
    ("/maintenance", "План технического обслуживания", "План ТО"),
    ("/expenses", "Расходы на автомобиль", "Расходы"),
]


@pytest.mark.parametrize("url, title, nav_label", PAGES)
def test_page_opens(url, title, nav_label, client):
    """Каждая страница из меню открывается и показывает свой заголовок."""
    response = client.get(url)

    assert response.status_code == 200
    assert f"<h1>{title}</h1>" in response.text


@pytest.mark.parametrize("url, title, nav_label", PAGES)
def test_active_nav_item(url, title, nav_label, client):
    """На каждой странице подсвечен свой пункт меню, и только он."""
    html = client.get(url).text

    assert html.count('class="active"') == 1
    active = html.split('class="active"', 1)[1].split("</a>", 1)[0]
    assert f'href="{url}" aria-current="page">' in active
    assert nav_label in active


def test_menu_links_lead_to_pages(client):
    """Ссылки меню ведут на страницы, а не на «#»."""
    html = client.get("/").text

    assert 'href="#"' not in html
    for url, _, _ in PAGES:
        assert f'href="{url}"' in html


def test_base_layout(client):
    """Страницы построены на base.html: шапка, карточка машины, подвал и свои стили."""
    html = client.get("/maintenance").text

    assert '<header class="topbar">' in html
    assert '<aside class="sidebar">' in html
    assert '<section class="car-card">' in html
    assert "/static/img/car.png" in html
    assert '<footer class="footer">' in html
    assert "/static/style.css" in html


def test_car_card_collapses_vin_by_default(client, session, car):
    car.vin = "JHMABC00000000001"
    session.commit()
    html = client.get("/").text

    assert html.count(car.vin) == 1
    details = html.split('<details class="vin-disclosure">', 1)[1].split(
        "</details>", 1
    )[0]
    summary, content = details.split("</summary>", 1)
    assert "Показать" in summary and "Скрыть" in summary
    assert car.vin in content


def test_style_css_versioned(client):
    """Ссылка на стили содержит версию файла, чтобы браузер не брал старые стили из кэша."""
    html = client.get("/").text

    assert f"/static/style.css?v={static_version('style.css')}" in html


def test_static_version_changes(tmp_path, monkeypatch):
    """Версия меняется вместе со временем изменения файла."""
    css = tmp_path / "static" / "style.css"
    css.parent.mkdir()
    css.write_text("body {}", encoding="utf-8")
    monkeypatch.setattr(pages, "APP_DIR", tmp_path)

    os.utime(css, (1_000_000, 1_000_000))
    first = static_version("style.css")
    os.utime(css, (2_000_000, 2_000_000))

    assert first == 1_000_000
    assert static_version("style.css") == 2_000_000


def test_index_dashboard(client, car):
    """Главная с машиной: сводка, история, ближайшее ТО и карточка помощника.

    Журнал пуст — о ближайшем ТО данных нет, ничего не «просрочено».
    """
    html = client.get("/").text

    assert 'class="stats"' in html
    assert 'class="timeline"' in html
    assert "Ближайшее ТО" in html
    assert "Нет данных — отметьте работы в журнале" in html
    assert "Просрочено" not in html
    assert "Записей пока нет" in html
    assert 'action="/#kolesych"' in html


def stats_block(html: str) -> str:
    """HTML плиток сводки — до следующего блока страницы."""
    return html.split('class="stats"', 1)[1].split("</div>\n</div>", 1)[0]


def test_index_mileage_from_db(client, session, car):
    """Плитка «Текущий пробег» и точка «Сейчас» — из машины в базе."""
    car.mileage = 85000
    session.commit()

    html = client.get("/").text
    stats = stats_block(html)

    assert format_km(85000) in stats
    assert "Нет данных: отметьте замену масла в журнале" in stats
    assert f"<h3>{format_km(85000)}<time>Сейчас</time></h3>" in html


def test_index_zero_mileage(client, session, car):
    """Пробег 0 км из базы показывается как есть, а не заменяется примером."""
    car.mileage = 0
    session.commit()

    assert format_km(0) in stats_block(client.get("/").text)


def test_expenses_mileage_from_db(client, session, car):
    """На расходах сводка тоже из базы."""
    car.mileage = 85000
    session.commit()

    stats = stats_block(client.get("/expenses").text)

    assert format_km(85000) in stats
    assert format_km(84500) not in stats


def test_chat_only_on_home(client, car):
    assert 'id="kolesych"' in client.get("/").text
    for url in (
        "/history",
        "/maintenance",
        "/expenses",
        f"/cars/{car.id}/survey/edit",
        f"/cars/{car.id}/records/order",
    ):
        html = client.get(url).text
        assert "Колёсыч" not in html and "/assistant" not in html
    assert (
        client.get("/assistant", follow_redirects=False).headers["location"]
        == "/#kolesych"
    )


def test_formatting():
    """Числа выводятся с пробелом между разрядами."""
    assert format_km(84500) == "84 500 км"
    assert format_money(1234.5) == "1 234,50 ₽"


@pytest.mark.parametrize("path", ["style.css", "img/car.png", "img/scenery.png"])
def test_static_files(path, client):
    """Стили и картинки отдаются приложением."""
    response = client.get(f"/static/{path}")

    assert response.status_code == 200
