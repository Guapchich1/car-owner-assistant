"""Журнал работ: добавление, изменение и удаление записи, обновление пробега машины."""

import re
from hashlib import sha256
from itertools import zip_longest
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Car, ServiceRecord, User, msk_today
from app.routers.cars import FormField, TargetCar
from app.routers.pages import CurrentUser, DbSession, page_context, templates
from app.services import llm
from app.services.documents import (
    JPEG_SIGNATURE,
    MAX_DRAFT,
    PNG_SIGNATURE,
    DocumentError,
    load_draft,
    order_images,
    read_upload,
    sign_draft,
)
from app.services.maintenance import (
    car_regulation,
    known_works,
    matching_order_works,
    suggest_works,
)
from app.services.mileage import set_mileage
from app.services.records import (
    MATERIAL_KINDS,
    MAX_NOTE,
    MAX_SERVICE,
    MAX_TITLE,
    MAX_WORK_ITEMS,
    offers_mileage_update,
    user_record,
    validate_record_form,
    values_from_record,
    work_item_form_values,
)
from app.services.users import SESSION_COOKIE
from app.services.vin import normalize_vin
from app.services.work_orders import (
    legacy_work_items,
    order_warnings,
    parse_model_order,
)

router = APIRouter()

# Отмеченные работы регламента: галочки формы и параметры адреса
FormList = Annotated[list[str], Form()]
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


def order_hints(items):
    hints = {}
    for index, item in enumerate(items, 1):
        title = item["title"].lower()
        if "свеч" in title and re.search(r"\bс\s*/\s*у\b", title):
            code = "glow_plugs" if "накал" in title else "spark_plugs"
            hints[code] = (
                f"Строка {index} · Снятие и установка. Отметьте, если свечи заменили."
            )
    return hints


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
    document_draft: str = "",
    order_vin: str = "",
    order_suggestions_url: str = "",
) -> HTMLResponse:
    context = page_context("history", session, user)
    car = record.car if record else context["car"]
    cancel_url = "/history"
    if record and request.query_params.get("origin") == "expenses":
        month = request.query_params.get("month", "")
        query = "origin=expenses"
        cancel_url = "/expenses"
        if re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
            query += f"&month={month}"
            cancel_url += f"?month={month}"
        cancel_url += f"#entry-{record.id}"
        form_action += f"?{query}"
        if order_suggestions_url:
            order_suggestions_url += f"&{query}"
    context.update(
        cancel_url=cancel_url,
        values=values,
        errors=errors,
        form_action=form_action,
        record=record,
        max_title=MAX_TITLE,
        max_work_items=MAX_WORK_ITEMS,
        material_kinds=MATERIAL_KINDS,
        max_service=MAX_SERVICE,
        max_note=MAX_NOTE,
        document_draft=document_draft,
        order_hints=order_hints(values.get("work_items") or [])
        if document_draft
        else {},
        order_vin=order_vin,
        order_suggestions_url=order_suggestions_url,
        order_vin_mismatch=bool(
            order_vin and car.vin and order_vin != normalize_vin(car.vin)
        ),
        amount_optional=bool(record and record.source == "pdf_report"),
        amount_fractional=bool(
            document_draft or (record and record.source == "work_order")
        ),
        **works_context(car, values["works"], touched),
    )
    return templates.TemplateResponse(
        request, template, context, status_code=status_code
    )


def order_upload_page(
    request: Request,
    session: Session,
    user: User,
    car: Car,
    error: str = "",
) -> HTMLResponse:
    context = page_context("history", session, user)
    context.update(
        title="Загрузить заказ-наряд",
        is_order=True,
        hint=f"Выберите заказ-наряд для {car.make} {car.model}. Подойдут фото, скан или PDF.",
        file_type="PNG, JPEG или PDF",
        accept="image/png,.png,image/jpeg,.jpg,.jpeg,application/pdf,.pdf",
        upload_url=f"/cars/{car.id}/records/order",
        cancel_url="/history",
        error=error,
    )
    return templates.TemplateResponse(
        request, "document_upload.html", context, status_code=422 if error else 200
    )


@router.get("/cars/{car_id}/records/order", response_class=HTMLResponse)
def upload_order_form(
    request: Request, session: DbSession, user: CurrentUser, car: TargetCar
) -> HTMLResponse:
    return order_upload_page(request, session, user, car)


