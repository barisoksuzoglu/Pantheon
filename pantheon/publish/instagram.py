"""ATHENA: Instagram Reels publisher.

Owned by the ATHENA session (see docs/AGENTS.md). Implements `publish.base.Publisher` for Instagram.

How a Reel gets posted (Meta "Content Publishing" API, v27.0):
  1. POST /<IG_ID>/media  media_type=REELS, caption, share_to_feed, thumb_offset  -> container id
     - upload "resumable" (default, Unified/Facebook Login): the mp4 goes from this computer to
       rupload.facebook.com; nothing is put on a public server.
     - upload "video_url" (Instagram Login only option): Meta downloads the file from
       `<instagram.public_base_url>/<path inside data_dir>`, which the guitarist must host themselves.
  2. upload the bytes (resumable only)
  3. GET /<container>?fields=status_code until FINISHED (Meta: poll about once a minute, up to 5 min)
  4. POST /<IG_ID>/media_publish creation_id=<container>  -> media id
  5. GET /<media>?fields=permalink,shortcode  -> live URL
A container can be published only once, so re-trying step 4 on the same container can never double-post.
Instagram's API has no scheduling: `schedule` raises NotSupported and MERLIN's local scheduler calls publish_now.

Credentials: one item `<tokens.SERVICE_PREFIX>.instagram / account` in the macOS Keychain / Windows Credential Manager,
written and read only via `publish.tokens`.
The token is sent only in an Authorization header (never in a URL), and no exception text from `requests`
(which can contain URLs) is ever surfaced: errors are rebuilt from Meta's error code + a redacted message.
"""
from __future__ import annotations

import getpass
import json
import logging
import re
import struct
import sys
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import tokens
from .base import AuthStatus, NotSupported, Publisher, PublishRequest, PublishResult, register

PLATFORM = "instagram"
_WIN = sys.platform == "win32"
_LINUX = sys.platform.startswith("linux")
# where tokens.py keeps secrets (with its article: used as "saved to {STORE}")
STORE = "Windows Credential Manager" if _WIN else ("your keyring" if _LINUX else "the macOS Keychain")
COMPUTER = "this PC" if _WIN else ("this computer" if _LINUX else "this Mac")
INSTALL_CLOUDFLARED = ("winget install --id Cloudflare.cloudflared" if _WIN else
                       "install cloudflared from your distribution or developers.cloudflare.com" if _LINUX else
                       "brew install cloudflared")
_STORE_FIX = ("Restart the PC and try again." if _WIN else
              "Unlock your keyring (log out and back in) and try again." if _LINUX else
              "Unlock the Keychain (or restart the Mac) and try again.")
TOKEN_KEY = "account"

# ---- Instagram's documented limits (IG User Media reference, Reels specs) -------------------------------------
CAPTION_MAX = 2200
HASHTAGS_MAX = 30
MENTIONS_MAX = 20
MIN_S, MAX_S = 3.0, 15 * 60.0
MAX_BYTES = 300 * 1024 * 1024
MAX_WIDTH = 1920
FPS_MIN, FPS_MAX = 23.0, 60.0
MAX_VIDEO_BPS = 25_000_000
VIDEO_CODECS = {"h264", "hevc"}
AUDIO_SR_MAX = 48_000

RATE_LIMIT_CODES = {4, 17, 32, 613, 80001, 80002}
AUTH_CODES = {102, 190, 463, 467}
PUBLISH_LIMIT_SUBCODE = 2207042

DEFAULTS = {
    "login": "unified",          # unified | facebook | instagram  (which Meta login made the token)
    "api_version": "v27.0",
    "upload": "auto",            # auto | resumable | video_url
    "public_base_url": "",       # only for upload=video_url: public https address of data_dir (you host it)
    "poll_interval_s": 20,
    "max_wait_s": 300,           # then return "processing"; status() finishes the job later
    "refresh_days_before_expiry": 15,
    "check_quota": True,
    "http_timeout_s": 30,
    "upload_timeout_s": 600,
    # Only for upload=video_url (Instagram Login): how Instagram gets a public link to the file.
    "public_host": "auto",       # auto: public_base_url if set, else tunnel | tunnel | base_url
    "cloudflared_path": "",      # empty = find `cloudflared` on PATH / Homebrew
    "send_cover_image": True,    # send cover.jpg as cover_url (only possible with a public link)
    "fetch_wait_s": 900,         # keep the temporary link open at most this long while Instagram downloads
    "account_handle": "",        # Instagram account to post as; empty = merlin.handle
}


def _want_handle(cfg, settings: dict) -> str:
    h = str(settings.get("account_handle") or "").strip().lstrip("@")
    return h or str(getattr(getattr(cfg, "merlin", None), "handle", "") or "").strip().lstrip("@")


def _settings(cfg) -> dict:
    """InstagramConfig from config.py if the HUB has added it, else these defaults."""
    s = dict(DEFAULTS)
    ic = getattr(cfg, "instagram", None) if cfg is not None else None
    if ic is not None:
        for k in DEFAULTS:
            if hasattr(ic, k):
                s[k] = getattr(ic, k)
    if s["login"] not in ("unified", "facebook", "instagram"):
        s["login"] = "unified"
    if s["upload"] == "auto":
        s["upload"] = "video_url" if s["login"] == "instagram" else "resumable"
    if s["public_host"] not in ("tunnel", "base_url"):
        s["public_host"] = "base_url" if str(s["public_base_url"]).strip() else "tunnel"
    return s


# ---- temporary public links (Instagram Login can only take a video by URL) ---------------------------------------
class HostError(Exception):
    """The temporary public link could not be made. Nothing was sent to Instagram; message is safe to show."""


def _find_cloudflared(path: str = "") -> str | None:
    import shutil
    extra = ([r"C:\Program Files (x86)\cloudflared\cloudflared.exe", r"C:\Program Files\cloudflared\cloudflared.exe"]
             if _WIN else ["/usr/local/bin/cloudflared", "/usr/bin/cloudflared"] if _LINUX
             else ["/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared"])
    for cand in ([path] if path else []) + ["cloudflared"] + extra:
        found = shutil.which(cand) if cand else None
        if found:
            return found
    return None


class _FileServer:
    """Serves exactly the given files, read-only, on 127.0.0.1 under an unguessable random path."""

    def __init__(self, files: dict[str, Path]):
        import secrets
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.prefix = secrets.token_urlsafe(24)
        self.routes = {f"/{self.prefix}/{name}": Path(p) for name, p in files.items()}
        self.served: dict[str, int] = {k: 0 for k in self.routes}
        routes, served = self.routes, self.served

        class H(BaseHTTPRequestHandler):
            server_version = "pantheon"
            sys_version = ""

            def log_message(self, *a):   # never print request paths (they are the secret part of the link)
                pass

            def _send(self, body: bool):
                p = routes.get(self.path.split("?")[0])
                if p is None or not p.is_file():
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                size = p.stat().st_size
                start, end = 0, size - 1
                rng = self.headers.get("Range", "")
                m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
                if m and (m.group(1) or m.group(2)):
                    if m.group(1):
                        start = int(m.group(1))
                        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                    else:
                        start = max(0, size - int(m.group(2)))
                    if start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                ctype = "image/jpeg" if p.suffix.lower() in (".jpg", ".jpeg") else (
                    "video/quicktime" if p.suffix.lower() == ".mov" else "video/mp4")
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if not body:
                    return
                left = end - start + 1
                try:
                    with open(p, "rb") as fh:
                        fh.seek(start)
                        while left > 0:
                            chunk = fh.read(min(1 << 20, left))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            left -= len(chunk)
                            served[self.path.split("?")[0]] += len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                self._send(True)

            def do_HEAD(self):
                self._send(False)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


