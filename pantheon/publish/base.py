"""The contract between MERLIN (publish stage + scheduler) and the platform publishers ATHENA / APOLLO / ZEUS.

Owned by the HUB session; change only after agreement (see docs/AGENTS.md).

A publisher receives one calendar entry (see `merlin/stage.py` for its fields) plus absolute paths, talks to its
platform, and returns a PublishResult. It never changes the calendar itself: the caller records the result under the
calendar lock. Publishers must never log or return secrets.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

Outcome = Literal["published", "scheduled", "processing", "sent_to_drafts", "failed", "cancelled", "dry_run"]
# sent_to_drafts: the video is in the app's drafts/inbox and the guitarist finishes the post there (never "published")


@dataclass
class AuthStatus:
    ok: bool
    account: str = ""            # public handle/channel name only, never an id that works as a credential
    detail: str = ""             # what is missing, e.g. "run `pantheon connect instagram`"
    can_publish_publicly: bool = False   # e.g. False for unaudited TikTok/YouTube apps
    native_scheduling: bool = False      # platform will hold the post until a time
    expires_at: str | None = None


@dataclass
class PublishResult:
    outcome: Outcome
    platform_post_id: str | None = None
    url: str | None = None
    scheduled_for: str | None = None      # ISO time the platform will publish (native scheduling only)
    error: str | None = None              # human-readable, safe to show (no tokens, no raw headers)
    retryable: bool = False               # True for rate limits / transient errors
    retry_after_s: int | None = None
    detail: dict = field(default_factory=dict)   # small, non-secret facts (container id, processing state…)


@dataclass
class PublishRequest:
    entry: dict                 # calendar entry (copy, config, planned_at, timezone, ids)
    video: Path                 # absolute path to the finished 1080x1920 mp4
    cover: Path | None          # absolute path to cover.jpg
    package: dict               # 30_merlin/packages/<clip>/<platform>.json
    dry_run: bool = False


class NotSupported(Exception):
    """The platform cannot do this (e.g. native scheduling); the caller falls back to the local scheduler."""


class Publisher(ABC):
    platform: str = ""

    def __init__(self, cfg):
        self.cfg = cfg

    @abstractmethod
    def auth_status(self) -> AuthStatus:
        """Cheap check whether stored credentials work and what the account may do. No uploads."""

    @abstractmethod
    def validate(self, req: PublishRequest) -> list[str]:
        """Problems that would make the platform reject the post (length, duration, format, missing auth…).
        Empty list = ready. Must not upload anything."""

    @abstractmethod
    def publish_now(self, req: PublishRequest) -> PublishResult:
        """Upload and publish immediately. With req.dry_run: validate and return outcome="dry_run"."""

    def schedule(self, req: PublishRequest, at: datetime) -> PublishResult:
        """Hand the post to the platform's own scheduler. Raise NotSupported when the platform has none
        (or the account may not use it); MERLIN's local scheduler then calls publish_now at the time."""
        raise NotSupported(f"{self.platform} has no native scheduling")

    def reschedule(self, entry: dict, at: datetime) -> PublishResult:
        raise NotSupported(f"{self.platform} cannot move a natively scheduled post")

    def cancel(self, entry: dict) -> PublishResult:
        raise NotSupported(f"{self.platform} cannot cancel a natively scheduled post")

    def status(self, entry: dict) -> PublishResult:
        """Re-check a post that is processing/scheduled/published (did it go live, was it removed)."""
        raise NotSupported(f"{self.platform} status check not implemented")

    def metrics(self, entry: dict) -> dict:
        """Views, likes, comments, shares, saves, watch time… for performance-based scheduling. {} if unknown."""
        return {}


PUBLISHERS: dict[str, type[Publisher]] = {}


def register(cls: type[Publisher]) -> type[Publisher]:
    PUBLISHERS[cls.platform] = cls
    return cls


def get_publisher(platform: str, cfg) -> Publisher:
    """Import the platform module on demand so a broken publisher can't break the others."""
    import importlib
    importlib.import_module(f".{platform}", __package__)
    if platform not in PUBLISHERS:
        raise KeyError(f"no publisher registered for {platform}")
    return PUBLISHERS[platform](cfg)
