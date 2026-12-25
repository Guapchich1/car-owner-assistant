"""Машина: добавление из справочника или по VIN, редактирование и удаление."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Car, CarPhoto, ServiceRecord, User
from app.routers.pages import (
    CurrentUser,
    DbSession,
    Today,
    page_context,
    render_index,
    templates,
)
from app.services.car_photos import (
    forget_report_photos,
    remember_report_photos,
    report_draft_photos,
)
from app.services.cars import (
    FORM_FIELDS,
    catalog_mismatches,
    form_options,
    get_car,
    validate_car_form,
    values_from_car,
)
from app.services.documents import (
    DocumentError,
    load_draft,
    read_upload,
    sign_draft,
)
from app.services.mileage import (
    car_rate,
    estimate,
    last_reading,
    set_mileage,
    validate_new_mileage,
)
from app.services.records import top_record, validate_record_form
from app.services.users import SESSION_COOKIE
from app.services.vehicle_reports import read_vehicle_report
from app.services.vin import (
    DAILY_LIMIT,
    FORMAT_ERROR,
    VinError,
    decode_vin,
    match_catalog,
    normalize_vin,
    requests_left,
)

router = APIRouter(prefix="/cars")


def get_target_car(car_id: int, session: DbSession, user: CurrentUser) -> Car:
    """Машина из адреса страницы, если она принадлежит вошедшему; иначе — 404.

    Чужая и несуществующая машина неотличимы, а без владельца не видна никому.
    Все адреса с номером машины получают её только отсюда.
    """
    query = select(Car).where(Car.id == car_id, Car.owner_id == user.id)
    car = session.scalars(query).first()
    if car is None:
        raise HTTPException(status_code=404)
    return car


TargetCar = Annotated[Car, Depends(get_target_car)]


def form_values(source) -> dict[str, str]:
    """Значения полей формы; отсутствующие — пустые строки."""
    return {name: source.get(name, "") for name in FORM_FIELDS}


def fields_context(values: dict[str, str], errors: dict[str, str]) -> dict:
    """Данные для блока зависимых списков и года."""
    return {
        "values": values,
        "errors": errors,
        "options": form_options(
            values["brand"], values["model"], values["generation"], values["engine"]
        ),
    }


def vin_context(session: Session, user: User) -> dict:
    """Остаток запросов по VIN на сегодня — подпись у кнопки «Заполнить по VIN»."""
    return {"vin_left": requests_left(session, user), "vin_limit": DAILY_LIMIT}


# Поле формы — строка, по умолчанию пустая: проверку и понятные сообщения
# об ошибках делает validate_car_form, а не FastAPI
FormField = Annotated[str, Form()]
EventField = Annotated[list[str], Form()]


# Способы добавления машины: адрес /cars/new?by=…
ADD_MODES = ("vin", "manual", "pdf")
VIN_REQUIRED = "Введите VIN. Если его нет под рукой — добавьте машину вручную."


def render_form(
    request: Request,
    session: Session,
    user: User,
    values: dict[str, str],
    errors: dict[str, str],
    mode: str,
    status_code: int = 200,
    details_hidden: bool = False,
    report_review: dict | None = None,
) -> HTMLResponse:
    """Форма добавления из справочника, по VIN или по PDF-отчёту.

    details_hidden — по VIN поля машины скрыты, пока VIN не расшифрован.
    """
    context = page_context("car", session, user)
    context.update(fields_context(values, errors))
    context.update(vin_context(session, user))
    context.update(
        form_action="/cars/new",
        submit_label="Сохранить машину",
        add_mode=mode,
        vin_mode=mode == "vin",
        details_hidden=details_hidden,
        report_review=report_review,
    )
    return templates.TemplateResponse(
        request, "car_new.html", context, status_code=status_code
    )


def render_edit_form(
    request: Request,
    session: Session,
    user: User,
    car: Car,
    values: dict[str, str],
    errors: dict[str, str],
    status_code: int = 200,
) -> HTMLResponse:
    context = page_context("car", session, user)
    context.update(fields_context(values, errors))
    context.update(vin_context(session, user))
    context.update(
        vin_mode=True,
        target_car=car,
        mismatches=catalog_mismatches(car),
        form_action=f"/cars/{car.id}/edit",
        submit_label="Сохранить изменения",
        photos=session.scalars(
            select(CarPhoto).where(CarPhoto.car_id == car.id).order_by(CarPhoto.id)
        ).all(),
    )
    return templates.TemplateResponse(
        request, "car_edit.html", context, status_code=status_code
    )


def get_target_photo(photo_id: int, session: DbSession, car: TargetCar) -> CarPhoto:
    photo = session.scalar(
        select(CarPhoto).where(CarPhoto.id == photo_id, CarPhoto.car_id == car.id)
    )
    if photo is None:
        raise HTTPException(status_code=404)
    return photo


TargetPhoto = Annotated[CarPhoto, Depends(get_target_photo)]


@router.get("/{car_id}/photos/{photo_id}")
def show_car_photo(photo: TargetPhoto) -> Response:
    return Response(
        photo.jpeg,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/{car_id}/photos/{photo_id}/cover")
def choose_car_photo(
    session: DbSession, car: TargetCar, photo: TargetPhoto
) -> Response:
    session.execute(
        update(CarPhoto)
        .where(CarPhoto.car_id == car.id)
        .values(is_cover=CarPhoto.id == photo.id)
    )
    session.commit()
    return RedirectResponse(f"/cars/{car.id}/edit#car-photos", status_code=303)


@router.post("/{car_id}/photos/{photo_id}/delete")
def delete_car_photo(
    session: DbSession, car: TargetCar, photo: TargetPhoto
) -> Response:
    session.delete(photo)
    session.commit()
    return RedirectResponse(f"/cars/{car.id}/edit#car-photos", status_code=303)


@router.get("/new", response_class=HTMLResponse)
def new_car(
    request: Request, session: DbSession, user: CurrentUser, by: str = ""
) -> Response:
    """Добавление машины: без by — выбор способа, с by — форма.

    Машина пока одна: если она есть — на главную.
    """
    if get_car(session, user):
        return RedirectResponse("/", status_code=303)
    if by not in ADD_MODES:
        context = page_context("car", session, user)
        context.update(vin_context(session, user))
        return templates.TemplateResponse(request, "car_new_choice.html", context)
    if by == "pdf":
        return report_upload_page(request, session, user)
    return render_form(
        request, session, user, form_values({}), {}, by, details_hidden=by == "vin"
    )


def report_upload_page(
    request: Request, session: Session, user: User, error: str = ""
) -> HTMLResponse:
    context = page_context("car", session, user)
    context.update(
        title="Загрузить PDF-отчёт",
        hint="Выберите PDF-отчёт об автомобиле. Подойдут текстовые страницы и сканы.",
        file_type="PDF",
        accept="application/pdf,.pdf",
        upload_url="/cars/new/report",
        cancel_url="/cars/new",
        error=error,
    )
    return templates.TemplateResponse(
        request, "document_upload.html", context, status_code=422 if error else 200
    )


@router.post("/new/report", response_class=HTMLResponse)
def preview_report(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    document: Annotated[UploadFile | None, File()] = None,
) -> Response:
    if get_car(session, user):
        return RedirectResponse("/", status_code=303)
    try:
        content = read_upload(document, b"%PDF-", "PDF")
        report, photos = read_vehicle_report(content)
    except DocumentError as exc:
        return report_upload_page(request, session, user, str(exc))
    if photos:
        report["photo_key"] = remember_report_photos(photos)
    review = {
        "report": report,
        "token": sign_draft(report, request.cookies[SESSION_COOKIE], "vehicle-report"),
        "mileage_date": report["reading"]["date"],
        "selected": [],
        "photo_count": len(photos),
    }
    return render_form(
        request,
        session,
        user,
        form_values(report["values"]),
        {},
        "pdf",
        report_review=review,
    )


def apply_report_review(car: Car, mileage: int, today: date, review: dict) -> dict:
    reading = review["report"]["reading"]
    report_date = date.fromisoformat(reading["date"]) if reading["date"] else None
    try:
        on_date = date.fromisoformat(review["mileage_date"])
    except ValueError:
        return {"mileage_date": "Укажите дату пробега."}
    if on_date > today or on_date.year < car.year - 1:
        return {"mileage_date": "Проверьте дату пробега и год выпуска машины."}
    if report_date is not None:
        if (
            report_date > today
            or report_date.year < car.year - 1
            or on_date < report_date
        ):
            return {
                "mileage_date": "Дата пробега должна совпадать с датой замера или быть позже."
            }
        if on_date > report_date and mileage < reading["mileage"]:
            return {
                "mileage": "Более свежий пробег не может быть меньше показания из отчёта."
            }
    using_earlier_reading = report_date is not None and on_date > report_date
    if using_earlier_reading:
        set_mileage(car, reading["mileage"], report_date, "car_added")
    else:
        set_mileage(car, mileage, on_date, "car_added")
    for index, event in enumerate(review["report"]["events"]):
        if str(index) not in review["selected"]:
            continue
        values = {**event, "category": "other", "mileage": str(event["mileage"])}
        data, errors = validate_record_form(
            values, car, today=today, amount_optional=True
        )
        if errors:
            return {"events": f"{event['title']}. {next(iter(errors.values()))}"}
        car.records.append(ServiceRecord(**data, source="pdf_report"))
    if using_earlier_reading:
        set_mileage(car, mileage, on_date, "manual")
    return {}


@router.post("/new", response_class=HTMLResponse)
def create_car(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    today: Today,
    by: FormField = "",
    vin: FormField = "",
    brand: FormField = "",
    model: FormField = "",
    generation: FormField = "",
    engine: FormField = "",
    year: FormField = "",
    mileage: FormField = "",
    gearbox: FormField = "",
    document_draft: FormField = "",
    mileage_date: FormField = "",
    selected_events: EventField = None,
    save_photos: FormField = "",
) -> Response:
    """Сохраняет машину. При ошибке форма возвращается с введёнными данными."""
    if get_car(session, user):
        return RedirectResponse("/", status_code=303)
    review = None
    photo_key = None
    photos = []
    if by == "pdf":
        try:
            report = load_draft(
                document_draft, request.cookies[SESSION_COOKIE], "vehicle-report"
            )
            photo_key = report.get("photo_key")
            if photo_key:
                photos = report_draft_photos(photo_key) or []
            if photo_key and save_photos == "1" and not photos:
                raise DocumentError(
                    "Фото из черновика недоступны. Загрузите PDF заново."
                )
        except DocumentError as exc:
            return report_upload_page(request, session, user, str(exc))
        review = {
            "report": report,
            "token": document_draft,
            "mileage_date": mileage_date,
            "selected": selected_events or [],
            "photo_count": len(photos),
            "save_photos": save_photos == "1",
        }
    values = {
        "vin": vin,
        "brand": brand,
        "model": model,
        "generation": generation,
        "engine": engine,
        "year": year,
        "mileage": mileage,
        "gearbox": gearbox,
    }
    data, errors = validate_car_form(values)
    if by == "vin" and not vin.strip():
        errors["vin"] = VIN_REQUIRED
    if errors:
        # Способ добавления сохраняется; если его нет — по тому, введён ли VIN
        mode = by if by in ADD_MODES else ("vin" if vin.strip() else "manual")
        return render_form(
            request,
            session,
            user,
            values,
            errors,
            mode,
            status_code=422,
            report_review=review,
        )
    mileage = data.pop("mileage")
    car = Car(**data, owner_id=user.id)
    if review:
        errors = apply_report_review(car, mileage, today, review)
        if errors:
            return render_form(
                request,
                session,
                user,
                values,
                errors,
                by,
                status_code=422,
                report_review=review,
            )
    else:
        set_mileage(car, mileage, today, "car_added")
    session.add(car)
    try:
        if photos and save_photos == "1":
            session.flush()
            session.add_all(CarPhoto(car_id=car.id, jpeg=photo) for photo in photos)
        session.commit()
    except IntegrityError:
        # Форму отправили дважды одновременно: машина у пользователя уже есть
        session.rollback()
        return RedirectResponse("/", status_code=303)
    if photo_key:
        forget_report_photos(photo_key)
    # Сразу предлагаем анкету: её можно пропустить и вернуться позже из карточки
    return RedirectResponse(f"/cars/{car.id}/survey/edit", status_code=303)


@router.get("/new/fields", response_class=HTMLResponse)
def car_fields(request: Request) -> HTMLResponse:
    """Блок зависимых списков для HTMX: обновляется при выборе в любом списке."""
    context = fields_context(form_values(request.query_params), {})
    return templates.TemplateResponse(request, "_car_fields.html", context)


@router.post("/new/vin", response_class=HTMLResponse)
def fill_by_vin(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    by: FormField = "",
    vin: FormField = "",
    brand: FormField = "",
    model: FormField = "",
    generation: FormField = "",
    engine: FormField = "",
    year: FormField = "",
    mileage: FormField = "",
    gearbox: FormField = "",
) -> HTMLResponse:
    """Кнопка «Заполнить по VIN» (HTMX) — для добавления и редактирования.

    Удалось — блок #car-details целиком: открытый, с подставленными значениями
    (пробег — как был введён), и сообщение под VIN (hx-swap-oob). Не удалось —
    только сообщение, поля формы не меняются. Сохраняет форма.
    """
    add_mode = by if by in ADD_MODES else ""
    values = {
        "mileage": mileage,
        "vin": vin,
        "brand": brand,
        "model": model,
        "generation": generation,
        "engine": engine,
        "year": year,
        "gearbox": gearbox,
    }
    errors, notes, candidates, filled = {}, [], [], False
    normalized = normalize_vin(vin)
    if normalized is None:
        errors["vin"] = FORMAT_ERROR
    else:
        values["vin"] = normalized
        try:
            matched = match_catalog(decode_vin(session, user, normalized))
        except VinError as exc:
            errors["vin"] = exc.message
        else:
            filled = True
            gearbox = matched["values"].pop("gearbox")
            values.update(matched["values"])
            if gearbox:
                values["gearbox"] = gearbox
            notes, candidates = matched["notes"], matched["candidates"]
    # В errors может быть только vin: списки марки и модели ошибок не показывают
    context = fields_context(values, errors)
    context.update(vin_context(session, user))
    context.update(
        add_mode=add_mode,
        submit_label="Сохранить машину" if add_mode else "Сохранить изменения",
        vin_notes=notes,
        vin_filled=filled,
        vin_candidates=candidates,
    )
    response = templates.TemplateResponse(request, "_vin_fill.html", context)
    if not filled:
        # Поля не трогаем: HTMX применит только сообщение (hx-swap-oob)
        response.headers["HX-Reswap"] = "none"
    return response


@router.get("/{car_id}/edit", response_class=HTMLResponse)
def edit_car(
    request: Request, session: DbSession, user: CurrentUser, car: TargetCar
) -> HTMLResponse:
    """Форма редактирования с сохранёнными характеристиками машины."""
    return render_edit_form(request, session, user, car, values_from_car(car), {})


@router.post("/{car_id}/edit", response_class=HTMLResponse)
def update_car(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    car: TargetCar,
    today: Today,
    vin: FormField = "",
    brand: FormField = "",
    model: FormField = "",
    generation: FormField = "",
    engine: FormField = "",
    year: FormField = "",
    mileage: FormField = "",
    gearbox: FormField = "",
) -> Response:
    """Сохраняет изменения. При ошибке форма возвращается с введёнными данными."""
    values = {
        "vin": vin,
        "brand": brand,
        "model": model,
        "generation": generation,
        "engine": engine,
        "year": year,
        "mileage": mileage,
        "gearbox": gearbox,
    }
    data, errors = validate_car_form(values, top_record(car))
    if errors:
        return render_edit_form(
            request, session, user, car, values, errors, status_code=422
        )
    mileage = data.pop("mileage")
    if mileage != car.mileage:
        set_mileage(car, mileage, today, "manual")
    for name, value in data.items():
        setattr(car, name, value)
    session.commit()
    return RedirectResponse("/?saved=1", status_code=303)


@router.post("/{car_id}/delete")
def delete_car(session: DbSession, car: TargetCar) -> Response:
    """Удаляет машину с журналом и анкетой. Подтверждение спрашивает кнопка (hx-confirm)."""
    session.delete(car)
    session.commit()
    # HTMX выполнит переход сам: обычный редирект он отрисовал бы внутри страницы
    return Response(status_code=204, headers={"HX-Redirect": "/"})


# --- Вопрос «У вас сейчас примерно N км?» на главной ---


@router.post("/{car_id}/mileage/confirm")
def confirm_mileage(session: DbSession, car: TargetCar, today: Today) -> Response:
    """«Да»: оценка на сегодня становится показанием.

    Оценку считаем заново, а не берём из формы. Оценки нет — ничего не меняем.
    """
    rate, _ = car_rate(car, today)
    estimated = estimate(last_reading(car), rate, today)
    if estimated is not None:
        set_mileage(car, estimated, today, "confirmed")
        session.commit()
    return RedirectResponse("/", status_code=303)


@router.post("/{car_id}/mileage", response_class=HTMLResponse)
def enter_mileage(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    car: TargetCar,
    today: Today,
    mileage: FormField = "",
) -> Response:
    """«Нет, сейчас …»: введённый пробег — показание. Ошибка — главная с ней."""
    value, error = validate_new_mileage(mileage, car)
    if error:
        return render_index(
            request,
            session,
            user,
            today,
            mileage_error=error,
            mileage_value=mileage,
            status_code=422,
        )
    set_mileage(car, value, today, "manual")
    session.commit()
    return RedirectResponse("/", status_code=303)


@router.post("/{car_id}/mileage/later")
def mileage_later(session: DbSession, car: TargetCar, today: Today) -> Response:
    """«Позже»: сегодня больше не спрашиваем."""
    car.mileage_prompt_hidden_on = today
    session.commit()
    return RedirectResponse("/", status_code=303)
