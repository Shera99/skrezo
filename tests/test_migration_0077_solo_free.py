"""Тесты миграции 0077: соло-подписки становятся бесплатным кабинетом (и обратно).

Миграция **меняет данные**: ошибка в ней видна только на живых строках, поэтому
здесь отдельный Postgres, схема 0076, засеянные подписки всех видов — и только
потом 0077, как на проде.

Ключевые риски:

* соло в статусе сроков и оплаты (``trial``, ``trial_expired``, ``past_due``)
  остался в нём — админка и дашборд продолжают показывать «триал кончился»;
* миграция задела то, чего не должна: клинику (она платит), решения Skrezo
  (``blocked``) или даты триала и периода (по ним работает downgrade);
* переход не оставил следа в ``subscription_event`` — потом не восстановить, кто
  и откуда стал бесплатным;
* ``downgrade`` не вернул прежние статусы, затёр решение, принятое после
  миграции (блок), или упал на соло, зарегистрированном уже бесплатным.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import _ensure_docker_env

try:  # как в conftest: без Docker тесты пропускаются мягко, а не падают импортом
    from testcontainers.postgres import PostgresContainer
except Exception:  # pragma: no cover
    PostgresContainer = None

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PREV = "0076_clinic_demo"
_REV = "0077_solo_free_cabinet"

# Клиники: соло во всех интересных статусах и одна клиника для контроля.
SOLO_TRIAL = "11111111-0000-0000-0000-000000000001"
SOLO_EXPIRED = "11111111-0000-0000-0000-000000000002"
SOLO_PAST_DUE = "11111111-0000-0000-0000-000000000003"
SOLO_PAID = "11111111-0000-0000-0000-000000000004"
SOLO_BLOCKED = "11111111-0000-0000-0000-000000000005"
SOLO_BLOCKED_LATER = "11111111-0000-0000-0000-000000000006"
CLINIC_EXPIRED = "22222222-0000-0000-0000-000000000001"
# Соло, зарегистрированный уже после миграции (бесплатным с рождения).
SOLO_BORN_FREE = "33333333-0000-0000-0000-000000000001"

_SEED_0076 = f"""
INSERT INTO clinic (id, name, type, lang) VALUES
 ('{SOLO_TRIAL}', 'Соло Триал', 'solo', 'ru'),
 ('{SOLO_EXPIRED}', 'Соло Истёк', 'solo', 'ru'),
 ('{SOLO_PAST_DUE}', 'Соло Просрочка', 'solo', 'ru'),
 ('{SOLO_PAID}', 'Соло Оплачен', 'solo', 'ru'),
 ('{SOLO_BLOCKED}', 'Соло Блок', 'solo', 'ru'),
 ('{SOLO_BLOCKED_LATER}', 'Соло Блок Потом', 'solo', 'ru'),
 ('{CLINIC_EXPIRED}', 'Клиника Истекла', 'clinic', 'ru');

INSERT INTO subscription (id, clinic_id, status, trial_started_at, trial_ends_at,
                          current_period_start, current_period_end) VALUES
 (gen_random_uuid(), '{SOLO_TRIAL}', 'trial',
  '2026-11-20 10:00:00+00', '2026-12-20 10:00:00+00', NULL, NULL),
 (gen_random_uuid(), '{SOLO_EXPIRED}', 'trial_expired',
  '2026-09-01 10:00:00+00', '2026-10-01 10:00:00+00', NULL, NULL),
 (gen_random_uuid(), '{SOLO_PAST_DUE}', 'past_due',
  '2026-07-01 10:00:00+00', '2026-07-31 10:00:00+00',
  '2026-07-31 10:00:00+00', '2026-08-31 10:00:00+00'),
 (gen_random_uuid(), '{SOLO_PAID}', 'active',
  '2026-07-01 10:00:00+00', '2026-07-31 10:00:00+00',
  '2026-11-30 10:00:00+00', '2026-12-30 10:00:00+00'),
 (gen_random_uuid(), '{SOLO_BLOCKED}', 'blocked',
  '2026-07-01 10:00:00+00', '2026-07-31 10:00:00+00', NULL, NULL),
 (gen_random_uuid(), '{SOLO_BLOCKED_LATER}', 'trial_expired',
  '2026-08-01 10:00:00+00', '2026-08-31 10:00:00+00', NULL, NULL),
 (gen_random_uuid(), '{CLINIC_EXPIRED}', 'trial_expired',
  '2026-09-01 10:00:00+00', '2026-10-01 10:00:00+00', NULL, NULL)
