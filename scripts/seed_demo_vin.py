"""Демо-VIN для показа без платного запроса к apipoint.

Кладёт в vin_decodes расшифровку VIN XTA00000000000000 из примера ответа
tests/fixtures/vindecode_sample.json — только result.vindecode, без цены
запроса и баланса. База — из DATABASE_URL (по умолчанию car_assistant.db).
К apipoint не обращается. Если запись уже есть — ничего не меняет.

Запуск из папки проекта: python scripts/seed_demo_vin.py
"""

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    # Запуск как скрипта: иначе пакет app не найдётся
    sys.path.insert(0, str(ROOT))

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.db import make_engine
from app.models import VinDecode

DEMO_VIN = "XTA00000000000000"
SAMPLE_PATH = ROOT / "tests" / "fixtures" / "vindecode_sample.json"
DEFAULT_URL = "sqlite:///./car_assistant.db"


class NoTables(Exception):
    """В базе нет таблицы vin_decodes: миграции не применены."""


def demo_vindecode() -> dict:
    """result.vindecode из примера ответа: без price и balance."""
    data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    return data["result"]["vindecode"]


def seed(url: str) -> bool:
    """Добавляет демо-расшифровку. True — добавлена, False — уже была."""
    engine = make_engine(url)
    try:
        if not inspect(engine).has_table(VinDecode.__tablename__):
            raise NoTables
        with Session(engine) as session:
            if session.get(VinDecode, DEMO_VIN) is not None:
                return False
            session.add(VinDecode(vin=DEMO_VIN, found=True, response=demo_vindecode()))
            session.commit()
            return True
    finally:
        engine.dispose()


def main() -> int:
    url = os.environ.get("DATABASE_URL", DEFAULT_URL)
    try:
        added = seed(url)
    except NoTables:
        print("В базе нет таблиц. Сначала выполните: python -m alembic upgrade head")
        return 1
    if added:
        print(f"Добавлено: демо-VIN {DEMO_VIN}. Введите его на сайте.")
    else:
        print(f"Уже есть: демо-VIN {DEMO_VIN}, ничего не изменено.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
