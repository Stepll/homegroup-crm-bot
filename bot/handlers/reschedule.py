"""Move the next meeting to another day — leaders' group chat.

Entry points:
- /reschedule
- "Перенести домашку" button under the schedule conflict warning

Stateless: buttons carry the dates, so they survive a bot restart. Every step checks that the
meeting is still on the date the button was made for, because someone may have moved it already.
"""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import date

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.api_client import api_client

router = Router()
router.callback_query.filter(F.message.chat.type != "private")
logger = logging.getLogger(__name__)

_WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]

# Two people confirming at once must not move the meeting twice
_move_lock = asyncio.Lock()


def _fmt(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{_WEEKDAYS[d.weekday()]} {d:%d.%m}"


async def _find_group(chat_id: int) -> dict | None:
    groups = await api_client.get_groups()
    return next((g for g in groups if g.get("telegramGroupId") == str(chat_id)), None)


# ── Texts and keyboards ───────────────────────────────────────────────────────

def conflict_keyboard(meeting_date: str) -> InlineKeyboardMarkup:
    """Button for the conflict warning sent by the scheduler."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📅 Перенести домашку", callback_data=f"mv_open_{meeting_date}")],
    ])


def _days_text(options: dict) -> str:
    time = f" о {options['meetingTime']}" if options.get("meetingTime") else ""
    text = f"<b>Перенести домашку</b>\n\nЗараз: {_fmt(options['nextMeetingDate'])}{time}\nОберіть новий день:"
    if any(d["conflicts"] for d in options["days"]):
        text += "\n\n<i>⚠️ — у цей день є накладка</i>"
    return text


def _days_kb(options: dict) -> InlineKeyboardMarkup:
    current = options["nextMeetingDate"]
    buttons = [
        InlineKeyboardButton(
            text=f"{'⚠️ ' if d['conflicts'] else ''}{_fmt(d['date'])}",
            callback_data=f"mv_day_{current}_{d['date']}",
        )
        for d in options["days"]
    ]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton(text="Скасувати", callback_data="mv_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _confirm_text(options: dict, day: dict) -> str:
    lines = [
        f"Перенести домашку з <b>{_fmt(options['nextMeetingDate'])}</b> на <b>{_fmt(day['date'])}</b>?",
        "",
        "План зустрічі переїде разом з нею.",
    ]
    if day["conflicts"]:
        names = ", ".join(html.escape(c) for c in day["conflicts"])
        lines.append(f"\n⚠️ У цей день накладка з: {names}")
    if day.get("replacesMeetingDate"):
        lines.append(f"\n❗ Домашка {_fmt(day['replacesMeetingDate'])} тоді не відбудеться: це той самий тиждень.")
    return "\n".join(lines)


def _confirm_kb(current: str, target: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Перенести", callback_data=f"mv_go_{current}_{target}")],
        [
            InlineKeyboardButton(text="← Інший день", callback_data=f"mv_back_{current}"),
            InlineKeyboardButton(text="Скасувати", callback_data="mv_cancel"),
        ],
    ])


# ── Entry points ──────────────────────────────────────────────────────────────

@router.message(Command("reschedule"))
async def cmd_reschedule(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer(
            "Ця команда працює в чаті лідерів. Тут: Домашка → Наступна домашка → Перенести."
        )
        return

    group = await _find_group(message.chat.id)
    if not group:
        await message.answer("Ця група не підключена до CRM.")
        return

    options = await api_client.get_move_options(group["id"])
    if not options.get("nextMeetingDate"):
        await message.answer("Немає запланованих зустрічей.")
        return
    await message.answer(_days_text(options), parse_mode="HTML", reply_markup=_days_kb(options))


async def _load_options(callback: CallbackQuery, current: str) -> tuple[int, dict] | None:
    """Group id and move options, or None (already answered) if the button is out of date."""
    try:
        group = await _find_group(callback.message.chat.id)
        if not group:
            await callback.answer("Ця група не підключена до CRM.", show_alert=True)
            return None
        options = await api_client.get_move_options(group["id"])
    except Exception:
        logger.exception("Failed to load move options")
        await callback.answer("Помилка завантаження. Спробуйте ще раз.", show_alert=True)
        return None

    actual = options.get("nextMeetingDate")
    if actual != current:
        now_text = f"Наступна домашка: {_fmt(actual)}." if actual else "Запланованих зустрічей немає."
        await callback.answer(f"Кнопка застаріла. {now_text} Щоб перенести: /reschedule", show_alert=True)
        return None
    return group["id"], options


@router.callback_query(F.data.startswith("mv_open_"))
async def cb_open(callback: CallbackQuery) -> None:
    result = await _load_options(callback, callback.data.removeprefix("mv_open_"))
    if result is None:
        return
    _, options = result
    # A new message: the conflict warning itself stays in the chat
    await callback.message.answer(_days_text(options), parse_mode="HTML", reply_markup=_days_kb(options))
    await callback.answer()


# ── Pick a day, confirm ───────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("mv_back_"))
async def cb_back(callback: CallbackQuery) -> None:
    result = await _load_options(callback, callback.data.removeprefix("mv_back_"))
    if result is None:
        return
    _, options = result
    await callback.message.edit_text(_days_text(options), parse_mode="HTML", reply_markup=_days_kb(options))
    await callback.answer()


@router.callback_query(F.data.startswith("mv_day_"))
async def cb_day(callback: CallbackQuery) -> None:
    current, target = callback.data.removeprefix("mv_day_").split("_")
    result = await _load_options(callback, current)
    if result is None:
        return
    _, options = result
    day = next((d for d in options["days"] if d["date"] == target), None)
    if day is None:
        await callback.answer("Цей день вже недоступний.", show_alert=True)
        return
    await callback.message.edit_text(
        _confirm_text(options, day), parse_mode="HTML", reply_markup=_confirm_kb(current, target),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("mv_go_"))
async def cb_go(callback: CallbackQuery) -> None:
    current, target = callback.data.removeprefix("mv_go_").split("_")
    async with _move_lock:
        result = await _load_options(callback, current)
        if result is None:
            return
        group_id, options = result
        if all(d["date"] != target for d in options["days"]):
            await callback.answer("Цей день вже недоступний.", show_alert=True)
            return
        try:
            await api_client.set_next_meeting(group_id, target, current)
        except Exception:
            logger.exception("Failed to move meeting of group %s", group_id)
            await callback.answer("Не вдалося перенести. Спробуйте ще раз.", show_alert=True)
            return

    who = html.escape(callback.from_user.full_name)
    await callback.message.edit_text(
        f"✅ Домашку перенесено: {_fmt(current)} → <b>{_fmt(target)}</b>\n<i>Хто переніс: {who}</i>",
        parse_mode="HTML",
    )
    await callback.answer("Перенесено")


@router.callback_query(F.data == "mv_cancel")
async def cb_cancel(callback: CallbackQuery) -> None:
    try:
        await callback.message.delete()
    except Exception:
        # Telegram refuses to delete messages older than 48 hours
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer()