"""

# После 0077: соло, заведённый бесплатным, и блок соло командой Skrezo.
_SEED_AFTER = f"""
INSERT INTO clinic (id, name, type, lang) VALUES
 ('{SOLO_BORN_FREE}', 'Соло Бесплатный', 'solo', 'ru');
INSERT INTO subscription (id, clinic_id, status, trial_started_at, trial_ends_at) VALUES
 (gen_random_uuid(), '{SOLO_BORN_FREE}', 'active',
  '2026-12-02 10:00:00+00', '2026-12-02 10:00:00+00');
INSERT INTO subscription_event (id, subscription_id, from_status, to_status, reason)
SELECT gen_random_uuid(), id, NULL, 'active', 'solo_free'
FROM subscription WHERE clinic_id = '{SOLO_BORN_FREE}';
UPDATE subscription SET status = 'blocked' WHERE clinic_id = '{SOLO_BLOCKED_LATER}';
INSERT INTO subscription_event (id, subscription_id, from_status, to_status, reason,
                                created_at)
SELECT gen_random_uuid(), id, 'active', 'blocked', 'manual_block', now() + interval '1 minute'
FROM subscription WHERE clinic_id = '{SOLO_BLOCKED_LATER}'
"""


# ── Инфраструктура ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def migration_pg() -> Iterator[str]:
    """Отдельный Postgres под миграционные тесты; отдаёт URL администратора (БД ``test``)."""
    if PostgresContainer is None:
        pytest.skip("testcontainers/Docker недоступны")
    _ensure_docker_env()
    with PostgresContainer(
        "postgres:16-alpine", username="test", password="test", dbname="test"
    ) as pg:
        host = pg.get_container_host_ip()
        port = pg.get_exposed_port(5432)
        yield f"postgresql+asyncpg://test:test@{host}:{port}/test"


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Запустить alembic отдельным процессом — как это делает деплой."""
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        check=False,
    )


def _must(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]


async def _sql(url: str, statements: str) -> None:
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        for statement in filter(None, (s.strip() for s in statements.split(";"))):
            await conn.execute(text(statement))
    await engine.dispose()


async def _fetch(url: str, query: str) -> list[tuple[Any, ...]]:
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        rows = (await conn.execute(text(query))).all()
    await engine.dispose()
    return [tuple(r) for r in rows]


async def _new_database(admin_url: str, name: str) -> str:
    """Создать пустую БД в контейнере и вернуть URL на неё."""
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await engine.dispose()
    return admin_url.rsplit("/", 1)[0] + f"/{name}"


async def _build(admin_url: str, name: str) -> str:
    """Свежая БД на схеме 0076 с засеянными подписками."""
    url = await _new_database(admin_url, name)
    _must(_alembic(url, "upgrade", _PREV))
    await _sql(url, _SEED_0076)
    return url


async def _statuses(url: str) -> dict[str, str]:
    rows = await _fetch(url, "SELECT clinic_id::text, status::text FROM subscription")
    return {row[0]: row[1] for row in rows}


async def _dates(url: str) -> dict[str, tuple[Any, ...]]:
    rows = await _fetch(
        url,
        "SELECT clinic_id::text, trial_started_at, trial_ends_at, current_period_start, "
        "current_period_end FROM subscription",
    )
    return {row[0]: row[1:] for row in rows}


async def _events(url: str, clinic_id: str) -> list[tuple[Any, ...]]:
    return await _fetch(
        url,
        "SELECT e.from_status::text, e.to_status::text, e.reason FROM subscription_event e "
        "JOIN subscription s ON s.id = e.subscription_id "
        f"WHERE s.clinic_id = '{clinic_id}' ORDER BY e.created_at",
    )


@pytest_asyncio.fixture(scope="module")
async def upgraded(migration_pg: str) -> AsyncIterator[tuple[str, dict[str, tuple[Any, ...]]]]:
    """БД после ``upgrade 0077`` и даты подписок до неё — тесты только читают."""
    url = await _build(migration_pg, "mig0077_upgraded")
    before = await _dates(url)
    _must(_alembic(url, "upgrade", _REV))
    yield url, before


