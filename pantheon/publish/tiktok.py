"""ZEUS: the TikTok publisher (Content Posting API + Login Kit for Desktop + Display API).

Owned by the ZEUS session. Implements `publish.base.Publisher`; MERLIN's publish stage and scheduler call it.

Two ways to post, chosen by the guitarist (`tiktok.mode` in config.local.json):

- "inbox"  (default) Upload to TikTok drafts (scope video.upload). TikTok sends the video to the guitarist's TikTok
           inbox; they add the caption, choose who can see it and post it in the TikTok app. TikTok's docs set no
           audit/private-only limit on drafts uploads (the app needs the video.upload scope approved). Reported as
           outcome="sent_to_drafts" (detail.stage="in_tiktok_drafts") until TikTok's status says the guitarist posted
           it (PUBLISH_COMPLETE): NEVER as published before that.
- "direct" Direct Post (scope video.publish). Pantheon posts it. Until TikTok audits the app every direct post is
           private (SELF_ONLY), so validation refuses any other privacy level while `tiktok.audited` is false.

TikTok has no scheduling in its API: `schedule()` raises NotSupported and MERLIN's local scheduler calls
`publish_now()` at the planned time.

Security: the app's Client key/secret and the OAuth tokens live only in the OS credential store (macOS Keychain /
Windows Credential Manager, via publish.tokens). They are
never printed, logged, returned, written to files or put into error messages. TikTok's upload_url carries an upload
credential, so it is treated the same way.
"""
from __future__ import annotations

import hashlib
import html
import http.server
import json
import re
import secrets
import sys
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

from ..oscompat import WINDOWS, locked
from . import tokens
from .base import AuthStatus, NotSupported, PublishRequest, PublishResult, Publisher, register

PLATFORM = "tiktok"
LINUX = sys.platform.startswith("linux")
# where publish.tokens keeps secrets, with its article, for messages
STORE = ("the Windows Credential Manager" if WINDOWS else "your keyring" if LINUX else "the macOS Keychain")
AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com"
TOKEN_URL = f"{API}/v2/oauth/token/"
REVOKE_URL = f"{API}/v2/oauth/revoke/"
USER_INFO = "/v2/user/info/"
CREATOR_INFO = "/v2/post/publish/creator_info/query/"
DIRECT_INIT = "/v2/post/publish/video/init/"
INBOX_INIT = "/v2/post/publish/inbox/video/init/"
STATUS_FETCH = "/v2/post/publish/status/fetch/"
VIDEO_QUERY = "/v2/video/query/"

PRIVACY_LEVELS = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")
PRIVACY_WORDS = {"PUBLIC_TO_EVERYONE": "Everyone", "MUTUAL_FOLLOW_FRIENDS": "Friends",
                 "FOLLOWER_OF_CREATOR": "Followers", "SELF_ONLY": "Only me"}
CAPTION_MAX_UTF16 = 2200            # Direct Post title limit, counted in UTF-16 code units
MAX_FILE_BYTES = 4 * 1024 ** 3
MIN_CHUNK = 5 * 1024 ** 2
MAX_CHUNK = 64 * 1024 ** 2
MIN_DURATION_S = 3.0
FPS_RANGE = (23.0, 60.0)
CODECS = {"h264", "hevc", "h265", "vp8", "vp9"}
APPROVED_STATUSES = {"approved", "scheduled"}
# Set by MERLIN's dashboard when the guitarist actively picked the privacy level for this post (TikTok forbids a
# pre-selected default). See the requirements sent to MERLIN.
PRIVACY_PICKED_KEY = "privacy_level_chosen_by_user"
FAIL_REASONS = {
    "file_format_check_failed": "TikTok rejected the file format",
    "duration_check_failed": "the video is too long or too short for this TikTok account",
    "frame_rate_check_failed": "TikTok rejected the frame rate",
    "picture_size_check_failed": "TikTok rejected the picture size",
    "internal": "TikTok had an internal error",
    "video_pull_failed": "TikTok couldn't fetch the video",
    "publish_cancelled": "the post was cancelled",
    "auth_removed": "the TikTok sign-in was removed while posting",
    "spam_risk_too_many_posts": "TikTok's daily posting limit for this account was reached",
    "spam_risk_user_banned_from_posting": "this TikTok account is currently not allowed to post",
    "spam_risk_text": "TikTok flagged the caption as spam",
    "spam_risk": "TikTok flagged the post as spam",
}
TRANSIENT_FAIL_REASONS = {"internal", "video_pull_failed"}
MODERATION_WAIT_H = 12   # after this long with no public id, a confirmed post is reported as not public


# --------------------------------------------------------------------------------------------------- settings ---
@dataclass
class _Settings:
    mode: str = "inbox"                 # inbox | direct
    audited: bool = False               # set true only after TikTok approves the app's audit
    redirect_port: int = 8723
    redirect_path: str = "/callback/"
    scopes: str = "user.info.basic,user.info.profile,video.upload,video.publish"
    chunk_mb: int = 10                  # used only for files bigger than 64 MB
    wait_for_status_s: int = 90         # how long publish_now waits for TikTok before returning "processing"
    http_timeout_s: int = 30
    upload_timeout_s: int = 300

    @property
    def scope_list(self) -> list[str]:
        """Scopes to request. Drafts mode doesn't ask for video.publish: an app without Direct Post can't grant it,
        and TikTok refuses the whole sign-in when a requested scope isn't enabled on the app."""
        out = [x.strip() for x in self.scopes.split(",") if x.strip()]
        return [x for x in out if not (self.mode == "inbox" and x == "video.publish")]

    @property
    def redirect_uri(self) -> str:
        # 127.0.0.1, not "localhost": the callback server binds IPv4 and browsers may resolve localhost to ::1.
        return f"http://127.0.0.1:{self.redirect_port}{self.redirect_path}"


def _settings(cfg) -> _Settings:
    s = _Settings()
    src = getattr(cfg, "tiktok", None) if cfg is not None else None
    if src is not None:
        for k in s.__dataclass_fields__:
            if hasattr(src, k):
                setattr(s, k, getattr(src, k))
    if s.mode not in ("inbox", "direct"):
        s.mode = "inbox"
    return s


# ----------------------------------------------------------------------------------------------------- errors ---
class TikTokError(Exception):
    def __init__(self, message: str, *, code: str = "", retryable: bool = False, retry_after_s: int | None = None,
                 reconnect: bool = False, log_id: str = ""):
        super().__init__(message)
        self.code, self.retryable, self.retry_after_s = code, retryable, retry_after_s
        self.reconnect, self.log_id = reconnect, log_id