_TRYCF = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class PublicLinks:
    """Context manager: public https links to a few local files for as long as Instagram needs them.

    tunnel   : a Cloudflare "quick tunnel" (`cloudflared tunnel --url`, no account) to a tiny local server that
               serves only these files under a random path; both are shut down on exit.
    base_url : the guitarist hosts data_dir themselves at instagram.public_base_url.
    The links are never logged or stored in results (only the host kind is).
    """

    def __init__(self, settings: dict, data_dir: Path, files: dict[str, Path]):
        self.s, self.data_dir, self.files = settings, Path(data_dir), {k: Path(v) for k, v in files.items() if v}
        self.urls: dict[str, str] = {}
        self._server: _FileServer | None = None
        self._proc = None

    @property
    def kind(self) -> str:
        return self.s["public_host"]

    def __enter__(self) -> "PublicLinks":
        if self.kind == "base_url":
            base = str(self.s["public_base_url"]).rstrip("/")
            if not base.startswith("https://"):
                raise HostError("instagram.public_base_url must be an https address")
            for k, p in self.files.items():
                try:
                    rel = p.resolve().relative_to(self.data_dir.resolve()).as_posix()
                except ValueError:
                    raise HostError(f"{p.name} is not inside the data folder, so it has no public address") from None
                self.urls[k] = f"{base}/{rel}"
            return self
        try:
            self._open_tunnel()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _open_tunnel(self) -> None:
        import subprocess
        import threading

        exe = _find_cloudflared(self.s.get("cloudflared_path", ""))
        if not exe:
            raise HostError("cloudflared is not installed (needed for Instagram's temporary video link): "
                            + INSTALL_CLOUDFLARED)
        self._names = {k: f"{k}{p.suffix.lower()}" for k, p in self.files.items()}
        self._server = _FileServer({self._names[k]: p for k, p in self.files.items()})
        cmd = [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self._server.port}"]
        self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                      bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        found: list[str] = []

        def reader():
            for line in self._proc.stdout:          # read (and drop) cloudflared's log so it never blocks
                if not found:
                    m = _TRYCF.search(line)
                    if m:
                        found.append(m.group(0))

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.monotonic() + 45
        while not found and time.monotonic() < deadline and self._proc.poll() is None:
            time.sleep(0.25)
        if not found:
            raise HostError("cloudflared did not open a temporary link (no internet, or a ~/.cloudflared "
                            "config file blocks quick tunnels)")
        base = found[0]
        self.urls = {k: f"{base}/{self._server.prefix}/{name}" for k, name in self._names.items()}
        self._wait_reachable(next(iter(self.urls.values())))

    def _wait_reachable(self, url: str) -> None:
        """A new quick tunnel takes a few seconds to resolve worldwide; check it from the outside first."""
        import requests
        ulog = logging.getLogger("urllib3")
        old = ulog.level
        ulog.setLevel(max(old, logging.WARNING))
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                try:
                    if requests.head(url, timeout=10).status_code == 200:
                        return
                except requests.RequestException:
                    pass
                time.sleep(2)
        finally:
            ulog.setLevel(old)
        raise HostError("the temporary Cloudflare link did not become reachable in time")

    def fully_served(self, key: str) -> bool:
        if not self._server:
            return False
        route = f"/{self._server.prefix}/{self._names[key]}"
        return self._server.served.get(route, 0) >= self.files[key].stat().st_size

    def __exit__(self, *exc) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=10)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._server is not None:
            self._server.close()
            self._server = None


def _host(login: str) -> str:
    return "https://graph.instagram.com" if login == "instagram" else "https://graph.facebook.com"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


# ---- safe errors -------------------------------------------------------------------------------------------------
_LONG_TOKENISH = re.compile(r"[A-Za-z0-9_\-|.%]{32,}")
_KV_SECRET = re.compile(r"(access_token|client_secret|code|token|authorization)\s*[=:]\s*\S+", re.I)


def _redact(s: str, limit: int = 300) -> str:
    s = _KV_SECRET.sub(r"\1=[redacted]", s or "")
    s = _LONG_TOKENISH.sub("[redacted]", s)
    return s.strip()[:limit]


class ApiError(Exception):
    """A classified, secret-free API failure."""

    def __init__(self, message: str, *, code: int | None = None, subcode: int | None = None,
                 http_status: int | None = None, transient: bool = False, network: bool = False,
                 retry_after_s: int | None = None):
        super().__init__(message)
        self.message = message
        self.code, self.subcode, self.http_status = code, subcode, http_status
        self.transient, self.network, self.retry_after_s = transient, network, retry_after_s

    @property
    def is_auth(self) -> bool:
        return self.code in AUTH_CODES

    @property
    def is_rate_limit(self) -> bool:
        return self.code in RATE_LIMIT_CODES or self.subcode == PUBLISH_LIMIT_SUBCODE

    @property
    def is_missing_object(self) -> bool:
        return self.code == 100 and self.subcode == 33

    @property
    def retryable(self) -> bool:
        return self.is_rate_limit or self.transient or self.network or (self.http_status or 0) >= 500

    def human(self) -> str:
        if self.is_auth:
            return "Instagram sign-in expired or was revoked: run `pantheon connect instagram` again."
        if self.subcode == PUBLISH_LIMIT_SUBCODE:
            return "Instagram's limit of API posts per 24 hours is reached; Pantheon will try again later."
        if self.is_rate_limit:
            return "Instagram is rate-limiting requests right now; Pantheon will try again later."
        if self.code == 10 or (self.code and 200 <= self.code < 300):
            return ("The Meta app is missing a permission (content publishing or insights): check the app's "
                    "login configuration, then run `pantheon connect instagram` again. Meta said: " + self.message)
        return self.message


def _retry_after(resp) -> int | None:
    ra = resp.headers.get("Retry-After")
    if ra and ra.isdigit():
        return int(ra)
    for h in ("x-business-use-case-usage", "x-app-usage", "x-ad-account-usage"):
        raw = resp.headers.get(h)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        mins = []
        for v in (data.values() if isinstance(data, dict) else []):
            for item in (v if isinstance(v, list) else [v]):
                if isinstance(item, dict) and item.get("estimated_time_to_regain_access"):
                    mins.append(int(item["estimated_time_to_regain_access"]))
        if mins:
            return max(mins) * 60
    return None


