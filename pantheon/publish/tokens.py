"""Pantheon credential store: macOS Keychain, Windows Credential Manager or the Linux keyring (Secret Service:
GNOME Keyring, KWallet); nothing on disk, nothing in logs.

Owned by the HUB session. Every publisher stores and reads its OAuth tokens / app secrets only through here.

- Secrets never appear in a process's command line (`ps` can read those): they are written to `security -i`
  through stdin, base64-encoded so no quoting can break.
- Values are JSON dicts (e.g. {"access_token": ..., "refresh_token": ..., "expires_at": ...}).
- Errors never include the secret.
- Windows: Credential Manager (generic credentials, persisted on this computer only, never roaming). A credential
  holds at most 2,560 bytes, so longer values are split over "<name>", "<name>#1", "<name>#2", ...
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
import sys

SERVICE_PREFIX = "pantheon"
_SAFE = re.compile(r"^[A-Za-z0-9._@-]{1,100}$")


class TokenError(Exception):
    pass


def _names(platform: str, key: str) -> tuple[str, str]:
    if not (_SAFE.match(platform) and _SAFE.match(key)):
        raise TokenError("platform/key may contain only letters, digits and . _ @ -")
    return f"{SERVICE_PREFIX}.{platform}", key


# ---------------------------------------------------------------- Linux keyring (Secret Service over D-Bus)
_LINUX = sys.platform.startswith("linux")
NO_KEYRING = ("No keyring found. Pantheon keeps sign-ins in your desktop's keyring (GNOME Keyring or KWallet), "
              "never in files; log in to a desktop session that has one, then try again.")


def _ss_collection():
    try:
        import secretstorage
        conn = secretstorage.dbus_init()
        col = secretstorage.get_default_collection(conn)
        if col.is_locked():
            col.unlock()                                   # the desktop asks for the keyring password
        if col.is_locked():
            raise TokenError("The keyring is locked; unlock it and try again.")
        return col
    except TokenError:
        raise
    except Exception:
        raise TokenError(NO_KEYRING) from None


def _ss_attrs(service: str, account: str) -> dict:
    return {"application": "pantheon", "service": service, "account": account}


def _ss_items(service: str, account: str):
    return list(_ss_collection().search_items(_ss_attrs(service, account)))


# ---------------------------------------------------------------- Windows Credential Manager
_WIN = sys.platform == "win32"
_CHUNK = 2000                      # characters of base64 per credential (limit is 2,560 bytes)


def _wincred():
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
    adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    adv.CredFree.argtypes = [ctypes.c_void_p]
    return ctypes, CREDENTIAL, adv


def _w_write(target: str, data: bytes) -> None:
    ctypes, CREDENTIAL, adv = _wincred()
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    c = CREDENTIAL(Type=1, TargetName=target, CredentialBlobSize=len(data), CredentialBlob=buf,
                   Persist=2, UserName="pantheon")          # 1 = generic, 2 = this computer only
    if not adv.CredWriteW(ctypes.byref(c), 0):
        raise TokenError(f"could not save {target} to Credential Manager (error {ctypes.get_last_error()})")


def _w_read(target: str) -> bytes | None:
    ctypes, CREDENTIAL, adv = _wincred()
    p = ctypes.POINTER(CREDENTIAL)()
    if not adv.CredReadW(target, 1, 0, ctypes.byref(p)):
        return None
    try:
        return ctypes.string_at(p.contents.CredentialBlob, p.contents.CredentialBlobSize)
    finally:
        adv.CredFree(p)


def _w_delete(target: str) -> bool:
    ctypes, _, adv = _wincred()
    return bool(adv.CredDeleteW(target, 1, 0))


def _chunks_save(base: str, blob: str, write, read, delete) -> None:
    parts = [blob[i:i + _CHUNK] for i in range(0, len(blob), _CHUNK)] or [""]
    old = _chunks_count(base, read)
    for i, part in enumerate(parts):
        write(base if i == 0 else f"{base}#{i}", (f"{len(parts)}|{part}" if i == 0 else part).encode())
    for i in range(len(parts), old):                      # a shorter value than before: drop the leftovers
        delete(f"{base}#{i}")


def _chunks_count(base: str, read) -> int:
    head = read(base)
    try:
        return int(head.decode().split("|", 1)[0]) if head else 0
    except ValueError:
        return 1


def _chunks_load(base: str, read) -> str | None:
    head = read(base)
    if head is None:
        return None
    n, first = head.decode().split("|", 1)
    rest = []
    for i in range(1, int(n)):
        part = read(f"{base}#{i}")
        if part is None:
            raise TokenError(f"{base} in Credential Manager is incomplete; connect again")
        rest.append(part.decode())
    return first + "".join(rest)


def _chunks_delete(base: str, read, delete) -> bool:
    n = _chunks_count(base, read)
    for i in range(1, n):
        delete(f"{base}#{i}")
    return delete(base) if n else False


def save(platform: str, key: str, value: dict) -> None:
    service, account = _names(platform, key)
    if _WIN:
        return _chunks_save(f"{service}/{account}", base64.b64encode(json.dumps(value).encode()).decode(),
                            _w_write, _w_read, _w_delete)
    if _LINUX:
        _ss_collection().create_item(f"Pantheon: {service}/{account}", _ss_attrs(service, account),
                                     json.dumps(value).encode(), replace=True, content_type="application/json")
        return
    blob = base64.b64encode(json.dumps(value).encode()).decode()
    cmd = f"add-generic-password -U -a {account} -s {service} -l {service} -w {blob}\n"
    r = subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True, timeout=20)
    if r.returncode != 0 or "error" in (r.stderr or "").lower():
        raise TokenError(f"could not save {service}/{account} to the Keychain (security exit {r.returncode})")


def load(platform: str, key: str) -> dict | None:
    service, account = _names(platform, key)
    if _WIN:
        blob = _chunks_load(f"{service}/{account}", _w_read)
        if blob is None:
            return None
        try:
            return json.loads(base64.b64decode(blob))
        except Exception:
            raise TokenError(f"{service}/{account} in Credential Manager is not in Pantheon's format") from None
    if _LINUX:
        items = _ss_items(service, account)
        if not items:
            return None
        try:
            return json.loads(items[0].get_secret())
        except Exception:
            raise TokenError(f"{service}/{account} in the keyring is not in Pantheon's format") from None
    r = subprocess.run(["security", "find-generic-password", "-a", account, "-s", service, "-w"],
                       capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return None
    try:
        return json.loads(base64.b64decode(r.stdout.strip()))
    except Exception:
        raise TokenError(f"{service}/{account} in the Keychain is not in Pantheon's format") from None


def delete(platform: str, key: str) -> bool:
    service, account = _names(platform, key)
    if _WIN:
        return _chunks_delete(f"{service}/{account}", _w_read, _w_delete)
    if _LINUX:
        items = _ss_items(service, account)
        for it in items:
            it.delete()
        return bool(items)
    r = subprocess.run(["security", "delete-generic-password", "-a", account, "-s", service],
                       capture_output=True, text=True, timeout=20)
    return r.returncode == 0


def exists(platform: str, key: str) -> bool:
    service, account = _names(platform, key)
    if _WIN:
        return _w_read(f"{service}/{account}") is not None
    if _LINUX:
        try:
            return bool(_ss_items(service, account))
        except TokenError:
            return False
    r = subprocess.run(["security", "find-generic-password", "-a", account, "-s", service],
                       capture_output=True, text=True, timeout=20)
    return r.returncode == 0
