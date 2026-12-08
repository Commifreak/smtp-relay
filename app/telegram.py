"""Telegram notifications through the Bot API (https://core.telegram.org/bots/api).

A bot is created with @BotFather. It can message a person only after that person has sent it a message
(e.g. /start); groups work once the bot has been added. The chat id is found with find_chats().
"""
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("smtp-relay.telegram")

API = "https://api.telegram.org"
MAX_TEXT = 4096
RETRY_DELAYS = (10, 30)  # seconds between background attempts


class TelegramError(Exception):
    pass


def call(token: str, method: str, params: dict, timeout: float = 10) -> object:
    request = urllib.request.Request(f"{API}/bot{token}/{method}", data=urllib.parse.urlencode(params).encode())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:  # the API explains errors in a JSON body
        try:
            body = json.load(exc)
        except ValueError:
            raise TelegramError(f"HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = str(getattr(exc, "reason", exc)).replace(token, "***")
        raise TelegramError(f"Telegram is not reachable: {reason}") from None
    if not body.get("ok"):
        raise TelegramError(body.get("description") or "unknown error")
    return body["result"]


def send_message(token: str, chat_id: str, text: str) -> None:
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - 1] + "…"
    call(token, "sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"})


def find_chats(token: str) -> list[dict]:
    """Chats that recently messaged the bot or added it, newest first: [{id, type, name}]."""
    chats = {}
    for update in reversed(call(token, "getUpdates", {"timeout": 0})):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update.get(key) or {}).get("chat")
            if chat and chat["id"] not in chats:
                name = chat.get("title") or " ".join(
                    p for p in (chat.get("first_name"), chat.get("last_name")) if p) or chat.get("username", "")
                if chat.get("username"):
                    name += f" (@{chat['username']})"
                chats[chat["id"]] = {"id": str(chat["id"]), "type": chat.get("type", ""), "name": name.strip()}
    return list(chats.values())


def send_in_background(token: str, chat_id: str, text: str) -> None:
    """Send without blocking the caller; retried a few times, results go to the container log."""
    def run():
        for attempt, delay in enumerate((0, *RETRY_DELAYS), start=1):
            time.sleep(delay)
            try:
                send_message(token, chat_id, text)
                log.info("Telegram alert sent to chat %s", chat_id)
                return
            except TelegramError as exc:
                log.warning("Telegram alert failed (attempt %d of %d): %s", attempt, len(RETRY_DELAYS) + 1, exc)

    threading.Thread(target=run, name="telegram-alert", daemon=True).start()
