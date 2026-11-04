"""
Record needs flow — group/private chat.

Entry points:
1. /record_needs slash command in leader (group) chat
2. Auto-trigger 30 min before meetingEndTime — sent to leader chat
3. "Записати потреби" button in private chat (from Домашка inline menu) → report stays private

The session belongs to the chat, not to a user: anyone in the chat can press any button or
answer any prompt, so one person may pick a member while another writes the need.
"""
from __future__ import annotations

import html
import logging
import secrets
from datetime import date, datetime

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Chat, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from bot.api_client import api_client
from bot.utils import find_admin_by_telegram

router = Router()
logger = logging.getLogger(__name__)


# chat_id → session. One session per chat. Fields:
#   sid, msg_id: the picker message and the id that ties its buttons to this session
#   prompts: {prompt message id: pick}, the ForceReply prompts still awaiting an answer.
#            pick is the person the need is for, or None when the prompt asks for a guest name.
#   group_id, meeting_date, candidates, recorded, has_attendance: set once recording starts
ACTIVE_SESSIONS: dict[int, dict] = {}

INITIAL_TEXT = "<b>Записати потреби членів домашки?</b>"


def _new_sid() -> str:
    return secrets.token_hex(3)


def _today_iso() -> str:
    return date.today().strftime("%Y-%m-%d")


def _fmt_date_uk(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(iso[:10]).strftime("%d.%m.%Y")
    except Exception:
        return iso


# ── Helpers ────────────────────────────────────────────────────────────────────

async def _find_group_by_chat(chat_id: int) -> dict | None:
    groups = await api_client.get_groups()
    return next((g for g in groups if g.get("telegramGroupId") == str(chat_id)), None)


async def _admin_primary_group(username: str | None) -> int | None:
    if not username:
        return None
    admin = await find_admin_by_telegram(username)
    if not admin:
        return None
    return admin.get("primaryGroupId")


async def _build_candidates(group_id: int, meeting_date: str) -> tuple[list[dict], bool]:
    """Returns (candidates [{tc, id, name}], has_attendance) — sorted alphabetically."""
    members = await api_client.get_group_members(group_id)
    members = [m for m in members if not m.get("isFormer")]

    try:
        attendance = await api_client.get_attendance(group_id, meeting_date)
    except Exception:
        attendance = []
    present_pids = {a["personId"] for a in attendance if a.get("personId") and a.get("wasPresent")}
    present_uids = {a["userId"] for a in attendance if a.get("userId") and a.get("wasPresent")}
    has_attendance = bool(present_pids or present_uids)

    out: list[dict] = []
    for m in members:
        is_admin = m.get("isAdmin", False)
        mid = m.get("userId") if is_admin else m.get("id")
        if mid is None:
            continue
        tc = "u" if is_admin else "p"
        if has_attendance:
            in_present = mid in (present_uids if is_admin else present_pids)
            if not in_present:
                continue
        full = f"{m.get('name') or ''} {m.get('lastName') or ''}".strip() or "—"
        out.append({"tc": tc, "id": mid, "name": full, "telegram": m.get("telegram") or ""})

    out.sort(key=lambda c: c["name"].lower())
    return out, has_attendance


# ── Keyboards ──────────────────────────────────────────────────────────────────

def _initial_kb(sid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Скасувати", callback_data=f"rn_can_{sid}"),
            InlineKeyboardButton(text="Розпочати запис", callback_data=f"rn_go_{sid}"),
        ],
    ])


