"""Бесплатный кабинет частного врача: соло-подписки переходят в ``active`` без срока.

Apple не пропускает приложение, пока одиночному пользователю что-то продаётся
мимо App Store (правило 3.1.3(c)), поэтому тариф «Соло-врач» бесплатный, платят
только клиники. Доступ код и так считает по типу клиники; миграция приводит в
соответствие **данные**, чтобы админка и дашборд не показывали соло-врачей как
«триал кончился» или «просрочка».

Что меняется: подписки клиник типа ``solo`` в статусах, которые ставит сама
система по срокам и оплате (``trial``, ``trial_expired``, ``awaiting_card``,
``past_due``), становятся ``active``. Даты триала и периода **не трогаются** —
это история, и по ним же восстанавливается downgrade. ``blocked`` и
``cancelled`` — решения Skrezo — остаются как есть. Каждый переход пишется в
``subscription_event`` с причиной ``solo_free`` и прежним статусом.

Downgrade рабочий и тоже ничего не удаляет: подписке, чьё последнее событие —
``solo_free``, возвращается прежний статус из этого события (переход пишется
событием ``solo_free_reverted``). Чего он не восстановит: соло, зарегистрированный
уже бесплатным (событие без прежнего статуса), получает триал 30 дней от даты
регистрации — до этой миграции триал выдавался именно так. Статус, сменившийся
после миграции другим событием (блок, оплата, перевод в клинику), downgrade не
трогает.

Порядок «миграция, потом перезапуск» безопасен: старый код читает ``active`` без
периода как действующую подписку и доступа соло-врачу не закрывает.

Revision ID: 0077_solo_free_cabinet
Revises: 0076_clinic_demo
"""

from __future__ import annotations

from alembic import op

revision = "0077_solo_free_cabinet"
down_revision = "0076_clinic_demo"
branch_labels = None
depends_on = None

#: Статусы, которые ставит система по срокам и оплате; решения Skrezo не трогаем.
_BILLING_STATUSES = "('trial', 'trial_expired', 'awaiting_card', 'past_due')"
#: Триал соло до этой миграции (настройка ``TRIAL_DAYS`` по умолчанию).
_TRIAL_DAYS = 30


def upgrade() -> None:
    # Сначала история (из неё виден прежний статус), потом сам переход.
    op.execute(
        f"""
        INSERT INTO subscription_event (id, subscription_id, from_status, to_status, reason)
        SELECT gen_random_uuid(), s.id, s.status, 'active', 'solo_free'
        FROM subscription s
        JOIN clinic c ON c.id = s.clinic_id
        WHERE c.type = 'solo' AND s.status IN {_BILLING_STATUSES}
        """
    )
    op.execute(
        f"""
        UPDATE subscription s
        SET status = 'active', updated_at = now()
        FROM clinic c
        WHERE c.id = s.clinic_id
          AND c.type = 'solo'
          AND s.status IN {_BILLING_STATUSES}
        """
    )


def downgrade() -> None:
    # Последнее событие каждой подписки; откатываем только те, где это
    # ``solo_free``, а подписка всё ещё ``active`` — иначе статус уже сменило
    # другое решение, и затирать его нельзя.
    op.execute(
        """
        CREATE TEMPORARY TABLE _solo_free_revert ON COMMIT DROP AS
        SELECT s.id AS subscription_id,
               COALESCE(e.from_status, 'trial') AS restore_to,
               e.from_status IS NULL AS registered_free
        FROM subscription s
        JOIN LATERAL (
            SELECT ev.from_status, ev.reason
            FROM subscription_event ev
            WHERE ev.subscription_id = s.id
            ORDER BY ev.created_at DESC
            LIMIT 1
        ) e ON TRUE
        WHERE s.status = 'active' AND e.reason = 'solo_free'
        """
    )
    op.execute(
        """
        INSERT INTO subscription_event (id, subscription_id, from_status, to_status, reason)
        SELECT gen_random_uuid(), r.subscription_id, 'active', r.restore_to, 'solo_free_reverted'
        FROM _solo_free_revert r
        """
    )
    op.execute(
        f"""
        UPDATE subscription s
        SET status = r.restore_to,
            trial_ends_at = CASE
                WHEN r.registered_free
                THEN s.trial_started_at + interval '{_TRIAL_DAYS} days'
                ELSE s.trial_ends_at
            END,
            updated_at = now()
        FROM _solo_free_revert r
        WHERE r.subscription_id = s.id
        """
    )
    op.execute("DROP TABLE IF EXISTS _solo_free_revert")
