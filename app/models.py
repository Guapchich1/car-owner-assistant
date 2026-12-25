"""Таблицы базы данных: пользователи, машины, журнал работ, показания пробега,
анкета, поездки и VIN."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    select,
)
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from app.db import Base

# В Москве круглый год UTC+3: летнего времени нет с 2014 года.
# ZoneInfo("Europe/Moscow") на Windows без пакета tzdata не работает.
MSK = timezone(timedelta(hours=3))


def msk_today() -> date:
    """Сегодняшняя дата по Москве."""
    return datetime.now(MSK).date()


# Категории работ в журнале; названия — WORK_TYPES в app/routers/pages.py
CATEGORIES = ("oil", "filters", "brakes", "tires", "diagnostic", "other")

# Источник записи журнала: код в базе → название в интерфейсе
RECORD_SOURCES = {
    "manual": "Добавлено вручную",
    "apipoint": "Из истории apipoint",
    "pdf_report": "Из PDF-отчёта",
    "work_order": "Из заказ-наряда",
}

# Откуда показание пробега: машину добавили, пользователь подтвердил оценку,
# ввёл пробег сам (в том числе при правке машины), пробег взят из записи журнала
MILEAGE_SOURCES = ("car_added", "confirmed", "manual", "journal")

# Коробки передач: код в базе → название в интерфейсе
GEARBOXES = {
    "manual": "МКПП",
    "automatic": "АКПП",
    "cvt": "Вариатор",
    "robot": "Робот",
}

# Варианты ответов анкеты: код в базе → название в интерфейсе.
# Для 4.1: None — вопрос пропущен, unknown — «не знаю», none — «ничего из этого».

# Один вариант ответа: в базе — строка с CHECK
TRIP_FREQUENCIES = {
    "daily": "Почти каждый день",
    "few_week": "Несколько раз в неделю",
    "weekly": "Раз в неделю",
    "rare": "Реже",
    "unknown": "Не знаю",
}
TRIP_LENGTHS = {
    "under_5": "До 5 км",
    "5_20": "5–20 км",
    "20_50": "20–50 км",
    "over_50": "Больше 50 км",
    "unknown": "Не знаю",
}
ROAD_MIXES = {
    "city_jams": "Город, часто пробки",
    "city_free": "Город, пробки редко",
    "mixed": "Город и трасса поровну",
    "highway": "В основном трасса",
    "unknown": "Не знаю",
}
LONG_TRIPS = {
    "never": "Никогда",
    "rare": "1–2 раза в год",
    "several": "Несколько раз в год",
    "monthly": "Раз в месяц и чаще",
    "unknown": "Не знаю",
}
LONG_TRIP_DISTANCES = {
    "200_500": "200–500 км",
    "500_1000": "500–1000 км",
    "over_1000": "Больше 1000 км",
    "unknown": "Не знаю",
}
SERVICE_HISTORIES = {
    "full": "Есть полная",
    "partial": "Есть частичная",
    "none": "Нет",
    "unknown": "Не знаю",
}
# Период, за который пользователь указал пробег
MILEAGE_PERIODS = {
    "week": "в неделю",
    "month": "в месяц",
    "year": "в год",
}
REMINDER_KM = (500, 1000, 2000, 3000)
REMINDER_MONTHS = (1, 2, 3)
MAX_MONTHLY_KM = 30_000

# Несколько вариантов ответа: в базе — JSON-список кодов, проверяет сервер
PURPOSES = {
    "work": "Работа",
    "study": "Учёба",
    "family": "Семейные дела",
    "travel": "Путешествия",
    "dacha": "Дача",
    "taxi_delivery": "Такси или доставка",
}
CONDITIONS = {
    "bad_roads": "Плохие и грунтовые дороги",
    "dust": "Пыль",
    "frost": "Морозы",
    "heat": "Жара",
    "heavy_loads": "Тяжёлые грузы",
    "trailer": "Прицеп",
    "long_idle": "Простои больше месяца",
    "none": "Ничего из этого",
    "unknown": "Не знаю",
}
SERVICE_TRIGGERS = {
    "mileage": "По пробегу",
    "time": "По времени",
    "schedule": "По регламенту",
    "dashboard": "По индикатору на панели",
    "mechanic": "По совету мастера",
    "symptoms": "Когда что-то не так",
    "unknown": "Не знаю",
}
SERVICE_PLACES = {
    "dealer": "У дилера",
    "independent": "В независимом сервисе",
    "private": "У частного мастера",
    "self": "Сам",
    "unknown": "Не знаю",
}
SELF_CHECKS = {
    "oil": "Масло",
    "coolant": "Охлаждающая жидкость",
    "tires": "Давление в шинах",
    "lights": "Свет",
    "brake_fluid": "Тормозная жидкость",
    "none": "Ничего",
    "unknown": "Не знаю",
}
CONCERNS = {
    "noises": "Посторонние шумы",
    "vibration": "Вибрация",
    "brakes": "Тормоза",
    "warning_lights": "Индикаторы на панели",
    "leaks": "Подтёки",
    "starting": "Запуск двигателя",
    "consumption": "Расход топлива или масла",
    "steering": "Руль и подвеска",
    "none": "Ничего",
    "unknown": "Не знаю",
}


def _one_of(column: str, values) -> str:
    """Условие CHECK: значение колонки — из списка."""
    listed = ", ".join(f"'{v}'" if isinstance(v, str) else str(v) for v in values)
    return f"{column} IN ({listed})"


class User(Base):
    """Пользователь: логин хранится так, как он введён, пароль — только хешем."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(30))
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )

    sessions: Mapped[list["UserSession"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


# Логин уникален без учёта регистра: Arsen и arsen — один и тот же логин
Index("uq_users_username_lower", func.lower(User.username), unique=True)


class UserSession(Base):
    """Сессия входа. В базе только хеш токена: сам токен есть лишь в cookie."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)  # UTC без часового пояса
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )

    user: Mapped[User] = relationship(back_populates="sessions")


class CarPhoto(Base):
    """Фото автомобиля, доступное владельцу."""

    __tablename__ = "car_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    car_id: Mapped[int] = mapped_column(
        ForeignKey("cars.id", ondelete="CASCADE"), index=True
    )
    jpeg: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    is_cover: Mapped[bool] = mapped_column(Boolean, server_default=false())


class Car(Base):
    """Машина пользователя."""

    __tablename__ = "cars"
    __table_args__ = (
        CheckConstraint(
            "gearbox IN ({})".format(", ".join(f"'{g}'" for g in GEARBOXES)),
            name="ck_cars_gearbox",
        ),
        # У пользователя не больше одной машины; NULL между собой не конфликтуют
        UniqueConstraint("owner_id", name="uq_cars_owner_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # NULL — машина добавлена до появления пользователей: её никто не видит
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL", name="fk_cars_owner_id_users")
    )
    make: Mapped[str] = mapped_column(String(50))  # марка
    model: Mapped[str] = mapped_column(String(50))
    # Поколение и коробка необязательны в базе: у старых записей их нет
    generation: Mapped[str | None] = mapped_column(String(100))
    gearbox: Mapped[str | None] = mapped_column(String(20))  # код из GEARBOXES
    year: Mapped[int] = mapped_column(Integer)
    engine: Mapped[str | None] = mapped_column(String(50))
    # Необязательный и не уникальный: одну машину могут добавить разные
    # пользователи (продали машину, семейная машина)
    vin: Mapped[str | None] = mapped_column(String(17), index=True)
    mileage: Mapped[int] = mapped_column(Integer)  # текущий пробег, км
    # Дата, на которую указан пробег (по Москве); меняется вместе с пробегом
    mileage_date: Mapped[date] = mapped_column(Date, default=msk_today)
    # День, когда на вопрос о пробеге ответили «Позже»: в этот день не спрашиваем
    mileage_prompt_hidden_on: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )
    cover_photo_id: Mapped[int | None] = column_property(
        select(CarPhoto.id)
        .where(CarPhoto.car_id == id)
        .order_by(CarPhoto.is_cover.desc(), CarPhoto.id)
        .limit(1)
        .correlate_except(CarPhoto)
        .scalar_subquery()
    )

    records: Mapped[list["ServiceRecord"]] = relationship(
        back_populates="car",
        cascade="all, delete-orphan",
        order_by="ServiceRecord.date",
    )
    survey: Mapped["CarSurvey | None"] = relationship(
        back_populates="car", cascade="all, delete-orphan"
    )
    readings: Mapped[list["MileageReading"]] = relationship(
        back_populates="car",
        cascade="all, delete-orphan",
        order_by="[MileageReading.date, MileageReading.id]",
    )
    trips: Mapped[list["Trip"]] = relationship(
        cascade="all, delete-orphan", order_by="[Trip.start_date, Trip.id]"
    )

    @property
    def active_trips(self) -> list["Trip"]:
        return [trip for trip in self.trips if trip.completed_on is None]


class Trip(Base):
    """Подготовка к поездке. Пробег при сохранении не включает саму поездку."""

    __tablename__ = "trips"
    __table_args__ = (
        # У завершённых поездок slot = NULL. Уникальность действует только для активных.
        CheckConstraint("slot IN (1, 2)", name="ck_trips_slot"),
        CheckConstraint(
            "(slot IS NOT NULL AND completed_on IS NULL AND start_km IS NULL AND end_km IS NULL) OR "
            "(slot IS NULL AND completed_on IS NOT NULL AND completed_on >= start_date "
            "AND start_km IS NOT NULL AND end_km IS NOT NULL AND start_km >= 0 AND end_km >= start_km)",
            name="ck_trips_completion",
        ),
        UniqueConstraint("car_id", "slot", name="uq_trips_car_slot"),
        CheckConstraint("distance_km > 0", name="ck_trips_distance"),
        CheckConstraint("mileage >= 0", name="ck_trips_mileage"),
        CheckConstraint("return_date >= start_date", name="ck_trips_dates"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    car_id: Mapped[int] = mapped_column(ForeignKey("cars.id", ondelete="CASCADE"))
    slot: Mapped[int | None]
    start_date: Mapped[date]
    return_date: Mapped[date | None]
    distance_km: Mapped[int]
    mileage: Mapped[int]
    checks: Mapped[list[str]] = mapped_column(JSON, default=list)
    custom_checks: Mapped[dict[str, str]] = mapped_column(
        JSON, default=dict, server_default="{}"
    )
    completed_on: Mapped[date | None]
    start_km: Mapped[int | None]
    end_km: Mapped[int | None]
    expenses: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    budget: Mapped[dict[str, str]] = mapped_column(
        JSON, default=dict, server_default="{}"
    )


class ServiceRecord(Base):
    """Запись журнала: выполненная работа и её стоимость."""

    __tablename__ = "service_records"
    __table_args__ = (
        CheckConstraint(
            "category IN ({})".format(", ".join(f"'{c}'" for c in CATEGORIES)),
            name="ck_service_records_category",
        ),
        CheckConstraint(
            _one_of("source", RECORD_SOURCES), name="ck_service_records_source"
        ),
        UniqueConstraint("car_id", "document_hash", name="uq_record_car_document"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    car_id: Mapped[int] = mapped_column(
        ForeignKey("cars.id", ondelete="CASCADE"), index=True
    )
    date: Mapped[date] = mapped_column(Date)
    mileage: Mapped[int] = mapped_column(Integer)  # пробег на момент работы, км
    category: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(200))  # название работы
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))  # стоимость, рубли
    document_hash: Mapped[str | None] = mapped_column(String(64))
    service: Mapped[str | None] = mapped_column(String(200))  # где выполнено
    note: Mapped[str | None] = mapped_column(Text)  # примечание
    # Откуда запись: код из RECORD_SOURCES
    source: Mapped[str] = mapped_column(
        String(20), default="manual", server_default="manual"
    )
    # Работы регламента, сделанные в этой записи: коды из справочника.
    # Только по ним план ТО узнаёт, когда работу делали; категория — для расходов
    works: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    work_items: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True))

    car: Mapped[Car] = relationship(back_populates="records")


class MileageReading(Base):
    """Показание пробега: по ним считаем средний пробег в день и оценку на сегодня."""

    __tablename__ = "mileage_readings"
    __table_args__ = (
        CheckConstraint(
            _one_of("source", MILEAGE_SOURCES), name="ck_mileage_readings_source"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    car_id: Mapped[int] = mapped_column(
        ForeignKey("cars.id", ondelete="CASCADE"), index=True
    )
    date: Mapped[date] = mapped_column(Date)  # дата показания по Москве
    mileage: Mapped[int] = mapped_column(Integer)  # км
    source: Mapped[str] = mapped_column(String(20))  # код из MILEAGE_SOURCES
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )

    car: Mapped[Car] = relationship(back_populates="readings")


class CarSurvey(Base):
    """Анкета об использовании: одна строка на машину.

    Строки нет — анкету не заполняли или пропустили. Сведения о последнем ТО —
    со слов владельца: в журнал работ они не попадают.
    """

    __tablename__ = "car_surveys"
    __table_args__ = (
        CheckConstraint(
            _one_of("trip_frequency", TRIP_FREQUENCIES),
            name="ck_car_surveys_trip_frequency",
        ),
        CheckConstraint(
            f"monthly_km BETWEEN 0 AND {MAX_MONTHLY_KM}",
            name="ck_car_surveys_monthly_km",
        ),
        CheckConstraint("mileage_amount >= 0", name="ck_car_surveys_mileage_amount"),
        CheckConstraint(
            _one_of("mileage_period", MILEAGE_PERIODS),
            name="ck_car_surveys_mileage_period",
        ),
        CheckConstraint(
            _one_of("trip_length", TRIP_LENGTHS), name="ck_car_surveys_trip_length"
        ),
        CheckConstraint(
            _one_of("road_mix", ROAD_MIXES), name="ck_car_surveys_road_mix"
        ),
        CheckConstraint(
            _one_of("long_trips", LONG_TRIPS), name="ck_car_surveys_long_trips"
        ),
        CheckConstraint(
            _one_of("long_trip_distance", LONG_TRIP_DISTANCES),
            name="ck_car_surveys_long_trip_distance",
        ),
        CheckConstraint(
            "last_service_mileage >= 0", name="ck_car_surveys_last_service_mileage"
        ),
        CheckConstraint(
            _one_of("service_history", SERVICE_HISTORIES),
            name="ck_car_surveys_service_history",
        ),
        CheckConstraint(
            _one_of("reminder_km", REMINDER_KM), name="ck_car_surveys_reminder_km"
        ),
        CheckConstraint(
            _one_of("reminder_months", REMINDER_MONTHS),
            name="ck_car_surveys_reminder_months",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    car_id: Mapped[int] = mapped_column(
        ForeignKey("cars.id", ondelete="CASCADE"), unique=True
    )

    # Поездки
    purposes: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    purposes_other: Mapped[str | None] = mapped_column(String(200))
    trip_frequency: Mapped[str | None] = mapped_column(String(20))
    # Оценка пробега за месяц, отдельно от cars.mileage. Для расчётов — только она;
    # mileage_amount и mileage_period нужны, чтобы показать ввод таким, каким он был
    monthly_km: Mapped[int | None] = mapped_column(Integer)
    mileage_amount: Mapped[int | None] = mapped_column(Integer)
    mileage_period: Mapped[str | None] = mapped_column(String(10))
    trip_length: Mapped[str | None] = mapped_column(String(20))
    road_mix: Mapped[str | None] = mapped_column(String(20))
    long_trips: Mapped[str | None] = mapped_column(String(20))
    long_trip_distance: Mapped[str | None] = mapped_column(String(20))

    # Условия эксплуатации
    conditions: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    conditions_other: Mapped[str | None] = mapped_column(String(200))

    # Обслуживание
    service_triggers: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    service_triggers_other: Mapped[str | None] = mapped_column(String(200))
    service_places: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    service_places_other: Mapped[str | None] = mapped_column(String(200))
    last_service_date: Mapped[date | None] = mapped_column(Date)
    last_service_mileage: Mapped[int | None] = mapped_column(Integer)
    # Коды из CATEGORIES, кроме other: вместо него — текст last_service_works_other
    last_service_works: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    last_service_works_other: Mapped[str | None] = mapped_column(String(200))
    # Дата и пробег последнего ТО указаны примерно
    last_service_approximate: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    service_history: Mapped[str | None] = mapped_column(String(20))
    self_checks: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    self_checks_other: Mapped[str | None] = mapped_column(String(200))

    # Предпочтения
    reminder_km: Mapped[int | None] = mapped_column(Integer)
    reminder_months: Mapped[int | None] = mapped_column(Integer)
    concerns: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    concerns_other: Mapped[str | None] = mapped_column(String(200))

    # Показывает, насколько устарела оценка monthly_km
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )

    car: Mapped[Car] = relationship(back_populates="survey")


class VinDecode(Base):
    """Расшифровка VIN от apipoint — общая для всех пользователей.

    Запрос платный, поэтому VIN запрашиваем один раз. Храним только
    result.vindecode: цена запроса и баланс счёта сюда не попадают.
    """

    __tablename__ = "vin_decodes"

    vin: Mapped[str] = mapped_column(String(17), primary_key=True)
    found: Mapped[bool] = mapped_column(Boolean)  # False — apipoint не нашёл VIN
    response: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )


class VinRequest(Base):
    """Проверка VIN пользователем — для лимита проверок в сутки.

    Учитывается и проверка, ответ на которую взят из vin_decodes: иначе по
    лимиту было бы видно, что этот VIN уже кто-то проверял.
    """

    __tablename__ = "vin_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    vin: Mapped[str] = mapped_column(String(17))
    # Пользователь получил ответ (найден или нет); False — ошибка сервиса
    answered: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    created_at: Mapped[datetime] = mapped_column(  # UTC без часового пояса
        DateTime, server_default=func.current_timestamp()
    )
