"""Подготовка к дальней поездке и сохранение проверок перед выездом."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError

from app.models import Trip
from app.routers.cars import FormField, TargetCar
from app.routers.pages import CurrentUser, DbSession, Today, page_context, templates
from app.services import llm
from app.services.cars import _whole_number
from app.services.mileage import set_mileage
from app.services.trips import (
    BUDGET_FIELDS,
    CHECKS,
    add_check,
    calculate_budget,
    trip_plan,
    validate_budget,
    validate_completion,
    validate_trip,
)

router = APIRouter(prefix="/cars/{car_id}/trips")


def get_trip(car: TargetCar, trip_id: int) -> Trip:
    for trip in car.trips:
        if trip.id == trip_id:
            return trip
    raise HTTPException(status_code=404)


TargetTrip = Annotated[Trip, Depends(get_trip)]


def active_trip(trip: TargetTrip) -> Trip:
    if trip.completed_on:
        raise HTTPException(status_code=409, detail="Поездка уже завершена")
    return trip


ActiveTrip = Annotated[Trip, Depends(active_trip)]


def trip_context(session: DbSession, user: CurrentUser, today: Today) -> dict:
    return page_context("maintenance", session, user, today)


Context = Annotated[dict, Depends(trip_context)]


def trip_values(
    start_date: FormField = "",
    return_date: FormField = "",
    distance_km: FormField = "",
    mileage: FormField = "",
    fuel_rate: FormField = "",
    fuel_price: FormField = "",
    tolls: FormField = "",
    lodging: FormField = "",
    reserve: FormField = "",
) -> dict:
    return {
        "start_date": start_date,
        "return_date": return_date,
        "distance_km": distance_km,
        "mileage": mileage,
        "fuel_rate": fuel_rate,
        "fuel_price": fuel_price,
        "tolls": tolls,
        "lodging": lodging,
        "reserve": reserve,
    }


Values = Annotated[dict, Depends(trip_values)]


def budget_preview(values):
    budget, errors = validate_budget(values)
    distance = _whole_number(str(values["distance_km"]))
    if errors:
        return {"budget_hint": next(iter(errors.values()))}
    if budget and not distance:
        return {"budget_hint": "Укажите расстояние за всю поездку."}
    return {"budget": calculate_budget(distance, budget) if distance else None}


@router.post("/budget")
def preview_trip_budget(request: Request, car: TargetCar, values: Values):
    return templates.TemplateResponse(
        request, "_trip_budget.html", budget_preview(values)
    )


def render_form(request, context, trip=None, values=None, errors=None):
    if values is None:
        values = {
            "start_date": trip.start_date if trip else "",
            "return_date": trip.return_date if trip and trip.return_date else "",
            "distance_km": trip.distance_km if trip else "",
            "mileage": context["car"].mileage,
            **(trip.budget if trip else {}),
        }
    context.update(
        trip=trip,
        values=values,
        errors=errors or {},
        budget_fields=BUDGET_FIELDS,
        budget_open=bool(trip) or any(values.get(k) for k in BUDGET_FIELDS),
        **budget_preview(values),
    )
    return templates.TemplateResponse(
        request, "trip.html", context, status_code=422 if errors else 200
    )


@router.get("/new")
def new_trip(request: Request, car: TargetCar, context: Context):
    return render_form(request, context)


def save_trip(request, session, car, context, values, trip=None):
    fields, errors = validate_trip(values, car)
    creating = trip is None
    if creating:
        slots = {1, 2} - {other.slot for other in car.active_trips}
        if not slots:
            errors["limit"] = (
                "Уже сохранены две поездки. Завершите или удалите одну из них."
            )
    if errors:
        return render_form(request, context, trip, values, errors)

    if creating:
        trip = Trip(car_id=car.id, slot=min(slots))
        session.add(trip)
    trip.start_date = fields["start_date"]
    trip.return_date = fields["return_date"]
    trip.distance_km = fields["distance_km"]
    trip.mileage = fields["mileage"]
    trip.budget = fields["budget"]
    if trip.mileage != car.mileage or car.mileage_date != context["today"]:
        set_mileage(car, trip.mileage, context["today"], "manual")

    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        if not creating or not any(t.slot == trip.slot for t in car.trips):
            raise
        return render_form(
            request,
            context,
            values=values,
            errors={
                "limit": "Список поездок изменился. Проверьте сохранённые поездки."
            },
        )
    return RedirectResponse(f"/cars/{car.id}/trips/{trip.id}", status_code=303)


@router.post("/new")
def create_trip(
    request: Request,
    session: DbSession,
    car: TargetCar,
    context: Context,
    values: Values,
):
    return save_trip(request, session, car, context, values)


@router.get("/{trip_id}")
def show_trip(request: Request, trip: TargetTrip, context: Context):
    return render_trip(request, trip, context)


@router.post("/{trip_id}/advice")
def get_trip_advice(request: Request, trip: ActiveTrip, context: Context):
    return render_trip(request, trip, context, advice=True)


def render_trip(request, trip, context, *, advice=False):
    context["trip"] = trip
    context["budget"] = calculate_budget(trip.distance_km, trip.budget)
    if trip.completed_on:
        context.update(
            actual_km=trip.end_km - trip.start_km,
            saved_checks=CHECKS | trip.custom_checks,
        )
    else:
        context.update(
            trip_plan(context["plan"], trip, context["car"].mileage, context["today"])
        )
        if advice:
            context["advice"], context["advice_links"] = llm.trip_advice(context)
    return templates.TemplateResponse(
        request,
        "trip.html",
        context,
        status_code=422
        if context.get("check_error") or context.get("finish_errors")
        else 200,
    )


@router.get("/{trip_id}/edit")
def edit_trip(request: Request, trip: ActiveTrip, context: Context):
    return render_form(request, context, trip)


@router.post("/{trip_id}/edit")
def update_trip(
    request: Request,
    session: DbSession,
    car: TargetCar,
    trip: ActiveTrip,
    context: Context,
    values: Values,
):
    return save_trip(request, session, car, context, values, trip)


@router.post("/{trip_id}/checks")
def update_checks(
    request: Request,
    session: DbSession,
    trip: ActiveTrip,
    checked: Annotated[list[str] | None, Form()] = None,
):
    checked = checked or []
    options = CHECKS | trip.custom_checks
    if set(checked) - options.keys():
        raise HTTPException(status_code=422, detail="Неизвестный пункт проверки")
    trip.checks = [code for code in options if code in checked]
    session.commit()
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            request, "_trip_checks.html", {"trip": trip, "refresh_remaining": True}
        )
    return back_to_checks(trip)


def back_to_checks(trip: Trip):
    return RedirectResponse(
        f"/cars/{trip.car_id}/trips/{trip.id}#checks", status_code=303
    )


@router.post("/{trip_id}/checks/add")
def add_trip_check(
    request: Request,
    session: DbSession,
    trip: ActiveTrip,
    context: Context,
    title: FormField = "",
):
    if error := add_check(trip, title):
        context.update(check_error=error, check_title=title)
        return show_trip(request, trip, context)
    session.commit()
    return back_to_checks(trip)


@router.post("/{trip_id}/checks/remove")
def remove_trip_check(session: DbSession, trip: ActiveTrip, key: FormField = ""):
    if key not in trip.custom_checks:
        raise HTTPException(status_code=404)
    trip.custom_checks = {k: v for k, v in trip.custom_checks.items() if k != key}
    trip.checks = [code for code in trip.checks if code != key]
    session.commit()
    return back_to_checks(trip)


@router.post("/{trip_id}/complete")
def complete_trip(
    request: Request,
    session: DbSession,
    car: TargetCar,
    trip: ActiveTrip,
    context: Context,
    completed_on: FormField = "",
    start_km: FormField = "",
    end_km: FormField = "",
    expenses: FormField = "",
    update_car: FormField = "",
):
    values = {
        "completed_on": completed_on,
        "start_km": start_km,
        "end_km": end_km,
        "expenses": expenses,
        "update_car": update_car == "1",
    }
    today = context["today"]
    fields, errors = validate_completion(values, trip, car, today)
    if errors:
        context.update(finish_values=values, finish_errors=errors)
        return show_trip(request, trip, context)

    trip.completed_on = fields["completed_on"]
    trip.start_km = fields["start_km"]
    trip.end_km = fields["end_km"]
    trip.expenses = fields["expenses"]
    trip.slot = None
    if values["update_car"] and (
        trip.end_km != car.mileage or car.mileage_date != today
    ):
        set_mileage(car, trip.end_km, today, "manual")
    session.commit()
    return RedirectResponse(f"/cars/{car.id}/trips/{trip.id}", status_code=303)


@router.post("/{trip_id}/delete")
def delete_trip(session: DbSession, trip: TargetTrip):
    session.delete(trip)
    session.commit()
    return RedirectResponse("/#trips", status_code=303)
