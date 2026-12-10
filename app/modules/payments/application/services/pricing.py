"""Цена подписки по действующему тарифу — одна для оплаты, баланса и автопродления.

Спецплан Skrezo (``clinic_custom_plan``), если он есть, заменяет пакеты целиком:
цена и места — из него, и это видят оплата, списание с баланса и автопродление.

Бесплатный кабинет соло-врача цены не имеет: карточка тарифа — с нулём, а цена
для оплаты — 409 ``free_cabinet`` (см. :func:`ensure_paid_cabinet`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ConflictError, NotFoundError, ValidationAppError
from app.modules.payments.domain.periods import MAX_MONTHS, MIN_MONTHS
from app.modules.payments.infrastructure.repositories.plan_repository import PlanRepository
from app.modules.subscriptions.domain.access import is_free_cabinet
from app.modules.subscriptions.infrastructure.repositories.subscription_repository import (
    SubscriptionRepository,
)
from app.modules.tariffs.domain.pricing import PackageDef, compute_clinic_price, package_for
from app.modules.tariffs.infrastructure.repositories.tariff_repository import TariffRepository
from app.shared.db.enums import ClinicType
from app.shared.db.models.clinic import Clinic
from app.shared.db.models.tariff_version import TariffVersion


@dataclass(frozen=True, slots=True)
class PriceQuote:
    """Цена подписки клиники: в месяц и за выбранный срок."""

    monthly_tiyin: int
    months: int
    seats: int | None

    @property
    def total_tiyin(self) -> int:
        return self.monthly_tiyin * self.months


@dataclass(frozen=True, slots=True)
class CustomPlanTerms:
    """Спецплан клиники так, как его видит кабинет."""

    title: str
    seats: int
    monthly_tiyin: int


@dataclass(frozen=True, slots=True)
class TariffCard:
    """Тариф клиники для кабинета: из чего складывается её цена."""

    clinic_type: ClinicType
    #: Пакеты по возрастанию мест; у соло — пусто (цена фиксированная).
    packages: list[PackageDef]
    #: Доплата за место сверх последнего пакета («Сеть»); у соло — ``None``.
    over_price_tiyin: int | None
    #: Мест, по которым считается цена; у соло — ``None``.
    seats: int | None
    #: Цена в месяц; у бесплатного кабинета — 0.
    monthly_tiyin: int
    #: Пакет, в который попадает клиника; ``None`` — соло или мест больше пакетов.
    current_package: str | None
    #: Спецплан Skrezo: заполнен — цена и места из него, пакеты только для справки.
    custom_plan: CustomPlanTerms | None = None
    #: Бесплатный кабинет (соло-врач): цены нет, оплата не принимается.
    free: bool = False


def ensure_paid_cabinet(clinic_type: ClinicType) -> None:
    """409 ``free_cabinet``, если кабинет бесплатный (соло-врач): платить нечего.

    Проверяется до создания платежа и до любого списания с баланса: одиночному
    врачу мимо App Store ничего не продаём (Apple, правило 3.1.3(c)), и отказ
    должен прийти раньше, чем человек увидит страницу оплаты.
    """
    if is_free_cabinet(clinic_type, enabled=settings.solo_free_cabinet):
        raise ConflictError(
            "Кабинет частного врача бесплатный — оплачивать ничего не нужно",
            code="free_cabinet",
        )


class SubscriptionPricing:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._tariffs = TariffRepository(session)
        self._subscriptions = SubscriptionRepository(session)

    async def quote(self, clinic_id: uuid.UUID, months: int) -> PriceQuote:
        """Клиника — пакет по местам (лимит по тарифу либо занятые).

        Бесплатный кабинет — 409 ``free_cabinet``: цены нет, и любое списание
        или страница оплаты начинаются отсюда, так что закрыть их здесь —
        значит закрыть все разом.
        """
        if not MIN_MONTHS <= months <= MAX_MONTHS:
            raise ValidationAppError(
                f"Оплатить можно от {MIN_MONTHS} до {MAX_MONTHS} месяцев",
                code="months_out_of_range",
            )
        card = await self.card(clinic_id)
        if card.free:
            ensure_paid_cabinet(card.clinic_type)
        return PriceQuote(monthly_tiyin=card.monthly_tiyin, months=months, seats=card.seats)

    async def card(self, clinic_id: uuid.UUID) -> TariffCard:
        """Тариф клиники целиком: пакеты, доплата за место и текущая цена.

        Считается тем же правилом, что и цена оплаты: мест — лимит по тарифу
        либо занятые, если занято больше. 409 ``tariff_not_configured`` —
        тариф для типа клиники ещё не заведён.
        """
        clinic = await self._session.get(Clinic, clinic_id)
        if clinic is None:
            raise NotFoundError("Клиника не найдена", code="clinic_not_found")
        if is_free_cabinet(clinic.type, enabled=settings.solo_free_cabinet):
            # Тариф соло для бесплатного кабинета не нужен: цены нет вовсе, и
            # незаведённый тариф не должен давать 409 на экране «Подписка».
            return TariffCard(
                clinic_type=clinic.type,
                packages=[],
                over_price_tiyin=None,
                seats=None,
                monthly_tiyin=0,
                current_package=None,
                free=True,
            )
        version = await self._tariffs.get_current(clinic.type)
        custom = await PlanRepository(self._session).custom_plan(clinic_id)
        if custom is not None:
            # Спецплан не зависит от того, настроены ли публичные пакеты.
            return TariffCard(
                clinic_type=clinic.type,
                packages=await self._packages(version) if version is not None else [],
                over_price_tiyin=(
                    int(version.over_price_tiyin)
                    if version is not None and version.over_price_tiyin
                    else None
                ),
                seats=custom.seats,
                monthly_tiyin=custom.price_tiyin,
                current_package=None,
                custom_plan=CustomPlanTerms(
                    title=custom.title, seats=custom.seats, monthly_tiyin=custom.price_tiyin
                ),
            )
        not_configured = ConflictError(
            "Тариф ещё не настроен — напишите в Skrezo", code="tariff_not_configured"
        )
        if version is None:
            raise not_configured
        if clinic.type is ClinicType.SOLO:
            if not version.price_tiyin:
                raise not_configured
            return TariffCard(
                clinic_type=clinic.type,
                packages=[],
                over_price_tiyin=None,
                seats=None,
                monthly_tiyin=int(version.price_tiyin),
                current_package=None,
            )
        packages = await self._packages(version)
        if not packages or not version.over_price_tiyin:
            raise not_configured
        used, limit = await self._subscriptions.seats(clinic_id)
        seats = max(limit or 0, used, 1)
        current = package_for(packages, seats)
        return TariffCard(
            clinic_type=clinic.type,
            packages=packages,
            over_price_tiyin=int(version.over_price_tiyin),
            seats=seats,
            monthly_tiyin=compute_clinic_price(packages, int(version.over_price_tiyin), seats),
            current_package=current.name if current else None,
        )

    async def _packages(self, version: TariffVersion) -> list[PackageDef]:
        """Пакеты версии тарифа по возрастанию мест."""
        return sorted(
            (
                PackageDef(name=p.name, up_to=p.up_to, price=p.price_tiyin)
                for p in await self._tariffs.list_packages(version.id)
            ),
            key=lambda p: p.up_to,
        )
