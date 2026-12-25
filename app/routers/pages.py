"""Страницы приложения по прототипу docs/design/prototype/.

Машина, журнал работ, расходы, план ТО и оценка пробега — из базы.
"""

from collections import OrderedDict
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.db import get_session
from app.models import GEARBOXES, RECORD_SOURCES, User, msk_today
from app.services import llm
from app.services.cars import NBSP, format_km, format_number, get_car, to_msk
from app.services.maintenance import (
    STATUSES,
    build_plan,
    next_service,
    oil_work,
    upcoming,
)
from app.services.mileage import car_rate, estimate, last_reading, needs_prompt
from app.services.records import (
    car_records,
    offers_mileage_update,
    spent_by_category,
    spent_month,
    spent_total,
    user_record,
)
from app.services.survey import car_mismatch_warnings
from app.services.trips import CHECKS
from app.services.users import (
    SESSION_COOKIE,
    LoginRequired,
    csrf_token_for,
    tokens_match,
    user_by_token,
)

APP_DIR = Path(__file__).resolve().parent.parent

router = APIRouter()
templates = Jinja2Templates(directory=APP_DIR / "templates")

# Сессия базы для обработчика: открывается на время запроса
DbSession = Annotated[Session, Depends(get_session)]


def get_today() -> date:
    """Сегодняшняя дата по Москве. В тестах подменяется (dependency_overrides)."""
    return msk_today()


Today = Annotated[date, Depends(get_today)]

CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def optional_user(request: Request, session: Session) -> User | None:
    """Пользователь действующей сессии из cookie; нет сессии — None."""
    token = request.cookies.get(SESSION_COOKIE)
    return user_by_token(session, token) if token else None


def get_current_user(request: Request, session: DbSession) -> User:
    """Вошедший пользователь; без входа — переход на /login. Токен для форм — в state."""
    user = optional_user(request, session)
    if user is None:
        raise LoginRequired
    request.state.csrf_token = csrf_token_for(request.cookies[SESSION_COOKIE])
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def verify_csrf(request: Request, user: CurrentUser) -> None:
    """Запрос, меняющий данные, должен нести токен этой сессии; иначе — 403.

    HTMX передаёт токен заголовком, обычная форма — скрытым полем.
    """
    if request.method in SAFE_METHODS:
        return
    sent = request.headers.get(CSRF_HEADER)
    if not sent:
        sent = (await request.form()).get(CSRF_FIELD)
    if not tokens_match(request.state.csrf_token, sent):
        raise HTTPException(status_code=403)


# Категории работ в журнале
WORK_TYPES = {
    "oil": "Масло и фильтр",
    "filters": "Фильтры",
    "brakes": "Тормоза",
    "tires": "Шины и диски",
    "diagnostic": "Диагностика",
    "other": "Прочие работы",
}


def format_money(value: float) -> str:
    return f"{format_number(value)}{NBSP}₽"


def format_date(value: str | date) -> str:
    """2026-10-05 → 05.10.2026; принимает строку или дату."""
    if isinstance(value, str):
        value = date.fromisoformat(value)
    return value.strftime("%d.%m.%Y")


def format_msk_datetime(value: datetime) -> str:
    """Время из базы (UTC) по Москве: 26.10.2026 14:05."""
    return to_msk(value).strftime("%d.%m.%Y %H:%M")


def static_version(path: str) -> int:
    """Версия файла из app/static/ — время его изменения. После правки файла
    адрес меняется, и браузер загружает файл заново, а не берёт из кэша."""
    return int((APP_DIR / "static" / path).stat().st_mtime)


templates.env.filters["km"] = format_km
templates.env.filters["money"] = format_money
templates.env.filters["number"] = format_number
templates.env.filters["ru_date"] = format_date
templates.env.filters["msk_datetime"] = format_msk_datetime
templates.env.globals["gearboxes"] = GEARBOXES
templates.env.globals["record_sources"] = RECORD_SOURCES
templates.env.globals["work_types"] = WORK_TYPES
templates.env.globals["static_version"] = static_version
templates.env.globals["plan_statuses"] = STATUSES
templates.env.globals["trip_checks"] = CHECKS


