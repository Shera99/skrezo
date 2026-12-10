"""Прикладной сервис подписок: стартовая подписка при провижининге.

Клиника получает триал: ``trial_started_at = now``, ``trial_ends_at = +30 дней``
(из настроек), карта не требуется. Соло-врач — бесплатный кабинет без триала и
срока (Apple, правило 3.1.3(c): одиночному пользователю мимо App Store ничего не
продаём). Пишет запись подписки и стартовое событие статуса.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.modules.subscriptions.domain.access import is_free_cabinet
from app.modules.subscriptions.infrastructure.repositories.subscription_repository import (
    FREE_CABINET_REASON,
    SubscriptionRepository,
)
from app.shared.db.enums import ClinicType, SubscriptionStatus
from app.shared.db.models.subscription import Subscription


class SubscriptionService:
    def __init__(self, repository: SubscriptionRepository) -> None:
        self._repo = repository

    async def create_for_clinic(
        self, clinic_id: uuid.UUID, clinic_type: ClinicType
    ) -> Subscription:
        """Завести подписку новой клиники: бесплатный кабинет или обычный триал.

        Бесплатный — у соло при включённом ``SOLO_FREE_CABINET``, триал — у всех
        остальных.
        """
        if is_free_cabinet(clinic_type, enabled=settings.solo_free_cabinet):
            return await self.create_free(clinic_id)
        return await self.create_trial(clinic_id)

    async def create_trial(self, clinic_id: uuid.UUID) -> Subscription:
        # 1 месяц бесплатно всем, полный доступ, без карты — card_attach_deadline не ставим.
        now = datetime.now(UTC)
        subscription = await self._repo.create(
            clinic_id=clinic_id,
            status=SubscriptionStatus.TRIAL,
            trial_started_at=now,
            trial_ends_at=now + timedelta(days=settings.trial_days),
        )
        await self._repo.add_event(
            subscription_id=subscription.id,
            from_status=None,
            to_status=SubscriptionStatus.TRIAL,
            reason="provisioned",
        )
        return subscription

    async def create_free(self, clinic_id: uuid.UUID) -> Subscription:
        """Бесплатный кабинет: ``active`` без периода.

        Даты триала записываются обычные (``trial_days`` от регистрации), хотя
        бесплатному кабинету срок не показывается: выключат бесплатный кабинет
        (``SOLO_FREE_CABINET=false``) — соло вернётся к триалу, положенному ему с
        регистрации, а не получит новый. Событие ``solo_free`` нужно сверке: по
        нему она узнаёт кабинет, который потом перевели в клинику или вернули к
        оплате.
        """
        now = datetime.now(UTC)
        subscription = await self._repo.create(
            clinic_id=clinic_id,
            status=SubscriptionStatus.ACTIVE,
            trial_started_at=now,
            trial_ends_at=now + timedelta(days=settings.trial_days),
        )
        await self._repo.add_event(
            subscription_id=subscription.id,
            from_status=None,
            to_status=SubscriptionStatus.ACTIVE,
            reason=FREE_CABINET_REASON,
        )
        return subscription