# ---- HTTP --------------------------------------------------------------------------------------------------------
@dataclass
class _Session:
    login: str
    version: str
    token: str
    timeout: int
    token_as_param = False   # class-wide: set if graph.instagram.com wants access_token as a parameter

    @property
    def base(self) -> str:
        return f"{_host(self.login)}/{self.version}"

    def call(self, method: str, path: str, *, params: dict | None = None, data: dict | None = None,
             url: str | None = None, headers: dict | None = None, body=None, timeout: int | None = None,
             auth_scheme: str = "Bearer") -> dict:
        import requests  # imported lazily so `pantheon accounts` stays fast when Instagram isn't used

        h = {} if (self.login == "instagram" and _Session.token_as_param and url is None) else \
            {"Authorization": f"{auth_scheme} {self.token}"}
        if not h:   # graph.instagram.com refused the header earlier: send it the documented way (not logged)
            if method == "GET":
                params = dict(params or {}, access_token=self.token)
            else:
                data = dict(data or {}, access_token=self.token)
        h.update(headers or {})
        target = url or f"{self.base}/{path.lstrip('/')}"
        # urllib3 logs request lines at DEBUG; make sure nothing about this call is logged.
        ulog = logging.getLogger("urllib3")
        old = ulog.level
        ulog.setLevel(max(old, logging.WARNING))
        try:
            resp = requests.request(method, target, params=params, data=body if body is not None else data,
                                    headers=h, timeout=timeout or self.timeout)
        except requests.Timeout:
            raise ApiError("Instagram did not answer in time (network timeout).", network=True) from None
        except requests.RequestException as e:
            raise ApiError(f"Could not reach Instagram ({type(e).__name__}).", network=True) from None
        finally:
            ulog.setLevel(old)
        try:
            j = resp.json()
        except ValueError:
            j = None
        if resp.status_code >= 400 or (isinstance(j, dict) and "error" in j):
            err = (j or {}).get("error") if isinstance(j, dict) else None
            if isinstance(err, dict):
                msg = err.get("error_user_msg") or err.get("message") or "unknown error"
                low = str(err.get("message") or "").lower()
                if (self.login == "instagram" and "Authorization" in h and url is None and not _Session.token_as_param
                        and (err.get("code") == 2500 or "cannot parse access token" in low
                             or "active access token must be used" in low)):
                    _Session.token_as_param = True
                    return self.call(method, path, params=params, data=data, url=url, headers=headers, body=body,
                                     timeout=timeout, auth_scheme=auth_scheme)
                raise ApiError(_redact(str(msg)), code=err.get("code"), subcode=err.get("error_subcode"),
                               http_status=resp.status_code, transient=bool(err.get("is_transient")),
                               retry_after_s=_retry_after(resp))
            raise ApiError(f"Instagram returned HTTP {resp.status_code}.", http_status=resp.status_code,
                           retry_after_s=_retry_after(resp))
        if j is None:
            raise ApiError(f"Instagram returned an unreadable answer (HTTP {resp.status_code}).",
                           http_status=resp.status_code, transient=True)
        return j


# ---- account / token -----------------------------------------------------------------------------------------------
def _load_account() -> dict | None:
    try:
        return tokens.load(PLATFORM, TOKEN_KEY)
    except tokens.TokenError:
        return None


def _list_accounts(login: str, version: str, token: str, timeout: int) -> list[dict]:
    """Every Instagram account the token can post to: [{ig_user_id, username, account_type?}]. Raises ApiError."""
    s = _Session(login, version, token, timeout)
    if login == "instagram":
        me = s.call("GET", "me", params={"fields": "user_id,username,account_type"})
        return [{"ig_user_id": str(me.get("user_id") or me.get("id")), "username": me.get("username", ""),
                 "account_type": me.get("account_type", "")}]
    accounts: list[dict] = []
    try:   # Unified Login (business integration system user token)
        r = s.call("GET", "me/assigned_instagram_accounts", params={"fields": "id,username"})
        accounts = [{"ig_user_id": str(a["id"]), "username": a.get("username", "")} for a in r.get("data", [])]
    except ApiError as e:
        if e.code != 100:   # 100 = this kind of token has no such edge (e.g. Facebook Login): try the next one
            raise
    if not accounts:   # classic Facebook Login: IG account linked to a Page
        try:
            r = s.call("GET", "me/accounts", params={"fields": "instagram_business_account{id,username}"})
        except ApiError as e:
            if e.code != 100:
                raise
            r = {}
        for page in r.get("data", []):
            iba = page.get("instagram_business_account")
            if iba:
                accounts.append({"ig_user_id": str(iba["id"]), "username": iba.get("username", "")})
    return accounts


def _discover(login: str, version: str, token: str, timeout: int, want_handle: str = "") -> dict:
    """The account to post as: want_handle if the token reaches it, else the first one. Raises ApiError/ValueError."""
    accounts = _list_accounts(login, version, token, timeout)
    if not accounts:
        raise ValueError("this token has no Instagram professional account assigned to it")
    if want_handle:
        for a in accounts:
            if a["username"].lower() == want_handle.lower():
                return a
    return accounts[0]


class _Acct:
    def __init__(self, data: dict, settings: dict):
        self.data, self.s = data, settings

    @property
    def login(self) -> str:
        return self.data.get("login") or self.s["login"]

    @property
    def ig(self) -> str:
        return self.data["ig_user_id"]

    def session(self) -> _Session:
        return _Session(self.login, self.s["api_version"], self.data["access_token"], int(self.s["http_timeout_s"]))


def _maybe_refresh(data: dict, settings: dict) -> dict:
    """Instagram Login tokens live 60 days and can be refreshed once they are >= 24 h old. Other login types use
    tokens whose lifetime is set in the Meta app's login configuration; nothing to refresh here."""
    login = data.get("login") or settings["login"]
    if login != "instagram":
        return data
    exp = _parse_iso(data.get("expires_at"))
    got = _parse_iso(data.get("refreshed_at") or data.get("saved_at"))
    if not exp or not got:
        return data
    now = _now()
    if exp - now > timedelta(days=float(settings["refresh_days_before_expiry"])) or now - got < timedelta(hours=24):
        return data
    if exp <= now:
        return data   # expired: only a new `pantheon connect instagram` helps
    s = _Session("instagram", settings["api_version"], data["access_token"], int(settings["http_timeout_s"]))
    try:
        r = s.call("GET", "", url="https://graph.instagram.com/refresh_access_token",
                   params={"grant_type": "ig_refresh_token"})
    except ApiError:
        return data   # keep the old one; auth_status reports the expiry date
    if not r.get("access_token"):
        return data
    new = dict(data)
    new["access_token"] = r["access_token"]
    new["refreshed_at"] = _iso(now)
    new["expires_at"] = _iso(now + timedelta(seconds=int(r.get("expires_in") or 60 * 86400)))
    new["expires_estimated"] = False
    tokens.save(PLATFORM, TOKEN_KEY, new)
    return new


