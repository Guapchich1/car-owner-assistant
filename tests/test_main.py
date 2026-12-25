import json
import os
from xml.etree import ElementTree

import pytest

from app.routers import pages
from app.routers.pages import format_km, format_money, static_version
from app.services.catalog import FULL_PATH, SAMPLE_PATH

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


def test_base_layout(client, car):
    """Общая шапка, раскрываемый профиль машины и подвал."""
    html = client.get("/maintenance").text

    assert '<header class="topbar">' in html
    assert '<details class="vehicle-strip">' in html
    assert f'href="/cars/{car.id}/edit"' in html
    assert "neutral-car.png" not in html
    assert '<footer class="footer">' in html
    assert "/static/style.css" in html


def test_kolesych_logo(client, anon_client, car):
    home = client.get("/").text
    header = home.split("</header>")[0]
    assert "/static/img/kolesych-180.png" in header and "АвтоГид AI" in header
    assert "/static/img/kolesych.png" not in home
    for url in ("/login", "/register"):
        html = anon_client.get(url).text
        assert "АвтоГид AI" in html.split("</header>")[0]
        assert html.count("<img ") == 1
        assert "/static/img/kolesych-600.png" in html
    logo = anon_client.get("/static/img/kolesych-180.png")
    assert logo.headers["content-type"] == "image/png"
    assert len(logo.content) < 60_000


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

    assert 'class="odometer"' in html and 'class="book-costs"' in html
    assert 'class="timeline"' in html
    assert "Ближайшее ТО" in html
    assert "Нет данных о выполненных работах" in html
    assert f'href="/cars/{car.id}/records/order"' in html
    assert "Просрочено" not in html
    assert "Записей пока нет" in html
    assert 'action="/#kolesych"' in html


def test_car_drawing_matches_model(client, session, car):
    granta = client.get("/").text
    assert granta.count('class="car-drawing"') == 1
    car.model = "Vesta"
    session.commit()
    vesta = client.get("/").text
    assert vesta.count('class="car-drawing"') == 1
    granta_svg = granta.split('class="car-drawing"')[1].split("</svg>")[0]
    vesta_svg = vesta.split('class="car-drawing"')[1].split("</svg>")[0]
    assert vesta_svg != granta_svg
    car.make = "Другой производитель"
    session.commit()
    assert 'class="car-drawing"' not in client.get("/").text


@pytest.mark.parametrize("path", [SAMPLE_PATH, FULL_PATH], ids=["sample", "full"])
def test_car_drawings_cover_catalog(path):
    """У каждой модели свой контур, общий для её поколений и рестайлингов."""
    brands = json.loads(path.read_text(encoding="utf-8"))["brands"]
    draw = pages.templates.get_template("_icons.html").module.car_drawing
    contours = {}
    for make, models in brands.items():
        for model, generations in models.items():
            drawings = {
                str(
                    draw({"make": make, "model": model, "generation": g["name"]})
                ).strip()
                for g in generations
            }
            assert len(drawings) == 1 and "" not in drawings, (make, model)
            svg = ElementTree.fromstring(drawings.pop())
            assert svg.tag == "svg" and svg.get("class") == "car-drawing"
            assert svg.get("aria-hidden") == "true"
            contour = svg.find("path").get("d")
            assert contour and contour not in contours, (make, model)
            contours[contour] = (make, model)


def test_car_drawing_normalizes_names_without_guessing():
    draw = pages.templates.get_template("_icons.html").module.car_drawing
    vesta = draw({"make": "Lada", "model": "Vesta"})
    assert draw({"make": " Лада ", "model": " VESTA "}) == vesta
    assert not draw({"make": "Kia", "model": "Rio X"}).strip()
    assert not draw({"make": "Lada", "model": "Granta", "generation": "II"}).strip()


def odometer_block(html: str) -> str:
    return html.split('class="odometer"', 1)[1].split("</div>", 1)[0]


def test_index_mileage_from_db(client, session, car):
    """Пробег из базы виден рядом с машиной, журнал содержит только работы."""
    car.mileage = 85000
    session.commit()

    html = client.get("/").text
    assert format_km(85000) in odometer_block(html)
    assert format_km(85000) not in html.split('class="timeline"')[1].split("</ol>")[0]
    assert "Нет данных о выполненных работах" in html


def test_index_zero_mileage(client, session, car):
    """Пробег 0 км из базы показывается как есть, а не заменяется примером."""
    car.mileage = 0
    session.commit()

    assert format_km(0) in odometer_block(client.get("/").text)


def test_expenses_mileage_from_db(client, session, car):
    """На расходах сводка тоже из базы."""
    car.mileage = 85000
    session.commit()

    stats = (
        client.get("/expenses")
        .text.split('class="vehicle-strip"')[1]
        .split("</summary>")[0]
    )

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


@pytest.mark.parametrize(
    "path", ["style.css", "img/neutral-car.png", "img/scenery.png"]
)
def test_static_files(path, client):
    """Стили и картинки отдаются приложением."""
    response = client.get(f"/static/{path}")

    assert response.status_code == 200
