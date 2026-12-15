#!/bin/bash
# One-time: connect the owner's Telegram chat for alerts (macOS only).
#
# 1. In Telegram, create a bot with @BotFather and send it /start.
# 2. Store its token (prompted, never echoed):
#      security add-generic-password -U -s telegram-alerts-bot-token -a ainvest -w
# 3. Run this script. It finds your chat with the bot, saves the chat id as
#    telegram-alerts-chat-id, and sends a test message.
set -euo pipefail
REPO="${AINVEST_REPO:-$HOME/codebase/ainvest}"
TELEGRAM_BOT_TOKEN="$(/usr/bin/security find-generic-password -s telegram-alerts-bot-token -w 2>/dev/null || true)"
export TELEGRAM_BOT_TOKEN
exec "$REPO/.venv/bin/python" -I "$REPO/deploy/macos/telegram.py" setup
