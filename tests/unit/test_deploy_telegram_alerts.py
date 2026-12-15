"""deploy/macos/telegram.py: owner alerts from the scheduled Mac jobs."""

import importlib.util
import io
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "macos" / "telegram.py"


@pytest.fixture
def telegram():
    spec = importlib.util.spec_from_file_location("deploy_telegram", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plain_keeps_lines_and_drops_controls(telegram):
    assert telegram.plain("a\u202eb\x00c\nnext\u2028line  ") == "abc\nnextline"
    assert len(telegram.plain("x" * 5000)) == telegram.LIMIT


def test_send_without_configuration_is_silent(telegram, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))
    monkeypatch.setattr(telegram, "call", lambda *a: pytest.fail("no network unless configured"))
    assert telegram.send() == 0


def test_send_posts_plain_text(telegram, monkeypatch):
    calls = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr("sys.stdin", io.StringIO("run failed\nAAPL HOLD\n"))
    monkeypatch.setattr(
        telegram, "call", lambda _t, method, body: calls.append((method, body)) or {}
    )
    assert telegram.send() == 0
    expected = {"chat_id": "42", "text": "run failed\nAAPL HOLD", "disable_web_page_preview": True}
    assert calls == [("sendMessage", expected)]


def test_setup_needs_exactly_one_private_chat(telegram, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    updates = [
        {"message": {"chat": {"id": 1, "type": "private", "first_name": "A"}}},
        {"message": {"chat": {"id": 2, "type": "private", "first_name": "B"}}},
        {"message": {"chat": {"id": -5, "type": "group"}}},
    ]
    answers = {"getMe": {"result": {"username": "bot"}}, "getUpdates": {"result": updates}}
    monkeypatch.setattr(telegram, "call", lambda token, method, payload: answers.get(method, {}))
    monkeypatch.setattr(telegram.subprocess, "run", lambda *a, **k: pytest.fail("nothing saved"))
    with pytest.raises(SystemExit, match="found 2"):
        telegram.setup()