# ---- media checks ----------------------------------------------------------------------------------------------------
def _top_atoms(path: Path, limit: int = 64) -> list[str]:
    out = []
    with open(path, "rb") as f:
        for _ in range(limit):
            h = f.read(8)
            if len(h) < 8:
                break
            size, typ = struct.unpack(">I4s", h)
            out.append(typ.decode("latin-1"))
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
                f.seek(size - 16, 1)
            elif size == 0:
                break
            else:
                f.seek(size - 8, 1)
    return out


def _probe(path: Path) -> dict:
    from .. import media
    p = media.probe(path)
    info = media.video_info(p)
    v = next((s for s in p["streams"] if s.get("codec_type") == "video"), {})
    info["field_order"] = v.get("field_order")
    info["format_name"] = p["format"].get("format_name", "")
    info["bit_rate"] = int(p["format"].get("bit_rate") or 0)
    info["video_bit_rate"] = int(v.get("bit_rate") or 0)
    return info


def _hashtags(caption: str) -> list[str]:
    return re.findall(r"(?<![\w&])#\w+", caption)


def _mentions(caption: str) -> list[str]:
    return re.findall(r"(?<![\w])@[\w.]+", caption)


def _post_fields(req: PublishRequest) -> dict:
    cfg = dict(req.package.get("config") or {})
    cfg.update(req.entry.get("config") or {})     # the guitarist's edits on the calendar entry win
    caption = cfg.get("caption")
    if caption is None:
        caption = (req.entry.get("copy") or req.package.get("copy") or {}).get("caption", "")
    thumb = cfg.get("thumb_offset_ms", req.package.get("cover_timestamp_ms"))
    return {"caption": caption or "", "share_to_feed": cfg.get("share_to_feed", True),
            "thumb_offset_ms": int(thumb) if thumb is not None else None,
            "collaborators": cfg.get("collaborators") or [], "audio_name": cfg.get("audio_name") or ""}


