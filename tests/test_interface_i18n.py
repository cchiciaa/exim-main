"""Regression checks for the browser interface language dictionaries."""

from pathlib import Path
import re


I18N_SOURCE = (Path(__file__).parents[1] / "web" / "i18n.js").read_text(encoding="utf-8")


def language_keys(code: str) -> set[str]:
    """Read the keys declared by one language block in i18n.js."""
    start = I18N_SOURCE.index(f"  {code}: {{")
    next_code = {"id": "en", "tl": "vi"}[code]
    end = I18N_SOURCE.index(f"\n  {next_code}: {{", start)
    return set(re.findall(r"^\s+'([^']+)':", I18N_SOURCE[start:end], re.MULTILINE))


def test_tagalog_has_the_same_keys_as_indonesian():
    assert language_keys("tl") == language_keys("id")


def test_tagalog_is_offered_with_a_tagalog_locale():
    assert "{ code: 'tl', label: 'TL', name: 'Tagalog', locale: 'fil-PH'" in I18N_SOURCE
