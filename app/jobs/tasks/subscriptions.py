"""Задачи по расписанию: состояние подписок клиник.

⚠️ Доступ эти задачи **не закрывают**. И конец триала, и конец оплаченного
периода считает политика подписки по датам — упавший воркер не должен раздавать
бесплатный доступ. Задачи приводят статус в БД в соответствие с реальностью
(чтобы админка, дашборд и отчёты не врали) и предупреждают людей.

Бесплатный кабинет соло-врача ни одна из задач сроков и оплаты не трогает;
``sync_free_cabinets`` сводит его подписку с типом клиники после ручного перевода.
"""

from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.core.db import session_factory
from app.jobs.tasks.context import attempt, notifier
from app.modules.access.application.services.subscription_policy import SubscriptionPolicy
from app.modules.access.infrastructure.repositories.subscription_policy_repository import (
    SubscriptionPolicyRepository,
)
from app.modules.clients.application.services.team_card_service import ClientTeamCardService
from app.modules.clients.infrastructure.repositories.client_card_repository import (
    ClientCardRepository,
)
from app.modules.jobs.application.services.job_recorder import JobRunRecorder
from app.modules.subscriptions.application.use_cases.expire_paid_periods import (
    ExpirePaidPeriodsUseCase,
)
from app.modules.subscriptions.application.use_cases.expire_trials import ExpireTrialsUseCase
from app.modules.subscriptions.application.use_cases.sync_free_cabinets import (
    SyncFreeCabinetsUseCase,
)
from app.modules.subscriptions.application.use_cases.warn_period_ending import (
    WarnPeriodEndingUseCase,
)
from app.modules.subscriptions.application.use_cases.warn_trial_ending import (
    WarnTrialEndingUseCase,
)
from app.modules.subscriptions.infrastructure.repositories.subscription_repository import (
    SubscriptionRepository,
)


async def sync_free_cabinets(ctx: dict[str, Any]) -> str:
    """Свести подписки с бесплатным кабинетом соло-врача: тип клиники и переключатель.

    Идёт раньше ``expire_trials``: бывший соло, переведённый в клинику, сначала
    получает свой триал, а уже потом попадает под проверку сроков. Запускается и
    при старте воркера: переключатель ``SOLO_FREE_CABINET`` меняют перезапуском,
    и соло не должны ждать до часа, пока их статус догонит настройку.
    """
    async with JobRunRecorder("sync_free_cabinets", attempt(ctx)) as run:
        async with session_factory() as session:
            redis = ctx.get("redis")
            policy = (
                SubscriptionPolicy(SubscriptionPolicyRepository(session), redis)
                if redis is not None
                else None
            )
            result = await SyncFreeCabinetsUseCase(
                session, SubscriptionRepository(session), policy
            ).execute()
        summary = (
            f"бесплатных кабинетов: {len(result.made_free)}, "
            f"вернулись к оплате: {len(result.billing_resumed)}, "
            f"триалов после перевода в клинику: {len(result.trials_started)}"
        )
        run.note(summary)
        return summary


async def expire_trials(ctx: dict[str, Any]) -> int:
    """Перевести истёкшие триалы в ``trial_expired`` и сообщить об этом.

    Владельцу — сообщение на телефон, команде — карточка клиента в канал.
    """
    async with JobRunRecorder("expire_trials", attempt(ctx)) as run:
        async with session_factory() as session:
            sender = notifier(ctx)
            use_case = ExpireTrialsUseCase(
                session,
                SubscriptionRepository(session),
                sender,
                ClientTeamCardService(ClientCardRepository(session), sender),
            )
            count = await use_case.execute()
        run.note(f"переведено клиник: {count}")
        return count


async def expire_paid_periods(ctx: dict[str, Any]) -> int:
    """Перевести клиники с истёкшим оплаченным периодом в ``past_due``."""
    async with JobRunRecorder("expire_paid_periods", attempt(ctx)) as run:
        async with session_factory() as session:
            use_case = ExpirePaidPeriodsUseCase(
                session, SubscriptionRepository(session), notifier(ctx)
            )
            count = await use_case.execute()
        run.note(f"переведено клиник: {count}")
        return count


async def warn_trial_ending(ctx: dict[str, Any]) -> int:
    """Предупредить владельцев, у кого триал кончается в ближайшие дни."""
    async with JobRunRecorder("warn_trial_ending", attempt(ctx)) as run:
        async with session_factory() as session:
            use_case = WarnTrialEndingUseCase(
                session, SubscriptionRepository(session), notifier(ctx)
            )
            count = await use_case.execute(settings.trial_warning_days)
        run.note(f"предупреждено клиник: {count}")
        return count


async def warn_period_ending(ctx: dict[str, Any]) -> int:
    """Предупредить тех, у кого оплаченный период кончается в ближайшие дни."""
    async with JobRunRecorder("warn_period_ending", attempt(ctx)) as run:
        async with session_factory() as session:
            use_case = WarnPeriodEndingUseCase(
                session, SubscriptionRepository(session), notifier(ctx)
            )
            count = await use_case.execute(settings.trial_warning_days)
        run.note(f"предупреждено клиник: {count}")
        return count
