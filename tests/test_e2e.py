"""End-to-end: client -> smtp-relay (incl. delivery queue) -> fake upstream relay."""
import asyncio
import json
import smtplib
import socket
import threading
import time

import pytest
from aiosmtpd.controller import Controller
from fastapi.testclient import TestClient

from app.auth import set_credentials
from app.config import Settings
from app.delivery import DeliveryQueue
from app.migrations import open_database
from app.smtp_server import protocol_factory
from app.web import create_app


class Upstream:
    def __init__(self):
        self.messages = []
        self.reject_rcpt = set()
        self.temp_rcpt = set()

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if address in self.reject_rcpt:
            return "550 5.1.1 No such user"
        if address in self.temp_rcpt:
            return "450 4.2.0 Mailbox busy, try later"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        self.messages.append(envelope)
        return "250 2.0.0 Ok: queued as ABC123"


class Env:
    def __init__(self, db, settings, queue, upstream, port, up_port, loop):
        self.db, self.settings, self.queue, self.upstream = db, settings, queue, upstream
        self.port, self.up_port, self.loop = port, up_port, loop

    def run(self, coro):
        """Run a coroutine on the server's event loop."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(30)

    def send(self, mail_from="nas@intern.lan", rcpts=("me@example.de",), msg=None):
        with smtplib.SMTP("127.0.0.1", self.port) as c:
            c.ehlo("nas.home.lan")
            return c.sendmail(mail_from, list(rcpts), msg or MSG)

    @property
    def relay_id(self):
        return self.queue.relays.first()["id"]

    def relay_down(self):
        assert self.queue.relays.save({"port": 1}, self.relay_id)[1] == []

    def relay_up(self):
        assert self.queue.relays.save({"port": self.up_port}, self.relay_id)[1] == []

    def make_due(self):
        self.db.execute("UPDATE messages SET next_attempt_at = 0 WHERE status = 'queued'")

    def message(self, message_id=1):
        return self.db.query_one("SELECT * FROM messages WHERE id = ?", (message_id,))


@pytest.fixture
def env(tmp_path):
    upstream = Upstream()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        up_port = sock.getsockname()[1]
    ctrl = Controller(upstream, hostname="127.0.0.1", port=up_port)
    ctrl.start()
    db = open_database(str(tmp_path / "t.db"))
    settings = Settings(db)
    assert not settings.update({"relay_timeout": 5, "allowed_networks": ["127.0.0.0/8"]})
    queue = DeliveryQueue(db, settings)
    _, errors = queue.relays.save({"name": "upstream", "host": "127.0.0.1", "port": up_port, "security": "none",
                                   "senders": ["nas@intern.lan", "@home.lan"], "rewrite_enabled": True,
                                   "rewrite_from_address": "relay@example.de"})
    assert not errors
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    server = asyncio.run_coroutine_threadsafe(
        loop.create_server(protocol_factory(db, settings, queue), "127.0.0.1", 0), loop).result()
    port = server.sockets[0].getsockname()[1]
    yield Env(db, settings, queue, upstream, port, up_port, loop)
    loop.call_soon_threadsafe(server.close)
    loop.call_soon_threadsafe(loop.stop)
    ctrl.stop()


def web_client(env) -> TestClient:
    """Web UI client with completed setup, logged in as the local admin."""
    set_credentials(env.settings, "admin", "secret-password")
    env.settings.set_internal(setup_completed=True)
    client = TestClient(create_app(env.db, env.settings, env.queue))
    r = client.post("/login", data={"username": "admin", "password": "secret-password"}, follow_redirects=False)
    assert r.status_code == 303
    return client


MSG = "From: NAS <nas@intern.lan>\r\nTo: me@example.de\r\nSubject: Backup ok\r\n\r\nAll good.\r\n"


def test_relay_success(env):
    env.send()
    assert len(env.upstream.messages) == 1
    env_up = env.upstream.messages[0]
    assert env_up.mail_from == "relay@example.de"
    assert b"From: NAS <relay@example.de>" in env_up.content
    assert b"X-Original-From: NAS <nas@intern.lan>" in env_up.content
    m = env.message()
    assert m["status"] == "relayed"
    assert m["subject"] == "Backup ok"
    assert m["attempts"] == 1
    assert json.loads(m["delivered_rcpts"]) == ["me@example.de"]
    assert json.loads(m["pending_rcpts"]) == []
    assert "queued as ABC123" in m["detail"]
    sessions = {s["kind"]: s for s in env.db.query("SELECT * FROM sessions")}
    inbound = [l["line"] for l in env.db.transcript(sessions["inbound"]["id"])]
    outbound = [l["line"] for l in env.db.transcript(sessions["outbound"]["id"])]
    assert any(l.lower().startswith("ehlo nas.home.lan") for l in inbound)
    assert any(l.lower().startswith("mail from:<nas@intern.lan>") for l in inbound)
    assert any("message content" in l for l in inbound)
    assert any(l.startswith("250 2.0.0 Ok: relayed as #1") for l in inbound)
    assert any(l.lower().startswith("mail from:<relay@example.de>") for l in outbound)
    assert any("queued as ABC123" in l for l in outbound)
    assert sessions["inbound"]["helo"] == "nas.home.lan"


def test_sender_rejected(env):
    with pytest.raises(smtplib.SMTPSenderRefused):
        env.send(mail_from="evil@example.com")
    assert not env.upstream.messages
    m = env.message()
    assert m["status"] == "rejected" and m["mail_from"] == "evil@example.com"


def test_permanent_rejection_is_returned_and_notified(env):
    env.settings.update({"alert_address": "admin@example.de"})
    env.upstream.reject_rcpt.add("bad@example.de")
    with pytest.raises(smtplib.SMTPDataError) as exc:
        env.send(mail_from="x@home.lan", rcpts=["bad@example.de"])
    assert exc.value.smtp_code == 550
    m = env.message()
    assert m["status"] == "failed"
    assert "No such user" in m["failed_rcpts"]
    note = env.db.query_one("SELECT * FROM messages WHERE is_notification = 1")
    assert note["status"] == "queued"
    assert json.loads(note["rcpt_to"]) == ["admin@example.de"]
    assert note["subject"] == "[smtp-relay] Undeliverable: Backup ok"


def test_network_rejected(env):
    env.settings.update({"allowed_networks": ["10.0.0.0/8"]})
    with pytest.raises(smtplib.SMTPConnectError):
        smtplib.SMTP("127.0.0.1", env.port)
    s = env.db.query_one("SELECT * FROM sessions")
    assert s["result"] == "rejected: network"


def test_relay_down_queues_and_retries(env):
    env.relay_down()
    before = time.time()
    assert env.send() == {}  # accepted by smtp-relay despite relay outage
    m = env.message()
    assert m["status"] == "queued"
    assert m["attempts"] == 1
    assert before + 55 < m["next_attempt_at"] < time.time() + 65  # first interval: 1 minute
    assert env.run(env.queue.process_due()) == 0  # not due yet

    env.relay_up()
    env.make_due()
    assert env.run(env.queue.process_due()) == 1
    m = env.message()
    assert m["status"] == "relayed" and m["attempts"] == 2 and m["next_attempt_at"] is None
    assert len(env.upstream.messages) == 1
    assert len(env.db.query("SELECT * FROM sessions WHERE message_id = 1")) == 2
    inbound = [l["line"] for l in env.db.transcript(m["session_id"])]
    reply = next(l for l in inbound if l.startswith("250 2.0.0 Ok: queued as #1"))
    assert "?" not in reply and " - next attempt" in reply


def test_retry_intervals_grow(env):
    env.relay_down()
    env.settings.update({"retry_intervals": "1, 10"})
    env.send()
    for expected in (10, 10):
        env.make_due()
        now = time.time()
        env.run(env.queue.process_due())
        m = env.message()
        assert m["status"] == "queued"
        assert abs(m["next_attempt_at"] - now - expected * 60) < 5
    assert env.message()["attempts"] == 3


def test_temporary_recipient_failure_retries_only_that_recipient(env):
    env.upstream.temp_rcpt.add("later@example.de")
    env.send(rcpts=["ok@example.de", "later@example.de"])
    m = env.message()
    assert m["status"] == "queued"
    assert json.loads(m["pending_rcpts"]) == ["later@example.de"]
    assert json.loads(m["delivered_rcpts"]) == ["ok@example.de"]
    assert env.upstream.messages[0].rcpt_tos == ["ok@example.de"]

    env.upstream.temp_rcpt.clear()
    env.make_due()
    env.run(env.queue.process_due())
    m = env.message()
    assert m["status"] == "relayed"
    assert env.upstream.messages[1].rcpt_tos == ["later@example.de"]
    assert json.loads(m["delivered_rcpts"]) == ["ok@example.de", "later@example.de"]


def test_queue_lifetime_exceeded(env):
    env.settings.update({"alert_address": "admin@example.de"})
    env.relay_down()
    env.send()
    env.db.execute("UPDATE messages SET queued_at = ? WHERE id = 1", (time.time() - 49 * 3600,))
    env.make_due()
    env.run(env.queue.process_due())
    m = env.message()
    assert m["status"] == "failed"
    assert "lifetime" in m["failed_rcpts"]
    alerts = {n["subject"]: n for n in env.db.query("SELECT * FROM messages WHERE is_notification = 1")}
    # one alert for the relay outage, one for the message; none about the (also failing) alerts
    assert set(alerts) == {"[smtp-relay] Relay “upstream” is not working", "[smtp-relay] Undeliverable: Backup ok"}
    assert all(a["status"] == "queued" for a in alerts.values())


def test_recover_interrupted_delivery(env):
    message_id = env.queue.accept(raw=MSG.encode(), mail_from="nas@intern.lan", rcpts=["me@example.de"])
    assert env.message(message_id)["status"] == "relaying"
    env.queue.recover()
    assert env.message(message_id)["status"] == "queued"
    env.run(env.queue.process_due())
    assert env.message(message_id)["status"] == "relayed"


def test_paused_queue(env):
    env.relay_down()
    env.send()
    env.relay_up()
    env.settings.update({"queue_paused": True})
    env.make_due()
    assert env.run(env.queue.process_due()) == 0
    assert env.run(env.queue.deliver_now(1)).status == "relayed"  # manual delivery ignores the pause


def test_content_dropped_after_delivery_when_not_stored(env):
    env.settings.update({"store_content": False})
    env.relay_down()
    env.send()
    assert env.message()["raw"] is not None  # kept while queued
    env.relay_up()
    env.make_due()
    env.run(env.queue.process_due())
    m = env.message()
    assert m["status"] == "relayed" and m["raw"] is None


def test_web_ui(env):
    env.send()
    env.relay_down()
    env.send()
    client = web_client(env)
    for url in ["/", "/?q=Backup", "/?status=queued", "/messages/1", "/messages/2", "/queue", "/sessions",
                "/sessions/1", "/sessions?kind=outbound", "/settings", "/tools", "/relays", "/relays/new", "/relays/1", "/messages/1/eml", "/healthz"]:
        r = client.get(url)
        assert r.status_code == 200, url
    assert "Backup ok" in client.get("/").text
    page = client.get("/messages/1").text
    assert "from:&lt;nas@intern.lan&gt;" in page and "queued as ABC123" in page
    assert "Deliver now" in client.get("/messages/2").text
    assert 'class="count">1<' in client.get("/queue").text

    r = client.post("/queue/pause", data={"paused": "1"}, follow_redirects=False)
    assert r.status_code == 303 and env.settings.get("queue_paused") is True
    r = client.post("/settings", data={"allowed_networks": "127.0.0.0/8", "smtp_hostname": "x",
                                       "max_message_size_mb": "10", "relay_timeout": "5", "retention_days": "7",
                                       "retry_intervals": "2,4", "queue_max_age_hours": "24", "alert_address": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    assert env.settings.get("relay_timeout") == 5
    assert env.settings.get("retry_intervals") == "2, 4"
    assert env.settings.get("queue_paused") is True  # not touched by the settings form

    env.relay_up()
    r = client.post("/queue/2/deliver", follow_redirects=False)
    assert r.status_code == 303 and env.message(2)["status"] == "relayed"
    r = client.post("/messages/1/resend", follow_redirects=False)
    assert r.status_code == 303
    assert len(env.db.query("SELECT * FROM sessions WHERE message_id = 1")) == 2


def test_web_remove_from_queue(env):
    env.relay_down()
    env.send()
    client = web_client(env)
    r = client.post("/queue/1/remove", follow_redirects=False)
    assert r.status_code == 303
    m = env.message()
    assert m["status"] == "failed" and "Manually" in m["failed_rcpts"]
    assert client.post("/queue/deliver-all", follow_redirects=False).status_code == 303


def test_routing_to_second_relay(env, tmp_path):
    """Senders are routed to the relay with the most specific matching pattern, each with its own rewriting."""
    second = Upstream()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ctrl = Controller(second, hostname="127.0.0.1", port=port)
    ctrl.start()
    try:
        _, errors = env.queue.relays.save({"name": "other", "host": "127.0.0.1", "port": port, "security": "none",
                                           "senders": ["printer@home.lan"]})
        assert not errors
        env.send(mail_from="printer@home.lan")   # exact pattern on "other" beats @home.lan on "upstream"
        env.send(mail_from="camera@home.lan")
        assert [m.mail_from for m in second.messages] == ["printer@home.lan"]  # no rewriting on "other"
        assert [m.mail_from for m in env.upstream.messages] == ["relay@example.de"]
        names = [r["relay_name"] for r in env.db.query("SELECT relay_name FROM messages ORDER BY id")]
        assert names == ["other", "upstream"]
    finally:
        ctrl.stop()


def test_queued_message_follows_relay_changes(env):
    """Routing happens on every attempt: a queued message uses the relay configured at retry time."""
    env.relay_down()
    env.send(mail_from="camera@home.lan")
    assert env.message()["status"] == "queued"
    env.queue.relays.delete(env.relay_id)
    env.make_due()
    env.run(env.queue.process_due())
    m = env.message()
    assert m["status"] == "failed" and "No enabled relay matches the sender" in m["failed_rcpts"]


def test_test_message_with_fixed_relay(env):
    client = web_client(env)
    r = client.post("/tools/send-test", data={"relay_id": str(env.relay_id), "from": "someone@else.org",
                                              "to": "me@example.de"}, follow_redirects=False)
    assert r.status_code == 303
    assert env.message()["status"] == "relayed" and env.message()["relay_id"] == env.relay_id


def test_web_relay_management(env):
    client = web_client(env)
    r = client.post("/relays/new", data={"name": "second", "host": "smtp.example.net", "port": "587",
                                         "security": "starttls", "senders": "@other.lan", "enabled": "on",
                                         "tls_verify": "on"}, follow_redirects=False)
    assert r.status_code == 303
    relay = env.queue.relays.route("x@other.lan")[0]
    assert relay["name"] == "second"
    r = client.post(f"/relays/{relay['id']}", data={"name": "second", "host": "smtp.example.net", "port": "587",
                                                    "security": "starttls", "senders": "@home.lan", "enabled": "on"})
    assert "already used by relay" in r.text
    assert "second" in client.get("/relays").text
    client.post(f"/relays/{relay['id']}/delete")
    assert env.queue.relays.route("x@other.lan") == (None, None)


def alert_subjects(env):
    return [m["subject"] for m in env.db.query("SELECT subject FROM messages WHERE client_name = 'Alert' ORDER BY id")]


def test_no_alerts_without_address(env):
    env.relay_down()
    env.send()
    with pytest.raises(smtplib.SMTPSenderRefused):
        env.send(mail_from="evil@example.com")
    assert alert_subjects(env) == []


def test_relay_down_alert_once_and_recovery(env):
    env.settings.update({"alert_address": "admin@example.de"})
    env.relay_down()
    env.send()
    env.send(mail_from="camera@home.lan")  # second failure during the same outage: no second alert
    assert alert_subjects(env) == ["[smtp-relay] Relay “upstream” is not working"]
    env.relay_up()
    env.make_due()
    env.run(env.queue.process_due())
    assert alert_subjects(env) == ["[smtp-relay] Relay “upstream” is not working",
                                   "[smtp-relay] Relay “upstream” works again"]
    assert all(m["status"] == "relayed" for m in env.db.query("SELECT status FROM messages"))
    alerts = [m for m in env.upstream.messages if m.rcpt_tos == ["admin@example.de"]]
    assert len(alerts) == 2 and b"Subject: [smtp-relay] Relay" in alerts[0].content


def test_relay_down_alert_prefers_other_relay(env):
    _, errors = env.queue.relays.save({"name": "backup", "host": "127.0.0.1", "port": env.up_port,
                                       "security": "none", "senders": ["@backup.lan"]})
    assert not errors
    env.settings.update({"alert_address": "admin@example.de"})
    env.relay_down()
    env.send()
    alert = env.db.query_one("SELECT * FROM messages WHERE client_name = 'Alert'")
    assert alert["relay_id"] == env.queue.relays.route("x@backup.lan")[0]["id"]


def test_recipient_rejection_is_no_relay_outage(env):
    """Recipient rejections are not relay outages."""
    env.settings.update({"alert_address": "admin@example.de"})
    env.upstream.reject_rcpt.add("bad@example.de")
    with pytest.raises(smtplib.SMTPDataError):
        env.send(rcpts=["bad@example.de"])
    assert alert_subjects(env) == ["[smtp-relay] Undeliverable: Backup ok"]


def test_queue_backlog_alert(env):
    env.settings.update({"alert_address": "admin@example.de", "alert_queue_backlog_minutes": 5,
                         "alert_relay_down": False})
    env.relay_down()
    env.send()
    env.queue.alerts.check_queue_backlog()
    assert alert_subjects(env) == []  # not stuck long enough yet
    env.db.execute("UPDATE messages SET queued_at = ? WHERE id = 1", (time.time() - 600,))
    env.queue.alerts.check_queue_backlog()
    env.queue.alerts.check_queue_backlog()
    assert alert_subjects(env) == ["[smtp-relay] 1 message(s) waiting in the queue"]
    env.relay_up()
    env.make_due()
    env.run(env.queue.process_due())
    env.queue.alerts.check_queue_backlog()
    assert alert_subjects(env)[-1] == "[smtp-relay] Queue is empty again"


def test_rejection_alerts_are_throttled(env):
    env.settings.update({"alert_address": "admin@example.de", "alert_client_rejected": True})
    for _ in range(2):
        with pytest.raises(smtplib.SMTPSenderRefused):
            env.send(mail_from="evil@example.com")
    env.settings.update({"allowed_networks": ["10.0.0.0/8"]})
    for _ in range(2):
        with pytest.raises(smtplib.SMTPConnectError):
            smtplib.SMTP("127.0.0.1", env.port)
    assert alert_subjects(env) == ["[smtp-relay] Rejected unknown sender evil@example.com",
                                   "[smtp-relay] Rejected connection from 127.0.0.1"]


def test_disabled_alert_kind(env):
    env.settings.update({"alert_address": "admin@example.de", "alert_sender_rejected": False})
    with pytest.raises(smtplib.SMTPSenderRefused):
        env.send(mail_from="evil@example.com")
    assert alert_subjects(env) == []


def test_login_failed_alert_and_test_alert(env):
    client = web_client(env)
    env.settings.update({"alert_address": "admin@example.de", "public_url": "https://relay.example.de/"})
    client.post("/login", data={"username": "admin", "password": "wrong"})
    assert alert_subjects(env) == ["[smtp-relay] Failed login from testclient"]
    r = client.post("/settings/test-alert", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/messages/")
    test_alert = env.db.query_one("SELECT * FROM messages WHERE subject = '[smtp-relay] Test alert'")
    assert test_alert["status"] == "relayed"
    assert b"Details: https://relay.example.de/" in env.upstream.messages[-1].content
    env.settings.update({"alert_address": ""})
    r = client.post("/settings/test-alert", follow_redirects=False)
    assert r.headers["location"] == "/settings?alert_error=1#alerts"


def test_alert_sender_address(env):
    """Alerts keep "smtp-relay" as display name and are not rewritten by the relay."""
    assert not env.queue.relays.save({"rewrite_name_mode": "address"}, env.relay_id)[1]
    env.settings.update({"alert_address": "admin@example.de"})
    client = web_client(env)
    client.post("/settings/test-alert")
    msg = env.upstream.messages[-1]
    assert msg.mail_from == "relay@example.de"  # the relay's rewriting address
    assert b"From: smtp-relay <relay@example.de>" in msg.content and b"X-Original-From" not in msg.content

    env.settings.update({"alert_from_address": "alerts@example.de"})
    client.post("/settings/test-alert")
    msg = env.upstream.messages[-1]
    assert msg.mail_from == "alerts@example.de"
    assert b"From: smtp-relay <alerts@example.de>" in msg.content


def test_alert_sender_fallbacks():
    from app.alerts import Alerts
    relay = {"rewrite_enabled": False, "rewrite_from_address": "", "username": "apikey"}
    settings = {"alert_from_address": "", "alert_address": "admin@example.de"}
    assert Alerts.sender_address(relay, settings) == "admin@example.de"  # "apikey" is no address
    relay["username"] = "me@mailbox.example"
    assert Alerts.sender_address(relay, settings) == "me@mailbox.example"
    relay.update(rewrite_enabled=True, rewrite_from_address="relay@example.de")
    assert Alerts.sender_address(relay, settings) == "relay@example.de"
    settings["alert_from_address"] = "alerts@example.de"
    assert Alerts.sender_address(relay, settings) == "alerts@example.de"


TELEGRAM_TOKEN = "123456789:AAH" + "x" * 32


def telegram_outbox(env):
    sent = []
    env.queue.alerts.telegram_sender = lambda token, chat, text: sent.append((token, chat, text))
    return sent


def test_alerts_also_go_to_telegram(env):
    sent = telegram_outbox(env)
    env.settings.update({"alert_address": "admin@example.de", "telegram_bot_token": TELEGRAM_TOKEN,
                         "telegram_chat_id": "42", "public_url": "https://relay.example.de"})
    env.relay_down()
    env.send()
    assert len(sent) == 1
    token, chat, text = sent[0]
    assert token == TELEGRAM_TOKEN and chat == "42"
    assert text.startswith("[smtp-relay] Relay “upstream” is not working")
    assert "Details: https://relay.example.de/messages/1" in text
    assert alert_subjects(env) == ["[smtp-relay] Relay “upstream” is not working"]  # mail as well


def test_telegram_without_alert_mail(env):
    sent = telegram_outbox(env)
    env.settings.update({"telegram_bot_token": TELEGRAM_TOKEN, "telegram_chat_id": "-1001234567890"})
    with pytest.raises(smtplib.SMTPSenderRefused):
        env.send(mail_from="evil@example.com")
    assert [t.splitlines()[0] for _, _, t in sent] == ["[smtp-relay] Rejected unknown sender evil@example.com"]
    assert alert_subjects(env) == []
    env.queue.alerts.test()  # the mail test alert does not go to Telegram
    assert len(sent) == 1


def test_telegram_settings(env, monkeypatch):
    from app import telegram
    client = web_client(env)
    base = {"allowed_networks": "127.0.0.0/8", "smtp_hostname": "x", "max_message_size_mb": "10",
            "relay_timeout": "5", "retention_days": "7", "retry_intervals": "1", "queue_max_age_hours": "24",
            "alert_queue_backlog_minutes": "30", "alert_relay_id": "0"}
    r = client.post("/settings", data={**base, "telegram_bot_token": "wrong", "telegram_chat_id": "abc"})
    assert "Invalid Telegram bot token" in r.text and "Invalid Telegram chat id" in r.text
    r = client.post("/settings", data={**base, "telegram_bot_token": TELEGRAM_TOKEN, "telegram_chat_id": "42"},
                    follow_redirects=False)
    assert r.status_code == 303 and env.settings.get("telegram_bot_token") == TELEGRAM_TOKEN
    page = client.get("/settings").text
    assert TELEGRAM_TOKEN not in page and "stored – leave empty to keep it" in page
    client.post("/settings", data={**base, "telegram_chat_id": "42"})  # empty token field keeps the token
    assert env.settings.get("telegram_bot_token") == TELEGRAM_TOKEN

    sent = []
    monkeypatch.setattr(telegram, "send_message", lambda token, chat, text: sent.append(chat))
    r = client.post("/settings/telegram-test", follow_redirects=False)
    assert r.headers["location"] == "/settings?telegram=ok#telegram" and sent == ["42"]

    def fail(token, chat, text):
        raise telegram.TelegramError("Forbidden: bot can't initiate conversation with a user")
    monkeypatch.setattr(telegram, "send_message", fail)
    r = client.post("/settings/telegram-test")
    assert "Telegram: Forbidden: bot can&#39;t initiate conversation" in r.text

    monkeypatch.setattr(telegram, "find_chats", lambda token: [{"id": "-100123", "type": "group", "name": "Homelab"}])
    r = client.post("/settings/telegram-chats")
    assert "Homelab" in r.text and "Use this chat" in r.text
    client.post("/settings/telegram-chat", data={"chat_id": "-100123"})
    assert env.settings.get("telegram_chat_id") == "-100123"

    client.post("/settings", data={**base, "clear_telegram_token": "on", "telegram_chat_id": "-100123"})
    assert env.settings.get("telegram_bot_token") == ""