class NotConnected(TikTokError):
    pass


_TOKENISH = re.compile(r"\b(?:act|rft|clt)\.[A-Za-z0-9!*._~%-]+|[A-Za-z0-9_\-.~!*%]{40,}")


def _safe(text) -> str:
    """Error text that may be shown/logged: token-like strings removed, length capped."""
    return _TOKENISH.sub("[redacted]", str(text or ""))[:300]


# code -> (human message, retryable, retry_after_s, reconnect)
_ERRORS = {
    "access_token_invalid": ("the TikTok sign-in expired or was revoked: reconnect TikTok on Pantheon's welcome page", False, None, True),
    "scope_not_authorized": ("the TikTok sign-in lacks a needed permission: reconnect TikTok on Pantheon's welcome page and allow all "
                             "requested permissions", False, None, True),
    "scope_permission_missed": ("the TikTok developer app lacks a needed product/scope (see README, ZEUS)", False,
                                None, True),
    "rate_limit_exceeded": ("TikTok's rate limit was hit", True, 60, False),
    "spam_risk_too_many_posts": ("TikTok's daily posting limit for this account is reached", True, 6 * 3600, False),
    "spam_risk_too_many_pending_share": ("too many videos are waiting in your TikTok drafts inbox: post or delete "
                                         "some in the TikTok app", True, 6 * 3600, False),
    "spam_risk_user_banned_from_posting": ("TikTok currently doesn't allow this account to post", False, None, False),
    "reached_active_user_cap": ("the TikTok app reached its daily user limit (unaudited apps)", True, 6 * 3600, False),
    "unaudited_client_can_only_post_to_private_accounts": (
        "TikTok hasn't audited this app yet, so it may only post privately: choose 'Only me' or use drafts mode",
        False, None, False),
    "privacy_level_option_mismatch": ("this privacy choice isn't offered for your TikTok account right now", False,
                                      None, False),
    "invalid_params": ("TikTok rejected the request parameters", False, None, False),
    "invalid_param": ("TikTok rejected the request parameters", False, None, False),
    "invalid_publish_id": ("TikTok doesn't know this upload any more", False, None, False),
    "token_not_authorized_for_specified_publish_id": ("this upload belongs to a different TikTok sign-in", False,
                                                      None, False),
    "invalid_file_upload": ("TikTok rejected the video file", False, None, False),
    "internal_error": ("TikTok had an internal error", True, 300, False),
}


def _raise_api_error(resp: requests.Response, body: dict | None) -> None:
    err = (body or {}).get("error") or {}
    if not isinstance(err, dict):      # OAuth endpoints use {"error": "...", "error_description": "..."}
        err = {"code": str(err), "message": (body or {}).get("error_description", "")}
    code = err.get("code") or ""
    log_id = _safe(err.get("log_id", ""))
    if code in _ERRORS:
        msg, retry, after, reconnect = _ERRORS[code]
    elif resp.status_code == 429:
        msg, retry, after, reconnect, code = "TikTok's rate limit was hit", True, 60, False, code or "http_429"
    elif resp.status_code >= 500:
        msg, retry, after, reconnect = f"TikTok server error (HTTP {resp.status_code})", True, 300, False
    elif resp.status_code == 401:
        msg, retry, after, reconnect = _ERRORS["access_token_invalid"]
    else:
        detail = _safe(err.get("message", ""))
        msg = f"TikTok error {code or resp.status_code}" + (f": {detail}" if detail else "")
        retry, after, reconnect = False, None, False
    raise TikTokError(msg, code=code, retryable=retry, retry_after_s=after, reconnect=reconnect, log_id=log_id)


# ---------------------------------------------------------------------------------------------- token storage ---
def _app_creds() -> dict | None:
    c = tokens.load(PLATFORM, "app")
    return c if c and c.get("client_key") and c.get("client_secret") else None


def _now() -> float:
    return time.time()


def _store_token_response(data: dict, previous: dict | None = None) -> dict:
    now = _now()
    tok = dict(previous or {})
    tok.update({
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or tok.get("refresh_token"),
        "expires_at": now + int(data.get("expires_in", 7200)),             # TikTok: 2 h
        "refresh_expires_at": now + int(data.get("refresh_expires_in", 180 * 86400)),  # TikTok: 180 days
        "scope": data.get("scope", tok.get("scope", "")),
        "open_id": data.get("open_id", tok.get("open_id", "")),
        "refreshed_at": now,
    })
    tokens.save(PLATFORM, "oauth", tok)
    return tok


def _token_request(form: dict, timeout: int) -> dict:
    try:
        r = requests.post(TOKEN_URL, data=form, timeout=timeout,
                          headers={"Content-Type": "application/x-www-form-urlencoded", "Cache-Control": "no-cache"})
    except requests.RequestException as e:
        raise TikTokError(f"couldn't reach TikTok ({type(e).__name__})", retryable=True, retry_after_s=120) from None
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code != 200 or not body or "access_token" not in body:
        if body and body.get("error") in ("invalid_grant", "invalid_request") and form.get("grant_type") == \
                "refresh_token":
            raise NotConnected("the TikTok sign-in expired: reconnect TikTok on Pantheon's welcome page", code="invalid_grant",
                               reconnect=True)
        _raise_api_error(r, body)
    return body


def _lock_path() -> Path:
    from ..config import load_config
    d = load_config().data_dir / ".locks"
    d.mkdir(parents=True, exist_ok=True)
    return d / "tiktok_token.lock"


def _refresh(tok: dict, timeout: int) -> dict:
    """Refresh under a file lock. TikTok rotates the refresh token on every refresh, so if the dashboard and the
    scheduler refreshed at the same moment one of them would invalidate the other's token."""
    with open(_lock_path(), "a+") as lf, locked(lf):
        latest = tokens.load(PLATFORM, "oauth") or tok
        if latest.get("access_token") != tok.get("access_token") and _now() < latest.get("expires_at", 0) - 300:
            return latest                              # another process refreshed already
        return _refresh_locked(latest, timeout)


