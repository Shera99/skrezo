"""Use-case: сверить подписки с бесплатным кабинетом соло-врача.

Бесплатен ли кабинет, решает **тип клиники**, а тип меняет менеджер — руками,
когда соло-врач обрастает сотрудниками (или наоборот). Подписка при этом сама
не меняется, и сверка приводит её в соответствие:

* **клиника стала соло** (или соло заведён старым кодом в окно деплоя), а
  подписка застряла в ``trial``/``trial_expired``/``awaiting_card``/``past_due``
  → ``active`` без срока, событие ``solo_free``;
* **соло стал клиникой**, а подписка всё ещё бесплатный кабинет (``active``,
  последнее событие ``solo_free``) → обычный триал клиники от момента сверки,
  событие ``solo_to_clinic``. Без этого переведённая клиника жила бы ``active``
  без даты конца — с полным доступом бессрочно и бесплатно.

Доступ от сверки не зависит: политика подписки смотрит на тип клиники сразу.
Сверка нужна, чтобы статус в БД не врал админке и дашборду и чтобы бывший
соло-врач получил свои 30 дней триала, а дальше — обычную оплату.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.access.application.services.subscription_policy import SubscriptionPolicy
from app.modules.subscriptions.infrastructure.repositories.subscription_repository import (
    FREE_CABINET_ENDED_REASON,
    FREE_CABINET_REASON,
    SubscriptionRepository,
)
from app.shared.db.enums import SubscriptionStatus


@dataclass(slots=True)
class FreeCabinetSync:
    """Итог сверки: каким клиникам что сделано."""

    #: Подписки, ставшие бесплатным кабинетом.
    made_free: list[uuid.UUID] = field(default_factory=list)
    #: Бывшие бесплатные кабинеты, получившие обычный триал клиники.
    trials_started: list[uuid.UUID] = field(default_factory=list)


class SyncFreeCabinetsUseCase:
    def __init__(
        self,
        session: AsyncSession,
        subscriptions: SubscriptionRepository,
        policy: SubscriptionPolicy | None = None,
    ) -> None:
        self._session = session
        self._subscriptions = subscriptions
        self._policy = policy

    async def execute(self, now: datetime | None = None) -> FreeCabinetSync:
        """Свести подписки с типами клиник; вернуть, кого перевели."""
        moment = now or datetime.now(UTC)
        result = FreeCabinetSync()

        for subscription in await self._subscriptions.claim_free_cabinets_to_normalize():
            from_status = subscription.status
            await self._subscriptions.mark_free(subscription)
            await self._subscriptions.add_event(
                subscription_id=subscription.id,
                from_status=from_status,
                to_status=SubscriptionStatus.ACTIVE,
                reason=FREE_CABINET_REASON,
            )
            result.made_free.append(subscription.clinic_id)

        for subscription in await self._subscriptions.claim_ended_free_cabinets():
            await self._subscriptions.restart_trial(
                subscription,
                started_at=moment,
                ends_at=moment + timedelta(days=settings.trial_days),
            )
            await self._subscriptions.add_event(
                subscription_id=subscription.id,
                from_status=SubscriptionStatus.ACTIVE,
                to_status=SubscriptionStatus.TRIAL,
                reason=FREE_CABINET_ENDED_REASON,
            )
            result.trials_started.append(subscription.clinic_id)

        await self._session.commit()
        # Кеш состояния — после коммита: сброшенный до него кеш успел бы
        # заполниться старым состоянием из ещё не закоммиченной транзакции.
        if self._policy is not None:
            for clinic_id in (*result.made_free, *result.trials_started):
                await self._policy.invalidate_clinic(clinic_id)
        return result
