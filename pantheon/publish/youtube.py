"""APOLLO: YouTube Shorts publisher (YouTube Data API v3 + YouTube Analytics API, plain HTTP via `requests`).

Owned by the APOLLO session. Implements `pantheon.publish.base.Publisher`; MERLIN's publish stage and scheduler
call only that interface. Pantheon's welcome page calls connect_form/connect_start/connect_progress/disconnect_app;
`pantheon connect youtube` / `pantheon disconnect youtube` call `connect(cfg)` / `disconnect(cfg)`, which use the same
functions. Setup guide for guitarists: docs/connect/youtube.md.

Security
- The OAuth client (client_id/secret of the guitarist's own Google Cloud "Desktop app") and the sign-in
  (refresh/access token) live only in the OS credential store via `pantheon.publish.tokens` (macOS Keychain;
  Windows Credential Manager on Windows)
  (service `pantheon.youtube`, accounts `client`, `oauth`, `upload-<hash>`).
- Nothing secret is printed, logged, returned or written to files. Error texts are built from Google's
  `error.message`/`reason` fields only, never from headers or request bodies.
- Sign-in happens in the guitarist's own browser (loopback redirect + PKCE). We never see a password.

Facts this module relies on (checked 2026-12-13 on Google's pages; sources in the README "APOLLO" section):
- Since 2 Nov 2026 uploads from unaudited API projects are no longer locked private, so public posting and
  native scheduling (`status.publishAt`, needs privacyStatus=private) work without Google's audit. Every upload is
  still checked afterwards, and a video YouTube kept private anyway is reported as `locked_private`.
- Quota: videos.insert uses its own bucket (1 unit, 100 uploads/day/project); everything else shares 10,000
  units/day (videos.list 1, videos.update 50, thumbnails.set 50, videos.delete 50). Reset: midnight Pacific.
- Custom thumbnails for Shorts work via thumbnails.set since 3 Nov 2026, once processing has succeeded
  (≤ 50 MB, JPEG/PNG, verified channel).
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sys
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from . import tokens
from .base import AuthStatus, NotSupported, Publisher, PublishRequest, PublishResult, register

PLATFORM = "youtube"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
ANALYTICS_URL = "https://youtubeanalytics.googleapis.com/v2/reports"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",     # videos.insert, thumbnails.set
    "https://www.googleapis.com/auth/youtube",            # videos.list/update/delete (status, reschedule, cancel)
    "https://www.googleapis.com/auth/youtube.readonly",   # Analytics API calls now also require this
    "https://www.googleapis.com/auth/yt-analytics.readonly",  # per-video performance
]
SHORTS_URL = "https://www.youtube.com/shorts/{}"

# Platform limits (YouTube Data API v3 video resource docs)
MAX_TITLE = 100            # characters
MAX_DESCRIPTION = 5000     # characters
MAX_TAGS_TOTAL = 500       # characters, a tag with a space counts its quotes, plus one per separator
MAX_SHORT_S = 180.0        # Shorts: square or vertical, up to 3 minutes (since 15 Oct 2024)
MAX_THUMB_BYTES = 50 * 1024 * 1024   # since 14 Sep 2026 (was 2 MB)
QUOTA_COST = {"insert": 1, "update": 50, "list": 1, "thumbnail": 50, "delete": 50}  # insert: own bucket, 100/day

CHUNK = 256 * 1024         # resumable chunks must be multiples of 256 KiB
HTTP_TIMEOUT = 60
_WIN = sys.platform == "win32"
_LINUX = sys.platform.startswith("linux")
# Where tokens.py keeps secrets, as the guitarist knows it: (long name, short name, help-text name).
STORE, STORE_SHORT, STORE_HELP = (
    ("Windows Credential Manager", "Credential Manager", "Windows Credential Manager") if _WIN else
    ("your keyring", "keyring", "your keyring") if _LINUX else
    ("macOS Keychain", "Keychain", "your Mac’s Keychain"))
THIS_COMPUTER = "this PC" if _WIN else "this computer" if _LINUX else "this Mac"
_KEY = "Return" if not (_WIN or _LINUX) else "Enter"
STORE_FAILED = (
    "Windows Credential Manager didn't accept the change. Try again; if it keeps failing, restart Pantheon." if _WIN
    else "Your keyring didn't accept the change. Unlock your keyring (GNOME Keyring or KWallet) and try again; if it "
         "keeps failing, restart Pantheon." if _LINUX
    else "Your Mac's Keychain didn't accept the change. Unlock the Keychain (or restart Pantheon) and try again.")
RECONNECT_HINT = "reconnect YouTube on Pantheon's welcome page (or run `pantheon connect youtube`)"
UPLOAD_SESSION_MAX_AGE_S = 6 * 24 * 3600   # Google keeps a resumable session about a week


# ── settings ────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class _Settings:
    """Defaults; `cfg.youtube` (a YouTubeConfig in config.py) overrides them when present."""
    native_scheduling: bool = True        # YouTube holds future posts (publishAt); False = Pantheon's scheduler
    notify_subscribers: bool = True
    set_thumbnail: bool = True            # MERLIN's cover.jpg as the Short's custom thumbnail (verified channel)
    wait_processed_s: int = 120           # wait this long after an upload for processing (then set thumbnail)
    cancel_action: str = "keep_private"   # keep_private | delete
    upload_chunk_mb: int = 8
    redirect_port: int = 0                # 0 = any free port on 127.0.0.1


def _settings(cfg) -> _Settings:
    s = _Settings()
    yc = getattr(cfg, "youtube", None)
    if yc is not None:
        for k in s.__dataclass_fields__:
            if hasattr(yc, k):
                setattr(s, k, getattr(yc, k))
    return s


# ── errors ──────────────────────────────────────────────────────────────────────────────────────────────────────

class YouTubeError(Exception):
    """Safe to show: message holds no tokens/headers."""

    def __init__(self, message: str, *, status: int = 0, reason: str = "", retryable: bool = False,
                 retry_after_s: int | None = None, auth: bool = False):
        super().__init__(message)
        self.status, self.reason, self.retryable, self.retry_after_s, self.auth = \
            status, reason, retryable, retry_after_s, auth


def _seconds_to_pacific_midnight() -> int:
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return int((nxt - now).total_seconds())


def _safe(text: str, limit: int = 300) -> str:
    text = " ".join(str(text).split())
    return text[:limit]


def _error_from_response(r) -> YouTubeError:
    """Classify a Google API error response. Only `error.message` and `errors[].reason` are used."""
    status = r.status_code
    reason, message = "", ""
    try:
        err = r.json().get("error", {})
        if isinstance(err, dict):
            message = err.get("message", "") or ""
            errs = err.get("errors") or []
            if errs:
                reason = errs[0].get("reason", "") or ""
            if not reason:
                for d in err.get("details") or []:
                    reason = d.get("reason", "") or reason
        else:  # OAuth endpoint: {"error": "invalid_grant", "error_description": "..."}
            reason, message = str(err), r.json().get("error_description", "") or ""
    except Exception:
        pass
    message = _safe(message or f"HTTP {status}")
    if reason in ("quotaExceeded", "dailyLimitExceeded"):
        return YouTubeError("YouTube API daily quota used up; it resets at midnight Pacific time.",
                            status=status, reason=reason, retryable=True,
                            retry_after_s=_seconds_to_pacific_midnight())
    if reason == "uploadLimitExceeded":
        return YouTubeError("This channel reached YouTube's daily upload limit; try again later.",
                            status=status, reason=reason, retryable=True, retry_after_s=6 * 3600)
    if reason in ("rateLimitExceeded", "userRateLimitExceeded") or status == 429:
        ra = r.headers.get("Retry-After")
        return YouTubeError("YouTube is rate-limiting requests; retrying later.", status=status, reason=reason,
                            retryable=True, retry_after_s=int(ra) if ra and ra.isdigit() else 120)
    if status >= 500:
        return YouTubeError(f"YouTube server error ({status}); retrying later.", status=status, reason=reason,
                            retryable=True, retry_after_s=300)
    if status == 401 or reason in ("invalid_grant", "authError", "unauthorized_client", "invalid_client"):
        hint = ("YouTube sign-in expired or was revoked: " + RECONNECT_HINT + ". (Google ends sign-ins after "
                "7 days if the app is in 'Testing' instead of Personal mode.)")
        return YouTubeError(hint, status=status, reason=reason, auth=True)
    if reason == "youtubeSignupRequired":
        return YouTubeError("This Google account has no YouTube channel yet; create one in the YouTube app.",
                            status=status, reason=reason)
    if reason == "insufficientPermissions" or (status == 403 and "scope" in message.lower()):
        return YouTubeError("The YouTube sign-in lacks a needed permission: " + RECONNECT_HINT + " and tick every "
                            "box on Google's consent page.", status=status, reason=reason, auth=True)
    return YouTubeError(f"YouTube refused the request ({status}{', ' + reason if reason else ''}): {message}",
                        status=status, reason=reason)


def _result_from_error(e: YouTubeError, *, posted_id: str | None = None) -> PublishResult:
    retryable = e.retryable and posted_id is None   # never ask for a retry once a video exists
    return PublishResult(outcome="failed", platform_post_id=posted_id,
                         url=SHORTS_URL.format(posted_id) if posted_id else None, error=str(e),
                         retryable=retryable, retry_after_s=e.retry_after_s if retryable else None,
                         detail={"reason": e.reason} if e.reason else {})


# ── OAuth / Keychain ────────────────────────────────────────────────────────────────────────────────────────────

def _client() -> dict | None:
    c = tokens.load(PLATFORM, "client")
    return c if c and c.get("client_id") and c.get("client_secret") else None


def _now() -> float:
    return time.time()


class _Auth:
    """Holds the access token in memory; refreshes from the Keychain refresh token. Never exposes values."""

    def __init__(self):
        self._tok: dict | None = None

    def load(self) -> dict | None:
        if self._tok is None:
            self._tok = tokens.load(PLATFORM, "oauth")
        return self._tok

    def connected(self) -> bool:
        t = self.load()
        return bool(t and t.get("refresh_token"))

    def header(self, force_refresh: bool = False) -> dict:
        t = self.load()
        if not t or not t.get("refresh_token"):
            raise YouTubeError("YouTube isn't connected: " + RECONNECT_HINT + ".", auth=True,
                               retryable=True, retry_after_s=3600)
        if force_refresh or not t.get("access_token") or float(t.get("expires_at", 0)) < _now() + 120:
            self._refresh(t)
        return {"Authorization": "Bearer " + self._tok["access_token"]}

    def _refresh(self, t: dict) -> None:
        import requests
        c = _client()
        if not c:
            raise YouTubeError(f"The YouTube app credentials are missing from the {STORE_SHORT}: " + RECONNECT_HINT
                               + ".", auth=True)
        try:
            r = requests.post(TOKEN_URL, data={"client_id": c["client_id"], "client_secret": c["client_secret"],
                                               "refresh_token": t["refresh_token"],
                                               "grant_type": "refresh_token"}, timeout=10)
        except requests.RequestException as e:
            raise YouTubeError(f"Could not reach Google to renew the sign-in ({type(e).__name__}).",
                               retryable=True, retry_after_s=300) from None
        if r.status_code != 200:
            raise _error_from_response(r)
        d = r.json()
        t = dict(t)
        t["access_token"] = d["access_token"]
        t["expires_at"] = _now() + int(d.get("expires_in", 3600))
        if d.get("refresh_token"):          # Google may rotate it
            t["refresh_token"] = d["refresh_token"]
        tokens.save(PLATFORM, "oauth", t)
        self._tok = t


# ── connecting: Pantheon's welcome page (connect_form/connect_start/connect_progress/disconnect_app) and the CLI ──
#
# The welcome page sends the Desktop-app client file as text, Pantheon starts a loopback listener on 127.0.0.1 in a
# daemon thread and returns Google's consent URL; the HUB opens it in the guitarist's browser and polls
# connect_progress(). The thread exchanges the one-time code (PKCE) and stores the sign-in in the Keychain.
# No function here prints, logs or returns a secret; every error text is fixed wording or Google's error code.

CONNECT_TIMEOUT_S = 600
CONNECT_LINKS = [
    {"label": "Google Cloud: set up Personal mode", "url": "https://console.cloud.google.com/auth/overview/personal"},
    {"label": "Turn on YouTube Data API v3",
     "url": "https://console.cloud.google.com/apis/library/youtube.googleapis.com"},
    {"label": "Turn on YouTube Analytics API",
     "url": "https://console.cloud.google.com/apis/library/youtubeanalytics.googleapis.com"},
    {"label": "Your OAuth clients (Google Cloud)", "url": "https://console.cloud.google.com/auth/clients"},
    {"label": "Verify your channel by phone (custom thumbnails)", "url": "https://www.youtube.com/verify"},
]


class ConnectError(Exception):
    """Plain-English, safe to show on the welcome page: never contains a secret."""


def _parse_client(text: str) -> dict:
    """The client_secret_….json text → {client_id, client_secret, project_id}. Raises ConnectError."""
    try:
        data = json.loads(text.lstrip("\ufeff"))   # Windows editors may add a byte-order mark
    except Exception:
        raise ConnectError("That file isn't a Google client file (it isn't JSON). In Google Cloud, open your "
                           "Desktop app client and download its JSON, then choose that file here.") from None
    if not isinstance(data, dict):
        raise ConnectError("That file isn't a Google client file. Choose the client_secret_….json you downloaded.")
    if "web" in data:
        raise ConnectError("That client is a 'Web application'. Pantheon needs a 'Desktop app' client: in Google "
                           "Cloud → Clients → Create client, pick Desktop app, and download its JSON.")
    inst = data.get("installed")
    if not isinstance(inst, dict):
        raise ConnectError("That file isn't a Desktop app client file. Choose the client_secret_….json from a "
                           "client of type Desktop app.")
    cid, sec = inst.get("client_id"), inst.get("client_secret")
    if not (isinstance(cid, str) and cid.endswith(".apps.googleusercontent.com") and isinstance(sec, str) and sec):
        raise ConnectError("That client file has no client secret in it. Create a new Desktop app client and click "
                           "Download JSON in the window that appears right after you create it.")
    return {"client_id": cid, "client_secret": sec, "project_id": _safe(inst.get("project_id", ""), 100)}


def _api_disabled(e: YouTubeError) -> bool:
    """Google's answer when an API isn't turned on in the Cloud project."""
    return e.reason in ("accessNotConfigured", "SERVICE_DISABLED") or "has not been used" in str(e) \
        or "is disabled" in str(e)


class _OAuthCallback(BaseHTTPRequestHandler):
    """Answers Google's redirect on 127.0.0.1; the code/state go to `self.server.result`, never to a log."""

    def do_GET(self):  # noqa: N802
        q = parse_qs(urlparse(self.path).query)
        if "code" not in q and "error" not in q:
            self.send_response(404)
            self.end_headers()
            return
        if not self.server.result:      # the first answer wins
            self.server.result = {k: v[0] for k, v in q.items()}
        ok = "code" in q
        body = ("<h2>Signed in to Google.</h2><p>Go back to Pantheon: it is finishing the YouTube connection. "
                "You can close this tab.</p>" if ok else
                "<h2>YouTube sign-in was cancelled.</h2><p>Go back to Pantheon to try again. "
                "You can close this tab.</p>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # the query string carries the one-time code: keep it out of every log
        pass


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _finish_sign_in(c: dict, res: dict, state: str, verifier: str, redirect: str) -> tuple[dict, list[str]]:
    """Google's redirect answer → (token record to store, warnings). Raises ConnectError. Stores nothing."""
    import requests
    if res.get("state") != state:
        raise ConnectError("The answer from Google didn't match this sign-in. Click Connect to try again.")
    if "error" in res:
        if res["error"] == "access_denied":
            raise ConnectError("The sign-in was cancelled on Google's page, or access wasn't allowed. Click "
                               "Connect again, choose the account that owns your channel, and allow every box.")
        raise ConnectError(f"Google stopped the sign-in ({_safe(res['error'], 60)}). Click Connect to try again.")
    try:
        r = requests.post(TOKEN_URL, data={"client_id": c["client_id"], "client_secret": c["client_secret"],
                                           "code": res.get("code", ""), "code_verifier": verifier,
                                           "grant_type": "authorization_code", "redirect_uri": redirect},
                          timeout=20)
    except requests.RequestException as e:
        raise ConnectError(f"Couldn't reach Google to finish signing in ({type(e).__name__}). Check the internet "
                           "connection and click Connect again.") from None
    if r.status_code != 200:
        e = _error_from_response(r)
        if e.reason in ("invalid_client", "unauthorized_client"):
            raise ConnectError("Google doesn't accept this app's client file: the client may have been deleted or "
                               "its secret changed. Download a fresh Desktop app client JSON and choose it here.")
        if e.reason == "invalid_grant":
            raise ConnectError("The sign-in took too long or was already used. Click Connect to try again.")
        raise ConnectError(f"Google didn't accept the sign-in ({e.reason or e.status}). Click Connect to try again.")
    d = r.json()
    if not d.get("refresh_token"):
        raise ConnectError("Google didn't give Pantheon a lasting sign-in. Open myaccount.google.com/permissions, "
                           "remove your Pantheon app's access, then click Connect again.")
    granted = set((d.get("scope") or "").split())
    if SCOPES[0] not in granted:
        raise ConnectError("Pantheon wasn't allowed to upload videos. Click Connect again and tick every box on "
                           "Google's permission page.")
    warnings: list[str] = []
    missing = [s.rsplit("/", 1)[-1] for s in SCOPES if s not in granted]
    if missing:
        warnings.append("Some permissions weren't allowed (" + ", ".join(missing) + "): rescheduling or stats may "
                        "not work. Connect again and tick every box to fix it.")
    tok = {"refresh_token": d["refresh_token"], "access_token": d["access_token"],
           "expires_at": _now() + int(d.get("expires_in", 3600)), "scope": " ".join(sorted(granted)),
           "connected_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    auth = {"Authorization": "Bearer " + d["access_token"]}
    try:   # which channel did they pick? (1 quota unit) Also proves the YouTube Data API is turned on.
        ch = requests.get(f"{API}/channels", params={"part": "snippet,status", "mine": "true"}, headers=auth,
                          timeout=20)
    except requests.RequestException as e:
        raise ConnectError(f"Couldn't reach YouTube ({type(e).__name__}). Click Connect again.") from None
    if ch.status_code != 200:
        e = _error_from_response(ch)
        if _api_disabled(e):
            raise ConnectError("The YouTube Data API v3 isn't turned on in your Google Cloud project. Open "
                               "'Turn on YouTube Data API v3', click Enable, wait a minute, then click Connect again.")
        raise ConnectError(f"YouTube didn't answer as expected ({e.reason or e.status}). Click Connect again.")
    items = ch.json().get("items") or []
    if not items:
        raise ConnectError("That Google account has no YouTube channel. If your channel is a Brand Account, click "
                           "Connect again and pick the channel on Google's 'Choose an account or brand account' "
                           "screen. Otherwise create your channel on youtube.com first.")
    sn, stt = items[0].get("snippet", {}), items[0].get("status", {})
    tok["channel_id"] = items[0].get("id", "")
    tok["channel_title"] = sn.get("title", "")
    tok["channel_handle"] = sn.get("customUrl", "")
    tok["phone_verified"] = stt.get("longUploadsStatus") == "allowed"
    if not tok["phone_verified"]:
        warnings.append("Your channel doesn't look phone-verified, so YouTube will choose the thumbnail itself. "
                        "Verify at youtube.com/verify to use your cover images.")
    try:   # is the YouTube Analytics API on? (free; only stats need it)
        day = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()
        a = requests.get(ANALYTICS_URL, params={"ids": "channel==MINE", "startDate": day, "endDate": day,
                                                "metrics": "views"}, headers=auth, timeout=20)
        if a.status_code == 403 and _api_disabled(_error_from_response(a)):
            warnings.append("The YouTube Analytics API isn't turned on, so stats won't load. Turn it on in Google "
                            "Cloud ('Turn on YouTube Analytics API'); no need to connect again.")
    except requests.RequestException:
        pass
    return tok, warnings


class _Flow:
    """One pending browser sign-in. Runs in a daemon thread; cancel() stops it without storing anything."""

    def __init__(self, cfg, c: dict, *, save_client: bool):
        self.client, self.save_client = c, save_client
        self.verifier, challenge = _pkce()
        self.state = secrets.token_urlsafe(24)
        self.srv = HTTPServer(("127.0.0.1", int(_settings(cfg).redirect_port)), _OAuthCallback)
        self.srv.result, self.srv.timeout = {}, 0.5
        self.redirect = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.url = AUTH_URL + "?" + urlencode({
            "client_id": c["client_id"], "redirect_uri": self.redirect, "response_type": "code",
            "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
            "include_granted_scopes": "true", "state": self.state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        self.cancelled, self.done = Event(), Event()
        self.state_name, self.error, self.account, self.warnings = "browser", None, None, []
        self.thread = Thread(target=self._run, daemon=True, name="pantheon-youtube-connect")

    def cancel(self) -> None:
        self.cancelled.set()

    def _fail(self, msg: str) -> None:
        self.state_name, self.error = "failed", msg

    def _run(self) -> None:
        try:
            end = _now() + CONNECT_TIMEOUT_S
            while not self.srv.result and not self.cancelled.is_set() and _now() < end:
                self.srv.handle_request()
            if self.cancelled.is_set():
                return self._fail("This sign-in was cancelled.")
            if not self.srv.result:
                return self._fail("No answer from Google within 10 minutes. Click Connect to try again.")
            tok, warnings = _finish_sign_in(self.client, self.srv.result, self.state, self.verifier, self.redirect)
            with _flow_lock:
                if self.cancelled.is_set():
                    return self._fail("This sign-in was cancelled.")
                if self.save_client:
                    tokens.save(PLATFORM, "client", self.client)
                tokens.save(PLATFORM, "oauth", tok)
                self.account = tok.get("channel_handle") or tok.get("channel_title") or "your channel"
                self.warnings = warnings
                self.state_name = "connected"
        except ConnectError as e:
            self._fail(str(e))
        except tokens.TokenError:
            self._fail(STORE_FAILED)
        except Exception as e:   # never leak details; the type name is enough to debug
            self._fail(f"Connecting failed unexpectedly ({type(e).__name__}). Click Connect to try again.")
        finally:
            self.srv.server_close()
            self.done.set()


_flow_lock = Lock()
_flow: _Flow | None = None


def _cancel_pending() -> None:
    global _flow
    with _flow_lock:
        f, _flow = _flow, None
    if f and not f.done.is_set():
        f.cancel()


def connect_form(cfg) -> dict:
    """What the welcome page shows for YouTube. No secrets: only whether the app/sign-in are stored."""
    app_saved = _client() is not None
    t = tokens.load(PLATFORM, "oauth") or {}
    return {
        "steps_doc": "docs/connect/youtube.md",
        "fields": [{
            "name": "client_json", "label": "Google client file (client_secret_….json)", "kind": "file",
            "accept": ".json", "optional": app_saved,
            "help": "From Google Cloud → Personal mode → Desktop app → Download JSON. Kept in "
                    f"{STORE_HELP}; you can delete the file "
                    "afterwards." + (" Already saved: leave empty to reuse it." if app_saved
                                                             else ""),
        }],
        "app_saved": app_saved,
        "connected": bool(t.get("refresh_token")),
        "account": t.get("channel_handle") or t.get("channel_title") or None,
        "links": CONNECT_LINKS,
    }


def connect_start(cfg, fields: dict) -> dict:
    """Validate the client file (if given), start the browser sign-in, return Google's consent URL at once."""
    global _flow
    try:
        text = (fields or {}).get("client_json") or ""
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        if text.strip():
            c = _parse_client(text)
            # Not connected yet: keep the app now so a failed sign-in needn't re-upload the file. Already connected:
            # store the new app only together with a new sign-in, so a failed attempt can't break the working one.
            save_later = _Auth().connected()
            if not save_later:
                tokens.save(PLATFORM, "client", c)
        else:
            c = _client()
            if not c:
                return {"ok": False, "error": "Choose your Google client file (client_secret_….json) first. The "
                                              "guide shows how to get it from Google Cloud."}
            save_later = False
        _cancel_pending()
        f = _Flow(cfg, c, save_client=save_later)
        with _flow_lock:
            _flow = f
        f.thread.start()
        return {"ok": True, "state": "browser", "url": f.url}
    except ConnectError as e:
        return {"ok": False, "error": str(e)}
    except tokens.TokenError:
        return {"ok": False, "error": STORE_FAILED}
    except OSError:
        return {"ok": False, "error": "Pantheon couldn't open a local port for Google's answer. If you set "
                                      "youtube.redirect_port, set it back to 0, then try again."}


def connect_progress(cfg) -> dict:
    with _flow_lock:
        f = _flow
    if f is None:
        t = tokens.load(PLATFORM, "oauth") or {}
        if t.get("refresh_token"):
            return {"state": "connected", "error": None,
                    "account": t.get("channel_handle") or t.get("channel_title") or "your channel"}
        return {"state": "failed", "error": "Not connected yet: click Connect."}
    out = {"state": f.state_name, "error": f.error}
    if f.state_name == "connected":
        out["account"], out["warnings"] = f.account, list(f.warnings)
    return out


def disconnect_app(cfg, forget_app: bool = False) -> dict:
    """Revoke the sign-in at Google and remove it from the Keychain; with forget_app also the client id/secret."""
    import requests
    _cancel_pending()
    revoked = None
    try:
        t = tokens.load(PLATFORM, "oauth")
        if t:
            try:
                r = requests.post(REVOKE_URL, data={"token": t.get("refresh_token", "")}, timeout=15)
                revoked = r.status_code == 200
            except requests.RequestException:
                revoked = False
            tokens.delete(PLATFORM, "oauth")
        if forget_app:
            tokens.delete(PLATFORM, "client")
    except tokens.TokenError:
        return {"ok": False, "error": STORE_FAILED}
    out = {"ok": True, "revoked": revoked, "app_forgotten": bool(forget_app)}
    if revoked is False:
        out["note"] = (f"Removed from {THIS_COMPUTER}. Google didn't confirm the revocation: you can also remove access at "
                       "myaccount.google.com/permissions.")
    return out


# ── CLI: `pantheon connect youtube` / `pantheon disconnect youtube` (same functions as the welcome page) ──

def _dragged_path(raw: str) -> str:
    """A path dragged into a terminal: quoted (Terminal, PowerShell, many Linux terminals), with spaces escaped as
    "\\ " (macOS Terminal, Linux), or as a file:// URI (some Linux file managers)."""
    raw = raw.strip().strip("'\"")
    if raw.startswith("file://") and not _WIN:
        return unquote(urlparse(raw).path)
    if not _WIN:
        raw = raw.replace("\\ ", " ")
    return raw


def _ask_client_file() -> tuple[str, Path]:
    print("\nFirst, Pantheon needs your own Google Cloud OAuth client (type: Desktop app).")
    print("Google Cloud → Personal mode (or Google Auth Platform → Clients) → your Desktop client → Download JSON.")
    found = sorted((Path.home() / "Downloads").glob("client_secret*.json"), key=lambda f: f.stat().st_mtime)
    if found:
        print("Found a Google client file (client_secret….json) in your Downloads folder.")
        raw = input(f"Press {_KEY} to use it, or drag a different file here and press {_KEY}: ").strip()
    else:
        raw = input(f"Drag the downloaded client_secret_….json file here and press {_KEY}: ").strip()
    raw = _dragged_path(raw)
    path = found[-1] if (not raw and found) else Path(raw).expanduser()
    try:
        return path.read_text(encoding="utf-8-sig"), path
    except OSError:
        raise SystemExit("Couldn't read that file. Nothing was saved.") from None


def connect(cfg) -> None:
    """`pantheon connect youtube`: the terminal version of the welcome page's Connect button."""
    fields, path = {}, None
    if not _client():
        fields["client_json"], path = _ask_client_file()
    r = connect_start(cfg, fields)
    if not r["ok"]:
        raise SystemExit(r["error"] + " Nothing else was changed.")
    print("\nOpening Google sign-in in your browser. Choose the Google account (or Brand Account) that owns your "
          "YouTube channel, then allow every permission.")
    if not webbrowser.open(r["url"]):
        print("Couldn't open a browser. Open this address yourself:\n" + r["url"])
    with _flow_lock:
        f = _flow
    if f:
        f.done.wait(CONNECT_TIMEOUT_S + 15)
    p = connect_progress(cfg)
    if p["state"] != "connected":
        raise SystemExit(p.get("error") or "The sign-in didn't finish. Run `pantheon connect youtube` again.")
    print(f"\n✓ Connected to YouTube as {p.get('account')}. The sign-in is stored in {STORE}.")
    for w in p.get("warnings") or []:
        print("  ! " + w)
    if path and input(f"Delete the downloaded client_secret….json file now (it's in the {STORE_SHORT})? [Y/n] ") \
            .strip().lower() in ("", "y", "yes"):
        try:
            path.unlink()
            print("Deleted.")
        except OSError:
            print("Couldn't delete it; please delete it yourself.")


def disconnect(cfg) -> None:
    """`pantheon disconnect youtube`: revoke and remove the sign-in. Run it again to also remove the app credentials."""
    if tokens.exists(PLATFORM, "oauth"):
        r = disconnect_app(cfg)
        if not r["ok"]:
            raise SystemExit(r["error"])
        print(f"✓ YouTube sign-in removed from the {STORE_SHORT}" + (" and revoked at Google." if r["revoked"] else "."))
        if r.get("note"):
            print("  " + r["note"])
        if _client():
            print(f"  Your Google Cloud app credentials stay in the {STORE_SHORT} for reconnecting; run "
                  "`pantheon disconnect youtube` again to remove them too.")
        return
    if _client():
        r = disconnect_app(cfg, forget_app=True)
        if not r["ok"]:
            raise SystemExit(r["error"])
        print(f"✓ YouTube app credentials (client id/secret) removed from the {STORE_SHORT}.")
        return
    print("YouTube isn't connected; nothing to remove.")


# ── publisher ───────────────────────────────────────────────────────────────────────────────────────────────────

def _iso_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("scheduled time must carry a time zone")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _tags_length(tags: list[str]) -> int:
    """YouTube's counting: tags joined with commas; a tag containing a space is wrapped in quotes."""
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + max(0, len(tags) - 1)


@register
class YouTubePublisher(Publisher):
    platform = PLATFORM

    def __init__(self, cfg):
        super().__init__(cfg)
        self.s = _settings(cfg)
        self._auth = _Auth()
        self._http = None

    # ── HTTP plumbing ──

    def _session(self):
        if self._http is None:
            import requests
            self._http = requests.Session()
        return self._http

    def _call(self, method: str, url: str, *, params=None, body=None, headers=None, data=None,
              timeout=HTTP_TIMEOUT, ok=(200,), raw=False):
        """One API call with one auth refresh on 401 and short retries on 5xx/network errors."""
        import requests
        refreshed = False
        for attempt in range(4):
            h = dict(headers or {})
            h.update(self._auth.header(force_refresh=refreshed))
            try:
                r = self._session().request(method, url, params=params, json=body, data=data, headers=h,
                                            timeout=timeout)
            except requests.RequestException as e:
                if attempt == 3:
                    raise YouTubeError(f"Network problem talking to YouTube ({type(e).__name__}).",
                                       retryable=True, retry_after_s=300) from None
                time.sleep(2 ** attempt)
                continue
            if r.status_code in ok:
                return r if raw else (r.json() if r.content else {})
            if r.status_code == 401 and not refreshed:
                refreshed = True
                continue
            err = _error_from_response(r)
            if r.status_code >= 500 and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise err
        raise YouTubeError("YouTube did not answer.", retryable=True, retry_after_s=300)

    def _get_video(self, vid: str, parts: str = "status,processingDetails,snippet") -> dict | None:
        d = self._call("GET", f"{API}/videos", params={"part": parts, "id": vid})
        items = d.get("items") or []
        return items[0] if items else None

    # ── request → metadata ──

    def _copy(self, req_entry: dict, package: dict | None = None) -> dict:
        package = package or {}
        cfgd = {**(package.get("config") or {}), **(req_entry.get("config") or {})}
        cp = {**(package.get("copy") or {}), **(req_entry.get("copy") or {})}
        out = dict(cfgd)
        for k in ("title", "description", "tags"):
            if cp.get(k) is not None:
                out[k] = cp[k]
        return out

    def _metadata(self, c: dict, *, privacy: str, publish_at: str | None = None) -> dict:
        snippet = {"title": c.get("title", ""), "description": c.get("description", ""),
                   "tags": list(c.get("tags") or []), "categoryId": str(c.get("categoryId") or "10")}
        if c.get("defaultLanguage"):
            snippet["defaultLanguage"] = c["defaultLanguage"]
            snippet["defaultAudioLanguage"] = c["defaultLanguage"]
        status = {"privacyStatus": privacy,
                  "selfDeclaredMadeForKids": bool(c.get("selfDeclaredMadeForKids", False)),
                  "embeddable": bool(c.get("embeddable", True)),
                  "license": c.get("license", "youtube"),
                  "publicStatsViewable": bool(c.get("publicStatsViewable", True))}
        if c.get("containsSyntheticMedia") is not None:
            status["containsSyntheticMedia"] = bool(c["containsSyntheticMedia"])
        if publish_at:
            status["publishAt"] = publish_at
        # Since 16 Nov 2026 this no longer defaults to false: declare it explicitly.
        paid = {"hasPaidProductPlacement": bool(c.get("hasPaidProductPlacement", False))}
        return {"snippet": snippet, "status": status, "paidProductPlacementDetails": paid}

    # ── contract ──

    def auth_status(self) -> AuthStatus:
        """No quota used: Keychain read, plus a token refresh only when the access token has expired."""
        if not _client():
            return AuthStatus(ok=False, detail="not connected: connect YouTube on the welcome page (guide: "
                                               "docs/connect/youtube.md)")
        try:
            t = self._auth.load()
        except tokens.TokenError as e:
            return AuthStatus(ok=False, detail=str(e))
        if not t or not t.get("refresh_token"):
            return AuthStatus(ok=False, detail="not signed in: " + RECONNECT_HINT)
        try:
            self._auth.header()
        except YouTubeError as e:
            if e.retryable and not e.auth:   # offline: stored sign-in exists, can't confirm it right now
                t = self._auth.load()
                return AuthStatus(ok=True, account=t.get("channel_handle") or t.get("channel_title", ""),
                                  detail="couldn't reach Google to confirm the sign-in",
                                  can_publish_publicly=True, native_scheduling=bool(self.s.native_scheduling))
            return AuthStatus(ok=False, detail=str(e))
        t = self._auth.load()
        scopes = set((t.get("scope") or "").split())
        notes = []
        if SCOPES[0] not in scopes and SCOPES[1] not in scopes:
            return AuthStatus(ok=False, account=t.get("channel_title", ""),
                              detail="sign-in lacks upload permission: " + RECONNECT_HINT)
        if SCOPES[1] not in scopes:
            notes.append("no manage permission: reschedule/cancel/status won't work")
        if SCOPES[3] not in scopes:
            notes.append("no analytics permission: only public view/like/comment counts")
        return AuthStatus(ok=True, account=t.get("channel_handle") or t.get("channel_title", ""),
                          detail="; ".join(notes), can_publish_publicly=True,
                          native_scheduling=bool(self.s.native_scheduling) and SCOPES[1] in scopes)

    def validate(self, req: PublishRequest) -> list[str]:
        return self._validate(req, check_auth=not req.dry_run)

    def _validate(self, req: PublishRequest, *, check_auth: bool) -> list[str]:
        p: list[str] = []
        c = self._copy(req.entry, req.package)
        title = c.get("title") or ""
        desc = c.get("description") or ""
        tags = [str(t) for t in (c.get("tags") or [])]
        if not title.strip():
            p.append("title is empty")
        if len(title) > MAX_TITLE:
            p.append(f"title is {len(title)} characters; YouTube allows {MAX_TITLE}")
        if len(desc) > MAX_DESCRIPTION:
            p.append(f"description is {len(desc)} characters; YouTube allows {MAX_DESCRIPTION}")
        for name, text in (("title", title), ("description", desc)):
            if "<" in text or ">" in text:
                p.append(f"{name} contains < or >, which YouTube rejects")
        if any(("<" in t or ">" in t or "," in t) for t in tags):
            p.append("a tag contains < > or a comma")
        if _tags_length(tags) > MAX_TAGS_TOTAL:
            p.append(f"tags total {_tags_length(tags)} characters; YouTube allows {MAX_TAGS_TOTAL}")
        if c.get("privacyStatus", "public") not in ("public", "private", "unlisted"):
            p.append(f"privacyStatus {c.get('privacyStatus')!r} is not public/private/unlisted")
        if not str(c.get("categoryId", "10")).isdigit():
            p.append("categoryId must be a number (10 = Music)")
        if "selfDeclaredMadeForKids" not in c:
            p.append("made-for-kids is not declared (YouTube requires the audience setting)")

        # video
        v = Path(req.video)
        if not v.is_file():
            p.append(f"video file missing: {v.name}")
        else:
            try:
                from ..media import probe, video_info
                info = video_info(probe(v))
                if info["duration_s"] > MAX_SHORT_S:
                    p.append(f"video is {info['duration_s']:.1f} s; a Short can be at most {MAX_SHORT_S:.0f} s")
                if info["duration_s"] <= 0:
                    p.append("video has no duration")
                if info["width"] > info["height"]:
                    p.append(f"video is landscape ({info['width']}×{info['height']}); a Short must be vertical "
                             "or square")
                if not info["has_audio"]:
                    p.append("video has no audio track")
            except Exception as e:
                p.append(f"couldn't read the video ({type(e).__name__})")

        if self.s.set_thumbnail and req.cover:
            cv = Path(req.cover)
            if not cv.is_file():
                p.append(f"cover file missing: {cv.name}")
            elif cv.stat().st_size > MAX_THUMB_BYTES:
                p.append(f"cover is {cv.stat().st_size // 2**20} MB; YouTube thumbnails must be ≤ 50 MB")
            elif cv.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                p.append("cover must be JPEG or PNG")

        if check_auth:
            if not self._auth.connected() or not _client():
                p.append("YouTube isn't connected: " + RECONNECT_HINT)
        return p

    def _dry(self, req: PublishRequest, *, publish_at: str | None) -> PublishResult:
        problems = self._validate(req, check_auth=False)
        c = self._copy(req.entry, req.package)
        privacy = "private" if publish_at else (c.get("privacyStatus") or "public")
        meta = self._metadata(c, privacy=privacy, publish_at=publish_at)
        notes = []
        if not self._auth.connected():
            notes.append("not connected (fine for a dry run)")
        thumb = bool(self.s.set_thumbnail and req.cover and Path(req.cover).is_file())
        detail = {"dry_run": True, "problems": problems, "notes": notes, "would_send": meta,
                  "thumbnail": Path(req.cover).name if thumb else None,
                  "quota_units": {"uploads_bucket": QUOTA_COST["insert"],
                                  "daily_units": (QUOTA_COST["thumbnail"] if thumb else 0)
                                  + QUOTA_COST["list"] * max(1, self.s.wait_processed_s // 10)},
                  "video_bytes": Path(req.video).stat().st_size if Path(req.video).is_file() else None,
                  "visibility": "public" if publish_at else privacy}
        if problems:
            return PublishResult(outcome="failed", error="; ".join(problems), detail=detail)
        return PublishResult(outcome="dry_run", scheduled_for=publish_at, detail=detail)

    def publish_now(self, req: PublishRequest) -> PublishResult:
        if req.dry_run:
            return self._dry(req, publish_at=None)
        return self._upload(req, publish_at=None)

    def schedule(self, req: PublishRequest, at: datetime) -> PublishResult:
        if not self.s.native_scheduling:
            raise NotSupported("YouTube native scheduling is switched off (youtube.native_scheduling)")
        if at.tzinfo is None:
            return PublishResult(outcome="failed", error="scheduled time has no time zone")
        if at <= datetime.now(timezone.utc) + timedelta(minutes=10):
            return self.publish_now(req)
        if req.dry_run:
            return self._dry(req, publish_at=_iso_z(at))
        return self._upload(req, publish_at=_iso_z(at))

    def _upload(self, req: PublishRequest, *, publish_at: str | None) -> PublishResult:
        if req.entry.get("platform_post_id"):
            vid = req.entry["platform_post_id"]
            return PublishResult(outcome="failed", platform_post_id=vid, url=SHORTS_URL.format(vid),
                                 error="already uploaded to YouTube (this entry has a video id); not uploading "
                                       "twice. Use status/reschedule instead.")
        problems = self._validate(req, check_auth=True)
        if problems:
            auth_only = all("connect" in x for x in problems)
            return PublishResult(outcome="failed", error="; ".join(problems), retryable=auth_only,
                                 retry_after_s=3600 if auth_only else None, detail={"problems": problems})
        c = self._copy(req.entry, req.package)
        wanted = "public" if publish_at else (c.get("privacyStatus") or "public")
        privacy = "private" if publish_at else wanted
        meta = self._metadata(c, privacy=privacy, publish_at=publish_at)
        try:
            video = self._resumable_upload(req, meta)
        except YouTubeError as e:
            return _result_from_error(e)

        vid = video["id"]
        st = video.get("status", {})
        cover = Path(req.cover) if (self.s.set_thumbnail and req.cover and Path(req.cover).is_file()) else None
        detail: dict = {"requested_visibility": wanted, "thumbnail": "pending" if cover else None,
                        "upload_status": st.get("uploadStatus")}
        if publish_at and not st.get("publishAt"):
            detail.update(requested_visibility="private", locked_private=True,
                          warning="YouTube didn't accept the publish time; the video is private. Publish or "
                                  "schedule it in YouTube Studio.")
        # Wait for processing: then the custom thumbnail can be set and a short clip often comes back live at once.
        res = None
        end = _now() + max(0, int(self.s.wait_processed_s))
        while _now() < end:
            time.sleep(10)
            try:
                res = self._status_from_video(vid, self._get_video(vid), prev=detail, cover=cover)
            except YouTubeError:
                break
            detail = res.detail
            if res.outcome != "processing" and detail.get("thumbnail") != "pending":
                return res
        if res is not None and res.outcome != "processing":
            return res
        if publish_at and st.get("publishAt"):
            return PublishResult(outcome="scheduled", platform_post_id=vid, url=SHORTS_URL.format(vid),
                                 scheduled_for=st["publishAt"], detail={**detail, "visibility": "public"})
        return PublishResult(outcome="processing", platform_post_id=vid, url=SHORTS_URL.format(vid),
                             detail={**detail, "visibility": st.get("privacyStatus", privacy)})

    # ── resumable upload ──

    def _session_key(self, req: PublishRequest) -> str:
        ident = f"{req.entry.get('id', '')}|{Path(req.video).resolve()}"
        return "upload-" + hashlib.sha256(ident.encode()).hexdigest()[:24]

    def _resumable_upload(self, req: PublishRequest, meta: dict) -> dict:
        """Upload with Google's resumable protocol. Survives network drops (in-process retries with backoff) and
        process crashes (the session URI is kept in the Keychain and resumed on the next call), so a crash after
        the last byte never leads to a second video."""
        import requests
        path = Path(req.video)
        size = path.stat().st_size
        key = self._session_key(req)
        sess = None
        try:
            sess = tokens.load(PLATFORM, key)
        except tokens.TokenError:
            pass
        if sess and (sess.get("size") != size or _now() - float(sess.get("created", 0)) > UPLOAD_SESSION_MAX_AGE_S):
            tokens.delete(PLATFORM, key)
            sess = None
        if sess:
            uri = sess["uri"]
        else:
            r = self._call("POST", UPLOAD_URL, raw=True,
                           params={"uploadType": "resumable", "part": "snippet,status,paidProductPlacementDetails",
                                   "notifySubscribers": "true" if self.s.notify_subscribers else "false"},
                           body=meta, headers={"X-Upload-Content-Length": str(size),
                                               "X-Upload-Content-Type": "video/mp4"})
            uri = r.headers.get("Location")
            if not uri:
                raise YouTubeError("YouTube didn't open an upload session.", retryable=True, retry_after_s=300)
            tokens.save(PLATFORM, key, {"uri": uri, "size": size, "created": _now()})

        chunk = max(1, int(self.s.upload_chunk_mb * 1024 * 1024) // CHUNK) * CHUNK
        offset = 0 if not sess else None     # None = ask Google how much it has
        failures = 0
        with path.open("rb") as f:
            while True:
                try:
                    if offset is None:
                        r = self._session().put(uri, headers={**self._auth.header(), "Content-Length": "0",
                                                              "Content-Range": f"bytes */{size}"},
                                                timeout=HTTP_TIMEOUT)
                    else:
                        f.seek(offset)
                        data = f.read(chunk)
                        end = offset + len(data) - 1
                        r = self._session().put(uri, data=data, timeout=max(HTTP_TIMEOUT, 120),
                                                headers={**self._auth.header(), "Content-Type": "video/mp4",
                                                         "Content-Length": str(len(data)),
                                                         "Content-Range": f"bytes {offset}-{end}/{size}"})
                except requests.RequestException:
                    failures += 1
                    if failures > 8:
                        raise YouTubeError("Upload kept failing because of the network; it will resume from where "
                                           "it stopped next time.", retryable=True, retry_after_s=600) from None
                    time.sleep(min(60, 2 ** failures))
                    offset = None
                    continue
                if r.status_code in (200, 201):
                    tokens.delete(PLATFORM, key)
                    return r.json()
                if r.status_code == 308:
                    rng = r.headers.get("Range")      # "bytes=0-12345"
                    offset = int(rng.rsplit("-", 1)[1]) + 1 if rng else 0
                    failures = 0
                    continue
                if r.status_code in (404, 410):      # session expired: nothing was created, start over once
                    tokens.delete(PLATFORM, key)
                    if sess is not None:
                        return self._resumable_upload(req, meta)
                    raise YouTubeError("YouTube dropped the upload session; try again.", retryable=True,
                                       retry_after_s=300)
                if r.status_code == 401:
                    self._auth.header(force_refresh=True)
                    offset = None
                    continue
                if r.status_code >= 500 or r.status_code == 429:
                    failures += 1
                    if failures > 8:
                        raise _error_from_response(r)
                    time.sleep(min(60, 2 ** failures))
                    offset = None
                    continue
                tokens.delete(PLATFORM, key)
                raise _error_from_response(r)

    def _set_thumbnail(self, vid: str, cover: Path) -> None:
        ctype = "image/png" if cover.suffix.lower() == ".png" else "image/jpeg"
        self._call("POST", "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                   params={"videoId": vid, "uploadType": "media"}, data=cover.read_bytes(),
                   headers={"Content-Type": ctype})

    # ── after upload ──

    def _status_from_video(self, vid: str, v: dict | None, *, prev: dict | None = None,
                           cover: Path | None = None) -> PublishResult:
        """Map a video resource to a PublishResult. Sets the pending custom thumbnail once processing succeeded."""
        url = SHORTS_URL.format(vid)
        detail = {k: val for k, val in (prev or {}).items()
                  if k in ("requested_visibility", "thumbnail", "synced")}
        if v is None:
            return PublishResult(outcome="failed", platform_post_id=vid, error="The video is no longer on YouTube "
                                 "(deleted or removed).", detail={**detail, "visibility": None})
        st = v.get("status", {})
        up = st.get("uploadStatus")
        proc = (v.get("processingDetails") or {}).get("processingStatus")
        privacy = st.get("privacyStatus")
        detail.update(visibility=privacy, upload_status=up)
        if proc:
            detail["processing"] = proc
        pa = _parse_iso(st.get("publishAt"))
        if st.get("publishAt"):
            detail["publish_at"] = st["publishAt"]
        now = datetime.now(timezone.utc)
        if up in ("failed", "rejected", "deleted") or proc in ("failed", "terminated"):
            why = st.get("failureReason") or st.get("rejectionReason") or proc or up
            return PublishResult(outcome="failed", platform_post_id=vid, url=url,
                                 error=f"YouTube couldn't process the video ({why}).", detail=detail)
        processed = up == "processed" or proc == "succeeded"
        if processed and detail.get("thumbnail") == "pending":
            if cover is None or not cover.is_file():
                detail["thumbnail"] = "not set: cover file not found"
            else:
                try:
                    self._set_thumbnail(vid, cover)
                    detail["thumbnail"] = "set"
                except YouTubeError as e:     # best-effort: never fails the post
                    detail["thumbnail"] = f"not set: {e}"
        wanted = detail.get("requested_visibility")
        if (processed and wanted in ("public", "unlisted") and privacy == "private"
                and (pa is None or pa < now - timedelta(minutes=15))):
            detail["locked_private"] = True
            detail["warning"] = "YouTube kept this video private; check it in YouTube Studio."
        if privacy == "private" and pa and pa > now:
            return PublishResult(outcome="scheduled", platform_post_id=vid, url=url, scheduled_for=st["publishAt"],
                                 detail={**detail, "visibility": "public"})
        if not processed:
            return PublishResult(outcome="processing", platform_post_id=vid, url=url, detail=detail)
        return PublishResult(outcome="published", platform_post_id=vid, url=url, detail=detail)

    def status(self, entry: dict) -> PublishResult:
        """Re-check an uploaded Short; also sets a still-pending custom thumbnail once processing has finished."""
        vid = entry.get("platform_post_id")
        if not vid:
            return PublishResult(outcome="failed", error="no YouTube video id on this entry")
        try:
            v = self._get_video(vid)
        except YouTubeError as e:
            r = _result_from_error(e, posted_id=vid)
            r.retryable, r.retry_after_s = e.retryable, e.retry_after_s   # a status check is safe to repeat
            return r
        prev = (entry.get("last_result") or {}).get("detail") or {}
        cover = None
        if entry.get("cover"):
            cover = Path(entry["cover"])
            if not cover.is_absolute():
                cover = Path(self.cfg.data_dir) / cover
        return self._status_from_video(vid, v, prev=prev, cover=cover)

    def reschedule(self, entry: dict, at: datetime) -> PublishResult:
        """Move a natively scheduled Short, and sync its title/description/tags from the entry (no re-upload).
        `at` ≤ now publishes it now."""
        vid = entry.get("platform_post_id")
        if not vid:
            raise NotSupported("nothing on YouTube to move (no video id)")
        if not self.s.native_scheduling:
            raise NotSupported("YouTube native scheduling is switched off (youtube.native_scheduling)")
        if at.tzinfo is None:
            return PublishResult(outcome="failed", platform_post_id=vid, error="time has no time zone")
        try:
            v = self._get_video(vid, "snippet,status")
            if v is None:
                return self._status_from_video(vid, None)
            st = v["status"]
            if st.get("privacyStatus") != "private" or not st.get("publishAt"):
                return PublishResult(outcome="failed", platform_post_id=vid, url=SHORTS_URL.format(vid),
                                     error="This video is no longer waiting for a publish time on YouTube "
                                           f"(it is {st.get('privacyStatus')}); not changed.",
                                     detail={"visibility": st.get("privacyStatus")})
            c = self._copy(entry, None)
            now = at <= datetime.now(timezone.utc) + timedelta(minutes=1)
            meta = self._metadata(c, privacy="public" if now else "private",
                                  publish_at=None if now else _iso_z(at))
            sn = v["snippet"]
            synced = []
            for k in ("title", "description", "tags"):
                if (sn.get(k) or ([] if k == "tags" else "")) != meta["snippet"][k]:
                    synced.append(k)
            snippet = {**{k: sn[k] for k in ("title", "description", "categoryId", "tags",
                                              "defaultLanguage", "defaultAudioLanguage") if k in sn},
                       **{k: meta["snippet"][k] for k in ("title", "description", "tags")}}
            status = {**{k: st[k] for k in ("embeddable", "license", "publicStatsViewable",
                                             "selfDeclaredMadeForKids", "containsSyntheticMedia") if k in st},
                      "privacyStatus": meta["status"]["privacyStatus"]}
            if "selfDeclaredMadeForKids" not in status:
                status["selfDeclaredMadeForKids"] = meta["status"]["selfDeclaredMadeForKids"]
            if not now:
                status["publishAt"] = meta["status"]["publishAt"]
            if status.get("publishAt") != st.get("publishAt"):
                synced.append("time")
            out = self._call("PUT", f"{API}/videos", params={"part": "snippet,status"},
                             body={"id": vid, "snippet": snippet, "status": status})
        except YouTubeError as e:
            r = _result_from_error(e, posted_id=vid)
            r.retryable, r.retry_after_s = e.retryable, e.retry_after_s   # update is idempotent
            return r
        prev = dict((entry.get("last_result") or {}).get("detail") or {})
        if now:
            prev["requested_visibility"] = "public"
        prev["synced"] = synced
        res = self._status_from_video(vid, out, prev=prev)
        return res

    def cancel(self, entry: dict) -> PublishResult:
        """Stop a natively scheduled Short from going live. Default: remove publishAt, keep it private in
        YouTube Studio (nothing is lost). With youtube.cancel_action = "delete": delete the unpublished video."""
        vid = entry.get("platform_post_id")
        if not vid:
            raise NotSupported("nothing on YouTube to cancel (no video id)")
        try:
            v = self._get_video(vid, "snippet,status")
            if v is None:
                return PublishResult(outcome="cancelled", platform_post_id=vid,
                                     detail={"visibility": None, "note": "video was already gone"})
            st = v["status"]
            if st.get("privacyStatus") != "private" or not st.get("publishAt"):
                return PublishResult(outcome="failed", platform_post_id=vid, url=SHORTS_URL.format(vid),
                                     error=f"This video is already {st.get('privacyStatus')} on YouTube, not "
                                           "waiting for a publish time; Pantheon won't take it down.",
                                     detail={"visibility": st.get("privacyStatus")})
            if self.s.cancel_action == "delete":
                self._call("DELETE", f"{API}/videos", params={"id": vid}, ok=(204, 200))
                return PublishResult(outcome="cancelled", platform_post_id=vid,
                                     detail={"visibility": None, "deleted": True})
            status = {k: st[k] for k in ("embeddable", "license", "publicStatsViewable",
                                         "selfDeclaredMadeForKids", "containsSyntheticMedia") if k in st}
            status["privacyStatus"] = "private"
            self._call("PUT", f"{API}/videos", params={"part": "status"}, body={"id": vid, "status": status})
        except YouTubeError as e:
            r = _result_from_error(e, posted_id=vid)
            r.retryable, r.retry_after_s = e.retryable, e.retry_after_s
            return r
        return PublishResult(outcome="cancelled", platform_post_id=vid, url=SHORTS_URL.format(vid),
                             detail={"visibility": "private",
                                     "note": "kept as a private video in YouTube Studio; delete it there if unwanted"})

    def metrics(self, entry: dict) -> dict:
        """Public counters from videos.list (1 unit) plus YouTube Analytics (watch time, shares, subscribers;
        separate quota, data ~1–2 days behind). {} if unknown."""
        vid = entry.get("platform_post_id")
        if not vid or not self._auth.connected():
            return {}
        out: dict = {"as_of": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        try:
            v = self._get_video(vid, "statistics,snippet")
        except YouTubeError:
            return {}
        if not v:
            return {}
        s = v.get("statistics", {})
        for k_in, k_out in (("viewCount", "views"), ("likeCount", "likes"), ("commentCount", "comments"),
                            ("favoriteCount", "favorites")):
            if k_in in s:
                out[k_out] = int(s[k_in])
        published = (v.get("snippet", {}).get("publishedAt") or "")[:10]
        if published:
            try:
                d = self._call("GET", ANALYTICS_URL, params={
                    "ids": "channel==MINE", "startDate": published,
                    "endDate": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "metrics": "views,likes,comments,shares,estimatedMinutesWatched,averageViewDuration,"
                               "averageViewPercentage,subscribersGained",
                    "filters": f"video=={vid}"})
                cols = [h["name"] for h in d.get("columnHeaders", [])]
                if d.get("rows"):
                    row = dict(zip(cols, d["rows"][0]))
                    out["analytics"] = row
                    out["shares"] = row.get("shares")
                    out["watch_time_min"] = row.get("estimatedMinutesWatched")
                    out["avg_view_duration_s"] = row.get("averageViewDuration")
                    out["avg_view_pct"] = row.get("averageViewPercentage")
                    out["subscribers_gained"] = row.get("subscribersGained")
            except YouTubeError as e:
                out["analytics_error"] = str(e)
        return out
