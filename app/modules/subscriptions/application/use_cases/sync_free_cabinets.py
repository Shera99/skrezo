"""Use-case: сверить подписки с бесплатным кабинетом соло-врача.

Бесплатен ли кабинет, решают **тип клиники** и переключатель
``SOLO_FREE_CABINET``. Тип меняет менеджер — руками, когда соло-врач обрастает
сотрудниками (или наоборот); переключатель — команда, правкой ``.env`` и
перезапуском. Подписка при этом сама не меняется, и сверка приводит её в
соответствие:

* **бесплатный кабинет включён, клиника — соло** (стала соло, заведена старым
  кодом или раньше платила), а подписка в ``trial``/``trial_expired``/
  ``awaiting_card``/``past_due`` → ``active`` без срока, событие ``solo_free``
  с прежним статусом;
* **бесплатный кабинет выключен, клиника — соло**, а подписка всё ещё
  бесплатный кабинет (``active``, последнее событие ``solo_free``) → прежний
  статус из этого события, даты как были, событие ``solo_free_off``. Соло,
  заведённый сразу бесплатным, получает ``trial`` со своим сроком от
  регистрации. Новый триал не выдаётся: иначе каждое включение и выключение
  дарило бы всем соло ещё 30 дней;
* **соло стал клиникой**, а подписка всё ещё бесплатный кабинет → обычный триал
  клиники от момента сверки, событие ``solo_to_clinic`` (при любом положении
  переключателя). Без этого переведённая клиника жила бы ``active`` без даты
  конца — с полным доступом бессрочно и бесплатно.

Доступ от сверки почти не зависит: политика подписки смотрит на тип клиники и
переключатель сразу. Сверка нужна, чтобы статус в БД не врал админке и
дашборду, а соло после выключения бесплатного кабинета вернулся к оплате.
Воркер запускает её при старте (смена переключателя — это перезапуск) и раз в час.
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
    FREE_CABINET_OFF_REASON,
    FREE_CABINET_REASON,
    SubscriptionRepository,
)
from app.shared.db.enums import SubscriptionStatus
from app.shared.db.models.subscription import Subscription


@dataclass(slots=True)
class FreeCabinetSync:
    """Итог сверки: каким клиникам что сделано."""

    #: Подписки, ставшие бесплатным кабинетом.
    made_free: list[uuid.UUID] = field(default_factory=list)
    #: Бывшие бесплатные кабинеты, получившие обычный триал клиники.
    trials_started: list[uuid.UUID] = field(default_factory=list)
    #: Соло, вернувшиеся к оплате: бесплатный кабинет выключен.
    billing_resumed: list[uuid.UUID] = field(default_factory=list)

    @property
    def changed(self) -> list[uuid.UUID]:
        """Все клиники, чья подписка сменила статус: им сбрасывается кеш доступа."""
        return [*self.made_free, *self.trials_started, *self.billing_resumed]


#: Статусы сроков и оплаты, которые сверка возвращает соло из события ``solo_free``.
_RESUMABLE = frozenset(
    {
        SubscriptionStatus.TRIAL,
        SubscriptionStatus.TRIAL_EXPIRED,
        SubscriptionStatus.AWAITING_CARD,
        SubscriptionStatus.PAST_DUE,
    }
)


def _resumed_state(
    subscription: Subscription, before_free: SubscriptionStatus | None
) -> tuple[SubscriptionStatus, datetime]:
    """Статус и конец триала соло, вернувшегося к оплате.

    Прежний статус — из события ``solo_free``. Его нет (соло заведён сразу
    бесплатным) или он не из статусов сроков и оплаты — ``trial``: соло получает
    тот пробный период, что положен ему с регистрации. Триал нулевой длины
    (так заводил бесплатный кабинет код до переключателя) растягивается до
    обычных ``trial_days`` от начала: «пробного периода не было» — не повод
    сразу закрыть кабинет. Истёкший к этому моменту триал закроет обычная
    джоба ``expire_trials`` — с сообщением владельцу и карточкой команде.
    """
    status = before_free if before_free in _RESUMABLE else SubscriptionStatus.TRIAL
    trial_ends_at = subscription.trial_ends_at
    if status is SubscriptionStatus.TRIAL and trial_ends_at <= subscription.trial_started_at:
        trial_ends_at = subscription.trial_started_at + timedelta(days=settings.trial_days)
    return status, trial_ends_at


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
        """Свести подписки с типами клиник и переключателем; вернуть, кого перевели."""
        moment = now or datetime.now(UTC)
        result = FreeCabinetSync()

        if settings.solo_free_cabinet:
            await self._make_free(result)
        else:
            await self._resume_billing(result)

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
            for clinic_id in result.changed:
                await self._policy.invalidate_clinic(clinic_id)
        return result

    async def _make_free(self, result: FreeCabinetSync) -> None:
        """Бесплатный кабинет включён: соло в статусах сроков и оплаты → ``active``."""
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

    async def _resume_billing(self, result: FreeCabinetSync) -> None:
        """Бесплатный кабинет выключен: соло — к прежним статусу и срокам."""
        for subscription, before_free in await self._subscriptions.claim_paused_free_cabinets():
            status, trial_ends_at = _resumed_state(subscription, before_free)
            await self._subscriptions.resume_billing(
                subscription, status=status, trial_ends_at=trial_ends_at
            )
            await self._subscriptions.add_event(
                subscription_id=subscription.id,
                from_status=SubscriptionStatus.ACTIVE,
                to_status=status,
                reason=FREE_CABINET_OFF_REASON,
            )
            result.billing_resumed.append(subscription.clinic_id)