@pytest_asyncio.fixture(scope="module")
async def downgraded(migration_pg: str) -> AsyncIterator[str]:
    """БД: 0076 → 0077 → данные после миграции → ``downgrade`` до 0076."""
    url = await _build(migration_pg, "mig0077_downgraded")
    _must(_alembic(url, "upgrade", _REV))
    await _sql(url, _SEED_AFTER)
    _must(_alembic(url, "downgrade", _PREV))
    yield url


# ── upgrade ─────────────────────────────────────────────────────────────────


async def test_upgrade_makes_solo_billing_statuses_active(
    upgraded: tuple[str, dict[str, tuple[Any, ...]]],
) -> None:
    """Соло в статусах сроков и оплаты → ``active``; блок и клиника не тронуты."""
    url, _ = upgraded
    statuses = await _statuses(url)

    assert statuses[SOLO_TRIAL] == "active"
    assert statuses[SOLO_EXPIRED] == "active"
    assert statuses[SOLO_PAST_DUE] == "active"
    assert statuses[SOLO_BLOCKED_LATER] == "active"
    assert statuses[SOLO_PAID] == "active"  # и был
    assert statuses[SOLO_BLOCKED] == "blocked"  # решение Skrezo
    assert statuses[CLINIC_EXPIRED] == "trial_expired"  # клиника платит


async def test_upgrade_keeps_dates_and_logs_previous_status(
    upgraded: tuple[str, dict[str, tuple[Any, ...]]],
) -> None:
    """Даты триала и периода не меняются; у каждого перехода — событие с прежним статусом."""
    url, before = upgraded
    assert await _dates(url) == before

    assert await _events(url, SOLO_TRIAL) == [("trial", "active", "solo_free")]
    assert await _events(url, SOLO_EXPIRED) == [("trial_expired", "active", "solo_free")]
    assert await _events(url, SOLO_PAST_DUE) == [("past_due", "active", "solo_free")]
    # Статус не менялся — и события нет.
    assert await _events(url, SOLO_PAID) == []
    assert await _events(url, SOLO_BLOCKED) == []
    assert await _events(url, CLINIC_EXPIRED) == []


# ── downgrade ───────────────────────────────────────────────────────────────


async def test_downgrade_restores_previous_statuses(downgraded: str) -> None:
    """Прежний статус — из события ``solo_free``; решения после миграции не затёрты."""
    statuses = await _statuses(downgraded)

    assert statuses[SOLO_TRIAL] == "trial"
    assert statuses[SOLO_EXPIRED] == "trial_expired"
    assert statuses[SOLO_PAST_DUE] == "past_due"
    assert statuses[SOLO_PAID] == "active"
    assert statuses[SOLO_BLOCKED] == "blocked"
    assert statuses[SOLO_BLOCKED_LATER] == "blocked"  # блок после миграции остаётся
    assert statuses[CLINIC_EXPIRED] == "trial_expired"
    assert await _events(downgraded, SOLO_EXPIRED) == [
        ("trial_expired", "active", "solo_free"),
        ("active", "trial_expired", "solo_free_reverted"),
    ]


async def test_downgrade_gives_born_free_solo_the_old_trial(downgraded: str) -> None:
    """Соло, заведённый бесплатным, получает триал 30 дней от регистрации — как до 0077."""
    statuses = await _statuses(downgraded)
    assert statuses[SOLO_BORN_FREE] == "trial"

    started, ends, *_ = (await _dates(downgraded))[SOLO_BORN_FREE]
    assert ends - started == timedelta(days=30)
    assert (await _events(downgraded, SOLO_BORN_FREE))[-1] == (
        "active",
        "trial",
        "solo_free_reverted",
    )


async def test_upgrade_after_downgrade_is_repeatable(migration_pg: str) -> None:
    """Повторный подъём после отката снова делает соло бесплатными (миграция не одноразовая)."""
    url = await _build(migration_pg, "mig0077_roundtrip")
    _must(_alembic(url, "upgrade", _REV))
    _must(_alembic(url, "downgrade", _PREV))
    _must(_alembic(url, "upgrade", _REV))

    statuses = await _statuses(url)
    assert statuses[SOLO_EXPIRED] == "active"
    assert statuses[CLINIC_EXPIRED] == "trial_expired"
