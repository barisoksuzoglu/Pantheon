"""Configuration: defaults, overridable by config.local.json and environment variables."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields, asdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# Where config.local.json and the default data folder live. The project folder for development; the desktop app
# sets PANTHEON_HOME to ~/Library/Application Support/Pantheon (its code inside the .app is read-only).
HOME_DIR = Path(os.environ["PANTHEON_HOME"]).expanduser() if os.environ.get("PANTHEON_HOME") else PROJECT_ROOT


@dataclass
class OrionConfig:
    max_clip_s: float = 30.0          # hard platform/brief limit, never exceeded
    min_clip_s: float = 12.0          # review feedback: 9 s clips felt "too short"
    max_candidates_for_review: int = 12
    max_clips: int = 8                # safety cap only; NOT a target
    analysis_sr: int = 22050
    visual_fps: float = 4.0
    use_llm: str = "auto"             # auto | always | never
    llm_model: str = "claude-opus-5-5"
    llm_effort: str = "high"
    declick_ms: float = 8.0           # micro-fade at cut points to avoid clicks (not an audible fade)


@dataclass
class VulcanConfig:
    # Audio. One master serves Instagram, YouTube and TikTok: all three normalise playback to about -14 LUFS.
    target_lufs: float = -14.0
    true_peak_db: float = -1.0
    max_lra: float = 20.0             # loudnorm linear mode keeps the dynamics; only a gain change is applied
    highpass_hz: int = 40
    denoise: str = "auto"             # auto (only when noise is measurable in pauses) | always | never
    denoise_floor_db: float = -60.0
    denoise_nr_db: int = 8
    audio_bitrate: str = "256k"
    # Video
    width: int = 1080
    height: int = 1920
    fps: str = "auto"                 # auto: 60 if the source is >= 50 fps, else 30
    crf: int = 17
    preset: str = "slow"
    look: str = "warm_stage"          # colour grade: none | clean_pop | warm_stage | moody (chosen 2026-12-13)
    framing: str = "auto"             # auto | crop | fit  (only matters when the source isn't already 9:16)
    min_crop_coverage: float = 0.80   # share of on-screen movement (hands, guitar) the crop must keep
    max_upscale: float = 1.6          # warn when the picture is enlarged more than this
    skip_review_rejected: bool = True # clips you rated "Skip" in the ORION review aren't processed


@dataclass
class MerlinConfig:
    # Who is posting. Captions only state what is in this profile or measured in the clip: nothing invented.
    artist_name: str = ""
    handle: str = ""                                   # your main @handle (no @); each platform can override it
    instrument: str = "electric guitar"
    gear: list = field(default_factory=list)          # e.g. ["Les Paul"]; only named in copy if listed here
    style_words: list = field(default_factory=lambda: ["melodic", "guitar solo"])
    language: str = "en"
    signature: str = ""                                # optional line appended to captions
    base_hashtags: list = field(default_factory=lambda: ["#guitar", "#guitarist"])
    use_llm: str = "auto"                              # auto | always | never (Claude writes the copy)
    llm_model: str = "claude-opus-5-5"
    llm_effort: str = "medium"
    # Scheduling. Until account analytics are connected these are ESTIMATES from published industry studies.
    timezone: str = ""                                 # your time zone; empty = this Mac's (e.g. Europe/Istanbul)
    audience_timezone: str = ""                        # where your viewers are; empty = same as yours
    posts_per_week: str = "auto"                       # auto, or a number per platform
    min_gap_hours: float = 20.0                        # between two posts on the same platform
    start_after_hours: float = 18.0                    # first slot no sooner than this (time to review/approve)
    # Publishing via Pantheon's own scheduler (publish/scheduler.py), for platforms without native scheduling.
    missed_post: str = "publish_late"                  # time passed while the Mac slept: publish_late | ask
    late_window_hours: float = 3.0                     # publish_late only this late; later always asks you
    publish_max_retries: int = 5                       # automatic retries for temporary errors (backoff 5 min → 2 h)
    scheduler_interval_min: int = 5                    # how often the launchd scheduler checks while the Mac is awake


@dataclass
class PublishingConfig:
    mode: str = "approval"            # approval (Mode A, default) | auto (Mode B: needs explicit enabling)
    clip_check: bool = True           # pause after ORION: you approve/reject each clip (main screen → Clips)
    clip_check_approves_posts: bool = True   # posts made from clips you approved are approved automatically


# Platform publisher settings (owned by ATHENA / APOLLO / ZEUS). Never secrets: those live in the Keychain.
@dataclass
class InstagramConfig:
    login: str = "unified"            # unified | facebook | instagram (which Meta login the token comes from)
    api_version: str = "v27.0"
    upload: str = "auto"              # auto | resumable | video_url
    public_base_url: str = ""         # only for video_url: public https address of data_dir you host
    poll_interval_s: int = 20
    max_wait_s: int = 300
    refresh_days_before_expiry: int = 15
    check_quota: bool = True
    http_timeout_s: int = 30
    upload_timeout_s: int = 600
    public_host: str = "auto"         # video_url only: auto | tunnel (temporary Cloudflare link) | base_url
    cloudflared_path: str = ""        # empty = find cloudflared on PATH / Homebrew
    send_cover_image: bool = True     # video_url only: send cover.jpg as the Reel cover
    fetch_wait_s: int = 900           # max time the temporary link stays open while Instagram downloads
    account_handle: str = ""          # Instagram account to post as (no @); empty = merlin.handle


@dataclass
class YouTubeConfig:
    account_handle: str = ""          # YouTube channel @handle without @; empty = merlin.handle
    native_scheduling: bool = True    # YouTube holds future posts (publishAt); False = Pantheon's scheduler
    notify_subscribers: bool = True
    set_thumbnail: bool = True        # cover.jpg as the Short's custom thumbnail
    wait_processed_s: int = 120
    cancel_action: str = "keep_private"   # keep_private | delete
    upload_chunk_mb: int = 8
    redirect_port: int = 0


@dataclass
class TikTokConfig:
    mode: str = "inbox"               # inbox (TikTok drafts, you finish the post in the app) | direct
    account_handle: str = ""          # TikTok @handle without @ (used for post links when TikTok doesn't send it)
    audited: bool = False
    redirect_port: int = 8723
    redirect_path: str = "/callback/"
    scopes: str = "user.info.basic,user.info.profile,video.upload,video.publish"   # + video.list for metrics (refused by sandbox apps)
    chunk_mb: int = 10
    wait_for_status_s: int = 90
    http_timeout_s: int = 30
    upload_timeout_s: int = 300


@dataclass
class AppConfig:
    parallel_recordings: int = 2      # recordings processed at the same time (1-4); more only compete for the same cores


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: HOME_DIR / "data")
    orion: OrionConfig = field(default_factory=OrionConfig)
    vulcan: VulcanConfig = field(default_factory=VulcanConfig)
    merlin: MerlinConfig = field(default_factory=MerlinConfig)
    publishing: PublishingConfig = field(default_factory=PublishingConfig)
    instagram: InstagramConfig = field(default_factory=InstagramConfig)
    youtube: YouTubeConfig = field(default_factory=YouTubeConfig)
    tiktok: TikTokConfig = field(default_factory=TikTokConfig)
    app: AppConfig = field(default_factory=AppConfig)

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def calendar_path(self) -> Path:
        return self.data_dir / "calendar" / "calendar.json"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["data_dir"] = str(self.data_dir)
        return d


def load_config() -> Config:
    cfg = Config()
    local = HOME_DIR / "config.local.json"
    if local.exists():
        raw = json.loads(local.read_text())
        if "data_dir" in raw:
            cfg.data_dir = Path(raw["data_dir"]).expanduser()
        for section, klass in (("orion", OrionConfig), ("vulcan", VulcanConfig), ("merlin", MerlinConfig),
                               ("publishing", PublishingConfig), ("instagram", InstagramConfig),
                               ("youtube", YouTubeConfig), ("tiktok", TikTokConfig), ("app", AppConfig)):
            for f in fields(klass):
                if f.name in raw.get(section, {}):
                    setattr(getattr(cfg, section), f.name, raw[section][f.name])
    data_env = os.environ.get("PANTHEON_DATA_DIR") or os.environ.get("GF_DATA_DIR")   # GF_*: old name, still read
    if data_env:
        cfg.data_dir = Path(data_env).expanduser()
    llm_env = os.environ.get("PANTHEON_USE_LLM") or os.environ.get("GF_USE_LLM")
    if llm_env:
        cfg.orion.use_llm = llm_env
    return cfg
