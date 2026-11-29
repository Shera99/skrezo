"""Матрица умений ассистента (Ф7): клиника × умение вместо одного режима.

Ступень доверия (``ai_mode``) — общий потолок; у каждого умения свой потолок
(``off`` — выключено, ``assisted`` — бот готовит, действие за человеком,
``auto`` — бот действует сам). Действующий уровень = min(ступень, потолок):
клиника в «Доверяю» может отвечать сама, но запись оставить за администратором.

Кабинет и приложение показывают только выключатели (решение фронта 27.11.2026):
ассистент включён — отвечает сам (``auto``), у умения — ``auto`` или ``off``.
``assisted`` и ступени ниже ``auto`` остаются для клиник, которые на них уже
стоят, и для мониторинга здоровья.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.shared.db.enums import AiMode

SKILLS: tuple[str, ...] = ("answers", "booking", "changes", "reminders", "debts", "recall")
SKILL_TITLES: dict[str, tuple[str, str]] = {
    "answers": (
        "Ответы в чате",
        "Вопросы о ценах, адресе, графике; выключено — такой вопрос уходит администратору",
    ),
    "booking": ("Запись на приём", "Подбор времени и кнопка подтверждения записи"),
    "changes": ("Перенос и отмена", "Своих будущих записей пациента — по кнопке"),
    "reminders": (
        "Напоминание о визите",
        "Шаблон за сутки с кнопками «Приду» / «Перенести»; без ответа — администратору",
    ),
    "debts": ("Напоминание о долге", "Шаблон по остатку в кассе через несколько дней после приёма"),
    "recall": (
        "Повторный осмотр",
        "Приглашение спустя полгода после визита с кнопками «Записаться» / «Не сейчас»",
    ),
}
CAP_LEVELS: tuple[str, ...] = ("off", "assisted", "auto")
#: Напоминания по умолчанию выключены: рассылку пациентам включает владелец,
#: когда шаблон одобрен Meta и клиника к этому готова.
DEFAULT_SKILLS: dict[str, str] = {
    "answers": "auto",
    "booking": "auto",
    "changes": "auto",
    "reminders": "off",
    "debts": "off",
    "recall": "off",
}

#: Инструменты, принадлежащие умению: при ``off`` модель их не видит.
SKILL_TOOLS: dict[str, frozenset[str]] = {
    "booking": frozenset({"create_patient", "propose_appointment"}),
    "changes": frozenset({"propose_reschedule", "propose_cancel"}),
}
#: Общие для записи и переноса: пропадают, только когда выключено и то и другое.
SHARED_TOOLS: frozenset[str] = frozenset({"get_available_days", "get_available_slots"})


def caps_from(raw: Mapping[str, Any] | None) -> dict[str, str]:
    """Потолки из JSONB клиники; неизвестное/битое значение — как «auto»."""
    caps = dict(DEFAULT_SKILLS)
    for skill in SKILLS:
        value = (raw or {}).get(skill)
        if value in CAP_LEVELS:
            caps[skill] = str(value)
    return caps


def effective_level(ai_mode: AiMode, cap: str) -> str:
    """Действующий уровень умения: ступень режет сверху, потолок — снизу."""
    if ai_mode is AiMode.OFF or cap == "off":
        return "off"
    if ai_mode is AiMode.SHADOW:
        return "shadow"
    if ai_mode is AiMode.ASSISTED:
        return "assisted"
    return cap


def effective_skills(ai_mode: AiMode, raw: Mapping[str, Any] | None) -> dict[str, str]:
    caps = caps_from(raw)
    return {skill: effective_level(ai_mode, caps[skill]) for skill in SKILLS}


def bot_answers(ai_mode: AiMode, raw: Mapping[str, Any] | None, skill: str) -> bool:
    """Ответит ли пациенту ассистент по этому умению — сам или черновиком.

    Нет — ассистент выключен, в «Наблюдаю» (ответ только в журнал) или умение
    выключено. Тогда обещать пациенту «напишите — подберу варианты» нельзя:
    подбирать некому (29.11.2026 — «Перенести» в напоминании, отправленном
    кнопкой «Напомнить сейчас» при выключенном ассистенте).
    """
    return effective_level(ai_mode, caps_from(raw)[skill]) in ("assisted", "auto")


def disabled_tools(effective: Mapping[str, str]) -> frozenset[str]:
    """Какие инструменты убрать из выдачи модели при таких уровнях."""
    disabled: set[str] = set()
    for skill, tools in SKILL_TOOLS.items():
        if effective.get(skill, "auto") == "off":
            disabled |= tools
    if all(effective.get(skill, "auto") == "off" for skill in SKILL_TOOLS):
        disabled |= SHARED_TOOLS
    return frozenset(disabled)


def skill_of_tool(name: str) -> str | None:
    for skill, tools in SKILL_TOOLS.items():
        if name in tools:
            return skill
    return None
