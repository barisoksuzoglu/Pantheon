"""Claude sign-in for ORION (clip picks) and MERLIN (captions), without a Terminal.

The Anthropic SDK finds credentials on its own (ANTHROPIC_API_KEY, or a profile saved by `ant auth login`).
For people who have neither, the welcome page saves an API key in the macOS Keychain (service
`pantheon.claude`), and `load_into_env()` hands it to the SDK at start-up through this process's environment.
The key is never printed, logged, written to a file or put in an error message.
"""
from __future__ import annotations

import os
from pathlib import Path

from .publish import tokens

_PLATFORM, _KEY = "claude", "api_key"


def _profile_saved() -> bool:
    """`ant auth login` stores profiles under ~/.config/anthropic/ (the SDK reads them with no key set)."""
    d = Path(os.environ.get("ANTHROPIC_CONFIG_DIR") or Path.home() / ".config" / "anthropic")
    return d.is_dir() and any(p.is_file() for p in d.rglob("*") if "credential" in p.name or "profile" in p.name)


def load_into_env() -> None:
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return
    try:
        v = tokens.load(_PLATFORM, _KEY)
    except Exception:  # noqa: BLE001  a broken Keychain item must not stop Pantheon; status() reports it
        return
    if v and v.get("api_key"):
        os.environ["ANTHROPIC_API_KEY"] = v["api_key"]
        os.environ["PANTHEON_CLAUDE_FROM_KEYCHAIN"] = "1"


def status() -> dict:
    if os.environ.get("PANTHEON_CLAUDE_FROM_KEYCHAIN"):
        return {"ok": True, "source": "keychain", "detail": "API key saved in Pantheon"}
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return {"ok": True, "source": "env", "detail": "API key from your environment"}
    if _profile_saved():
        return {"ok": True, "source": "profile", "detail": "signed in with ant auth login"}
    return {"ok": False, "source": None, "detail": "not signed in: clips are picked by rules, captions are templates"}


def connect(api_key: str) -> dict:
    key = (api_key or "").strip()
    if not key.startswith("sk-ant-") or len(key) < 40 or any(c.isspace() for c in key):
        return {"ok": False, "error": "That doesn't look like a Claude API key (it starts with sk-ant-). "
                                      "Copy it again from console.anthropic.com → API keys."}
    try:
        import anthropic
        anthropic.Anthropic(api_key=key, max_retries=1, timeout=20).models.list(limit=1)
    except Exception as e:  # noqa: BLE001  report the kind of failure only, never the key
        name = type(e).__name__
        if "Authentication" in name or "PermissionDenied" in name:
            return {"ok": False, "error": "Anthropic didn't accept this key. Check it isn't revoked, or create a new one."}
        return {"ok": False, "error": f"Couldn't reach Anthropic to check the key ({name}). Check your internet and try again."}
    tokens.save(_PLATFORM, _KEY, {"api_key": key})
    os.environ["ANTHROPIC_API_KEY"] = key
    os.environ["PANTHEON_CLAUDE_FROM_KEYCHAIN"] = "1"
    return {"ok": True}


def disconnect() -> dict:
    tokens.delete(_PLATFORM, _KEY)
    if os.environ.pop("PANTHEON_CLAUDE_FROM_KEYCHAIN", None):
        os.environ.pop("ANTHROPIC_API_KEY", None)
    return {"ok": True}