@router.post("/cars/{car_id}/records/order", response_class=HTMLResponse)
def preview_order(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    car: TargetCar,
    document: Annotated[UploadFile | None, File()] = None,
    recognition: FormField = "",
) -> HTMLResponse:
    try:
        content = read_upload(
            document, (PNG_SIGNATURE, JPEG_SIGNATURE, b"%PDF-"), "PNG, JPEG или PDF"
        )
        if recognition != "cloud":
            raise DocumentError(
                "Для распознавания подтвердите отправку заказ-наряда в Cloud.ru."
            )
        result = llm.extract_order(user.id, order_images(content))
        vin, values = parse_model_order(result)
    except DocumentError as exc:
        return order_upload_page(request, session, user, car, str(exc))
    values["warnings"] = order_warnings(values, car.records, msk_today())
    items = values["work_items"]
    values["works"] = matching_order_works(car, [item["title"] for item in items])
    draft = sign_draft(
        {
            "vin": vin,
            "hash": sha256(content).hexdigest(),
            "work_items": items,
            "materials": values.get("materials", []),
            "discount": values.get("discount", ""),
        },
        request.cookies[SESSION_COOKIE],
        f"work-order:{car.id}",
    )
    values["work_items"] = work_item_form_values(items)
    if len(draft) > MAX_DRAFT:
        return order_upload_page(
            request,
            session,
            user,
            car,
            "Слишком много данных для черновика. Оставьте только страницы с работами и материалами.",
        )
    return render_record_form(
        request,
        session,
        user,
        "record_new.html",
        values,
        {},
        f"/cars/{car.id}/records/new",
        touched=True,
        document_draft=draft,
        order_vin=vin,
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


def order_items_form(
    items: list[dict],
    titles: list[str] | None,
    categories: list[str] | None,
    prices: list[str] | None,
) -> list[dict]:
    if titles is None and categories is None and prices is None:
        return work_item_form_values(items)
    return [
        {"title": title, "category": category, "price": price}
        for title, category, price in zip_longest(
            titles or [], categories or [], prices or [], fillvalue=""
        )
    ]


def supply_form(
    supplies_present: FormField = "",
    material_titles: FormList = None,
    material_kinds: FormList = None,
    material_skus: FormList = None,
    material_quantities: FormList = None,
    material_units: FormList = None,
    material_prices: FormList = None,
    discount: FormField = "",
):
    if not supplies_present and not material_titles:
        return None
    rows = [
        {
            "title": title,
            "kind": kind,
            "sku": sku,
            "quantity": quantity,
            "unit_price": unit,
            "price": price,
        }
        for title, kind, sku, quantity, unit, price in zip_longest(
            material_titles or [],
            material_kinds or [],
            material_skus or [],
            material_quantities or [],
            material_units or [],
            material_prices or [],
            fillvalue="",
        )
    ]
    return {"materials": rows, "discount": discount}


Supplies = Annotated[dict | None, Depends(supply_form)]


def saved_supplies(record):
    def price(cents):
        return "" if cents is None else f"{cents // 100}.{cents % 100:02d}"

    materials = []
    discount = ""
    for item in record.work_items or []:
        if item.get("kind") == "discount":
            discount = price(item["amount_cents"])
        elif item.get("kind") in MATERIAL_KINDS:
            materials.append(
                {k: item[k] for k in ("kind", "title", "sku", "quantity")}
                | {
                    "price": price(item["amount_cents"]),
                    "unit_price": price(item["unit_cents"]),
                }
            )
    return {"materials": materials, "discount": discount}


def record_order_items(record: ServiceRecord) -> list[dict]:
    if record.source == "work_order":
        return [
            i for i in record.work_items or [] if not i.get("kind")
        ] or legacy_work_items(record.note or "")
    return []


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


@router.post("/cars/{car_id}/records/works", response_class=HTMLResponse)
def rematch_order(request: Request, car: TargetCar, item_titles: FormList = None):
    """По явному запросу заново подбираем работы из исправленных строк."""
    titles = (item_titles or [])[:MAX_WORK_ITEMS]
    context = works_context(car, matching_order_works(car, titles), True)
    context.update(
        document_draft=True, order_hints=order_hints([{"title": t} for t in titles])
    )
    return templates.TemplateResponse(request, "_record_works.html", context)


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
    supplies: Supplies,
    date: FormField = "",
    mileage: FormField = "",
    category: FormField = "",
    title: FormField = "",
    amount: FormField = "",
    service: FormField = "",
    note: FormField = "",
    works: FormList = None,
    works_touched: FormField = "",
    document_draft: FormField = "",
    item_titles: FormList = None,
    item_categories: FormList = None,
    item_prices: FormList = None,
) -> Response:
    """Сохраняет запись. При ошибке форма возвращается с введёнными данными."""
    values = record_values(date, mileage, category, title, amount, service, note, works)
    document_hash = None
    order_vin = ""
    existing_order = None
    if document_draft:
        try:
            order = load_draft(
                document_draft, request.cookies[SESSION_COOKIE], f"work-order:{car.id}"
            )
        except DocumentError as exc:
            return order_upload_page(request, session, user, car, str(exc))
        order_vin = order["vin"]
        values.update(
            supplies
            or {
                "materials": order.get("materials", []),
                "discount": order.get("discount", ""),
            }
        )
        values["work_items"] = order_items_form(
            order["work_items"], item_titles, item_categories, item_prices
        )
        document_hash = order["hash"]
        existing_order = select(ServiceRecord.id).where(
            ServiceRecord.car_id == car.id, ServiceRecord.document_hash == document_hash
        )
        if (existing_id := session.scalar(existing_order)) is not None:
            return RedirectResponse(f"/history?saved={existing_id}", status_code=303)
    data, errors = validate_record_form(
        values,
        car,
        allowed_works=known_works(car),
        amount_fractional=bool(document_draft),
    )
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
            document_draft=document_draft,
            order_vin=order_vin,
        )
    record = ServiceRecord(
        **data,
        car=car,
        source="work_order" if document_hash else "manual",
        document_hash=document_hash,
    )
    session.add(record)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        if (
            existing_order is None
            or (existing_id := session.scalar(existing_order)) is None
        ):
            raise
        return RedirectResponse(f"/history?saved={existing_id}", status_code=303)
    return RedirectResponse(f"/history?saved={record.id}", status_code=303)


