"""Operator-configurable DEC-012 risk limits fail closed."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from ainvest.config import ConfigError
from ainvest.risk.config_file import load_risk_rule_config

REPO = Path(__file__).resolve().parents[3]
EXAMPLE = REPO / "config" / "risk-rules.example.yaml"


def _write(tmp_path: Path, document: object, name: str = "risk.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _example() -> dict[str, object]:
    loaded = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


@pytest.mark.unit
def test_example_loads_with_conservative_values() -> None:
    config = load_risk_rule_config(EXAMPLE)
    assert config.exposure.max_order_notional == Decimal("500")
    assert config.exposure.max_symbol_weight == Decimal("0.10")
    assert config.exposure.max_daily_loss == Decimal("200")
    assert config.exposure.min_cash_reserve_weight == Decimal("0.20")
    assert config.market_quality.pretrade.max_quote_age_seconds == 5
    assert [entry.symbol for entry in config.eligibility.allowlist] == ["EXMPL"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["exposure"].pop("max_daily_loss"),
        lambda d: d["exposure"].update(max_order_notional="0"),
        lambda d: d["exposure"].update(max_symbol_weight="1.5"),
        lambda d: d["exposure"].update(unexpected="1"),
        lambda d: d.pop("order_conflicts"),
        lambda d: d["eligibility"].update(allowlist=[]),
        lambda d: d["market_quality"]["pretrade"].update(max_quote_age_seconds=0),
    ],
)
def test_missing_or_invalid_limits_fail_closed(tmp_path: Path, mutate: object) -> None:
    document = _example()
    mutate(document)  # type: ignore[operator]
    with pytest.raises(ConfigError) as error:
        load_risk_rule_config(_write(tmp_path, document))
    assert error.value.code == "RISK_CONFIG_INVALID"


@pytest.mark.unit
def test_placeholder_values_fail_closed(tmp_path: Path) -> None:
    document = _example()
    document["exposure"]["max_order_notional"] = "PLACEHOLDER_MAX_ORDER_NOTIONAL"  # type: ignore[index]
    with pytest.raises(ConfigError) as error:
        load_risk_rule_config(_write(tmp_path, document))
    assert error.value.code == "RISK_CONFIG_PLACEHOLDER"


@pytest.mark.unit
def test_unsafe_files_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as missing:
        load_risk_rule_config(tmp_path / "absent.yaml")
    assert missing.value.code == "RISK_CONFIG_FILE"

    link = tmp_path / "link.yaml"
    link.symlink_to(EXAMPLE)
    with pytest.raises(ConfigError) as symlink:
        load_risk_rule_config(link)
    assert symlink.value.code == "RISK_CONFIG_FILE"

    big = tmp_path / "big.yaml"
    big.write_text("#" * (64 * 1024 + 1), encoding="utf-8")
    with pytest.raises(ConfigError) as oversized:
        load_risk_rule_config(big)
    assert oversized.value.code == "RISK_CONFIG_SIZE"

    executable = tmp_path / "exec.yaml"
    executable.write_text("!!python/object/apply:os.system ['true']\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_risk_rule_config(executable)
