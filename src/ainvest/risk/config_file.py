"""Operator-configurable risk limits (DEC-012) loaded from one YAML file.

The owner decided on 2026-12-12 that concrete risk limits are operator
configuration rather than constants. This loader maps a YAML document onto the
strict :class:`~ainvest.risk.models.RiskRuleConfig` with no defaults:

* a missing file, missing field, unknown field, placeholder value, or invalid
  number raises :class:`~ainvest.config.ConfigError`, so a caller that has no
  valid limits cannot build a risk config and every order stays rejected
  (DEC-002 fail-closed behaviour is unchanged);
* the file must be a regular, non-symlink file under a size bound and is read
  with safe YAML only.

``config/risk-rules.example.yaml`` carries conservative *suggested* values; it
is an example, not an approval.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from ainvest.config import ConfigError, load_yaml_mapping
from ainvest.risk.models import RiskRuleConfig

MAX_RISK_CONFIG_BYTES: Final = 64 * 1024
PLACEHOLDER_PREFIX: Final = "PLACEHOLDER"


def _contains_placeholder(node: Any) -> bool:
    if isinstance(node, str):
        return node.strip().upper().startswith(PLACEHOLDER_PREFIX)
    if isinstance(node, dict):
        return any(_contains_placeholder(value) for value in node.values())
    if isinstance(node, list | tuple):
        return any(_contains_placeholder(value) for value in node)
    return False


def load_risk_rule_config(path: Path | str) -> RiskRuleConfig:
    """Load operator risk limits or raise ``ConfigError``; never default."""

    file_path = Path(path)
    try:
        if file_path.is_symlink() or not file_path.is_file():
            raise ConfigError("Risk config must be a regular file", code="RISK_CONFIG_FILE")
        if file_path.stat().st_size > MAX_RISK_CONFIG_BYTES:
            raise ConfigError("Risk config exceeds the size bound", code="RISK_CONFIG_SIZE")
    except OSError as exc:
        raise ConfigError("Risk config is unreadable", code="RISK_CONFIG_FILE") from exc
    raw = load_yaml_mapping(file_path)
    if _contains_placeholder(raw):
        raise ConfigError(
            "Risk config still contains placeholder values", code="RISK_CONFIG_PLACEHOLDER"
        )
    try:
        return RiskRuleConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError("Risk config failed validation", code="RISK_CONFIG_INVALID") from exc


__all__ = ["MAX_RISK_CONFIG_BYTES", "load_risk_rule_config"]
