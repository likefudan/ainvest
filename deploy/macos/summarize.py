"""One-line notification text from the daily Paper report on stdin."""

import json
import sys

try:
    report = json.loads(sys.stdin.read())
except ValueError:
    print("daily paper: unreadable output")
    raise SystemExit(0) from None
parts = []
for line in report.get("symbols", []):
    trade = line.get("trade")
    if trade:
        detail = f"{trade['side']} {trade['quantity']}@{trade['price']}"
    else:
        detail = line.get("code") or line.get("signal") or line.get("terminal") or "-"
    parts.append(f"{line.get('symbol')} {detail}")
account = report.get("account", {})
head = " ".join(str(v) for v in (report.get("status"), report.get("code")) if v)
tail = f"equity {account.get('equity', '?')} ({account.get('total_return_pct', '?')}%)"
print(" | ".join([head, "; ".join(parts), tail]).replace('"', "'"))