def _picker_kb(sid: str, candidates: list[dict], recorded_keys: set[tuple]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="+ Гість", callback_data=f"rn_gu_{sid}")]
    ]
    row: list[InlineKeyboardButton] = []
    for c in candidates:
        mark = "✓ " if (c["tc"], c["id"]) in recorded_keys else ""
        row.append(InlineKeyboardButton(
            text=f"{mark}{c['name']}",
            callback_data=f"rn_pk_{sid}_{c['tc']}_{c['id']}",
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton(text="Скасувати", callback_data=f"rn_can_{sid}"),
        InlineKeyboardButton(text="Готово", callback_data=f"rn_dn_{sid}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _force_reply(placeholder: str) -> ForceReply:
    # Selective: only the mentioned user gets the reply field opened, so nobody else's typing
    # is redirected to this prompt. Anyone can still answer by replying manually, and a reply
    # to the bot reaches it even with Group Privacy on.
    return ForceReply(selective=True, input_field_placeholder=placeholder)


async def _send_prompt(
    bot: Bot, session: dict, chat: Chat, user: User, action: str, placeholder: str, pick: dict | None,
) -> None:
    """Ask for input in its own message. The answer is matched by replying to this message."""
    action = html.escape(action)
    if chat.type == "private":
        text = action[0].upper() + action[1:]
    else:
        mention = f'<a href="tg://user?id={user.id}">{html.escape(user.first_name)}</a>'
        text = f"{mention}, {action}\n<i>Написати може будь-хто: відповідайте на це повідомлення.</i>"
    prompt = await bot.send_message(
        chat.id, text, parse_mode="HTML", reply_markup=_force_reply(placeholder),
    )
    session["prompts"][prompt.message_id] = pick


async def _discard_prompt(bot: Bot, chat_id: int, session: dict, prompt_id: int) -> None:
    session["prompts"].pop(prompt_id, None)
    try:
        await bot.delete_message(chat_id, prompt_id)
    except Exception:
        pass


async def _clear_prompts(bot: Bot, chat_id: int, session: dict) -> None:
    for prompt_id in list(session["prompts"]):
        await _discard_prompt(bot, chat_id, session, prompt_id)


def _picker_text(meeting_date: str | None, has_attendance: bool) -> str:
    header = f"<b>Запис потреб {_fmt_date_uk(meeting_date)}</b>"
    if not has_attendance:
        header += "\n<i>За цю зустріч відмічань не було. Показані всі члени домашки.</i>"
    return header + "\n\nОберіть кого додати:"


# ── Initial prompt (shared) ────────────────────────────────────────────────────

async def _send_initial(
    bot: Bot, chat_id: int, *, edit_message_id: int | None = None,
) -> tuple[str, int]:
    """Send/edit initial prompt. Returns (sid, msg_id). Deduplicates old prompt in same chat."""
    prior = ACTIVE_SESSIONS.get(chat_id)
    if prior:
        await _clear_prompts(bot, chat_id, prior)
        if prior["msg_id"] != edit_message_id:
            try:
                await bot.delete_message(chat_id, prior["msg_id"])
            except Exception:
                pass

    sid = _new_sid()

    if edit_message_id is not None:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=edit_message_id,
            text=INITIAL_TEXT, parse_mode="HTML", reply_markup=_initial_kb(sid),
        )
        msg_id = edit_message_id
    else:
        sent = await bot.send_message(
            chat_id, INITIAL_TEXT, parse_mode="HTML", reply_markup=_initial_kb(sid),
        )
        msg_id = sent.message_id

    ACTIVE_SESSIONS[chat_id] = {"sid": sid, "msg_id": msg_id, "prompts": {}}
    return sid, msg_id


# Public API for scheduler
async def send_record_needs_prompt(bot: Bot, chat_id: int) -> None:
    await _send_initial(bot, chat_id)


# ── Entry: /record_needs in group chat ─────────────────────────────────────────

@router.message(Command("record_needs"))
async def cmd_record_needs(message: Message, bot: Bot) -> None:
    if message.chat.type == "private":
        await message.answer("Ця команда працює тільки в груповому чаті лідерів.")
        return

    group = await _find_group_by_chat(message.chat.id)
    if not group:
        await message.answer("Цей чат не привʼязаний до домашки в CRM.")
        return

    await _send_initial(bot, message.chat.id)
    try:
        await bot.delete_message(message.chat.id, message.message_id)
    except Exception:
        pass


# ── Entry: "Записати потреби" from private chat (Домашка inline kb) ────────────

@router.callback_query(F.data == "hg_record_needs")
async def cb_record_needs_private(callback: CallbackQuery, bot: Bot) -> None:
    if callback.message.chat.type != "private":
        return
    group_id = await _admin_primary_group(callback.from_user.username)
    if group_id is None:
        await callback.answer("Ваш акаунт не знайдено або немає основної групи.", show_alert=True)
        return

    await _send_initial(bot, callback.message.chat.id, edit_message_id=callback.message.message_id)
    await callback.answer()


# ── Helpers ────────────────────────────────────────────────────────────────────

def _get_session(callback: CallbackQuery, sid: str) -> dict | None:
    session = ACTIVE_SESSIONS.get(callback.message.chat.id)
    return session if session and session["sid"] == sid else None


# ── Initial: Cancel / Start ────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("rn_can_"))
async def cb_cancel(callback: CallbackQuery, bot: Bot) -> None:
    sid = callback.data.split("_", 2)[2]
    session = _get_session(callback, sid)
    if not session:
        await callback.answer("Цей запис вже завершено.", show_alert=True)
        return
    chat_id = callback.message.chat.id
    ACTIVE_SESSIONS.pop(chat_id, None)
    await _clear_prompts(bot, chat_id, session)
    try:
        await bot.delete_message(chat_id, callback.message.message_id)
    except Exception:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("rn_go_"))
async def cb_start(callback: CallbackQuery) -> None:
    sid = callback.data.split("_", 2)[2]
    session = _get_session(callback, sid)
    if not session:
        await callback.answer("Цей запис вже завершено.", show_alert=True)
        return
    if "candidates" in session:  # someone else has already started it
        await callback.answer()
        return

    chat_id = callback.message.chat.id
    is_private = callback.message.chat.type == "private"

    if is_private:
        group_id = await _admin_primary_group(callback.from_user.username)
        if group_id is None:
            await callback.answer("Ваш акаунт не знайдено.", show_alert=True)
            return
    else:
        group = await _find_group_by_chat(chat_id)
        if not group:
            await callback.answer("Чат не привʼязаний до групи.", show_alert=True)
            return
        group_id = group["id"]

    try:
        cabinet = await api_client.get_cabinet(group_id)
    except Exception:
        logger.exception("Failed to fetch cabinet")
        await callback.answer("Помилка завантаження.", show_alert=True)
        return

    meeting_date = cabinet.get("prevScheduledMeetingDate") or cabinet.get("lastMeetingDate") or _today_iso()

    try:
        candidates, has_attendance = await _build_candidates(group_id, meeting_date)
    except Exception:
        logger.exception("Failed to build candidates")
        await callback.answer("Помилка завантаження.", show_alert=True)
        return

    if not candidates:
        await callback.answer("У домашці немає членів.", show_alert=True)
        return

    # Two people can press Start together: the first to get here wins, and it must not
    # reset a list of needs that recording has already added to.
    if "candidates" in session or ACTIVE_SESSIONS.get(chat_id) is not session:
        await callback.answer()
        return

    session.update(
        group_id=group_id,
        meeting_date=meeting_date,
        candidates=candidates,
        recorded=[],
        has_attendance=has_attendance,
    )

    await callback.message.edit_text(
        _picker_text(meeting_date, has_attendance),
        parse_mode="HTML",
        reply_markup=_picker_kb(sid, candidates, set()),
    )
    await callback.answer()


# ── Pick member / guest / done ─────────────────────────────────────────────────

@router.callback_query(F.data.startswith("rn_pk_"))
async def cb_pick(callback: CallbackQuery, bot: Bot) -> None:
    parts = callback.data.split("_")
    # rn_pk_{sid}_{tc}_{id}
    sid, tc, mid = parts[2], parts[3], int(parts[4])
    session = _get_session(callback, sid)
    if not session:
        await callback.answer("Цей запис вже завершено.", show_alert=True)
        return

    candidate = next(
        (c for c in session.get("candidates", []) if c["tc"] == tc and c["id"] == mid),
        None,
    )
    if candidate is None:
        await callback.answer("Невідомий учасник.", show_alert=True)
        return

    chat_id = callback.message.chat.id
    # A repeat tap on the same person replaces their prompt; other people's prompts stay open.
    for prompt_id, pick in list(session["prompts"].items()):
        if pick and pick["tc"] == tc and pick["id"] == mid:
            await _discard_prompt(bot, chat_id, session, prompt_id)

    name = candidate["name"]
    await _send_prompt(
        bot, session, callback.message.chat, callback.from_user,
        f"введіть потребу для {name}:", "Текст потреби…",
        {"tc": tc, "id": mid, "name": name, "telegram": candidate.get("telegram") or ""},
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rn_gu_"))
async def cb_guest(callback: CallbackQuery, bot: Bot) -> None:
    sid = callback.data.split("_", 2)[2]
    session = _get_session(callback, sid)
    if not session:
        await callback.answer("Цей запис вже завершено.", show_alert=True)
        return

    await _send_prompt(
        bot, session, callback.message.chat, callback.from_user,
        "введіть імʼя гостя:", "Імʼя гостя…", None,
    )
    await callback.answer()


async def _answers_prompt(message: Message, state: FSMContext) -> dict | bool:
    """Matches a message that answers an open prompt and passes on which one.

    In groups only a direct reply counts, so ordinary chat is never taken for a need. In a
    private chat plain text answers the newest prompt too, unless the user has since entered
    another flow, whose text input this must not capture.
    """
    session = ACTIVE_SESSIONS.get(message.chat.id)
    if not session or not session["prompts"]:
        return False

    if message.reply_to_message:
        prompt_id = message.reply_to_message.message_id
        if prompt_id not in session["prompts"]:
            return False
    elif message.chat.type == "private" and await state.get_state() is None:
        prompt_id = max(session["prompts"])
    else:
        return False

    return {"rn_session": session, "prompt_id": prompt_id}


@router.message(_answers_prompt)
async def receive_prompt_answer(message: Message, bot: Bot, rn_session: dict, prompt_id: int) -> None:
    session = rn_session
    chat_id = message.chat.id
    text = (message.text or "").strip()
    if not text:
        return

    pick = session["prompts"][prompt_id]

    if pick is None:  # the answer is a guest's name, the need itself comes next
        await _discard_prompt(bot, chat_id, session, prompt_id)
        await _delete_answer(message)
        await _send_prompt(
            bot, session, message.chat, message.from_user,
            f"введіть потребу для {text}:", "Текст потреби…",
            {"tc": "g", "id": None, "name": text, "telegram": ""},
        )
        return

    try:
        await api_client.create_need(session["group_id"], {
            "subjectName": pick["name"],
            "description": text,
            "personId": pick["id"] if pick["tc"] == "p" else None,
            "userId": pick["id"] if pick["tc"] == "u" else None,
        })
    except Exception:
        logger.exception("Failed to create need")
        # The text and the prompt stay in the chat so it can be sent again.
        await message.reply("Не вдалося зберегти потребу. Спробуйте ще раз.")
        return

    session["recorded"].append({**pick, "description": text})
    await _discard_prompt(bot, chat_id, session, prompt_id)
    await _delete_answer(message)

    if ACTIVE_SESSIONS.get(chat_id) is not session:  # finished while saving: the picker is now the report
        return

    recorded_keys = {(r["tc"], r["id"]) for r in session["recorded"] if r["tc"] in ("p", "u")}
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=session["msg_id"],
            text=_picker_text(session["meeting_date"], session["has_attendance"]),
            parse_mode="HTML",
            reply_markup=_picker_kb(session["sid"], session["candidates"], recorded_keys),
        )
    except TelegramBadRequest as e:
        # A second need for an already ticked person leaves the picker unchanged.
        if "message is not modified" not in str(e):
            raise


async def _delete_answer(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


@router.callback_query(F.data.startswith("rn_dn_"))
async def cb_done(callback: CallbackQuery, bot: Bot) -> None:
    sid = callback.data.split("_", 2)[2]
    session = _get_session(callback, sid)
    if not session:
        await callback.answer("Цей запис вже завершено.", show_alert=True)
        return

    chat_id = callback.message.chat.id
    ACTIVE_SESSIONS.pop(chat_id, None)
    await _clear_prompts(bot, chat_id, session)

    await callback.message.edit_text(
        _build_report(session.get("meeting_date"), session.get("recorded", [])),
        parse_mode="HTML", disable_web_page_preview=True,
    )
    await callback.answer("Готово")


# ── Report ─────────────────────────────────────────────────────────────────────

def _build_report(meeting_date: str | None, recorded: list[dict]) -> str:
    header = f"📝 <b>Потреби домашки {_fmt_date_uk(meeting_date)}</b>"
    if not recorded:
        return f"{header}\n\nПотреби не записано"

    grouped_descs: dict[tuple[str, str, int | None], list[str]] = {}
    telegrams: dict[tuple[str, str, int | None], str] = {}
    order: list[tuple[str, str, int | None]] = []
    for r in recorded:
        key = (r["tc"], r["name"], r["id"])
        if key not in grouped_descs:
            grouped_descs[key] = []
            telegrams[key] = r.get("telegram") or ""
            order.append(key)
        grouped_descs[key].append(r["description"])

    lines = [header, ""]
    for key in order:
        tc, name, _ = key
        descs = "; ".join(grouped_descs[key])
        if tc == "g":
            label = f"{html.escape(name)} (гість)"
        else:
            tg = telegrams[key].lstrip("@").strip()
            if tg:
                url = f"https://t.me/{tg}"
                label = f'<a href="{html.escape(url)}">{html.escape(name)}</a>'
            else:
                label = html.escape(name)
        lines.append(f"• {label} — {html.escape(descs)}")

    return "\n".join(lines)
