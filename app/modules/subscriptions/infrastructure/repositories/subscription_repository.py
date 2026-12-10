"""Репозиторий подписок (запись; коммит — на стороне транзакции провижининга)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Row, ScalarSelect, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.subscriptions.domain.access import FREE_CLINIC_TYPES, is_free_cabinet
from app.modules.subscriptions.domain.models import SubscriptionContact
from app.shared.db.enums import SubscriptionStatus
from app.shared.db.models.account import Account
from app.shared.db.models.clinic import Clinic
from app.shared.db.models.membership import Membership
from app.shared.db.models.role import Role
from app.shared.db.models.subscription import Subscription
from app.shared.db.models.subscription_event import SubscriptionEvent

#: Причина события, которым подписка становится бесплатным кабинетом. По ней же
#: сверка узнаёт подписку, которую с тех пор никто не оплачивал и не открывал.
FREE_CABINET_REASON = "solo_free"
#: Причина события «бывший бесплатный кабинет получил обычный триал клиники».
FREE_CABINET_ENDED_REASON = "solo_to_clinic"
#: Причина события «бесплатный кабинет выключен (SOLO_FREE_CABINET=false):
#: соло вернулся к прежним статусу и срокам и снова платит».
FREE_CABINET_OFF_REASON = "solo_free_off"

#: Статусы, которые ставит сама система по срокам и оплате. У бесплатного
#: кабинета их быть не должно — сверка переводит его из них в ``active``.
_BILLING_STATUSES = (
    SubscriptionStatus.TRIAL,
    SubscriptionStatus.TRIAL_EXPIRED,
    SubscriptionStatus.AWAITING_CARD,
    SubscriptionStatus.PAST_DUE,
)


def _paid_clinic() -> ColumnElement[bool]:
    """Условие «подписка платной клиники».

    Джобы сроков и оплаты бесплатный кабинет не трогают: без этого условия соло-
    врач с давно кончившимся триалом получил бы ``trial_expired``, карточку
    «конец триала» в канал команды и сообщение «оплатите». Бесплатный кабинет
    выключен (``SOLO_FREE_CABINET=false``) — платят все, условие пустое.
    """
    if not settings.solo_free_cabinet:
        return true()
    return Subscription.clinic_id.in_(
        select(Clinic.id).where(Clinic.type.not_in(FREE_CLINIC_TYPES))
    )


def _latest_event(column: Any) -> ScalarSelect[Any]:
    """Поле последнего события подписки (коррелированный подзапрос по ``Subscription``)."""
    return (
        select(column)
        .where(SubscriptionEvent.subscription_id == Subscription.id)
        .order_by(SubscriptionEvent.created_at.desc())
        .limit(1)
        .scalar_subquery()
    )


class SubscriptionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def by_clinic(self, clinic_id: uuid.UUID, *, fresh: bool = False) -> Subscription | None:
        """Подписка клиники (одна активная запись на клинику).

        ``fresh`` — перечитать из базы, даже если объект уже в сессии: без этого
        сессия отдаёт закешированный снимок, и решение «продлевать ли и с какой
        даты» принималось бы по состоянию до чужого коммита.
        """
        stmt = select(Subscription).where(Subscription.clinic_id == clinic_id)
        if fresh:
            stmt = stmt.execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def is_free_cabinet(self, clinic_id: uuid.UUID) -> bool:
        """Бесплатный ли кабинет у клиники (по типу и переключателю; клиники нет — ``False``)."""
        clinic_type = (
            await self._session.execute(select(Clinic.type).where(Clinic.id == clinic_id))
        ).scalar_one_or_none()
        return clinic_type is not None and is_free_cabinet(
            clinic_type, enabled=settings.solo_free_cabinet
        )

    async def seats(self, clinic_id: uuid.UUID) -> tuple[int, int | None]:
        """(занято мест, лимит по тарифу). Лимит ``None`` — соло, мест не считаем.

        Занято = активные членства, кроме владельца: он не занимает платного
        места. Тот же счёт, что в админке Skrezo, — иначе клиника и команда
        видели бы разные числа и спорили бы о том, кому добавлять места.
        """
        limit = (
            await self._session.execute(select(Clinic.seats_limit).where(Clinic.id == clinic_id))
        ).scalar_one_or_none()
        used = (
            await self._session.execute(
                select(func.count())
                .select_from(Membership)
                .join(Role, Role.id == Membership.role_id)
                .where(
                    Membership.clinic_id == clinic_id,
                    Membership.active.is_(True),
                    Role.is_owner.is_(False),
                )
            )
        ).scalar_one()
        return int(used), limit

    async def create(
        self,
        *,
        clinic_id: uuid.UUID,
        status: SubscriptionStatus,
        trial_started_at: datetime,
        trial_ends_at: datetime,
        card_attach_deadline: datetime | None = None,
    ) -> Subscription:
        subscription = Subscription(
            clinic_id=clinic_id,
            status=status,
            trial_started_at=trial_started_at,
            trial_ends_at=trial_ends_at,
            card_attach_deadline=card_attach_deadline,
        )
        self._session.add(subscription)
        await self._session.flush()
        return subscription

    async def expire_trials(self, now: datetime) -> list[SubscriptionContact]:
        """Перевести триалы с истёкшим сроком в ``trial_expired``.

        Один UPDATE с ``RETURNING`` вместо «выбрать и обновить по одной»: клиник
        может быть много, а условие ``status = 'trial'`` делает операцию
        идемпотентной — повторный прогон ничего не найдёт. Из него же берётся
        список, кому писать: перешедших видит только этот запрос.
        """
        rows = (
            await self._session.execute(
                update(Subscription)
                .where(
                    Subscription.status == SubscriptionStatus.TRIAL,
                    Subscription.trial_ends_at <= now,
                    _paid_clinic(),
                )
                .values(status=SubscriptionStatus.TRIAL_EXPIRED)
                .returning(
                    Subscription.id,
                    Subscription.clinic_id,
                    Subscription.trial_ends_at.label("deadline"),
                )
            )
        ).all()
        return await self._with_owners(rows)

    async def expire_paid_periods(self, now: datetime) -> list[SubscriptionContact]:
        """Перевести оплаченные подписки с истёкшим периодом в ``past_due``.

        Зеркало :meth:`expire_trials` и с той же оговоркой: доступ закрывает не
        этот запрос, а политика подписки по дате ``current_period_end``. Статус
        нужен, чтобы админка, дашборд и отчёты видели должника.

        Условие ``current_period_end IS NOT NULL`` обязательно: ``active`` без
        даты конца периода — запись, сделанная руками, и трогать её джоба не
        должна (``NULL <= now`` в SQL и так не выполнится, но условие говорит об
        этом вслух).
        """
        rows = (
            await self._session.execute(
                update(Subscription)
                .where(
                    Subscription.status == SubscriptionStatus.ACTIVE,
                    Subscription.current_period_end.is_not(None),
                    Subscription.current_period_end <= now,
                    _paid_clinic(),
                )
                .values(status=SubscriptionStatus.PAST_DUE)
                .returning(
                    Subscription.id,
                    Subscription.clinic_id,
                    Subscription.current_period_end.label("deadline"),
                )
            )
        ).all()
        return await self._with_owners(rows)

    async def activate(
        self, clinic_id: uuid.UUID, *, period_start: datetime, period_end: datetime
    ) -> Subscription | None:
        """Отметить оплату: подписка становится ``active`` до ``period_end``.

        Возвращает подписку (или ``None``, если её нет). Событие перехода пишет
        вызывающий use-case — ему видно, из какого статуса пришли.
        """
        subscription = await self.by_clinic(clinic_id)
        if subscription is None:
            return None
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.current_period_start = period_start
        subscription.current_period_end = period_end
        subscription.cancelled_at = None
        # ⚠️ Отметка предупреждения сбрасывается: у нового периода свой конец, и
        # без сброса клиент получил бы предупреждение только про самый первый
        # оплаченный период, а дальше — тишина до момента отключения.
        subscription.period_warning_sent_at = None
        await self._session.flush()
        return subscription

    async def set_status(
        self, clinic_id: uuid.UUID, status: SubscriptionStatus
    ) -> Subscription | None:
        """Перевести подписку в статус вручную (блок Skrezo)."""
        subscription = await self.by_clinic(clinic_id)
        if subscription is None:
            return None
        subscription.status = status
        await self._session.flush()
        return subscription

    async def claim_free_cabinets_to_normalize(self) -> list[Subscription]:
        """Бесплатные кабинеты, застрявшие в статусах сроков и оплаты (под блокировкой).

        Такие появляются, если менеджер перевёл клинику в соло или если соло-врач
        заведён старым кодом в окно деплоя. Доступ они не теряют и так — политика
        смотрит на тип клиники, — но админка, дашборд и ответ подписки не должны
        показывать «триал кончился» тому, кто ничего не должен.

        ``SKIP LOCKED``: второй прогон (ретрай, второй воркер) не ждёт первый и
        не пишет событие перехода дважды.
        """
        stmt = (
            select(Subscription)
            .join(Clinic, Clinic.id == Subscription.clinic_id)
            .where(
                Clinic.type.in_(FREE_CLINIC_TYPES),
                Subscription.status.in_(_BILLING_STATUSES),
            )
            .with_for_update(of=Subscription, skip_locked=True)
        )
        return list((await self._session.execute(stmt)).scalars())

    async def claim_ended_free_cabinets(self) -> list[Subscription]:
        """Подписки клиник, которые уже платные, но всё ещё живут как бесплатный кабинет.

        Признак — статус ``active`` и последнее событие подписки
        ``solo_free``: после перехода в бесплатный кабинет период никто не
        открывал (оплата, отметка Skrezo) и доступ не закрывал. Без этой сверки
        соло-врач, которого менеджер перевёл в клинику, остался бы ``active`` без
        даты конца периода — с полным доступом бессрочно и бесплатно.

        Соло, когда-то оплативший период, сюда не попадает: у него последнее
        событие — оплата, и после перевода он живёт по датам своего периода.

        Только клиники **не** соло — при любом положении переключателя: соло при
        выключенном бесплатном кабинете возвращается к прежним срокам
        (:meth:`claim_paused_free_cabinets`), а не получает новый триал.
        """
        stmt = (
            select(Subscription)
            .join(Clinic, Clinic.id == Subscription.clinic_id)
            .where(
                Subscription.status == SubscriptionStatus.ACTIVE,
                Clinic.type.not_in(FREE_CLINIC_TYPES),
                _latest_event(SubscriptionEvent.reason) == FREE_CABINET_REASON,
            )
            .with_for_update(of=Subscription, skip_locked=True)
        )
        return list((await self._session.execute(stmt)).scalars())

    async def claim_paused_free_cabinets(
        self,
    ) -> list[tuple[Subscription, SubscriptionStatus | None]]:
        """Соло, всё ещё живущие бесплатным кабинетом, и их статус до него (под блокировкой).

        Нужны, когда бесплатный кабинет выключен (``SOLO_FREE_CABINET=false``).
        Признак тот же, что у :meth:`claim_ended_free_cabinets`: ``active`` и
        последнее событие ``solo_free``. Второе значение пары — ``from_status``
        этого события: из него сверка возвращает прежний статус. ``None`` — соло
        заведён сразу бесплатным, статуса до кабинета у него не было.
        """
        stmt = (
            select(Subscription, _latest_event(SubscriptionEvent.from_status))
            .join(Clinic, Clinic.id == Subscription.clinic_id)
            .where(
                Subscription.status == SubscriptionStatus.ACTIVE,
                Clinic.type.in_(FREE_CLINIC_TYPES),
                _latest_event(SubscriptionEvent.reason) == FREE_CABINET_REASON,
            )
            .with_for_update(of=Subscription, skip_locked=True)
        )
        return [(row[0], row[1]) for row in await self._session.execute(stmt)]

    async def mark_free(self, subscription: Subscription) -> None:
        """Перевести подписку в бесплатный кабинет: ``active`` без срока.

        Даты триала и периода не трогаются: это история, а у бесплатного кабинета
        срок всё равно не показывается. Отметки предупреждений тоже — джобы сроков
        бесплатный кабинет не видят.
        """
        subscription.status = SubscriptionStatus.ACTIVE
        await self._session.flush()

    async def resume_billing(
        self,
        subscription: Subscription,
        *,
        status: SubscriptionStatus,
        trial_ends_at: datetime,
    ) -> None:
        """Вернуть бывшему бесплатному кабинету статус сроков и оплаты.

        Даты периода не трогаются: срок, оплаченный до бесплатного кабинета,
        остаётся своим. Конец триала передаётся явно — сверка чинит им триал
        нулевой длины у соло, заведённого бесплатным старым кодом.
        """
        subscription.status = status
        subscription.trial_ends_at = trial_ends_at
        await self._session.flush()

    async def restart_trial(
        self, subscription: Subscription, *, started_at: datetime, ends_at: datetime
    ) -> None:
        """Дать подписке обычный триал клиники заново (бывший бесплатный кабинет).

        Отметка «предупредили о конце триала» сбрасывается: у нового триала свой
        конец, и без сброса предупреждение не пришло бы вовсе.
        """
        subscription.status = SubscriptionStatus.TRIAL
        subscription.trial_started_at = started_at
        subscription.trial_ends_at = ends_at
        subscription.trial_warning_sent_at = None
        await self._session.flush()

    async def claim_period_warnings(
        self, now: datetime, until: datetime
    ) -> list[SubscriptionContact]:
        """Забрать оплаченные клиники, у которых период кончается на днях.

        Устроено как :meth:`claim_trial_warnings`, и отметка сбрасывается при
        каждой активации — иначе предупреждение о продлении пришло бы ровно
        один раз за всю жизнь клиента.
        """
        rows = (
            await self._session.execute(
                update(Subscription)
                .where(
                    Subscription.status == SubscriptionStatus.ACTIVE,
                    Subscription.period_warning_sent_at.is_(None),
                    Subscription.current_period_end.is_not(None),
                    Subscription.current_period_end > now,
                    Subscription.current_period_end <= until,
                    _paid_clinic(),
                )
                .values(period_warning_sent_at=now)
                .returning(
                    Subscription.id,
                    Subscription.clinic_id,
                    Subscription.current_period_end.label("deadline"),
                )
            )
        ).all()
        return await self._with_owners(rows)

    async def claim_trial_warnings(
        self, now: datetime, until: datetime
    ) -> list[SubscriptionContact]:
        """Забрать клиники, которым пора сказать «триал скоро кончится».

        «Забрать», а не «выбрать»: отметка ``trial_warning_sent_at`` ставится тем
        же UPDATE, что и отбирает строки. Разделённые SELECT и UPDATE дали бы
        второе предупреждение, если джоба запустилась дважды (ретрай, второй
        воркер) — а условие ``IS NULL`` внутри одного UPDATE этого не допустит.
        """
        rows = (
            await self._session.execute(
                update(Subscription)
                .where(
                    Subscription.status == SubscriptionStatus.TRIAL,
                    Subscription.trial_warning_sent_at.is_(None),
                    Subscription.trial_ends_at > now,
                    Subscription.trial_ends_at <= until,
                    _paid_clinic(),
                )
                .values(trial_warning_sent_at=now)
                .returning(
                    Subscription.id,
                    Subscription.clinic_id,
                    Subscription.trial_ends_at.label("deadline"),
                )
            )
        ).all()
        return await self._with_owners(rows)

    async def _with_owners(self, rows: Sequence[Row[Any]]) -> list[SubscriptionContact]:
        """Дополнить строки подписок названием клиники и телефоном владельца.

        Владелец подцепляется LEFT JOIN'ом: клиника без активного владельца
        (такого быть не должно, но бывает после архивации) не должна пропадать
        из результата — иначе джоба молча не заметит её вовсе.
        """
        if not rows:
            return []
        owner = (
            select(
                Membership.clinic_id.label("clinic_id"),
                Membership.account_id.label("owner_account_id"),
            )
            .join(Role, Role.id == Membership.role_id)
            .where(Membership.active.is_(True), Role.is_owner.is_(True))
            .subquery()
        )
        clinic_ids = [row.clinic_id for row in rows]
        contacts = (
            await self._session.execute(
                select(Clinic.id, Clinic.name, Account.phone)
                .select_from(Clinic)
                .outerjoin(owner, owner.c.clinic_id == Clinic.id)
                .outerjoin(Account, Account.id == owner.c.owner_account_id)
                .where(Clinic.id.in_(clinic_ids))
            )
        ).all()
        by_clinic = {row[0]: (row[1], row[2]) for row in contacts}
        return [
            SubscriptionContact(
                subscription_id=row.id,
                clinic_id=row.clinic_id,
                clinic_name=by_clinic.get(row.clinic_id, ("", None))[0],
                deadline=row.deadline,
                owner_phone=by_clinic.get(row.clinic_id, ("", None))[1],
            )
            for row in rows
        ]

    async def add_event(
        self,
        *,
        subscription_id: uuid.UUID,
        from_status: SubscriptionStatus | None,
        to_status: SubscriptionStatus,
        reason: str | None = None,
    ) -> None:
        self._session.add(
            SubscriptionEvent(
                subscription_id=subscription_id,
                from_status=from_status,
                to_status=to_status,
                reason=reason,
            )
        )
        await self._session.flush()