def _refresh_locked(tok: dict, timeout: int) -> dict:
    app = _app_creds()
    if not app:
        raise NotConnected("TikTok app keys are missing: reconnect TikTok on Pantheon's welcome page", reconnect=True)
    if not tok.get("refresh_token") or _now() >= tok.get("refresh_expires_at", 0):
        raise NotConnected("the TikTok sign-in expired: reconnect TikTok on Pantheon's welcome page", reconnect=True)
    data = _token_request({"client_key": app["client_key"], "client_secret": app["client_secret"],
                           "grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}, timeout)
    return _store_token_response(data, tok)


# ------------------------------------------------------------------------------------------------- publisher ---
def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def _chunk_plan(size: int, chunk_mb: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) per TikTok's media transfer rules: files up to 64 MB go in one chunk;
    bigger files use chunks of 5–64 MB, count = floor(size / chunk_size), the last chunk takes the remainder."""
    if size <= MAX_CHUNK:
        return size, 1
    chunk = min(max(chunk_mb * 1024 ** 2, MIN_CHUNK), MAX_CHUNK)
    return chunk, size // chunk


@register
class TikTokPublisher(Publisher):
    platform = PLATFORM

    def __init__(self, cfg):
        super().__init__(cfg)
        self.s = _settings(cfg)
        self._http = requests.Session()
        self._creator_cache: tuple[float, dict] | None = None

    # ---- HTTP --------------------------------------------------------------------------------------------
    def _token(self, force_refresh: bool = False) -> dict:
        tok = tokens.load(PLATFORM, "oauth")
        if not tok or not tok.get("access_token"):
            raise NotConnected("TikTok isn't connected: reconnect TikTok on Pantheon's welcome page", reconnect=True)
        if force_refresh or _now() >= tok.get("expires_at", 0) - 300:
            tok = _refresh(tok, self.s.http_timeout_s)
        return tok

    def _api(self, path: str, *, body: dict | None = None, params: dict | None = None, method: str = "POST") -> dict:
        for attempt in (0, 1):
            tok = self._token(force_refresh=attempt == 1)
            headers = {"Authorization": f"Bearer {tok['access_token']}",
                       "Content-Type": "application/json; charset=UTF-8"}
            try:
                r = self._http.request(method, API + path, headers=headers, params=params,
                                       data=json.dumps(body or {}) if method == "POST" else None,
                                       timeout=self.s.http_timeout_s)
            except requests.RequestException as e:
                raise TikTokError(f"couldn't reach TikTok ({type(e).__name__})", retryable=True,
                                  retry_after_s=120) from None
            try:
                payload = r.json()
            except ValueError:
                payload = None
            err = (payload or {}).get("error") or {}
            if r.status_code == 200 and isinstance(err, dict) and err.get("code", "ok") == "ok":
                return (payload or {}).get("data") or {}
            if attempt == 0 and (r.status_code == 401 or err.get("code") == "access_token_invalid"):
                continue                               # refresh once, then retry
            _raise_api_error(r, payload)
        raise AssertionError("unreachable")

    # ---- account -----------------------------------------------------------------------------------------
    def _user(self) -> dict:
        tok = tokens.load(PLATFORM, "oauth") or {}
        fields = ["open_id", "display_name"]
        if "user.info.profile" in tok.get("scope", ""):
            fields.append("username")
        return (self._api(USER_INFO, params={"fields": ",".join(fields)}, method="GET").get("user") or {})

    def creator_info(self, fresh: bool = True) -> dict:
        """TikTok's creator_info, which TikTok requires before every Direct Post and which the dashboard must show
        (nickname, privacy options, disabled interactions, max duration). Safe to show; contains no credentials."""
        if not fresh and self._creator_cache and _now() - self._creator_cache[0] < 60:
            return self._creator_cache[1]
        d = self._api(CREATOR_INFO)
        info = {
            "nickname": d.get("creator_nickname", ""),
            "username": d.get("creator_username", ""),
            "avatar_url": d.get("creator_avatar_url", ""),
            "privacy_level_options": list(d.get("privacy_level_options") or []),
            "comment_disabled": bool(d.get("comment_disabled")),
            "duet_disabled": bool(d.get("duet_disabled")),
            "stitch_disabled": bool(d.get("stitch_disabled")),
            "max_video_post_duration_sec": d.get("max_video_post_duration_sec"),
            "audited": bool(self.s.audited),
        }
        if not self.s.audited:   # an unaudited app may only post privately, whatever the account offers
            info["privacy_level_options_allowed"] = [p for p in info["privacy_level_options"] if p == "SELF_ONLY"]
        else:
            info["privacy_level_options_allowed"] = info["privacy_level_options"]
        self._creator_cache = (_now(), info)
        return info

    def _handle_at(self, tok: dict) -> str:
        """'@handle' typed on the welcome page (sandbox apps don't get user.info.profile), else from config."""
        h = (tok.get("handle") or str(getattr(getattr(self.cfg, "tiktok", None), "account_handle", "") or "")
             ).lstrip("@")
        return f"@{h}" if h else ""

    def auth_status(self) -> AuthStatus:
        try:
            tok = tokens.load(PLATFORM, "oauth")
        except tokens.TokenError as e:
            return AuthStatus(ok=False, detail=_safe(e))
        if not tok:
            return AuthStatus(ok=False, detail="reconnect TikTok on Pantheon's welcome page")
        if _now() >= tok.get("refresh_expires_at", 0):
            return AuthStatus(ok=False, detail="sign-in expired: reconnect TikTok on Pantheon's welcome page")
        if self.s.mode == "inbox":
            mode = "drafts mode: videos land in your TikTok inbox and you post them in the app"
            public = True    # you choose the audience (Everyone included) when you post the draft in the app
        elif self.s.audited:
            mode, public = "direct posting", True
        else:
            mode, public = "direct posting, app not audited yet: posts are private (only you)", False
        missing = [sc for sc in (("video.upload",) if self.s.mode == "inbox" else ("video.publish",))
                   if sc not in tok.get("scope", "")]
        if missing:
            return AuthStatus(ok=False, account=tok.get("account", ""), detail=f"permission {', '.join(missing)} "
                              "not granted: reconnect TikTok on Pantheon's welcome page", expires_at=_iso(tok.get("refresh_expires_at")))
        try:
            u = self._user()
            account = f"@{u['username']}" if u.get("username") else (self._handle_at(tok) or u.get("display_name")
                                                                     or tok.get("account", ""))
            detail = mode
        except NotConnected as e:
            return AuthStatus(ok=False, detail=str(e))
        except TikTokError as e:
            if e.reconnect:
                return AuthStatus(ok=False, detail=str(e))
            account = self._handle_at(tok) or tok.get("account", "")
            detail = f"{mode} (not verified just now: {e})"
        return AuthStatus(ok=True, account=account, detail=detail, can_publish_publicly=public,
                          native_scheduling=False, expires_at=_iso(tok.get("refresh_expires_at")))

    # ---- validation --------------------------------------------------------------------------------------
    @staticmethod
    def _caption(req: PublishRequest) -> str:
        conf = req.entry.get("config") or req.package.get("config") or {}
        copy = req.entry.get("copy") or req.package.get("copy") or {}
        return conf.get("caption") or copy.get("caption") or ""

    @staticmethod
    def _conf(req: PublishRequest) -> dict:
        return dict(req.entry.get("config") or req.package.get("config") or {})

    def _offline_problems(self, req: PublishRequest) -> tuple[list[str], dict]:
        """Everything that can be checked without an account. Returns (problems, facts)."""
        problems: list[str] = []
        facts: dict = {"mode": self.s.mode}
        v = Path(req.video)
        if not v.is_file():
            return [f"video file not found: {v.name}"], facts
        size = v.stat().st_size
        facts["size_bytes"] = size
        if v.suffix.lower() not in (".mp4", ".mov", ".webm"):
            problems.append(f"TikTok accepts MP4, MOV or WebM, not {v.suffix}")
        if size == 0 or size > MAX_FILE_BYTES:
            problems.append("video file is empty or larger than TikTok's 4 GB limit")
        try:
            from .. import media
            info = media.video_info(media.probe(v))
            facts.update({k: info[k] for k in ("width", "height", "fps", "duration_s", "video_codec")})
            if (info["video_codec"] or "").lower() not in CODECS:
                problems.append(f"video codec {info['video_codec']} isn't accepted by TikTok (use H.264)")
            if not FPS_RANGE[0] <= info["fps"] <= FPS_RANGE[1]:
                problems.append(f"frame rate {info['fps']} is outside TikTok's 23–60 fps")
            if min(info["width"], info["height"]) < 360 or max(info["width"], info["height"]) > 4096:
                problems.append(f"picture size {info['width']}x{info['height']} is outside TikTok's 360–4096 px")
            if info["duration_s"] < MIN_DURATION_S:
                problems.append(f"video is {info['duration_s']:.1f} s; TikTok needs at least {MIN_DURATION_S:.0f} s")
            if not info["has_audio"]:
                facts["note_no_audio"] = True
        except Exception as e:  # ffprobe missing or unreadable file: TikTok would reject it too
            problems.append(f"couldn't read the video ({type(e).__name__})")
        chunk, count = _chunk_plan(size, self.s.chunk_mb)
        facts.update({"chunk_size": chunk, "total_chunk_count": count})

        caption = self._caption(req)
        facts["caption_utf16"] = _utf16_len(caption)
        conf = self._conf(req)
        if self.s.mode == "direct":
            if _utf16_len(caption) > CAPTION_MAX_UTF16:
                problems.append(f"caption is {_utf16_len(caption)} characters; TikTok allows {CAPTION_MAX_UTF16}")
            pl = conf.get("privacy_level")
            if pl not in PRIVACY_LEVELS:
                problems.append("choose who can see this TikTok (TikTok requires a choice for every post)")
            elif not conf.get(PRIVACY_PICKED_KEY):
                problems.append("TikTok requires you to pick who can see each post yourself; the current value "
                                f"({PRIVACY_WORDS[pl]}) is a default: confirm it in the dashboard")
            elif not self.s.audited and pl != "SELF_ONLY":
                problems.append(f"'{PRIVACY_WORDS[pl]}' isn't possible yet: until TikTok audits the Pantheon app, "
                                "direct posts can only be 'Only me' (or switch TikTok to drafts mode)")
            for k in ("disable_comment", "disable_duet", "disable_stitch", "brand_content_toggle",
                      "brand_organic_toggle", "is_aigc"):
                if k in conf and not isinstance(conf[k], bool):
                    problems.append(f"{k} must be true or false")
            if conf.get("commercial_content") and not (conf.get("brand_organic_toggle")
                                                       or conf.get("brand_content_toggle")):
                problems.append("you need to indicate if your content promotes yourself, a third party, or both "
                                "('Your brand' / 'Branded content')")
            if conf.get("brand_content_toggle") and pl == "SELF_ONLY":
                problems.append("branded content can't be private on TikTok: choose another audience or turn off "
                                "'Branded content'")
            cov = conf.get("video_cover_timestamp_ms")
            if cov is not None and facts.get("duration_s") and not 0 <= int(cov) <= facts["duration_s"] * 1000:
                problems.append("cover frame time is outside the video")
        return problems, facts

    def _online_problems(self, req: PublishRequest, ci: dict) -> list[str]:
        problems = []
        conf = self._conf(req)
        mx = ci.get("max_video_post_duration_sec")
        dur = req.package.get("duration_s") or req.entry.get("duration_s")
        if mx and dur and float(dur) > float(mx):
            problems.append(f"video is {float(dur):.1f} s; this TikTok account may post at most {mx} s")
        pl = conf.get("privacy_level")
        opts = ci.get("privacy_level_options") or []
        if pl and opts and pl not in opts:
            problems.append(f"'{PRIVACY_WORDS.get(pl, pl)}' isn't offered for this TikTok account right now")
        if not self.s.audited and "PUBLIC_TO_EVERYONE" in opts:
            # TikTok: unaudited apps may only post to accounts that are set to private at the time of posting.
            problems.append("your TikTok account is public, and TikTok lets an unaudited app post only to private "
                            "accounts: use drafts mode (tiktok.mode = \"inbox\")")
        return problems

    def validate(self, req: PublishRequest) -> list[str]:
        problems, _ = self._offline_problems(req)
        try:
            self._token()
        except TikTokError as e:
            return problems + [str(e)]
        if self.s.mode == "direct":
            try:
                problems += self._online_problems(req, self.creator_info())
            except TikTokError as e:
                problems.append(str(e))
        return problems

    # ---- publishing --------------------------------------------------------------------------------------
    def _post_info(self, req: PublishRequest, ci: dict) -> tuple[dict, list[str]]:
        conf = self._conf(req)
        notes = []
        info = {"title": self._caption(req), "privacy_level": conf["privacy_level"],
                "disable_comment": bool(conf.get("disable_comment", False)),
                "disable_duet": bool(conf.get("disable_duet", False)),
                "disable_stitch": bool(conf.get("disable_stitch", False)),
                "brand_content_toggle": bool(conf.get("brand_content_toggle", False)),
                "brand_organic_toggle": bool(conf.get("brand_organic_toggle", False)),
                "is_aigc": bool(conf.get("is_aigc", False))}
        if conf.get("video_cover_timestamp_ms") is not None:
            info["video_cover_timestamp_ms"] = int(conf["video_cover_timestamp_ms"])
        for k in ("comment", "duet", "stitch"):   # the account's own TikTok settings win
            if ci.get(f"{k}_disabled") and not info[f"disable_{k}"]:
                info[f"disable_{k}"] = True
                notes.append(f"{k}s are off in your TikTok settings, so they stay off for this post")
        return info, notes

    def publish_now(self, req: PublishRequest) -> PublishResult:
        problems, facts = self._offline_problems(req)
        status = req.entry.get("status")
        auto = getattr(getattr(self.cfg, "publishing", None), "mode", "approval") == "auto"
        # Mode B may upload drafts unattended (the guitarist still posts them in the app), but TikTok requires
        # per-post user control for Direct Post, so direct mode always needs the dashboard approval.
        approved = (auto and self.s.mode == "inbox") or status in APPROVED_STATUSES
        if req.dry_run:
            return self._dry_run(req, problems, facts, approved)
        if not approved:
            return PublishResult("failed", error="not approved yet: approve it in the dashboard first")
        if problems:
            return PublishResult("failed", error="; ".join(problems), detail={"mode": self.s.mode})
        started = _now()
        try:
            notes: list[str] = []
            if self.s.mode == "direct":
                ci = self.creator_info()
                online = self._online_problems(req, ci)
                if online:
                    return PublishResult("failed", error="; ".join(online), detail={"mode": "direct"})
                post_info, notes = self._post_info(req, ci)
                body = {"post_info": post_info, "source_info": {
                    "source": "FILE_UPLOAD", "video_size": facts["size_bytes"], "chunk_size": facts["chunk_size"],
                    "total_chunk_count": facts["total_chunk_count"]}}
                data = self._api(DIRECT_INIT, body=body)
            else:
                body = {"source_info": {"source": "FILE_UPLOAD", "video_size": facts["size_bytes"],
                                        "chunk_size": facts["chunk_size"],
                                        "total_chunk_count": facts["total_chunk_count"]}}
                data = self._api(INBOX_INIT, body=body)
                post_info = None
            publish_id, upload_url = data.get("publish_id"), data.get("upload_url")
            if not publish_id or not upload_url:
                return PublishResult("failed", error="TikTok didn't return an upload slot", retryable=True,
                                     retry_after_s=300)
        except TikTokError as e:  # nothing exists on TikTok yet
            return self._error_result(e)

        detail = {"mode": self.s.mode, "publish_id": publish_id, "started_at": _iso(started),
                  "duration_s": facts.get("duration_s")}
        if post_info:
            detail["privacy_level"] = post_info["privacy_level"]
        if notes:
            detail["notes"] = notes
        try:
            self._upload(upload_url, Path(req.video), facts)
        except TikTokError as e:  # TikTok never posts an incomplete upload
            return PublishResult("failed", error=f"upload failed: {e}", retryable=e.retryable,
                                 retry_after_s=e.retry_after_s or 300, detail=detail)
        finally:
            upload_url = None

        deadline = _now() + self.s.wait_for_status_s
        result = None
        while _now() < deadline:
            time.sleep(5)
            try:
                result = self._status_by_id(publish_id, detail)
            except TikTokError as e:
                result = PublishResult("processing", detail={**detail, "last_check_error": str(e)})
            if result.outcome != "processing" or result.detail.get("awaiting_user"):
                return result
        return result or PublishResult("processing", detail={**detail, "stage": "uploaded",
                                                             "message": "uploaded; TikTok is still processing"})

    def _upload(self, upload_url: str, video: Path, facts: dict) -> None:
        size, chunk, count = facts["size_bytes"], facts["chunk_size"], facts["total_chunk_count"]
        with video.open("rb") as fh:
            for i in range(count):
                first = i * chunk
                last = size - 1 if i == count - 1 else first + chunk - 1
                fh.seek(first)
                blob = fh.read(last - first + 1)
                headers = {"Content-Type": "video/mp4", "Content-Length": str(len(blob)),
                           "Content-Range": f"bytes {first}-{last}/{size}"}
                for attempt in range(3):
                    try:
                        r = self._http.put(upload_url, data=blob, headers=headers, timeout=self.s.upload_timeout_s)
                    except requests.RequestException as e:
                        if attempt == 2:
                            raise TikTokError(f"network error while uploading ({type(e).__name__})", retryable=True,
                                              retry_after_s=300) from None
                        time.sleep(3 * (attempt + 1))
                        continue
                    if r.status_code in (200, 201, 206):
                        break
                    if r.status_code >= 500 and attempt < 2:
                        time.sleep(3 * (attempt + 1))
                        continue
                    raise TikTokError(f"TikTok refused chunk {i + 1}/{count} (HTTP {r.status_code})",
                                      # 403 = upload slot expired (1 h): a fresh publish_now starts a new one
                                      retryable=r.status_code >= 500 or r.status_code in (403, 429),
                                      retry_after_s=300)

    def _status_by_id(self, publish_id: str, detail: dict) -> PublishResult:
        d = self._api(STATUS_FETCH, body={"publish_id": publish_id})
        st = d.get("status", "")
        detail = {**detail, "tiktok_status": st, "checked_at": _iso(_now())}
        privacy = detail.get("privacy_level")
        if st == "PUBLISH_COMPLETE":
            # Direct Post: TikTok posted it. Drafts: "the user has clicked on the inbox notification and has
            # successfully posted the media" (TikTok docs). The post id comes only for public posts once moderation
            # passed (~1 min, up to a few hours); private posts never get one. A draft can be posted more than once.
            ids = [str(x) for x in (d.get("publicaly_available_post_id") or d.get("publicly_available_post_id")
                                    or [])]
            seen = detail.get("posted_seen_at") or _iso(_now())
            detail = {**detail, "posted_seen_at": seen}
            if ids:
                url = self._share_url(ids[0]) or self._video_url(ids[0])
                vis = "public" if privacy in (None, "PUBLIC_TO_EVERYONE") else "limited"
                extra = {"all_post_ids": ids} if len(ids) > 1 else {}
                return PublishResult("published", platform_post_id=ids[0], url=url,
                                     detail={**detail, **extra, "visibility": vis})
            if privacy == "SELF_ONLY":
                return PublishResult("published", detail={
                    **detail, "visibility": "self_only",
                    "message": "posted privately (only you can see it). TikTok gives no link for private posts: "
                               "find it on your profile and switch it to Everyone there if you like"})
            waited_h = (_now() - datetime.fromisoformat(seen).timestamp()) / 3600
            if waited_h >= MODERATION_WAIT_H:
                # Posted (TikTok confirmed) but still no public id: it was posted for friends/followers/only you,
                # or is held in review. Report what we know; there is no link to give.
                return PublishResult("published", detail={
                    **detail, "visibility": "not_public",
                    "message": "posted on TikTok, but it isn't public, so TikTok gives no link: check it on your "
                               "profile"})
            return PublishResult("processing", detail={
                **detail, "stage": "moderation",
                "message": "posted; TikTok is reviewing it (usually a minute, sometimes hours) before the link "
                           "appears"})
        if st == "SEND_TO_USER_INBOX":
            return PublishResult("sent_to_drafts", detail={
                **detail, "stage": "in_tiktok_drafts", "awaiting_user": True,
                "message": "Sent to TikTok drafts (not posted): open the TikTok app, tap the inbox notification, "
                           "add the caption, choose who can see it and post it"})
        if st == "FAILED":
            reason = d.get("fail_reason", "")
            return PublishResult("failed", error=FAIL_REASONS.get(reason, f"TikTok couldn't post it ({_safe(reason)})"),
                                 retryable=reason in TRANSIENT_FAIL_REASONS, retry_after_s=600,
                                 detail={**detail, "fail_reason": _safe(reason)})
        return PublishResult("processing", detail={**detail, "stage": st.lower() or "processing",
                                                   "uploaded_bytes": d.get("uploaded_bytes")})

    def _video_url(self, video_id: str) -> str:
        tok = tokens.load(PLATFORM, "oauth") or {}
        acct = tok.get("account", "")
        handle = (acct[1:] if acct.startswith("@") else "") or self._handle_at(tok)[1:]  # display name is no handle
        return f"https://www.tiktok.com/@{handle}/video/{video_id}" if handle else \
            f"https://www.tiktok.com/video/{video_id}"

    def _share_url(self, video_id: str) -> str | None:
        tok = tokens.load(PLATFORM, "oauth") or {}
        if "video.list" not in tok.get("scope", ""):
            return None
        try:
            d = self._api(VIDEO_QUERY, params={"fields": "id,share_url"},
                          body={"filters": {"video_ids": [str(video_id)]}})
        except TikTokError:
            return None
        vids = d.get("videos") or []
        return vids[0].get("share_url") if vids else None

    def _error_result(self, e: TikTokError) -> PublishResult:
        return PublishResult("failed", error=str(e), retryable=e.retryable, retry_after_s=e.retry_after_s,
                             detail={"code": e.code, "log_id": e.log_id, "reconnect": e.reconnect} if e.code
                             else {"reconnect": e.reconnect})

    def _dry_run(self, req: PublishRequest, problems: list[str], facts: dict, approved: bool) -> PublishResult:
        detail = {**facts, "dry_run": True}
        if not approved:
            detail["note_approval"] = "a real run would wait: this entry isn't approved yet"
        try:
            tok = tokens.load(PLATFORM, "oauth")
        except tokens.TokenError:
            tok = None
        detail["account"] = "connected" if tok else "not connected (fine for a dry run; real posts need " \
                                                     "`pantheon connect tiktok`)"
        if tok and self.s.mode == "direct":
            try:
                problems = problems + self._online_problems(req, self.creator_info())
            except TikTokError as e:
                detail["creator_info"] = f"not checked: {e}"
        if self.s.mode == "inbox":
            detail["would"] = (f"upload {facts.get('size_bytes', 0) / 1e6:.1f} MB in {facts.get('total_chunk_count')} "
                               "chunk(s) to your TikTok drafts; you add the caption and post it in the TikTok app")
            detail["caption_to_paste"] = self._caption(req)
        else:
            conf = self._conf(req)
            detail["would"] = (f"post directly as '{PRIVACY_WORDS.get(conf.get('privacy_level'), '?')}', "
                               f"{facts.get('total_chunk_count')} chunk(s)")
        if problems:
            return PublishResult("failed", error="; ".join(problems), detail=detail)
        return PublishResult("dry_run", detail=detail)

    # ---- after posting -----------------------------------------------------------------------------------
    def schedule(self, req: PublishRequest, at: datetime) -> PublishResult:
        raise NotSupported("TikTok's API has no scheduling; Pantheon's scheduler posts at the planned time")

    def status(self, entry: dict) -> PublishResult:
        last = (entry.get("last_result") or {}).get("detail") or {}
        publish_id = last.get("publish_id")
        if publish_id and entry.get("status") != "published":
            try:
                return self._status_by_id(publish_id, {k: last[k] for k in ("mode", "publish_id", "started_at", "duration_s", "posted_seen_at",
                                                                               "privacy_level") if k in last})
            except TikTokError as e:   # couldn't check: keep the previous state, don't downgrade it
                prev = "sent_to_drafts" if last.get("stage") == "in_tiktok_drafts" else "processing"
                return PublishResult(prev, retryable=e.retryable, retry_after_s=e.retry_after_s,
                                     detail={**last, "last_check_error": str(e)})
        if entry.get("platform_post_id"):
            m = self.metrics(entry)
            if m:
                return PublishResult("published", platform_post_id=entry["platform_post_id"],
                                     url=m.get("url") or entry.get("url"), detail={**last, "checked_at": _iso(_now())})
            return PublishResult("published", platform_post_id=entry["platform_post_id"], url=entry.get("url"),
                                 detail={**last, "note": "couldn't re-check on TikTok just now"})
        raise NotSupported("nothing to check: this entry has no TikTok publish id")

    def metrics(self, entry: dict) -> dict:
        vid = entry.get("platform_post_id")
        if not vid:
            return {}
        try:
            d = self._api(VIDEO_QUERY, params={"fields": "id,create_time,share_url,duration,view_count,like_count,"
                                                         "comment_count,share_count"},
                          body={"filters": {"video_ids": [str(vid)]}})
        except TikTokError:
            return {}
        vids = d.get("videos") or []
        if not vids:
            return {}
        v = vids[0]
        return {"views": v.get("view_count"), "likes": v.get("like_count"), "comments": v.get("comment_count"),
                "shares": v.get("share_count"), "duration_s": v.get("duration"),
                "created_at": _iso(v.get("create_time")), "url": v.get("share_url"),
                "fetched_at": _iso(_now()), "source": "tiktok_display_api"}


# ----------------------------------------------------------------------------------------- connect/disconnect ---
# Used by Pantheon's welcome page (HUB routes /api/connect/tiktok…) and by the CLI. Values typed on the page arrive
# in memory, go straight to the OS credential store and are never printed, logged, returned or put into errors.
import threading  # noqa: E402

PORTAL_URL = "https://developers.tiktok.com/apps/"
STEPS_DOC = "docs/connect/tiktok.md"
SIGN_IN_TIMEOUT_S = 300
_HANDLE_RE = re.compile(r"^[A-Za-z0-9._]{2,24}$")
_FLOW_LOCK = threading.Lock()
_FLOW: dict = {}          # the one pending browser sign-in: state, error, account, cancel event, thread


def _pkce_pair() -> tuple[str, str]:
    """TikTok Login Kit for Desktop: code_challenge is the HEX-encoded SHA-256 of the verifier (not base64url)."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    verifier = "".join(secrets.choice(alphabet) for _ in range(64))
    return verifier, hashlib.sha256(verifier.encode()).hexdigest()


def _check_keys(key: str, secret: str) -> str | None:
    """Plain-English problem with pasted app keys, or None. Never includes the values."""
    if not key or not secret:
        return "Paste both the Client key and the Client secret."
    if any(c.isspace() for c in key + secret):
        return "The keys contain spaces or line breaks: copy them with the copy icon next to each and paste again."
    if not key.isalnum() or len(key) > 40:
        return (f"That doesn't look like a TikTok Client key (a short code of letters and digits; what was pasted is "
                f"{len(key)} characters with other symbols). Copy only the Client key with its copy icon.")
    if not secret.isalnum() or len(secret) > 80:
        return "That doesn't look like a TikTok Client secret (letters and digits only). Copy it with its copy icon."
    return None


def _clean_handle(h: str) -> tuple[str, str | None]:
    h = (h or "").strip().lstrip("@").strip()
    if h.lower().startswith(("https://", "http://", "www.", "tiktok.com")):
        m = re.search(r"/@([A-Za-z0-9._]+)", h)
        h = m.group(1) if m else ""
    if h and not _HANDLE_RE.match(h):
        return "", "That TikTok username doesn't look right: type it without @, e.g. myguitarname."
    return h, None


def connect_form(cfg) -> dict:
    s = _settings(cfg)
    try:
        saved = _app_creds() is not None
    except tokens.TokenError:
        saved = False
    return {
        "steps_doc": STEPS_DOC,
        "fields": [
            {"name": "client_key", "label": "Client key", "kind": "secret", "optional": saved,
             "help": "TikTok for Developers → Manage apps → your app → Sandbox → Credentials. Use the copy icon."},
            {"name": "client_secret", "label": "Client secret", "kind": "secret", "optional": saved,
             "help": "Next to the Client key (Sandbox credentials, not Production)."},
            {"name": "account_handle", "label": "Your TikTok username", "kind": "text", "optional": True,
             "help": "Without @. Sandbox apps can't read it, so Pantheon needs it to build links to your posts."},
        ],
        "app_saved": saved,
        "links": [{"label": "Open TikTok for Developers (Manage apps)", "url": PORTAL_URL},
                  {"label": f"Redirect URI to register: {s.redirect_uri}", "url": PORTAL_URL}],
        "redirect_uri": s.redirect_uri,
        "note": "Videos arrive in your TikTok inbox as drafts; you add the caption and post them in the TikTok app.",
    }


def _set_flow(**kw) -> None:
    with _FLOW_LOCK:
        _FLOW.update(kw)


def _cancel_pending() -> None:
    with _FLOW_LOCK:
        ev, th = _FLOW.get("cancel"), _FLOW.get("thread")
    if ev is not None:
        ev.set()
    if th is not None and th.is_alive():
        th.join(timeout=3)


def _make_handler(expected_path: str, sink: dict):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path.rstrip("/") != expected_path.rstrip("/"):
                self.send_response(404)
                self.end_headers()
                return
            q = dict(urllib.parse.parse_qsl(parsed.query))
            sink.update(q)
            ok = "code" in q and "error" not in q
            msg = ("Signed in to TikTok. You can close this tab and go back to Pantheon." if ok else
                   "TikTok sign-in didn't finish: " + html.escape(_safe(q.get("error_description")
                                                                         or q.get("error"))))
            body = (f"<!doctype html><meta charset=utf-8><title>Pantheon</title>"
                    f"<p style='font:16px system-ui;margin:40px'>{msg}")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):  # the request line carries the one-time code: never log it
            pass
    return Handler


def _finish_sign_in(cfg, server, sink: dict, state: str, verifier: str, handle: str,
                    cancel: threading.Event) -> None:
    s = _settings(cfg)
    try:
        deadline = time.time() + SIGN_IN_TIMEOUT_S
        while time.time() < deadline and not sink and not cancel.is_set():
            server.handle_request()                    # server.timeout = 1 s, so cancel is noticed quickly
    finally:
        server.server_close()
    if cancel.is_set():
        return
    try:
        if not sink:
            raise TikTokError("TikTok didn't answer within 5 minutes. Click Connect again and finish the sign-in "
                              "in the browser.")
        if sink.get("state") != state:
            raise TikTokError("TikTok's answer didn't match this sign-in attempt. Click Connect again.")
        if "error" in sink or "code" not in sink:
            raise TikTokError("TikTok sign-in didn't finish: " + _safe(sink.get("error_description")
                                                                       or sink.get("error") or "no code returned"))
        app = _app_creds()
        if not app:
            raise TikTokError("The TikTok app keys are missing. Paste the Client key and secret again.")
        data = _token_request({"client_key": app["client_key"], "client_secret": app["client_secret"],
                               "code": sink["code"], "grant_type": "authorization_code",
                               "redirect_uri": s.redirect_uri, "code_verifier": verifier}, s.http_timeout_s)
        tok = _store_token_response(data)
        if handle:
            tok["handle"] = handle
        try:
            u = TikTokPublisher(cfg)._user()
            tok["account"] = f"@{u['username']}" if u.get("username") else (f"@{handle}" if handle
                                                                            else u.get("display_name", ""))
        except TikTokError:
            tok["account"] = f"@{handle}" if handle else ""
        tokens.save(PLATFORM, "oauth", tok)
        granted = set(tok.get("scope", "").split(","))
        missing = [sc for sc in s.scope_list if sc not in granted]
        need = "video.upload" if s.mode == "inbox" else "video.publish"
        if need not in granted:
            _set_flow(state="failed", error=f"Signed in, but TikTok didn't grant {need}. Add the Content Posting "
                                             "API to the Sandbox app and connect again.", account=tok["account"])
            return
        _set_flow(state="connected", error=None, account=tok["account"], not_granted=missing)
    except TikTokError as e:
        _set_flow(state="failed", error=str(e))
    except Exception as e:  # never leave the page polling forever; no values in the message
        _set_flow(state="failed", error=f"Sign-in failed unexpectedly ({type(e).__name__}). Try again.")


def connect_start(cfg, fields: dict) -> dict:
    """Save the app keys (if given) and start the browser sign-in. Returns at once with the consent URL."""
    s = _settings(cfg)
    fields = fields or {}
    key = str(fields.get("client_key") or "").strip()
    secret = str(fields.get("client_secret") or "").strip()
    handle, problem = _clean_handle(str(fields.get("account_handle") or ""))
    if problem:
        return {"ok": False, "error": problem}
    try:
        if key or secret:
            problem = _check_keys(key, secret)
            if problem:
                return {"ok": False, "error": problem}
            tokens.save(PLATFORM, "app", {"client_key": key, "client_secret": secret})
        app = _app_creds()
    except tokens.TokenError:
        return {"ok": False, "error": (f"Pantheon couldn't use {STORE}. " + (
            "Make sure you're signed in to your Windows account and try again." if WINDOWS else
            "Unlock your keyring (GNOME Keyring or KWallet) and try again." if LINUX else
            "Unlock your Mac's login keychain and try again."))}
    finally:
        key = secret = ""
    if not app:
        return {"ok": False, "error": "Paste the Client key and Client secret from your TikTok app's Sandbox page."}
    if not handle:
        handle = str(getattr(getattr(cfg, "tiktok", None), "account_handle", "") or "").lstrip("@")

    _cancel_pending()                                  # a second Connect click replaces the pending one
    try:
        server = http.server.HTTPServer(("127.0.0.1", s.redirect_port), _make_handler(s.redirect_path, sink := {}))
    except OSError:
        return {"ok": False, "error": f"Port {s.redirect_port} on this computer is busy. Quit whatever uses it, or change "
                                      "tiktok.redirect_port and register the matching redirect URI in TikTok."}
    server.timeout = 1
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_key": app["client_key"], "scope": ",".join(s.scope_list), "response_type": "code",
        "redirect_uri": s.redirect_uri, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    cancel = threading.Event()
    th = threading.Thread(target=_finish_sign_in, args=(cfg, server, sink, state, verifier, handle, cancel),
                          name="tiktok-sign-in", daemon=True)
    with _FLOW_LOCK:
        _FLOW.clear()
        _FLOW.update(state="browser", error=None, account="", cancel=cancel, thread=th, started=time.time())
    th.start()
    return {"ok": True, "state": "browser", "url": url}


def connect_progress(cfg) -> dict:
    with _FLOW_LOCK:
        f = dict(_FLOW)
    if not f:
        try:
            connected = tokens.exists(PLATFORM, "oauth")
        except Exception:
            connected = False
        return {"state": "connected" if connected else "failed",
                "error": None if connected else "No TikTok sign-in has been started."}
    out = {"state": f.get("state"), "error": f.get("error")}
    if f.get("account"):
        out["account"] = f["account"]
    if f.get("not_granted"):
        out["note"] = ("Connected. TikTok didn't grant " + ", ".join(f["not_granted"]) +
                       " (normal for Sandbox apps); uploads to drafts still work.")
    return out


def disconnect_app(cfg, forget_app: bool = False) -> dict:
    """Revoke the sign-in at TikTok (best effort), remove it from the Keychain; optionally forget the app keys."""
    s = _settings(cfg)
    _cancel_pending()
    revoked = False
    try:
        tok = tokens.load(PLATFORM, "oauth")
        app = _app_creds()
    except tokens.TokenError:
        tok, app = None, None
    if tok and app:
        try:
            r = requests.post(REVOKE_URL, timeout=s.http_timeout_s,
                              headers={"Content-Type": "application/x-www-form-urlencoded"},
                              data={"client_key": app["client_key"], "client_secret": app["client_secret"],
                                    "token": tok.get("access_token", "")})
            revoked = r.status_code == 200
        except requests.RequestException:
            revoked = False
    removed = tokens.delete(PLATFORM, "oauth")
    forgot = tokens.delete(PLATFORM, "app") if forget_app else False
    with _FLOW_LOCK:
        _FLOW.clear()
    return {"ok": True, "signed_out": removed, "revoked_at_tiktok": revoked, "app_keys_removed": forgot}


# ---- CLI (`pantheon connect tiktok` / `pantheon disconnect tiktok`) ----------------------------------------------
def connect(cfg) -> None:
    import getpass
    form = connect_form(cfg)
    fields: dict = {}
    if not form["app_saved"]:
        print("\nPaste your TikTok app's Sandbox keys (see docs/connect/tiktok.md). Typing is hidden; they go straight "
              f"into {STORE}.\n")
        fields["client_key"] = getpass.getpass("Client key: ")
        fields["client_secret"] = getpass.getpass("Client secret: ")
    if not (getattr(getattr(cfg, "tiktok", None), "account_handle", "") or ""):
        fields["account_handle"] = input("Your TikTok username without @ (Enter to skip): ")
    res = connect_start(cfg, fields)
    fields.clear()
    if not res.get("ok"):
        raise SystemExit(res["error"])
    print(f"\nOpening TikTok in your browser. Sign in and allow access. (Redirect URI: {form['redirect_uri']})")
    if not webbrowser.open(res["url"]):
        print("Couldn't open the browser automatically; open this address yourself:\n" + res["url"])
    while True:
        p = connect_progress(cfg)
        if p["state"] != "browser":
            break
        time.sleep(1)
    if p["state"] != "connected":
        raise SystemExit(p.get("error") or "TikTok sign-in failed.")
    print(f"\nTikTok connected{(' as ' + p['account']) if p.get('account') else ''}.")
    if p.get("note"):
        print(p["note"])


def disconnect(cfg) -> None:
    import sys
    forget = False
    if sys.stdin.isatty() and _app_creds():
        forget = input("Also forget the TikTok app's Client key/secret? [y/N] ").strip().lower() == "y"
    r = disconnect_app(cfg, forget_app=forget)
    print(f"TikTok sign-in removed from {STORE}." if r["signed_out"] else "No TikTok sign-in was stored.")
    if r["app_keys_removed"]:
        print("App keys removed.")
