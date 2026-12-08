"""Telegram Bot API client (network calls replaced by fakes)."""
import io
import json
import urllib.error

import pytest

from app import telegram

TOKEN = "123456789:AAH" + "x" * 32


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def api(monkeypatch):
    """Records requests and answers with the queued responses (dict = JSON body, Exception = raised)."""
    state = {"requests": [], "responses": []}

    def urlopen(request, timeout=None):
        state["requests"].append((request.full_url, dict(p.split("=", 1) for p in request.data.decode().split("&"))))
        response = state["responses"].pop(0)
        if isinstance(response, Exception):
            raise response
        return FakeResponse(json.dumps(response).encode())

    monkeypatch.setattr(telegram.urllib.request, "urlopen", urlopen)
    return state


def test_send_message(api):
    api["responses"].append({"ok": True, "result": {"message_id": 1}})
    telegram.send_message(TOKEN, "42", "x" * 5000)
    url, params = api["requests"][0]
    assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert params["chat_id"] == "42" and len(params["text"]) <= telegram.MAX_TEXT * 3  # url-encoded "…"


def test_api_error_description(api):
    body = io.BytesIO(json.dumps({"ok": False, "description": "Forbidden: bot can't initiate conversation"}).encode())
    api["responses"].append(urllib.error.HTTPError("url", 403, "Forbidden", {}, body))
    with pytest.raises(telegram.TelegramError, match="can't initiate conversation"):
        telegram.send_message(TOKEN, "42", "hi")


def test_network_error_hides_token(api):
    api["responses"].append(urllib.error.URLError(f"failed for https://api.telegram.org/bot{TOKEN}/sendMessage"))
    with pytest.raises(telegram.TelegramError) as exc:
        telegram.send_message(TOKEN, "42", "hi")
    assert TOKEN not in str(exc.value) and "not reachable" in str(exc.value)


def test_find_chats(api):
    api["responses"].append({"ok": True, "result": [
        {"update_id": 1, "message": {"chat": {"id": 42, "type": "private", "first_name": "Max",
                                              "last_name": "Muster", "username": "maxm"}}},
        {"update_id": 2, "my_chat_member": {"chat": {"id": -100123, "type": "supergroup", "title": "Homelab"}}},
        {"update_id": 3, "message": {"chat": {"id": 42, "type": "private", "first_name": "Max"}}},
    ]})
    chats = telegram.find_chats(TOKEN)
    assert chats == [{"id": "42", "type": "private", "name": "Max"},
                     {"id": "-100123", "type": "supergroup", "name": "Homelab"}]
