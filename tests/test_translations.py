"""strings.json, en.json and de.json stay in sync."""

import json
from pathlib import Path

from custom_components.schoolboost.manager import ALL_ISSUES

BASE = Path(__file__).parent.parent / "custom_components" / "schoolboost"


def _keys(data: object, prefix: str = "") -> set[str]:
    if not isinstance(data, dict):
        return {prefix}
    out: set[str] = set()
    for key, value in data.items():
        out |= _keys(value, f"{prefix}.{key}")
    return out


def test_same_keys() -> None:
    strings = json.loads((BASE / "strings.json").read_text())
    for lang in ("en", "de"):
        other = json.loads((BASE / "translations" / f"{lang}.json").read_text())
        assert _keys(strings) == _keys(other), lang


def test_every_issue_translated() -> None:
    strings = json.loads((BASE / "strings.json").read_text())
    for kind in ALL_ISSUES:
        assert kind in strings["issues"], kind
        assert "confirm" in strings["issues"][kind]["fix_flow"]["step"]
