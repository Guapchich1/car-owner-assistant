"""Журнал работ: добавление, изменение и удаление записи, обновление пробега машины."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.models import Car, ServiceRecord, User
from app.routers.cars import FormField, TargetCar
from app.routers.pages import CurrentUser, DbSession, page_context, templates
from app.services.maintenance import car_regulation, known_works, suggest_works
from app.services.mileage import set_mileage
from app.services.records import (
    MAX_NOTE,
    MAX_SERVICE,
    MAX_TITLE,
    offers_mileage_update,
    user_record,
    validate_record_form,
    values_from_record,
)

router = APIRouter()

# Отмеченные работы регламента: галочки формы и параметры адреса
WorksField = Annotated[list[str], Form()]
WorksQuery = Annotated[list[str], Query()]


def get_target_record(
    record_id: int, session: DbSession, user: CurrentUser
) -> ServiceRecord:
    """Запись из адреса страницы, если она в журнале машины вошедшего; иначе — 404.

    Чужая и несуществующая запись неотличимы. Все адреса с номером записи
    получают её только отсюда.
    """
    record = user_record(session, user, record_id)
    if record is None:
        raise HTTPException(status_code=404)
    return record


TargetRecord = Annotated[ServiceRecord, Depends(get_target_record)]


def works_context(car: Car, checked: list[str], touched: bool) -> dict:
    """Галочки «Что сделано по регламенту»: работы регламента машины и уже
    отмеченные работы, которых в нём нет (машину могли исправить).

    touched — человек сам менял галочки: подсказка по названию их не трогает.
    """
    known = known_works(car)
    codes = [w["code"] for w in car_regulation(car)["works"]]
    codes += [c for c in checked if c in known and c not in codes]
    return {
        "work_options": [(code, known[code]["title"]) for code in codes],
        "works_checked": checked,
        "works_touched": touched,
        "works_url": f"/cars/{car.id}/records/works",
    }


def render_record_form(
    request: Request,
    session: Session,
    user: User,
    template: str,
    values: dict,
    errors: dict[str, str],
    form_action: str,
    record: ServiceRecord | None = None,
    status_code: int = 200,
    touched: bool = False,
) -> HTMLResponse:
    context = page_context("history", session, user)
    car = record.car if record else context["car"]
    context.update(
        values=values,
        errors=errors,
        form_action=form_action,
        record=record,
        max_title=MAX_TITLE,
        max_service=MAX_SERVICE,
        max_note=MAX_NOTE,
        **works_context(car, values["works"], touched),
    )
    return templates.TemplateResponse(
        request, template, context, status_code=status_code
    )


def record_values(
    date: str,
    mileage: str,
    category: str,
    title: str,
    amount: str,
    service: str,
    note: str,
    works: list[str] | None = None,
) -> dict:
    return {
        "date": date,
        "mileage": mileage,
        "category": category,
        "title": title,
        "amount": amount,
        "service": service,
        "note": note,
        "works": list(works or []),
    }


@router.get("/cars/{car_id}/records/new", response_class=HTMLResponse)
def new_record(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    car: TargetCar,
    date: str = "",
    mileage: str = "",
    category: str = "",
    title: str = "",
    works: WorksQuery = None,
) -> HTMLResponse:
    """Форма новой записи журнала.

    Поля можно заполнить из адреса: из подсказки об анкете (дата и пробег
    последнего ТО) или «Отметить выполненным» в плане ТО (работа отмечена).
    Всё проверяется при сохранении, как обычно.
    """
    values = record_values(date, mileage, category, title, "", "", "", works)
    return render_record_form(
        request,
        session,
        user,
        "record_new.html",
        values,
        {},
        f"/cars/{car.id}/records/new",
        touched=bool(works),
    )


@router.get("/cars/{car_id}/records/works", response_class=HTMLResponse)
def record_works(
    request: Request,
    car: TargetCar,
    title: str = "",
    works: WorksQuery = None,
    works_touched: str = "",
) -> HTMLResponse:
    """Блок галочек для HTMX при вводе названия работы.

    Пока человек сам не менял галочки — отмечаем работы по названию;
    после этого оставляем его выбор.
    """
    touched = bool(works_touched)
    checked = list(works or [])
    if not touched:
        codes = [w["code"] for w in car_regulation(car)["works"]]
        checked = suggest_works(title, codes)
    context = works_context(car, checked, touched)
    return templates.TemplateResponse(request, "_record_works.html", context)


@router.post("/cars/{car_id}/records/new", response_class=HTMLResponse)
def create_record(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    car: TargetCar,
    date: FormField = "",
    mileage: FormField = "",
    category: FormField = "",
    title: FormField = "",
    amount: FormField = "",
    service: FormField = "",
    note: FormField = "",
    works: WorksField = None,
    works_touched: FormField = "",
) -> Response:
    """Сохраняет запись. При ошибке форма возвращается с введёнными данными."""
    values = record_values(date, mileage, category, title, amount, service, note, works)
    data, errors = validate_record_form(values, car, allowed_works=known_works(car))
    if errors:
        return render_record_form(
            request,
            session,
            user,
            "record_new.html",
            values,
            errors,
            f"/cars/{car.id}/records/new",
            status_code=422,
            touched=bool(works_touched),
        )
    record = ServiceRecord(**data, car=car, source="manual")
    session.add(record)
    session.commit()
    return RedirectResponse(f"/history?saved={record.id}", status_code=303)


@router.get("/records/{record_id}/edit", response_class=HTMLResponse)
def edit_record(
    request: Request, session: DbSession, user: CurrentUser, record: TargetRecord
) -> HTMLResponse:
    """Форма изменения записи с сохранёнными значениями.

    Сохранённые галочки — выбор человека: подсказка по названию их не меняет.
    """
    return render_record_form(
        request,
        session,
        user,
        "record_edit.html",
        values_from_record(record),
        {},
        f"/records/{record.id}/edit",
        record=record,
        touched=True,
    )


@router.post("/records/{record_id}/edit", response_class=HTMLResponse)
def update_record(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    record: TargetRecord,
    date: FormField = "",
    mileage: FormField = "",
    category: FormField = "",
    title: FormField = "",
    amount: FormField = "",
    service: FormField = "",
    note: FormField = "",
    works: WorksField = None,
    works_touched: FormField = "",
) -> Response:
    """Сохраняет изменения. Источник записи не меняется."""
    values = record_values(date, mileage, category, title, amount, service, note, works)
    data, errors = validate_record_form(
        values, record.car, record, allowed_works=known_works(record.car)
    )
    if errors:
        return render_record_form(
            request,
            session,
            user,
            "record_edit.html",
            values,
            errors,
            f"/records/{record.id}/edit",
            record=record,
            status_code=422,
            touched=bool(works_touched),
        )
    for name, value in data.items():
        setattr(record, name, value)
    session.commit()
    return RedirectResponse(f"/history?saved={record.id}", status_code=303)


@router.post("/records/{record_id}/delete")
def delete_record(session: DbSession, record: TargetRecord) -> Response:
    """Удаляет запись. Подтверждение спрашивает кнопка (hx-confirm)."""
    session.delete(record)
    session.commit()
    # HTMX выполнит переход сам: обычный редирект он отрисовал бы внутри страницы
    return Response(status_code=204, headers={"HX-Redirect": "/history"})


@router.post("/records/{record_id}/update-mileage")
def update_car_mileage(session: DbSession, record: TargetRecord) -> Response:
    """Пробег машины — из записи, если запись по-прежнему новее и пробег больше.

    Иначе ничего не меняем: форму могли отправить повторно или после правок.
    Новый пробег сохраняется и как показание из журнала.
    """
    car = record.car
    if offers_mileage_update(record, car):
        set_mileage(car, record.mileage, record.date, "journal")
        session.commit()
        return RedirectResponse("/history?mileage_updated=1", status_code=303)
    return RedirectResponse("/history", status_code=303)