def page_context(
    active_nav: str, session: Session, user: User, today: date | None = None
) -> dict:
    """Общие данные для всех страниц: пользователь, его машина, журнал, сводка,
    оценка пробега и план ТО (ближайшая работа — в боковой панели)."""
    today = today or get_today()
    car = get_car(session, user)
    records = car_records(car)
    context = {
        "active_nav": active_nav,
        "ai_cloud": llm.provider() == "cloud",
        "ai_configured": llm.configured(),
        "user": user,
        "car": car,
        "records": records,
        "spent_total": spent_total(records),
        "spent_month": spent_month(records),
        "today": today,
        "plan": None,
        "next_work": None,
        "reading": None,
        "rate_source": None,
        "mileage_estimate": None,
    }
    if car is not None:
        rate, rate_source = car_rate(car, today)
        reading = last_reading(car)
        plan = build_plan(car, records, rate, today)
        context.update(
            plan=plan,
            next_work=next_service(plan),
            reading=reading,
            rate_source=rate_source,
            mileage_estimate=estimate(reading, rate, today),
        )
    return context


# Короткий диалог в пределах сессии, машины и режима модели.
_dialogs = OrderedDict()
_dialog_lock = Lock()


def load_dialog(request, context):
    car = context["car"]
    key = (
        request.state.csrf_token,
        car.id if car else None,
        car.created_at if car else None,
        llm.provider(),
    )
    with _dialog_lock:
        now = monotonic()
        while _dialogs and next(iter(_dialogs.values()))[0] <= now - 1800:
            _dialogs.popitem(last=False)
        context["dialog"] = _dialogs.get(key, (0, []))[1]
    return key


def render_index(
    request: Request,
    session: Session,
    user: User,
    today: date,
    saved: bool = False,
    mileage_error: str = "",
    mileage_value: str = "",
    status_code: int = 200,
    chat: dict | None = None,
) -> HTMLResponse:
    """Главная. mileage_error — ошибка ответа «Нет, сейчас …» на вопрос о пробеге:
    вопрос показываем снова, с введённым значением."""
    context = page_context("car", session, user, today)
    if chat is None:
        load_dialog(request, context)
    else:
        context.update(chat)
    context["saved"] = saved
    records = context["records"]
    recent = [r.amount for r in records if r.amount is not None][:8]
    top = max(recent, default=1) or 1
    context["timeline"] = list(reversed(records[:4]))
    context["chart"] = [
        max(10, round(amount / top * 100)) for amount in reversed(recent)
    ]
    car = context["car"]
    # Сразу после правки машины: её новые данные могли разойтись с анкетой
    context["car_warnings"] = (
        car_mismatch_warnings(car.survey, car) if saved and car and car.survey else []
    )
    plan = context["plan"]
    context["upcoming_works"] = upcoming(plan) if plan else []
    context["oil"] = oil_work(plan) if plan else None
    context["mileage_prompt"] = bool(
        car and (mileage_error or needs_prompt(car, context["mileage_estimate"], today))
    )
    context["mileage_error"] = mileage_error
    context["mileage_value"] = mileage_value
    return templates.TemplateResponse(
        request, "index.html", context, status_code=status_code
    )


@router.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    today: Today,
    saved: int = 0,
) -> HTMLResponse:
    """Главная: сводка по машине; без машины — приглашение её добавить."""
    return render_index(request, session, user, today, saved=bool(saved))


