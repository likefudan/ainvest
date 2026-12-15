"""deploy/macos/telegram.py: owner alerts from the scheduled Mac jobs."""

import importlib.util
import io
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "macos" / "telegram.py"


@pytest.fixture
def telegram() -> ModuleType:
    spec = importlib.util.spec_from_file_location("deploy_telegram", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plain_keeps_lines_and_drops_controls(telegram: ModuleType) -> None:
    assert telegram.plain("a\u202eb\x00c\nnext\u2028line  ") == "abc\nnextline"
    assert len(telegram.plain("x" * 5000)) == telegram.LIMIT


def test_send_without_configuration_is_silent(
    telegram: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO("hello"))

    def no_network(*_args: object) -> dict[str, Any]:
        pytest.fail("no network unless configured")

    monkeypatch.setattr(telegram, "call", no_network)
    assert telegram.send() == 0


def test_send_posts_plain_text(telegram: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr("sys.stdin", io.StringIO("run failed\nAAPL HOLD\n"))

    def record(_token: str, method: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, body))
        return {}

    monkeypatch.setattr(telegram, "call", record)
    assert telegram.send() == 0
    expected = {"chat_id": "42", "text": "run failed\nAAPL HOLD", "disable_web_page_preview": True}
    assert calls == [("sendMessage", expected)]


def test_setup_needs_exactly_one_private_chat(
    telegram: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    updates = [
        {"message": {"chat": {"id": 1, "type": "private", "first_name": "A"}}},
        {"message": {"chat": {"id": 2, "type": "private", "first_name": "B"}}},
        {"message": {"chat": {"id": -5, "type": "group"}}},
    ]
    answers: dict[str, dict[str, Any]] = {
        "getMe": {"result": {"username": "bot"}},
        "getUpdates": {"result": updates},
    }

    def answer(_token: str, method: str, _body: dict[str, Any]) -> dict[str, Any]:
        return answers.get(method, {})

    def no_save(*_args: object, **_kwargs: object) -> None:
        pytest.fail("nothing saved")

    monkeypatch.setattr(telegram, "call", answer)
    monkeypatch.setattr(telegram.subprocess, "run", no_save)
    with pytest.raises(SystemExit, match="found 2"):
        telegram.setup()
