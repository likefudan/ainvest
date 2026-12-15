"""Owner alerts on Telegram for the scheduled Mac jobs (macOS, stdlib only).

Run with the interpreter's isolated mode (`python -I`), like summarize.py.

  send   One plain-text message from stdin to the owner's chat. Token and chat
         id come from TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID; without them it
         does nothing and exits 0, so an unconfigured Mac stays quiet.
  setup  Find the owner's private chat with the bot (send the bot /start
         first), store its id in the login Keychain as telegram-alerts-chat-id,
         and send a test message. The token is read from TELEGRAM_BOT_TOKEN.

A message is a notice only. Nothing here reads replies or approves anything.
The token is never printed and never put on a command line.
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

API = "https://api.telegram.org"
CHAT_ITEM = "telegram-alerts-chat-id"
LIMIT = 3500  # Telegram allows 4096; leave room and never split a message.


def call(token: str, method: str, payload: dict) -> dict:
    request = urllib.request.Request(
        f"{API}/bot{token}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "ainvest-mac-alerts"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        # The URL holds the token: report the status only.
        raise SystemExit(f"Telegram answered {error.code} to {method}") from None
    except (urllib.error.URLError, TimeoutError, ValueError):
        raise SystemExit(f"Telegram unreachable for {method}") from None


def plain(text: str) -> str:
    # Keep line breaks; drop other control and format characters.
    kept = "".join(c for c in text if c == "\n" or (c.isprintable() and c not in "\u2028\u2029"))
    return kept.strip()[:LIMIT]


def send() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    text = plain(sys.stdin.read())
    if not token or not chat or not text:
        return 0
    call(token, "sendMessage", {"chat_id": chat, "text": text, "disable_web_page_preview": True})
    return 0


KEYCHAIN_SET = ["/usr/bin/security", "add-generic-password", "-U", "-s", CHAT_ITEM, "-a", "ainvest"]


def setup() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise SystemExit("telegram-alerts-bot-token is not in the Keychain yet")
    bot = call(token, "getMe", {}).get("result", {})
    updates = call(token, "getUpdates", {"allowed_updates": ["message"]}).get("result", [])
    chats = {}
    for update in updates:
        chat = (update.get("message") or {}).get("chat") or {}
        if chat.get("type") == "private" and isinstance(chat.get("id"), int):
            chats[chat["id"]] = chat.get("username") or chat.get("first_name") or "?"
    if len(chats) != 1:
        raise SystemExit(
            f"expected one private chat with @{bot.get('username', '?')}, found {len(chats)}: "
            "send the bot /start from your own account only, then run setup again"
        )
    ((chat_id, name),) = chats.items()
    subprocess.run(
        [*KEYCHAIN_SET, "-w", str(chat_id)],
        check=True,
    )
    hello = "ainvest 提醒已接通。以后出错或需要你处理时会发到这里。"
    call(token, "sendMessage", {"chat_id": chat_id, "text": hello})
    print(f"bot @{bot.get('username', '?')} -> chat with {name}")
    print(f"chat id {chat_id} saved in the Keychain as {CHAT_ITEM}")
    print("Put the same token and this chat id into the review site's secrets")
    print("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "send":
        raise SystemExit(send())
    if mode == "setup":
        raise SystemExit(setup())
    raise SystemExit("usage: telegram.py send|setup")