# ---- publisher ----------------------------------------------------------------------------------------------------------
@register
class InstagramPublisher(Publisher):
    platform = PLATFORM

    def __init__(self, cfg):
        super().__init__(cfg)
        self.s = _settings(cfg)

    # -- auth ---------------------------------------------------------------------------------------------------------
    def _account(self, refresh: bool = True) -> _Acct | None:
        data = _load_account()
        if not data or not data.get("access_token") or not data.get("ig_user_id"):
            return None
        if refresh:
            data = _maybe_refresh(data, self.s)
        return _Acct(data, self.s)

    def auth_status(self) -> AuthStatus:
        """Keychain read only (plus, at most every few weeks, one token refresh for Instagram Login)."""
        acct = self._account(refresh=True)
        if acct is None:
            return AuthStatus(ok=False, detail="run `pantheon connect instagram`")
        d = acct.data
        exp = _parse_iso(d.get("expires_at"))
        handle = "@" + d.get("username", "") if d.get("username") else "Instagram account"
        if exp and exp <= _now():
            return AuthStatus(ok=False, account=handle, expires_at=_iso(exp),
                              detail="sign-in expired: run `pantheon connect instagram`")
        notes = []
        want = _want_handle(self.cfg, self.s)
        if want and d.get("username") and d["username"].lower() != want.lower():
            notes.append(f"connected account is not @{want}")
        if exp:
            notes.append(f"sign-in valid until {exp.date().isoformat()}" + (" (estimate)" if d.get("expires_estimated") else ""))
        up = self._upload_problems()
        if up:
            notes.append(up[0])
        return AuthStatus(ok=True, account=handle, detail="; ".join(notes), can_publish_publicly=True,
                          native_scheduling=False, expires_at=_iso(exp))

    # -- validation ------------------------------------------------------------------------------------------------------
    def _media_problems(self, video: Path, thumb_ms: int | None) -> tuple[list[str], dict]:
        problems: list[str] = []
        if not video or not Path(video).is_file():
            return [f"video file not found: {video}"], {}
        try:
            info = _probe(Path(video))
        except Exception as e:  # ffprobe missing or unreadable file; message has no secrets
            return [f"could not read the video ({type(e).__name__}): {str(e)[:200]}"], {}
        fmt = info["format_name"]
        if "mp4" not in fmt and "mov" not in fmt:
            problems.append(f"container must be MP4 or MOV (is {fmt})")
        if info["video_codec"] not in VIDEO_CODECS:
            problems.append(f"video codec must be H.264 or HEVC (is {info['video_codec']})")
        if info["pix_fmt"] and not info["pix_fmt"].startswith(("yuv420p", "yuvj420p", "nv12")):
            problems.append(f"video must be 4:2:0 chroma (is {info['pix_fmt']})")
        if info.get("field_order") not in (None, "", "progressive", "unknown"):
            problems.append(f"video must be progressive scan (is {info['field_order']})")
        if not (MIN_S <= info["duration_s"] <= MAX_S):
            problems.append(f"duration {info['duration_s']:.1f} s is outside Instagram's 3 s – 15 min")
        if not (FPS_MIN <= info["fps"] <= FPS_MAX + 0.01):
            problems.append(f"frame rate {info['fps']} is outside Instagram's 23–60 fps")
        if info["width"] > MAX_WIDTH:
            problems.append(f"width {info['width']} px is over Instagram's {MAX_WIDTH} px")
        if info["size_bytes"] > MAX_BYTES:
            problems.append(f"file is {info['size_bytes'] / 1e6:.0f} MB; Instagram's limit is 300 MB")
        vbps = info["video_bit_rate"] or info["bit_rate"]
        if vbps > MAX_VIDEO_BPS:
            problems.append(f"bitrate {vbps / 1e6:.1f} Mbps is over Instagram's 25 Mbps")
        if info["has_audio"]:
            if info["audio_codec"] != "aac":
                problems.append(f"audio must be AAC (is {info['audio_codec']})")
            if (info["audio_sr"] or 0) > AUDIO_SR_MAX:
                problems.append(f"audio sample rate {info['audio_sr']} Hz is over 48 kHz")
            if (info["audio_channels"] or 0) > 2:
                problems.append(f"audio must be mono or stereo (has {info['audio_channels']} channels)")
        try:
            atoms = _top_atoms(Path(video))
            if "moov" in atoms and "mdat" in atoms and atoms.index("moov") > atoms.index("mdat"):
                problems.append("the mp4 index (moov) must be at the start of the file (ffmpeg -movflags +faststart)")
        except OSError:
            pass
        if thumb_ms is not None and not (0 <= thumb_ms <= info["duration_s"] * 1000):
            problems.append(f"cover frame at {thumb_ms} ms is outside the video")
        return problems, info

    def _content_problems(self, f: dict) -> list[str]:
        problems = []
        cap = f["caption"]
        if len(cap) > CAPTION_MAX:
            problems.append(f"caption is {len(cap)} characters; Instagram allows {CAPTION_MAX}")
        if len(_hashtags(cap)) > HASHTAGS_MAX:
            problems.append(f"caption has {len(_hashtags(cap))} hashtags; Instagram allows {HASHTAGS_MAX}")
        if len(_mentions(cap)) > MENTIONS_MAX:
            problems.append(f"caption has {len(_mentions(cap))} @mentions; Instagram allows {MENTIONS_MAX}")
        if not isinstance(f["share_to_feed"], bool):
            problems.append("share_to_feed must be true or false")
        if len(f["collaborators"]) > 3:
            problems.append("Instagram allows at most 3 collaborators")
        return problems

    def _upload_problems(self) -> list[str]:
        if self.s["upload"] != "video_url":
            return []
        if self.s["public_host"] == "base_url":
            if not str(self.s["public_base_url"]).startswith("https://"):
                return ["instagram.public_base_url must be a public https address that serves the data folder"]
            return []
        if not _find_cloudflared(self.s["cloudflared_path"]):
            return ["cloudflared is not installed (Instagram Login needs a temporary public link to the video): "
                    + (INSTALL_CLOUDFLARED if _LINUX else f"run `{INSTALL_CLOUDFLARED}` once")]
        return []

    def _cover_for(self, req: PublishRequest) -> Path | None:
        """cover.jpg as cover_url: only with a public link (Instagram Login route), JPEG, <= 8 MB."""
        if self.s["upload"] != "video_url" or not self.s["send_cover_image"] or not req.cover:
            return None
        p = Path(req.cover)
        try:
            if p.is_file() and p.stat().st_size <= 8 * 1024 * 1024 and p.open("rb").read(2) == b"\xff\xd8":
                return p
        except OSError:
            pass
        return None

    def validate(self, req: PublishRequest) -> list[str]:
        f = _post_fields(req)
        problems = self._content_problems(f)
        problems += self._media_problems(req.video, f["thumb_offset_ms"])[0]
        problems += self._upload_problems()
        if not req.dry_run:
            st = self.auth_status()
            if not st.ok:
                problems.append(f"Instagram is not connected: {st.detail}")
        return problems

    # -- publishing ------------------------------------------------------------------------------------------------------
    def _container_params(self, f: dict, cover: Path | None = None) -> dict:
        p = {"media_type": "REELS", "caption": f["caption"],
             "share_to_feed": "true" if f["share_to_feed"] else "false"}
        if f["thumb_offset_ms"] is not None and cover is None:   # cover_url wins over thumb_offset anyway
            p["thumb_offset"] = str(int(f["thumb_offset_ms"]))
        if f["collaborators"]:
            p["collaborators"] = json.dumps(list(f["collaborators"]))
        if f["audio_name"]:
            p["audio_name"] = f["audio_name"]
        return p

    def publish_now(self, req: PublishRequest) -> PublishResult:
        f = _post_fields(req)
        if req.dry_run:
            return self._dry_run(req, f)
        problems = self.validate(req)
        if problems:
            return PublishResult("failed", error="; ".join(problems)[:500], retryable=False,
                                 detail={"problems": problems})
        acct = self._account()
        if acct is None:
            return PublishResult("failed", error="Instagram is not connected: run `pantheon connect instagram`.")
        s = acct.session()
        detail: dict = {"account": acct.data.get("username", ""), "upload": self.s["upload"]}
        prev = ((req.entry.get("last_result") or {}).get("detail") or {})

        try:
            # 0. never post twice: a container from an earlier attempt that is still usable is reused.
            cid = None
            if prev.get("container_id"):
                st = self._container_status(s, prev["container_id"])
                if st == "PUBLISHED":
                    return self._resolve_published(acct, s, prev["container_id"], prev, f["caption"])
                # with a temporary link, an unfinished old upload may have lost its link: start a new one
                if st == "FINISHED" or (st == "IN_PROGRESS" and self.s["upload"] == "resumable"):
                    cid = prev["container_id"]
                    detail.update({k: prev[k] for k in ("container_id", "container_created_at") if k in prev})
            # 1. quota
            if cid is None and self.s["check_quota"]:
                q = self._quota(acct, s)
                if q:
                    detail["quota"] = q
                    if q.get("usage") is not None and q.get("total") and q["usage"] >= q["total"]:
                        return PublishResult("failed", retryable=True, retry_after_s=3600, detail=detail,
                                             error=f"Instagram's limit of {q['total']} API posts per 24 h is reached.")
            # 2. container + 3. upload (resumable) or let Instagram fetch it from a temporary link (video_url)
            state = None
            if cid is None and self.s["upload"] == "resumable":
                params = self._container_params(f)
                r = s.call("POST", f"{acct.ig}/media", params={"upload_type": "resumable"}, data=params)
                cid = str(r["id"])
                detail.update(container_id=cid, container_created_at=_iso(_now()),
                              cover=f"frame at {(f['thumb_offset_ms'] or 0) / 1000:.1f} s")
                self._upload(s, cid, r.get("uri"), Path(req.video))
                detail["uploaded"] = True
            elif cid is None:
                cover = self._cover_for(req)
                files = {"video": Path(req.video), **({"cover": cover} if cover else {})}
                with PublicLinks(self.s, self.cfg.data_dir, files) as links:
                    params = self._container_params(f, cover)
                    params["video_url"] = links.urls["video"]
                    if cover:
                        params["cover_url"] = links.urls["cover"]
                    detail.update(public_host=links.kind, cover="cover.jpg" if cover else "frame")
                    r = s.call("POST", f"{acct.ig}/media", data=params)
                    cid = str(r["id"])
                    detail.update(container_id=cid, container_created_at=_iso(_now()))
                    try:   # keep the link open while Instagram downloads and processes the file
                        state = self._wait(s, cid, float(self.s["fetch_wait_s"]))
                    except ApiError:
                        state = None
                    detail["fetched"] = links.fully_served("video") if links.kind == "tunnel" else None
        except HostError as e:
            return PublishResult("failed", error=str(e)[:300], retryable="install" not in str(e), detail=detail,
                                 retry_after_s=300 if "install" not in str(e) else None)
        except ApiError as e:
            return self._fail(e, detail, posted_possible=False)

        # 4. wait for Instagram to process the video
        try:
            if state is None or state == "IN_PROGRESS":
                state = self._wait(s, cid)
        except ApiError as e:
            if e.retryable:
                detail["note"] = "status check failed; will re-check"
                return PublishResult("processing", detail=detail)
            return self._fail(e, detail, posted_possible=False)
        if state in ("ERROR", "EXPIRED"):
            return self._container_failed(s, cid, state, detail)
        if state == "PUBLISHED":
            return self._resolve_published(acct, s, cid, detail, f["caption"])
        if state != "FINISHED":
            detail["container_state"] = state
            return PublishResult("processing", detail=detail)

        # 5. publish (+ 6. permalink)
        return self._publish_container(acct, s, cid, detail, f["caption"])

    def _dry_run(self, req: PublishRequest, f: dict) -> PublishResult:
        problems = self._content_problems(f)
        mp, info = self._media_problems(req.video, f["thumb_offset_ms"])
        problems += mp + self._upload_problems()
        st = self.auth_status()
        plan = ["GET content_publishing_limit"] if self.s["check_quota"] else []
        cover = self._cover_for(req)
        if self.s["upload"] == "video_url":
            plan.append(f"open a temporary Cloudflare link from {COMPUTER} (only this video" + (" + cover" if cover else "")
                        + ", random address)" if self.s["public_host"] == "tunnel" else "use links under instagram.public_base_url")
            plan.append("POST /<ig>/media (media_type=REELS, video_url" + (", cover_url)" if cover else ", thumb_offset)"))
            plan.append(f"keep the link open while Instagram downloads it (max {self.s['fetch_wait_s']} s), then close it")
        else:
            plan.append("POST /<ig>/media (media_type=REELS, upload_type=resumable)")
        if self.s["upload"] == "resumable":
            plan.append(f"POST rupload.facebook.com/ig-api-upload/{self.s['api_version']}/<container> "
                        f"({info.get('size_bytes', 0) / 1e6:.1f} MB from {COMPUTER})")
        plan += [f"poll container status every {self.s['poll_interval_s']} s (max {self.s['max_wait_s']} s)",
                 "POST /<ig>/media_publish", "GET permalink"]
        would_send = self._container_params(f, cover)
        if self.s["upload"] == "video_url":
            would_send["video_url"] = "<temporary https link>"
            if cover:
                would_send["cover_url"] = "<temporary https link to cover.jpg>"
        detail = {"would_send": would_send, "plan": plan, "auth_ok": st.ok, "account": st.account,
                  "auth_detail": st.detail, "problems": problems, "login": self.s["login"],
                  "upload": self.s["upload"], "visibility": "public",
                  "video": {k: info.get(k) for k in ("duration_s", "width", "height", "fps", "video_codec",
                                                     "audio_codec", "size_bytes")} if info else {},
                  "public_host": self.s["public_host"] if self.s["upload"] == "video_url" else None,
                  "cover": ("cover.jpg" if cover else f"frame at {(f['thumb_offset_ms'] or 0) / 1000:.1f} s")}
        if problems:
            return PublishResult("failed", error="; ".join(problems)[:500], retryable=False, detail=detail)
        return PublishResult("dry_run", detail=detail)

    def _upload(self, s: _Session, cid: str, uri: str | None, video: Path) -> None:
        url = uri if (uri and uri.startswith("https://rupload.facebook.com/")) else \
            f"https://rupload.facebook.com/ig-api-upload/{s.version}/{cid}"
        size = video.stat().st_size
        last: ApiError | None = None
        for attempt in range(3):
            try:
                with open(video, "rb") as fh:
                    r = s.call("POST", "", url=url, auth_scheme="OAuth",
                               headers={"offset": "0", "file_size": str(size)}, body=fh,
                               timeout=int(self.s["upload_timeout_s"]))
                if r.get("success") is False:
                    raise ApiError(_redact(str(r.get("message") or r.get("debug_info") or "upload rejected")))
                return
            except ApiError as e:
                last = e
                if not e.retryable:
                    raise
                time.sleep(5 * (attempt + 1))
        raise last  # type: ignore[misc]

    def _container_status(self, s: _Session, cid: str) -> str:
        r = s.call("GET", cid, params={"fields": "status_code,status"})
        return str(r.get("status_code") or "IN_PROGRESS")

    def _wait(self, s: _Session, cid: str, max_wait_s: float | None = None) -> str:
        deadline = time.monotonic() + float(max_wait_s if max_wait_s is not None else self.s["max_wait_s"])
        interval = max(5.0, float(self.s["poll_interval_s"]))
        state = self._container_status(s, cid)
        while state == "IN_PROGRESS" and time.monotonic() + interval <= deadline:
            time.sleep(interval)
            state = self._container_status(s, cid)
        return state

    def _container_failed(self, s: _Session, cid: str, state: str, detail: dict) -> PublishResult:
        why = ""
        try:
            why = _redact(str(s.call("GET", cid, params={"fields": "status"}).get("status") or ""), 200)
        except ApiError:
            pass
        detail.update(container_state=state)
        if state == "EXPIRED":
            return PublishResult("failed", retryable=True, detail=detail,
                                 error="Instagram's upload expired before it was published (24 h); it will be re-uploaded.")
        # With video_url the usual cause is a failed download from the temporary link: nothing was posted, retry.
        by_url = self.s["upload"] == "video_url"
        return PublishResult("failed", retryable=by_url, retry_after_s=300 if by_url else None, detail=detail,
                             error="Instagram could not process the video" + (f": {why}" if why else "."))

    def _publish_container(self, acct: _Acct, s: _Session, cid: str, detail: dict, caption: str) -> PublishResult:
        try:
            r = s.call("POST", f"{acct.ig}/media_publish", data={"creation_id": cid})
        except ApiError as e:
            if e.network or (e.http_status or 0) >= 500:
                # unknown whether Instagram published it: status() checks the container (it can't double-post)
                detail.update(publish_uncertain=True)
                return PublishResult("processing", detail=detail,
                                     error="No clear answer from Instagram while publishing; re-checking.")
            return self._fail(e, detail, posted_possible=False)
        media_id = str(r["id"])
        detail.update(media_id=media_id, published_at=_iso(_now()))
        return self._finish(s, media_id, detail)

    def _finish(self, s: _Session, media_id: str, detail: dict) -> PublishResult:
        try:
            m = s.call("GET", media_id, params={"fields": "id,permalink,shortcode,timestamp,media_type"})
        except ApiError:
            m = {}
        url = m.get("permalink") or (f"https://www.instagram.com/reel/{m['shortcode']}/" if m.get("shortcode") else None)
        detail["visibility"] = "public"
        if not url:
            detail["note"] = "published; waiting for Instagram to return the link"
            return PublishResult("processing", platform_post_id=media_id, detail=detail)
        return PublishResult("published", platform_post_id=media_id, url=url, detail=detail)

    def _resolve_published(self, acct: _Acct, s: _Session, cid: str, detail: dict, caption: str) -> PublishResult:
        """Container says PUBLISHED but we lost the media id (e.g. the publish answer never arrived)."""
        detail = dict(detail, container_id=cid)
        since = _parse_iso(detail.get("container_created_at"))
        try:
            r = s.call("GET", f"{acct.ig}/media", params={"fields": "id,caption,permalink,timestamp", "limit": "15"})
        except ApiError as e:
            if e.retryable:
                return PublishResult("processing", detail=detail)
            return self._fail(e, detail, posted_possible=True)
        for m in r.get("data", []):
            ts = _parse_iso((m.get("timestamp") or "").replace("+0000", "+00:00"))
            if (m.get("caption") or "") == caption and (since is None or ts is None or ts >= since - timedelta(minutes=5)):
                detail.update(media_id=str(m["id"]), visibility="public")
                if m.get("permalink"):
                    return PublishResult("published", platform_post_id=str(m["id"]), url=m["permalink"], detail=detail)
                return self._finish(s, str(m["id"]), detail)
        detail["note"] = "Instagram reports it as published but the post wasn't found yet; re-checking."
        return PublishResult("processing", detail=detail)

    def _fail(self, e: ApiError, detail: dict, posted_possible: bool) -> PublishResult:
        retry = e.retryable and not posted_possible
        ra = e.retry_after_s or (3600 if e.subcode == PUBLISH_LIMIT_SUBCODE else (600 if e.is_rate_limit else None))
        detail = dict(detail, meta_error_code=e.code, meta_error_subcode=e.subcode)
        return PublishResult("failed", error=e.human()[:500], retryable=retry,
                             retry_after_s=ra if retry else None, detail=detail)

    def _quota(self, acct: _Acct, s: _Session) -> dict:
        try:
            r = s.call("GET", f"{acct.ig}/content_publishing_limit", params={"fields": "quota_usage,config"})
        except ApiError:
            return {}
        d = (r.get("data") or [{}])[0]
        c = d.get("config") or {}
        return {"usage": d.get("quota_usage"), "total": c.get("quota_total"), "window_s": c.get("quota_duration")}

    # -- after publishing --------------------------------------------------------------------------------------------------
    def schedule(self, req: PublishRequest, at: datetime) -> PublishResult:
        raise NotSupported("Instagram's API has no scheduling; Pantheon's scheduler publishes at the planned time")

    def status(self, entry: dict) -> PublishResult:
        detail = dict(((entry.get("last_result") or {}).get("detail")) or {})
        acct = self._account()
        if acct is None:
            return PublishResult("failed", error="Instagram is not connected: run `pantheon connect instagram`.",
                                 detail=detail)
        s = acct.session()
        media_id = entry.get("platform_post_id") or detail.get("media_id")
        caption = (entry.get("config") or {}).get("caption") or (entry.get("copy") or {}).get("caption") or ""
        try:
            if media_id:
                try:
                    m = s.call("GET", str(media_id), params={"fields": "id,permalink,shortcode,timestamp"})
                except ApiError as e:
                    if e.is_missing_object or (e.code == 100 and (e.http_status or 0) in (400, 404)):
                        detail.update(removed=True)
                        return PublishResult("failed", platform_post_id=str(media_id), detail=detail,
                                             error="This post is no longer on Instagram (deleted or removed).")
                    raise
                url = m.get("permalink") or (f"https://www.instagram.com/reel/{m['shortcode']}/" if m.get("shortcode") else None)
                detail.update(media_id=str(media_id), visibility="public")
                if url:
                    return PublishResult("published", platform_post_id=str(media_id), url=url, detail=detail)
                return PublishResult("processing", platform_post_id=str(media_id), detail=detail)
            cid = detail.get("container_id")
            if not cid:
                return PublishResult("failed", error="Nothing to check: no Instagram upload is recorded for this post.",
                                     detail=detail)
            state = self._container_status(s, cid)
            detail["container_state"] = state
            if state == "IN_PROGRESS":
                return PublishResult("processing", detail=detail)
            if state == "FINISHED":   # processed but not yet published (or the publish call was lost): publish it
                return self._publish_container(acct, s, cid, detail, caption)
            if state == "PUBLISHED":
                return self._resolve_published(acct, s, cid, detail, caption)
            return self._container_failed(s, cid, state, detail)
        except ApiError as e:
            if e.retryable:
                return PublishResult("processing", platform_post_id=media_id, detail=detail,
                                     error="Couldn't reach Instagram to check; will try again.")
            return self._fail(e, detail, posted_possible=True)

    REEL_METRICS = ["views", "reach", "likes", "comments", "shares", "saved", "total_interactions",
                    "ig_reels_avg_watch_time", "ig_reels_video_view_total_time", "reels_skip_rate", "reposts"]

    def metrics(self, entry: dict) -> dict:
        """Lifetime Reel insights. Meta says data can lag up to 48 h. {} when unknown / not connected."""
        media_id = entry.get("platform_post_id") or (((entry.get("last_result") or {}).get("detail")) or {}).get("media_id")
        acct = self._account()
        if not media_id or acct is None:
            return {}
        s = acct.session()
        raw: dict = {}

        def fetch(names: list[str]) -> None:
            r = s.call("GET", f"{media_id}/insights", params={"metric": ",".join(names)})
            for row in r.get("data", []):
                vals = row.get("values") or [{}]
                v = row.get("total_value", {}).get("value") if row.get("total_value") else vals[0].get("value")
                if v is not None:
                    raw[row.get("name")] = v

        try:
            fetch(self.REEL_METRICS)
        except ApiError as e:
            if e.is_auth or e.is_rate_limit or e.network:
                return {}
            for name in self.REEL_METRICS:   # one unsupported metric fails the whole call: ask one by one
                try:
                    fetch([name])
                except ApiError as e2:
                    if e2.is_auth or e2.is_rate_limit or e2.network:
                        break
        if not raw:
            return {}
        out = {k: raw[k] for k in ("views", "reach", "likes", "comments", "shares", "saved", "total_interactions",
                                   "reposts") if k in raw}
        if "ig_reels_avg_watch_time" in raw:
            out["avg_watch_time_s"] = round(float(raw["ig_reels_avg_watch_time"]) / 1000.0, 2)
        if "ig_reels_video_view_total_time" in raw:
            out["watch_time_total_s"] = round(float(raw["ig_reels_video_view_total_time"]) / 1000.0, 1)
        if "reels_skip_rate" in raw:
            out["skip_rate"] = raw["reels_skip_rate"]
        out["fetched_at"] = _iso(_now())
        out["source"] = "instagram_insights"
        return out


