import html
import logging

from aiogram.types import Chat, ForceReply, User

from bot.api_client import api_client

logger = logging.getLogger(__name__)


def reply_prompt_text(chat: Chat, user: User, action: str) -> str:
    """HTML text of a prompt answered by replying to it. action starts lowercase."""
    action = html.escape(action)
    if chat.type == "private":
        return action[0].upper() + action[1:]
    mention = f'<a href="tg://user?id={user.id}">{html.escape(user.first_name)}</a>'
    return f"{mention}, {action}\n<i>Написати може будь-хто: відповідайте на це повідомлення.</i>"


def reply_prompt_markup(placeholder: str) -> ForceReply:
    # Selective: only the mentioned user gets the reply field opened, so nobody else's typing
    # is redirected to this prompt. Anyone can still answer by replying manually, and a reply
    # to the bot reaches it even with Group Privacy on.
    return ForceReply(selective=True, input_field_placeholder=placeholder)


async def find_admin_by_telegram(username: str) -> dict | None:
    username_clean = username.lstrip("@").lower()
    try:
        admins = await api_client.get_admins()
        for admin in admins:
            tg = (admin.get("telegram") or "").lstrip("@").lower()
            if tg and tg == username_clean:
                return admin
    except Exception:
        logger.exception("Failed to fetch admins")
    return None


async def find_person_by_telegram(username: str) -> dict | None:
    username_clean = username.lstrip("@").lower()
    try:
        people = await api_client.get_people()
        for person in people:
            if person.get("isAdmin"):
                continue
            tg = (person.get("telegram") or "").lstrip("@").lower()
            if tg and tg == username_clean:
                return person
    except Exception:
        logger.exception("Failed to fetch people")
    return None
