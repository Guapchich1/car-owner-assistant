from io import BytesIO
from pathlib import Path

from PIL import Image
from sqlalchemy import select

from app.models import CarPhoto
from app.services.vehicle_reports import read_vehicle_report

REPORT = Path(__file__).with_name("fixtures") / "vehicle_report_photos.pdf"


def test_existing_photos_private_and_hidden(
    client, session, car, make_client, make_user
):
    _, photos = read_vehicle_report(REPORT.read_bytes())
    session.add_all(CarPhoto(car_id=car.id, jpeg=photo) for photo in photos)
    session.commit()
    base = f"/cars/{car.id}/photos"
    first, second = session.scalars(select(CarPhoto).order_by(CarPhoto.id)).all()
    first_url = f"{base}/{first.id}"
    second_url = f"{base}/{second.id}"
    home = client.get("/").text
    assert first_url not in home
    assert 'class="car-photo"' not in home
    assert "<img" not in home.split('class="service-banner"')[1].split("</section>")[0]
    assert second_url not in client.get("/").text
    edit = client.get(f"/cars/{car.id}/edit").text
    assert first_url not in edit and second_url not in edit
    assert 'type="file"' not in edit
    image = client.get(first_url)
    assert image.content == first.jpeg
    assert image.headers["content-type"] == "image/jpeg"
    assert image.headers["cache-control"] == "private, no-store"
    with Image.open(BytesIO(image.content)) as saved:
        assert saved.size == (640, 480)
        assert not saved.getexif()

    other = make_client(make_user("another_owner"))
    assert other.get(first_url).status_code == 404
    assert other.post(f"{first_url}/cover").status_code == 404
    assert client.post(f"{second_url}/cover", follow_redirects=False).status_code == 303
    session.refresh(car)
    assert car.cover_photo_id == second.id
    assert second_url not in client.get("/").text
    assert (
        client.post(f"{second_url}/delete", follow_redirects=False).status_code == 303
    )
    assert client.get(second_url).status_code == 404
    session.refresh(car)
    assert car.cover_photo_id == first.id
    assert first_url not in client.get("/").text
    assert client.post(f"{first_url}/delete", follow_redirects=False).status_code == 303
    home = client.get("/").text
    assert 'class="car-photo"' not in home and "neutral-car.png" not in home


def test_car_edit_has_no_photo_upload(client, session, car):
    edit = client.get(f"/cars/{car.id}/edit").text
    assert 'id="car-photos"' not in edit
    assert 'type="file"' not in edit
    response = client.post(
        f"/cars/{car.id}/photos/from-report",
        files={"document": (REPORT.name, REPORT.read_bytes(), "application/pdf")},
    )
    assert response.status_code in {404, 405}
    assert session.scalar(select(CarPhoto)) is None
