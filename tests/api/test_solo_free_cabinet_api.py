"""API-тесты бесплатного кабинета частного врача (клиника типа ``solo``).

Apple не пропускает приложение, пока одиночному пользователю что-то продаётся
мимо App Store (правило 3.1.3(c)). Решение владельца: тариф «Соло-врач»
бесплатный, платят только клиники. Готово, когда соло-кабинет старше 30 дней
открывается и работает без оплаты, а ответ подписки несёт признак ``free``.

Ключевые риски:

* соло-врач с давно кончившимся триалом (до изменения так жили все соло) попадает
  в режим чтения — значит, выход в App Store сорван;
* бесплатный кабинет оказывается урезанным «вечным триалом» (ограничения
  ``permission.in_trial``) и врачу приходится что-то докупать;
* джобы сроков и оплаты по-прежнему пишут соло «триал кончился», «оплатите»,
  переводят его в ``trial_expired``/``past_due`` или списывают с баланса;
* оплата и пополнение для соло проходят (продажа мимо App Store);
* ручной блок Skrezo перестаёт закрывать соло — решение команды должно работать;
* соло, которого менеджер перевёл в клинику, остаётся бесплатным навсегда
  (``active`` без даты конца) вместо обычного триала клиники;
* кеш состояния прошлой версии (без признака) на секунды деплоя закрывает соло.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import orjson
from httpx import AsyncClient
from sqlalchemy import select, update

from app.modules.access.application.services.subscription_policy import (
    CLINIC_STATE_CACHE,
    SubscriptionPolicy,
)
from app.modules.access.infrastructure.repositories.subscription_policy_repository import (
    SubscriptionPolicyRepository,
)
from app.modules.payments.application.services.ledger_service import LedgerService
from app.modules.payments.application.use_cases.autopay import AutopaySubscriptionsUseCase
from app.modules.subscriptions.application.use_cases.expire_paid_periods import (
    ExpirePaidPeriodsUseCase,
)
from app.modules.subscriptions.application.use_cases.expire_trials import ExpireTrialsUseCase
from app.modules.subscriptions.application.use_cases.manage_subscription import (
    ManageSubscriptionUseCase,
)
from app.modules.subscriptions.application.use_cases.sync_free_cabinets import (
    SyncFreeCabinetsUseCase,
)
from app.modules.subscriptions.application.use_cases.warn_trial_ending import (
    WarnTrialEndingUseCase,
)
from app.modules.subscriptions.infrastructure.repositories.subscription_repository import (
    SubscriptionRepository,
)
from app.shared.db.enums import ClinicType, SubscriptionStatus
from app.shared.db.models.clinic import Clinic
from app.shared.db.models.clinic_wallet import ClinicWallet
from app.shared.db.models.permission import Permission
from app.shared.db.models.platform_payment import PlatformPayment
from app.shared.db.models.subscription import Subscription
from app.shared.db.models.subscription_event import SubscriptionEvent
from tests.conftest import API, Resources, otp_code, otp_login, own_membership_id, working_slot

_phone_seq = itertools.count(1)


def _phone() -> str:
    return f"070091{next(_phone_seq):04d}"


async def _refs(client: AsyncClient) -> tuple[str, str]:
    """(specializationId, cityId) из публичных справочников."""
    spec = (await client.get(f"{API}/specializations")).json()[0]["id"]
    city = (await client.get(f"{API}/cities")).json()[0]["id"]
    return spec, city


async def _register_solo(client: AsyncClient, name: str) -> tuple[str, dict[str, str]]:
    """Соло-врач регистрируется сам (OTP → анкета); вернуть (clinicId, заголовки)."""
    phone = _phone()
    requested = await client.post(f"{API}/auth/otp/request", json={"phone": phone})
    assert requested.status_code == 200, requested.text
    verify = await client.post(
        f"{API}/auth/otp/verify", json={"phone": phone, "code": await otp_code(phone)}
    )
    assert verify.json()["status"] == "registration_required", verify.text
    spec, city = await _refs(client)
    registered = await client.post(
        f"{API}/auth/solo/register",
        json={
            "registrationToken": verify.json()["registrationToken"],
            "fullName": name,
            "specializationId": spec,
            "cityId": city,
        },
    )
    assert registered.status_code == 201, registered.text
    body = registered.json()
    return str(body["activeClinicId"]), {"Authorization": f"Bearer {body['accessToken']}"}


async def _admin_solo(admin_client: AsyncClient) -> tuple[str, str]:
    """Соло, заведённый командой Skrezo; вернуть (clinicId, телефон владельца)."""
    spec, city = await _refs(admin_client)
    phone = _phone()
    created = await admin_client.post(
        f"{API}/admin/clients",
        json={
            "type": "solo",
            "adminFullName": "Соло Старожил",
            "adminPhone": phone,
            "cityId": city,
            "specializationId": spec,
        },
    )
    assert created.status_code == 201, created.text
    return str(created.json()["id"]), phone


async def _make_legacy(
    res: Resources,
    clinic_id: str,
    status: SubscriptionStatus,
    *,
    trial_ends_in: timedelta = timedelta(days=-15),
    period_end_in: timedelta | None = None,
) -> None:
    """Состояние соло до бесплатного кабинета: триал 30 дней от регистрации.

    По умолчанию — кабинету 45 дней, триал кончился 15 дней назад. Кеш
    состояния подписки сбрасывается: в проде то же самое делает TTL.
    """
    now = datetime.now(UTC)
    ends = now + trial_ends_in
    async with res.factory() as session:
        await session.execute(
            update(Subscription)
            .where(Subscription.clinic_id == uuid.UUID(clinic_id))
            .values(
                status=status,
                trial_started_at=ends - timedelta(days=30),
                trial_ends_at=ends,
                current_period_start=(
                    now + period_end_in - timedelta(days=30) if period_end_in else None
                ),
                current_period_end=now + period_end_in if period_end_in else None,
            )
        )
        await session.commit()
    await res.fake.delete(CLINIC_STATE_CACHE.format(clinic_id))


async def _subscription(res: Resources, clinic_id: str) -> Subscription:
    async with res.factory() as session:
        found = (
            await session.execute(
                select(Subscription).where(Subscription.clinic_id == uuid.UUID(clinic_id))
            )
        ).scalar_one()
        return found


async def _events(res: Resources, clinic_id: str) -> list[tuple[Any, Any, Any]]:
    """(from, to, reason) событий подписки клиники в порядке появления."""
    async with res.factory() as session:
        rows = (
            await session.execute(
                select(
                    SubscriptionEvent.from_status,
                    SubscriptionEvent.to_status,
                    SubscriptionEvent.reason,
                )
                .join(Subscription, Subscription.id == SubscriptionEvent.subscription_id)
                .where(Subscription.clinic_id == uuid.UUID(clinic_id))
                .order_by(SubscriptionEvent.created_at)
            )
        ).all()
    return [tuple(r) for r in rows]


async def _book(client: AsyncClient, headers: dict[str, str]) -> int:
    """Записать пациента на приём (мутирующая операция); вернуть код ответа."""
    patient = await client.post(
        f"{API}/clinic/patients",
        headers=headers,
        json={"phone": _phone(), "firstName": "Пациент", "lastName": "Соловьёв"},
    )
    assert patient.status_code == 201, patient.text
    service = await client.post(
        f"{API}/clinic/services", headers=headers, json={"name": "Осмотр", "priceTiyin": 50000}
    )
    assert service.status_code == 201, service.text
    booked = await client.post(
        f"{API}/clinic/appointments",
        headers=headers,
        json={
            "patientId": patient.json()["id"],
            "doctorMembershipId": await own_membership_id(client, headers),
            "scheduledAt": working_slot(),
            "items": [{"serviceId": service.json()["id"], "teeth": [36]}],
        },
    )
    return booked.status_code


def _assert_free(body: dict[str, Any]) -> None:
    """Ответ подписки бесплатного кабинета: без срока, триала и режима чтения."""
    assert body["free"] is True
    assert body["status"] == "active"
    assert body["isTrial"] is False
    assert body["expiresAt"] is None
    assert body["daysLeft"] == 0
    assert body["expired"] is False
    assert body["writesBlocked"] is False
    assert body["currentPeriodStart"] is None
    assert body["currentPeriodEnd"] is None


# ── 1. Новый соло-врач: бесплатный кабинет сразу, без триала ────────────────


async def test_new_solo_gets_free_cabinet_without_trial(
    client: AsyncClient, _resources: Resources
) -> None:
    """Регистрация соло → ``active`` без срока, событие ``solo_free``, признак в ответе."""
    clinic_id, headers = await _register_solo(client, "Соло Новичок")

    resp = await client.get(f"{API}/clinic/subscription", headers=headers)
    assert resp.status_code == 200, resp.text
    _assert_free(resp.json())
    assert resp.json()["seatsLimit"] is None

    subscription = await _subscription(_resources, clinic_id)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.current_period_end is None
    # Триала не было: колонки обязательные, поэтому он нулевой длины.
    assert subscription.trial_started_at == subscription.trial_ends_at
    assert await _events(_resources, clinic_id) == [(None, SubscriptionStatus.ACTIVE, "solo_free")]


async def test_clinic_subscription_is_not_free(
    admin_client: AsyncClient, client: AsyncClient
) -> None:
    """У клиники всё по-прежнему: триал 30 дней, ``free: false``."""
    phone = _phone()
    created = await admin_client.post(
        f"{API}/admin/clients",
        json={
            "type": "clinic",
            "adminFullName": "Владелец Платный",
            "adminPhone": phone,
            "name": "Клиника Платная",
            "businessPhone": "0700000000",
            "seats": 3,
        },
    )
    assert created.status_code == 201, created.text
    headers = await otp_login(client, phone)

    body = (await client.get(f"{API}/clinic/subscription", headers=headers)).json()
    assert body["free"] is False
    assert body["status"] == "trial" and body["isTrial"] is True
    assert body["expiresAt"] is not None and body["daysLeft"] >= 29


# ── 2. Готово: соло старше 30 дней работает без оплаты ──────────────────────


async def test_old_solo_with_expired_trial_works_without_payment(
    admin_client: AsyncClient, client: AsyncClient, _resources: Resources
) -> None:
    """Кабинету 45 дней, триал кончился 15 дней назад, статус ``trial_expired``.

    Ровно так соло-врач жил до бесплатного кабинета — и раньше видел режим
    чтения. Теперь: записи проходят, ответ подписки — бесплатный кабинет.
    """
    clinic_id, phone = await _admin_solo(admin_client)
    await _make_legacy(_resources, clinic_id, SubscriptionStatus.TRIAL_EXPIRED)
    headers = await otp_login(client, phone)

    assert await _book(client, headers) == 201

    resp = await client.get(f"{API}/clinic/subscription", headers=headers)
    assert resp.status_code == 200, resp.text
    _assert_free(resp.json())


async def test_old_solo_past_due_with_ended_period_works(
    admin_client: AsyncClient, client: AsyncClient, _resources: Resources
) -> None:
    """Соло, когда-то оплативший месяц, с давно кончившимся периодом — не в режиме чтения."""
    clinic_id, phone = await _admin_solo(admin_client)
    await _make_legacy(
        _resources,
        clinic_id,
        SubscriptionStatus.PAST_DUE,
        trial_ends_in=timedelta(days=-60),
        period_end_in=timedelta(days=-20),
    )
    headers = await otp_login(client, phone)

    assert await _book(client, headers) == 201
    _assert_free((await client.get(f"{API}/clinic/subscription", headers=headers)).json())


async def test_old_cache_entry_without_free_flag_is_reread(
    admin_client: AsyncClient, client: AsyncClient, _resources: Resources
) -> None:
    """Запись кеша прошлой версии («истёкший триал», без признака) не закрывает соло.

    Без перечитывания соло-врач на секунды деплоя попадал бы в режим чтения.
    """
    clinic_id, phone = await _admin_solo(admin_client)
    await _make_legacy(_resources, clinic_id, SubscriptionStatus.TRIAL)
    headers = await otp_login(client, phone)
    old_payload = {
        "status": "trial",
        "trial_ends_at": (datetime.now(UTC) - timedelta(days=15)).isoformat(),
        "current_period_end": None,
    }
    await _resources.fake.set(CLINIC_STATE_CACHE.format(clinic_id), orjson.dumps(old_payload))

    assert await _book(client, headers) == 201


# ── 3. Не «вечный триал»: ограничения триала на соло не действуют ───────────


async def test_free_cabinet_ignores_trial_feature_restrictions(
    admin_client: AsyncClient, client: AsyncClient, _resources: Resources
) -> None:
    """Функция, выключенная на триале, у бесплатного кабинета работает.

    Статус в БД — даже ``trial`` (соло до сверки): решает тип клиники.
    """
    clinic_id, phone = await _admin_solo(admin_client)
    await _make_legacy(
        _resources, clinic_id, SubscriptionStatus.TRIAL, trial_ends_in=timedelta(days=10)
    )
    headers = await otp_login(client, phone)
    switched = await admin_client.patch(
        f"{API}/admin/trial-features",
        json={"items": [{"key": "patients.view", "inTrial": False}]},
    )
    assert switched.status_code == 200, switched.text
    try:
        resp = await client.get(f"{API}/clinic/patients", headers=headers)
        assert resp.status_code == 200, resp.text
        me = await client.get(f"{API}/auth/me", headers=headers)
        assert "patients.view" in me.json()["permissions"]
    finally:
        async with _resources.factory() as session:
            await session.execute(
                update(Permission).where(Permission.key == "patients.view").values(in_trial=True)
            )
            await session.commit()


# ── 4. Решение Skrezo по-прежнему закрывает соло ────────────────────────────


async def test_manual_block_still_closes_free_cabinet(
    admin_client: AsyncClient, client: AsyncClient
) -> None:
    """Блок команды Skrezo — не оплата: бесплатный кабинет он закрывает как и раньше."""
    clinic_id, phone = await _admin_solo(admin_client)
    headers = await otp_login(client, phone)

    blocked = await admin_client.post(
        f"{API}/admin/clients/{clinic_id}/subscription/block", json={"reason": "нарушение"}
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["free"] is True and blocked.json()["writesBlocked"] is True

    resp = await client.post(
        f"{API}/clinic/patients",
        headers=headers,
        json={"phone": _phone(), "firstName": "Пациент", "lastName": "Блоков"},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"] == "subscription_inactive"

    body = (await client.get(f"{API}/clinic/subscription", headers=headers)).json()
    assert body["free"] is True
    assert body["status"] == "blocked"
    assert body["writesBlocked"] is True


# ── 5. Джобы сроков и оплаты соло не трогают ────────────────────────────────


async def test_billing_jobs_skip_free_cabinet(
    admin_client: AsyncClient, client: AsyncClient, _resources: Resources
) -> None:
    """Ни ``trial_expired``, ни ``past_due``, ни «триал кончается», ни «не хватает»."""
    expired_trial, _ = await _admin_solo(admin_client)
    await _make_legacy(_resources, expired_trial, SubscriptionStatus.TRIAL)
    ending_trial, _ = await _admin_solo(admin_client)
    await _make_legacy(
        _resources, ending_trial, SubscriptionStatus.TRIAL, trial_ends_in=timedelta(days=1)
    )
    ended_period, _ = await _admin_solo(admin_client)
    await _make_legacy(
        _resources,
        ended_period,
        SubscriptionStatus.ACTIVE,
        trial_ends_in=timedelta(days=-60),
        period_end_in=timedelta(days=-1),
    )
    fresh, _ = await _admin_solo(admin_client)  # бесплатный с рождения: active без периода

    async with _resources.factory() as session:
        repo = SubscriptionRepository(session)
        assert await ExpireTrialsUseCase(session, repo).execute() == 0
        assert await WarnTrialEndingUseCase(session, repo).execute(3) == 0
        assert await ExpirePaidPeriodsUseCase(session, repo).execute() == 0
        manage = ManageSubscriptionUseCase(
            session,
            repo,
            SubscriptionPolicy(SubscriptionPolicyRepository(session), _resources.fake),
        )
        report = await AutopaySubscriptionsUseCase(
            session, LedgerService(session), manage
        ).execute()
    assert report.renewed == [] and report.warned == []

    assert (await _subscription(_resources, expired_trial)).status is SubscriptionStatus.TRIAL
    ending = await _subscription(_resources, ending_trial)
    assert ending.trial_warning_sent_at is None
    assert (await _subscription(_resources, ended_period)).status is SubscriptionStatus.ACTIVE
    async with _resources.factory() as session:
        wallet = (
            await session.execute(
                select(ClinicWallet).where(ClinicWallet.clinic_id == uuid.UUID(fresh))
            )
        ).scalar_one_or_none()
    # Автопродление даже не завело соло кошелёк, а значит, и не предупреждало.
    assert wallet is None or wallet.autopay_warned_until is None


# ── 6. Оплата и пополнение соло не предлагаются и не проходят ───────────────


async def test_payments_closed_for_free_cabinet(client: AsyncClient, _resources: Resources) -> None:
    """Цена, оплата подписки, пополнение и оплата с баланса — 409 ``free_cabinet``."""
    clinic_id, headers = await _register_solo(client, "Соло Неплательщик")

    price = await client.get(f"{API}/clinic/subscription/price?months=1", headers=headers)
    assert price.status_code == 409, price.text
    assert price.json()["error"] == "free_cabinet"

    for body in ({"months": 1}, {"amountTiyin": 500000}):
        started = await client.post(
            f"{API}/clinic/subscription/payments", headers=headers, json=body
        )
        assert started.status_code == 409, started.text
        assert started.json()["error"] == "free_cabinet"

    from_balance = await client.post(
        f"{API}/clinic/subscription/pay-from-balance", headers=headers, json={"months": 1}
    )
    assert from_balance.status_code == 409, from_balance.text
    assert from_balance.json()["error"] == "free_cabinet"

    # Экран тарифа: цены нет, сменить нечего — без 409 «тариф не настроен».
    packages = await client.get(f"{API}/clinic/subscription/packages", headers=headers)
    assert packages.status_code == 200, packages.text
    assert packages.json()["monthlyTiyin"] == 0
    assert packages.json()["canChange"] is False

    async with _resources.factory() as session:
        payments = (
            await session.execute(
                select(PlatformPayment).where(PlatformPayment.clinic_id == uuid.UUID(clinic_id))
            )
        ).all()
    assert payments == []  # ни одной строки платежа


async def test_admin_credit_to_free_cabinet_does_not_charge(
    admin_client: AsyncClient, _resources: Resources
) -> None:
    """Деньги, внесённые командой, лежат на балансе: продление с баланса не срабатывает."""
    clinic_id, _ = await _admin_solo(admin_client)
    credited = await admin_client.post(
        f"{API}/admin/clients/{clinic_id}/ledger/entries",
        json={"kind": "credit", "amountTiyin": 500000, "comment": "Остаток с платных времён"},
    )
    assert credited.status_code == 201, credited.text

    ledger = (await admin_client.get(f"{API}/admin/clients/{clinic_id}/ledger")).json()
    assert ledger["balanceTiyin"] == 500000
    assert [row["kind"] for row in ledger["list"]] == ["credit"]
    subscription = await _subscription(_resources, clinic_id)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.current_period_end is None


# ── 7. Сверка: соло ↔ клиника после ручного перевода менеджером ─────────────


async def _set_type(res: Resources, clinic_id: str, clinic_type: ClinicType) -> None:
    """Перевод соло ↔ клиника — как его делает менеджер (правкой клиники)."""
    async with res.factory() as session:
        await session.execute(
            update(Clinic)
            .where(Clinic.id == uuid.UUID(clinic_id))
            .values(type=clinic_type, seats_limit=3 if clinic_type is ClinicType.CLINIC else None)
        )
        await session.commit()
    await res.fake.delete(CLINIC_STATE_CACHE.format(clinic_id))


async def _sync(res: Resources) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    async with res.factory() as session:
        result = await SyncFreeCabinetsUseCase(
            session,
            SubscriptionRepository(session),
            SubscriptionPolicy(SubscriptionPolicyRepository(session), res.fake),
        ).execute()
    return result.made_free, result.trials_started


async def test_sync_moves_legacy_solo_to_free_cabinet(
    admin_client: AsyncClient, _resources: Resources
) -> None:
    """Соло, застрявший в ``trial_expired``, становится ``active``; повтор ничего не делает."""
    clinic_id, _ = await _admin_solo(admin_client)
    await _make_legacy(_resources, clinic_id, SubscriptionStatus.TRIAL_EXPIRED)

    made_free, started = await _sync(_resources)
    assert uuid.UUID(clinic_id) in made_free and started == []
    assert (await _subscription(_resources, clinic_id)).status is SubscriptionStatus.ACTIVE
    assert (await _events(_resources, clinic_id))[-1] == (
        SubscriptionStatus.TRIAL_EXPIRED,
        SubscriptionStatus.ACTIVE,
        "solo_free",
    )

    assert await _sync(_resources) == ([], [])  # идемпотентно


async def test_solo_converted_to_clinic_gets_regular_trial_and_pays_again(
    admin_client: AsyncClient, client: AsyncClient, _resources: Resources
) -> None:
    """Менеджер перевёл соло в клинику → обычный триал 30 дней, дальше — оплата.

    Без сверки бывший соло остался бы ``active`` без даты конца — полный доступ
    бессрочно и бесплатно.
    """
    clinic_id, phone = await _admin_solo(admin_client)
    headers = await otp_login(client, phone)
    await _set_type(_resources, clinic_id, ClinicType.CLINIC)

    # Сразу после перевода клиника уже не бесплатная: оплата не отвергается как free_cabinet.
    before = (await client.get(f"{API}/clinic/subscription", headers=headers)).json()
    assert before["free"] is False
    price = await client.get(f"{API}/clinic/subscription/price?months=1", headers=headers)
    assert price.json().get("error") != "free_cabinet", price.text

    made_free, started = await _sync(_resources)
    assert made_free == [] and started == [uuid.UUID(clinic_id)]

    body = (await client.get(f"{API}/clinic/subscription", headers=headers)).json()
    assert body["free"] is False
    assert body["status"] == "trial" and body["isTrial"] is True
    assert body["expiresAt"] is not None and body["daysLeft"] >= 29
    assert (await _events(_resources, clinic_id))[-1] == (
        SubscriptionStatus.ACTIVE,
        SubscriptionStatus.TRIAL,
        "solo_to_clinic",
    )

    # Триал клиники кончается как обычно — джоба его видит.
    async with _resources.factory() as session:
        await session.execute(
            update(Subscription)
            .where(Subscription.clinic_id == uuid.UUID(clinic_id))
            .values(trial_ends_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await session.commit()
        assert await ExpireTrialsUseCase(session, SubscriptionRepository(session)).execute() == 1
    assert await _sync(_resources) == ([], [])  # повторной выдачи триала нет


async def test_paid_solo_converted_to_clinic_keeps_its_period(
    admin_client: AsyncClient, _resources: Resources
) -> None:
    """Соло с периодом, отмеченным Skrezo, после перевода живёт по датам периода, без триала."""
    clinic_id, _ = await _admin_solo(admin_client)
    paid_until = (datetime.now(UTC) + timedelta(days=20)).isoformat()
    activated = await admin_client.post(
        f"{API}/admin/clients/{clinic_id}/subscription/activate", json={"paidUntil": paid_until}
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["free"] is True
    await _set_type(_resources, clinic_id, ClinicType.CLINIC)

    assert await _sync(_resources) == ([], [])
    subscription = await _subscription(_resources, clinic_id)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.current_period_end is not None


async def test_clinic_converted_to_solo_becomes_free(
    admin_client: AsyncClient, client: AsyncClient, _resources: Resources
) -> None:
    """Обратный перевод: клиника на триале → соло — бесплатный кабинет сразу и в данных."""
    phone = _phone()
    created = await admin_client.post(
        f"{API}/admin/clients",
        json={
            "type": "clinic",
            "adminFullName": "Бывшая Клиника",
            "adminPhone": phone,
            "name": "Клиника Уменьшилась",
            "businessPhone": "0700000000",
            "seats": 3,
        },
    )
    assert created.status_code == 201, created.text
    clinic_id = str(created.json()["id"])
    headers = await otp_login(client, phone)
    await _set_type(_resources, clinic_id, ClinicType.SOLO)

    _assert_free((await client.get(f"{API}/clinic/subscription", headers=headers)).json())
    made_free, _ = await _sync(_resources)
    assert made_free == [uuid.UUID(clinic_id)]
    assert (await _events(_resources, clinic_id))[-1] == (
        SubscriptionStatus.TRIAL,
        SubscriptionStatus.ACTIVE,
        "solo_free",
    )