@router.get("/records/{record_id}/edit", response_class=HTMLResponse)
def edit_record(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    record: TargetRecord,
    suggest_from_order: bool = False,
) -> HTMLResponse:
    """Форма изменения записи с сохранёнными значениями.

    Сохранённые галочки — выбор человека: подсказка по названию их не меняет.
    """
    values = values_from_record(record)
    items = record_order_items(record)
    suggestions_url = ""
    if items:
        values.update(saved_supplies(record))
        values["work_items"] = work_item_form_values(items)
        if not record.work_items:
            values["note"] = ""
        suggested = matching_order_works(record.car, [item["title"] for item in items])
        if suggest_from_order:
            values["works"] = list(dict.fromkeys([*values["works"], *suggested]))
        elif any(code not in values["works"] for code in suggested):
            suggestions_url = f"/records/{record.id}/edit?suggest_from_order=true"
    return render_record_form(
        request,
        session,
        user,
        "record_edit.html",
        values,
        {},
        f"/records/{record.id}/edit",
        record=record,
        touched=True,
        order_suggestions_url=suggestions_url,
    )


@router.post("/records/{record_id}/edit", response_class=HTMLResponse)
def update_record(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    record: TargetRecord,
    supplies: Supplies,
    date: FormField = "",
    mileage: FormField = "",
    category: FormField = "",
    title: FormField = "",
    amount: FormField = "",
    service: FormField = "",
    note: FormField = "",
    works: FormList = None,
    works_touched: FormField = "",
    item_titles: FormList = None,
    item_categories: FormList = None,
    item_prices: FormList = None,
) -> Response:
    """Сохраняет изменения. Источник записи не меняется."""
    values = record_values(date, mileage, category, title, amount, service, note, works)
    if items := record_order_items(record):
        values.update(supplies or saved_supplies(record))
        values["work_items"] = order_items_form(
            items, item_titles, item_categories, item_prices
        )
    data, errors = validate_record_form(
        values,
        record.car,
        record,
        allowed_works=known_works(record.car),
        amount_optional=record.source == "pdf_report",
        amount_fractional=record.source == "work_order",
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