@router.get("/history", response_class=HTMLResponse)
def history(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    q: str = "",
    type: str = "all",
    year: str = "all",
    saved: int = 0,
    mileage_updated: int = 0,
) -> HTMLResponse:
    """Журнал работ с поиском и фильтрами.

    saved — номер только что сохранённой записи: показываем «Запись сохранена»
    и, если нужно, предложение обновить пробег машины. Чужую запись не ищем.
    """
    context = page_context("history", session, user)
    records = context["records"]
    query = q.strip().lower()
    found = [
        r
        for r in records
        if (
            type == "all"
            or r.category == type
            or any(
                not item.get("kind") and item["category"] == type
                for item in r.work_items or []
            )
        )
        and (year == "all" or str(r.date.year) == year)
        and (
            query in r.title.lower()
            or query in (r.service or "").lower()
            or any(
                query in item["title"].lower() or query in item.get("sku", "").lower()
                for item in r.work_items or []
            )
        )
    ]
    saved_record = user_record(session, user, saved) if saved else None
    car = context["car"]
    context.update(
        found=found,
        years=sorted({str(r.date.year) for r in records}, reverse=True),
        q=q,
        selected_type=type,
        selected_year=year,
        saved_record=saved_record,
        offer_mileage=bool(saved_record and offers_mileage_update(saved_record, car)),
        mileage_updated=bool(mileage_updated),
    )
    return templates.TemplateResponse(request, "history.html", context)


@router.get("/maintenance", response_class=HTMLResponse)
def maintenance(
    request: Request, session: DbSession, user: CurrentUser, today: Today
) -> HTMLResponse:
    """План ТО по регламенту машины и журналу (app/services/maintenance.py)."""
    context = page_context("maintenance", session, user, today)
    return templates.TemplateResponse(request, "maintenance.html", context)


@router.get("/expenses", response_class=HTMLResponse)
def expenses(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    today: Today,
    month: str = "",
) -> HTMLResponse:
    """Расходы за выбранный месяц или за всё время, с записями для сверки."""
    context = page_context("expenses", session, user, today)
    records = context["records"]
    # Журнал уже отсортирован от новых записей к старым.
    months = {r.date.strftime("%Y-%m"): r.date for r in records}
    period = months.get(month)
    entries = (
        [r for r in records if r.date.strftime("%Y-%m") == month] if period else records
    )
    total = spent_total(entries)
    groups = [
        {
            "key": key,
            "title": WORK_TYPES[key],
            "amount": amount,
            "share": amount * 100 / total,
        }
        for key, amount in spent_by_category(entries).items()
    ]
    groups.sort(key=lambda g: g["amount"], reverse=True)
    context.update(
        months=months, period=period, entries=entries, total=total, groups=groups
    )
    return templates.TemplateResponse(request, "expenses.html", context)


@router.get("/assistant")
def assistant(user: CurrentUser) -> RedirectResponse:
    """Старые закладки ведут к диалогу на главной."""
    return RedirectResponse("/#kolesych", status_code=303)


@router.post("/", response_class=HTMLResponse)
@router.post("/assistant", response_class=HTMLResponse)
def ask_assistant(
    request: Request,
    session: DbSession,
    user: CurrentUser,
    today: Today,
    q: Annotated[str, Form()] = "",
    reset: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    context = page_context("car", session, user, today)
    key = load_dialog(request, context)
    question = q.strip()
    if reset:
        with _dialog_lock:
            _dialogs.pop(key, None)
        context["dialog"] = []
    else:
        answer, sources = llm.answer(context, question)
        if sources is None:
            context.update(chat_error=answer, question=question)
        else:
            turn = {"question": question, "answer": answer, "sources": sources}
            context["dialog"] = [*context["dialog"][-2:], turn]
            with _dialog_lock:
                _dialogs[key] = (monotonic(), context["dialog"])
                _dialogs.move_to_end(key)
                if len(_dialogs) > 256:
                    _dialogs.popitem(last=False)
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(request, "_assistant_card.html", context)
    keys = ("question", "dialog", "chat_error", "service_query")
    chat = {key: context[key] for key in keys if key in context}
    return render_index(request, session, user, today, chat=chat)
