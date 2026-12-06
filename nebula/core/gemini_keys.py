"""Gemini API key discovery and rotation shared by every LLM caller.

Operators can provide **several** API keys and the platform will rotate to the
next one when a key runs out of quota (HTTP 429) or is revoked (401/403).

Sources (in priority order, duplicates removed):

1. An explicit value passed by the caller (may contain several keys).
2. ``GEMINI_API_KEYS`` / ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY`` environment
   variables. A variable may contain one key per line, comma or semicolon.
3. Key files: ``GEMINI_APIKEY_FILE`` / ``GEMINI_API_KEYS_FILE`` and the default
   locations ``/nebula/gemini_apikey``, ``gemini_apikey``, ``/nebula/apikey``,
   ``apikey``. Each non-empty line is one key (``#`` starts a comment).

The module keeps a process-wide cooldown map so every caller (frontend chat,
node agents, crew backend) observes the same rotation state. State helpers are
best-effort and never raise: the safe-degradation contract of the platform is
preserved.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time

#: One key per line, but also accept comma/semicolon separated values.
_KEY_SPLIT_RE = re.compile(r"[\s,;]+")

#: Files probed when no explicit key file is configured.
DEFAULT_KEY_FILES = (
    "/nebula/gemini_apikey",
    "gemini_apikey",
    "/nebula/apikey",
    "apikey",
)

#: Environment variables that may carry one or more keys.
_KEY_ENV_VARS = ("GEMINI_API_KEYS", "GEMINI_API_KEY", "GOOGLE_API_KEY")

#: Environment variables that point to a key file.
_KEY_FILE_ENV_VARS = ("GEMINI_APIKEY_FILE", "GEMINI_API_KEYS_FILE")

DEFAULT_KEY_COOLDOWN_S = 300.0
DEFAULT_INVALID_KEY_COOLDOWN_S = 3600.0

_LOCK = threading.Lock()
#: key -> monotonic timestamp until which the key should not be used.
_COOLDOWN_UNTIL: dict[str, float] = {}


def _cooldown_s(env: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(env, str(default))))
    except (TypeError, ValueError):
        return default


def split_api_keys(raw: str | None) -> list[str]:
    """Split a raw string into individual keys (one per line/comma/semicolon)."""
    if not raw:
        return []
    keys: list[str] = []
    for line in str(raw).splitlines():
        line = line.split("#", 1)[0]
        for token in _KEY_SPLIT_RE.split(line.strip()):
            token = token.strip()
            if token:
                keys.append(token)
    return keys


def _dedupe(keys: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _read_key_file(path: str) -> list[str]:
    try:
        with open(path) as handle:
            return split_api_keys(handle.read())
    except (OSError, UnicodeError):
        return []


def _key_files() -> list[str]:
    files: list[str] = []
    for env in _KEY_FILE_ENV_VARS:
        value = os.environ.get(env, "").strip()
        if value:
            files.append(value)
    files.extend(DEFAULT_KEY_FILES)
    return _dedupe(files)


def discover_gemini_keys(explicit: str | None = None) -> list[str]:
    """Return every configured key, preserving priority order.

    Never raises; an unreadable file or missing environment is simply skipped.
    """
    keys: list[str] = []
    keys.extend(split_api_keys(explicit))
    for env in _KEY_ENV_VARS:
        keys.extend(split_api_keys(os.environ.get(env, "")))
    for path in _key_files():
        keys.extend(_read_key_file(path))
    return _dedupe(keys)


def key_on_cooldown(key: str) -> bool:
    """True while a key is marked exhausted/invalid."""
    if not key:
        return True
    with _LOCK:
        until = _COOLDOWN_UNTIL.get(key)
        if until is None:
            return False
        if until <= time.monotonic():
            _COOLDOWN_UNTIL.pop(key, None)
            return False
        return True


def mark_key_exhausted(key: str, seconds: float | None = None) -> None:
    """Park a key that returned 429 (quota) for ``seconds`` (default 300s)."""
    if not key:
        return
    wait = _cooldown_s("GEMINI_KEY_COOLDOWN_S", DEFAULT_KEY_COOLDOWN_S) if seconds is None else seconds
    with _LOCK:
        _COOLDOWN_UNTIL[key] = time.monotonic() + max(0.0, wait)
    logging.warning("SMAC | Gemini key agotada (cuota); rotando a la siguiente (%s)", _mask(key))


def mark_key_invalid(key: str, seconds: float | None = None) -> None:
    """Park a key that returned 401/403 for a long cooldown (default 1h)."""
    if not key:
        return
    wait = (
        _cooldown_s("GEMINI_KEY_INVALID_COOLDOWN_S", DEFAULT_INVALID_KEY_COOLDOWN_S)
        if seconds is None
        else seconds
    )
    with _LOCK:
        _COOLDOWN_UNTIL[key] = time.monotonic() + max(0.0, wait)
    logging.warning("SMAC | Gemini key inválida/revocada; se descarta temporalmente (%s)", _mask(key))


def note_key_success(key: str) -> None:
    """A successful call proves the key is healthy again."""
    if not key:
        return
    with _LOCK:
        _COOLDOWN_UNTIL.pop(key, None)


def available_gemini_keys(explicit: str | None = None) -> list[str]:
    """Keys that are not currently parked, preserving order."""
    return [key for key in discover_gemini_keys(explicit) if not key_on_cooldown(key)]


def current_gemini_key(explicit: str | None = None) -> str:
    """Highest-priority currently usable key, or "" when none is configured."""
    keys = discover_gemini_keys(explicit)
    for key in keys:
        if not key_on_cooldown(key):
            return key
    # All keys are cooling down: returning the first keeps callers functional
    # in case the quota recovered (and lets a 429 re-arm the cooldown).
    return keys[0] if keys else ""


def rotation_candidates(explicit: str | None = None) -> list[str]:
    """All configured keys; usable ones first, parked ones as last resort."""
    keys = discover_gemini_keys(explicit)
    usable = [key for key in keys if not key_on_cooldown(key)]
    parked = [key for key in keys if key_on_cooldown(key)]
    return usable + parked


def reset_key_cooldowns() -> None:
    """Clear rotation state (tests / manual recovery)."""
    with _LOCK:
        _COOLDOWN_UNTIL.clear()


def _mask(key: str) -> str:
    key = str(key or "")
    if len(key) <= 8:
        return "***"
    return f"{key[:4]}…{key[-2:]}"


__all__ = [
    "DEFAULT_INVALID_KEY_COOLDOWN_S",
    "DEFAULT_KEY_COOLDOWN_S",
    "available_gemini_keys",
    "current_gemini_key",
    "discover_gemini_keys",
    "key_on_cooldown",
    "mark_key_exhausted",
    "mark_key_invalid",
    "note_key_success",
    "reset_key_cooldowns",
    "rotation_candidates",
    "split_api_keys",
]