# ---- connecting: Pantheon's welcome page (connect_form / connect_start / ...) and the CLI ------------------------------
STEPS_DOC = "docs/connect/instagram.md"
_PRO_TYPES = ("BUSINESS", "MEDIA_CREATOR", "CREATOR")


def connect_form(cfg) -> dict:
    """What the welcome page shows for Instagram. Token-paste flow: no app credentials, no browser listener."""
    s = _settings(cfg)
    where = {"unified": "Instagram → API setup with Unified login",
             "instagram": "Instagram → API setup with Instagram login",
             "facebook": "Tools → Graph API Explorer"}[s["login"]]
    return {
        "steps_doc": STEPS_DOC,
        "fields": [
            {"name": "access_token", "label": "Access token", "kind": "secret", "optional": False,
             "help": f"In your Meta app: {where} → Generate token next to your account → Copy. "
                     "Meta shows it only once."},
            {"name": "account_handle", "label": "Instagram username", "kind": "text", "optional": True,
             "help": "Without @. Only needed if your app has more than one Instagram account."},
        ],
        "app_saved": False,   # Instagram needs no app id/secret in Pantheon: the token alone is enough
        "links": [
            {"label": "Meta for Developers: My Apps", "url": "https://developers.facebook.com/apps/"},
            {"label": "Create a business portfolio", "url": "https://business.facebook.com/overview"},
            {"label": "Accept the tester invite (Instagram website)",
             "url": "https://www.instagram.com/accounts/manage_access/"},
        ],
    }


