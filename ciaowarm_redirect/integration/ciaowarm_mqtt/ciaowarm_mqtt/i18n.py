"""Lightweight runtime translation helper for the local integration."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_TRANSLATIONS: dict[str, dict] = {}
_TRANSLATIONS_DIR = Path(__file__).parent / "translations"


def _preload_all() -> None:
    """Load all supported translations synchronously (run via executor)."""
    for language in ("zh-Hans", "en"):
        _load(language)


async def async_preload(hass) -> None:
    """Preload translations outside the event loop to avoid blocking I/O."""
    if "zh-Hans" in _TRANSLATIONS and "en" in _TRANSLATIONS:
        return
    await hass.async_add_executor_job(_preload_all)


def _normalize_language(language: Any) -> str:
    value = str(language or "en")
    lowered = value.lower()
    if lowered.startswith("zh"):
        return "zh-Hans"
    if lowered.startswith("en"):
        return "en"
    return "en"


def _load(language: str) -> dict:
    if language in _TRANSLATIONS:
        return _TRANSLATIONS[language]
    data: dict = {}
    try:
        path = _TRANSLATIONS_DIR / f"{language}.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
        elif language != "en":
            fallback = _TRANSLATIONS_DIR / "en.json"
            if fallback.exists():
                data = json.loads(fallback.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    _TRANSLATIONS[language] = data
    return data


def _lookup(language: str, key: str) -> str | None:
    data = _load(language).get("text", {})
    value = data.get(key)
    if isinstance(value, str):
        return value
    if language != "en":
        fallback = _load("en").get("text", {}).get(key)
        if isinstance(fallback, str):
            return fallback
    return None


def localize(hass, key: str, **kwargs) -> str:
    """Return translated text for the current HA language."""
    language = _normalize_language(getattr(getattr(hass, "config", None), "language", "en"))
    text = _lookup(language, key)
    if text is None:
        text = key
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text
    return text


def mode_from_legacy_label(value: Any) -> str | None:
    """Map a previously stored translated mode label back to its mode key."""
    if not isinstance(value, str):
        return None
    for language in ("zh-Hans", "en"):
        for mode in ("local_only", "local_first", "cloud_only"):
            label = _lookup(language, f"mode.{mode}")
            if label and value == label:
                return mode
    return None


def localize_mode_options(hass) -> list[dict]:
    """Return SelectSelector option dictionaries for the mode dropdown."""
    return [
        {"value": "local_only", "label": localize(hass, "mode.local_only")},
        {"value": "local_first", "label": localize(hass, "mode.local_first")},
        {"value": "cloud_only", "label": localize(hass, "mode.cloud_only")},
    ]
