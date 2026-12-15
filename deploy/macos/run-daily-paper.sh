#!/bin/bash
# launchd entry point for the scheduled daily Paper run (macOS only).
#
# Fires every 30 minutes; the runner itself does nothing outside the regular
# session, before 10:00 America/New_York, or once today's run is done, and in
# those cases it never opens the Robinhood gateway.
#
# Secrets stay in the login Keychain and reach the process only as environment
# variables, which the runner removes before doing anything else:
#   ainvest-anthropic-api-key  -> ANTHROPIC_API_KEY   (research model)
#   ainvest-sec-contact        -> AINVEST_SEC_CONTACT (SEC EDGAR User-Agent)
#   telegram-alerts-bot-token  -> TELEGRAM_BOT_TOKEN  (owner alerts; optional,
#   telegram-alerts-chat-id    -> TELEGRAM_CHAT_ID     only for telegram.py)
# The Robinhood credential is read by rh-mcp from its own Keychain item.
set -euo pipefail

REPO="${AINVEST_REPO:-$HOME/codebase/ainvest}"
CONF="${AINVEST_CONF:-$HOME/.config/ainvest}"
STATE="${AINVEST_STATE:-$HOME/Library/Application Support/ainvest/daily-paper}"
LOGS="$HOME/Library/Logs/ainvest"
mkdir -p "$LOGS" "$STATE"
chmod 700 "$STATE"

keychain() {
  /usr/bin/security find-generic-password -s "$1" -w 2>/dev/null || true
}

ANTHROPIC_API_KEY="$(keychain ainvest-anthropic-api-key)"
AINVEST_SEC_CONTACT="$(keychain ainvest-sec-contact)"
export ANTHROPIC_API_KEY AINVEST_SEC_CONTACT

set +e
out="$("$REPO/.venv/bin/ainvest-daily-paper" \
  --config "$CONF/daily-paper.yaml" \
  --env-file "$CONF/staging.env" \
  --secrets-dir "$CONF/secrets" \
  --risk-config "$CONF/risk-rules.yaml" \
  --instrument-reference "$CONF/instrument-reference.yaml" \
  --state-dir "$STATE" 2>>"$LOGS/daily-paper.err")"
status=$?
set -e
unset ANTHROPIC_API_KEY AINVEST_SEC_CONTACT

# The runner's own summary is the last stdout line that is a JSON object naming
# its command; library log lines may also reach stdout and are not the summary.
summary="$(printf '%s\n' "$out" | grep '^{.*"command": "daily_paper"' | tail -n 1 || true)"
if [[ -z "$summary" ]]; then
  summary="{\"command\": \"daily_paper\", \"status\": \"error\", \"code\": \"no_summary_exit_$status\"}"
fi
printf '%s %s\n' "$(date -u +%FT%TZ)" "$summary" >>"$LOGS/daily-paper.log"

# Notify once per real run, never for the half-hourly "skipped" launches, and
# only once per day for the same failure (a failed day retries every 30 min).
if ! printf '%s' "$summary" | grep -q '"status": "skipped"'; then
  notify=1
  if [[ "$status" -ne 0 ]]; then
    marker="$STATE/.notified-$(date -u +%F)"
    if [[ -f "$marker" ]] && grep -qxF -- "$summary" "$marker"; then
      notify=0
    else
      printf '%s\n' "$summary" >>"$marker"
    fi
  fi
  if [[ "$notify" -eq 1 ]]; then
    text="$(printf '%s' "$summary" | "$REPO/.venv/bin/python" -I "$REPO/deploy/macos/summarize.py" 2>/dev/null \
      || echo "daily paper finished with status $status")"
    /usr/bin/osascript -e "display notification \"$text\" with title \"ainvest 模拟盘\"" >/dev/null 2>&1 || true
    # The same line on the owner's phone; a failure says so first. Without the
    # two Keychain items telegram.py sends nothing.
    if [[ "$status" -ne 0 ]]; then title="ainvest 模拟盘运行失败（退出码 $status）"; else title="ainvest 模拟盘今日结果"; fi
    printf '%s\n%s\n' "$title" "$text" \
      | TELEGRAM_BOT_TOKEN="$(keychain telegram-alerts-bot-token)" TELEGRAM_CHAT_ID="$(keychain telegram-alerts-chat-id)" \
        "$REPO/.venv/bin/python" -I "$REPO/deploy/macos/telegram.py" send >/dev/null 2>>"$LOGS/daily-paper.err" || true
  fi
fi
exit "$status"