def _connect_error(e: ApiError) -> str:
    if e.is_auth or e.code in (100, 2500) and "token" in e.message.lower():
        return ("Meta didn't accept this token. Click Generate token again and use Copy (don't select it by hand): "
                "Meta shows each token only once.")
    if e.code == 10 or (e.code and 200 <= e.code < 300):
        return ("The token works but is missing a permission. In your app's login configuration, add content "
                "publishing and insights (instagram_content_publish, instagram_manage_insights), then generate a "
                "new token.")
    if e.network:
        return "Couldn't reach Meta. Check your internet connection and try again."
    if e.is_rate_limit:
        return "Meta is busy right now. Wait a few minutes and try again."
    return f"Meta said: {e.message[:200]} Generate a new token and try again."


def connect_start(cfg, fields: dict) -> dict:
    """Check a pasted token with Meta and store it (Keychain / Credential Manager). Never logged or put in errors."""
    s = _settings(cfg)
    tok = str((fields or {}).get("access_token") or "").strip()
    want = str((fields or {}).get("account_handle") or "").strip().lstrip("@") or _want_handle(cfg, s)
    asked = bool(str((fields or {}).get("account_handle") or "").strip())
    if not tok:
        return {"ok": False, "error": "Paste the access token from Meta's Generate token button."}
    if len(tok) < 40 or any(c.isspace() for c in tok):
        return {"ok": False, "error": "That doesn't look like a whole Meta token (too short, or it has spaces). "
                                      "Use Meta's Copy button and paste again."}
    try:
        accounts = _list_accounts(s["login"], s["api_version"], tok, int(s["http_timeout_s"]))
    except ApiError as e:
        return {"ok": False, "error": _connect_error(e)}
    if not accounts:
        return {"ok": False, "error": "The token works, but no Instagram account is added to your Meta app yet. "
                                      "Add your account as an Instagram Tester, accept the invite on instagram.com, "
                                      "then generate a new token."}
    acc = next((a for a in accounts if want and a["username"].lower() == want.lower()), None)
    if acc is None and asked:
        names = ", ".join("@" + a["username"] for a in accounts if a.get("username"))
        return {"ok": False, "error": f"This token can't post as @{want}; it reaches {names}. Leave the username "
                                      "empty to use that account, or add the other account to your app."}
    acc = acc or accounts[0]
    if s["login"] == "instagram" and acc.get("account_type") and acc["account_type"].upper() not in _PRO_TYPES:
        return {"ok": False, "error": f"@{acc['username']} is a personal account. In the Instagram app: Settings → "
                                      "Account type and tools → Switch to professional account → Creator. "
                                      "Then generate a new token."}
    now = _now()
    data = {"login": s["login"], "access_token": tok, **acc, "saved_at": _iso(now)}
    if s["login"] == "instagram":   # dashboard tokens are long-lived (60 days); refreshed automatically later
        data.update(expires_at=_iso(now + timedelta(days=59)), expires_estimated=True)
    try:
        tokens.save(PLATFORM, TOKEN_KEY, data)
    except tokens.TokenError:
        return {"ok": False, "error": f"Couldn't save to {STORE}. {_STORE_FIX}"}
    finally:
        del tok, data
    out = {"ok": True, "state": "connected", "account": "@" + acc["username"]}
    if want and acc["username"].lower() != want.lower():
        out["note"] = f"Connected @{acc['username']}, which is not @{want} from Pantheon's settings."
    return out


def connect_progress(cfg) -> dict:
    """Instagram connects in one step (no browser listener): report whether a sign-in is stored."""
    data = _load_account()
    if data and data.get("access_token") and data.get("ig_user_id"):
        return {"state": "connected", "error": None}
    return {"state": "failed", "error": "Not connected yet."}


def disconnect_app(cfg, forget_app: bool = False) -> dict:
    """Remove the stored Instagram sign-in. There are no app credentials to forget for Instagram."""
    try:
        tokens.delete(PLATFORM, TOKEN_KEY)
    except tokens.TokenError:
        return {"ok": False, "error": f"Couldn't change {STORE}. {_STORE_FIX}"}
    return {"ok": True}


# ---- CLI: pantheon connect / disconnect instagram (same logic as the welcome page) ------------------------------------
_GUIDE = {
    "unified": [
        "In developers.facebook.com: your app > Instagram > API setup with Unified login.",
        "Under your Instagram account (added as Instagram Tester and accepted), click Generate token.",
        "Copy the token, then paste it here.",
    ],
    "facebook": [
        "In developers.facebook.com > Tools > Graph API Explorer: pick your app, add permissions",
        "instagram_basic, instagram_content_publish, instagram_manage_insights, pages_show_list,",
        "pages_read_engagement, then Generate Access Token and sign in. Copy the token, paste it here.",
    ],
    "instagram": [
        "In developers.facebook.com: your app > Instagram > API setup with Instagram login.",
        "Check the permissions include instagram_business_basic, instagram_business_content_publish and",
        "instagram_business_manage_insights. Then 'Generate access tokens': Add account (sign in with",
        "Instagram in that window if asked), then Generate token next to @your account. Copy it, paste it here.",
    ],
}


def connect(cfg) -> None:
    s = _settings(cfg)
    if not sys.stdin.isatty():
        raise SystemExit("Run `pantheon connect instagram` yourself in a Terminal window (it asks for a pasted token), "
                         "or connect on Pantheon's welcome page.")
    print(f"Connect Instagram (login type: {s['login']}). Step-by-step guide: {STEPS_DOC}\n")
    for line in _GUIDE[s["login"]]:
        print("  " + line)
    print("\nYou sign in on Meta's own pages; Pantheon never sees your password.")
    try:
        webbrowser.open("https://developers.facebook.com/apps/")
    except Exception:
        pass
    tok = getpass.getpass(f"\nPaste the access token (hidden, goes only into {STORE}): ")
    r = connect_start(cfg, {"access_token": tok})
    del tok
    if not r["ok"]:
        raise SystemExit(r["error"] + " Nothing saved.")
    print(f"\n✓ Connected {r['account']}. The token is stored in {STORE} "
          f"({tokens.SERVICE_PREFIX}.{PLATFORM} / {TOKEN_KEY}).")
    if r.get("note"):
        print("  Note: " + r["note"])


def disconnect(cfg) -> None:
    had = tokens.exists(PLATFORM, TOKEN_KEY)
    disconnect_app(cfg)
    print(f"Instagram sign-in removed from {STORE}." if had else "No Instagram sign-in was stored.")
    print("To revoke access on Meta's side too: Instagram > Settings > Website permissions > Apps and websites.")
