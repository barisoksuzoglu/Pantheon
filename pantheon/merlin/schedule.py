"""Scheduling strategy: when each finished video goes out on each platform.

Without account analytics, slot preferences are ESTIMATES from published 2026 industry studies (Buffer, Metricool,
Later) and every planned time says so. Once analytics are connected, `PLATFORM_PROFILE` gets replaced by the
account's own audience-activity data (see recommend_from_performance).

Principles: each platform has its own rhythm (days and hours differ, so the same clip doesn't land everywhere at
once); a sustainable cadence instead of dumping a recording's clips in one day; at least `min_gap_hours` between
posts on one platform; strongest clips first, and neighbouring moments of the same recording aren't posted back to
back.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

PLATFORM_PROFILE = {
    "instagram": {
        "weights": {"Mon": 0.8, "Tue": 0.9, "Wed": 1.0, "Thu": 0.85, "Fri": 0.4, "Sat": 0.6, "Sun": 0.6},
        "time": time(18, 0),
        "why": "Instagram engagement peaks on weekday evenings, best midweek and weakest on Fridays "
               "(Buffer 2026; Later: Reels do well in the evening)",
    },
    "tiktok": {
        "weights": {"Mon": 0.9, "Tue": 0.8, "Wed": 0.75, "Thu": 0.75, "Fri": 0.8, "Sat": 0.7, "Sun": 1.0},
        "time": time(19, 0),
        "why": "TikTok does best in the early evening (6–8 pm), Sunday and Monday strongest (Metricool 2026, "
               "Buffer 7M-post study)",
    },
    "youtube": {
        "weights": {"Mon": 0.5, "Tue": 0.55, "Wed": 0.6, "Thu": 0.7, "Fri": 1.0, "Sat": 0.95, "Sun": 0.7},
        "time": time(17, 0),
        "why": "YouTube Shorts peak Friday–Saturday late afternoon, 4–7 pm (Buffer 2026)",
    },
}


def local_tz_name() -> str:
    try:
        import os
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


def zones(cfg) -> tuple[ZoneInfo, ZoneInfo]:
    mine = ZoneInfo(cfg.timezone or local_tz_name())
    aud = ZoneInfo(cfg.audience_timezone) if cfg.audience_timezone else mine
    return mine, aud


def cadence(n_clips: int, cfg) -> int:
    """Posts per week per platform. Sustainable by default: a recording's clips last a few weeks."""
    if cfg.posts_per_week != "auto":
        return max(1, min(7, int(cfg.posts_per_week)))
    if n_clips >= 6:
        return 3
    if n_clips >= 3:
        return 2
    return max(1, n_clips)


def weekly_days(platform: str, per_week: int) -> list[str]:
    """Best weekdays for a platform, not on consecutive days when the cadence allows it."""
    w = PLATFORM_PROFILE[platform]["weights"]
    chosen: list[int] = []
    for d in sorted(range(7), key=lambda i: -w[DAYS[i]]):
        if len(chosen) >= per_week:
            break
        if per_week <= 3 and any(min((d - c) % 7, (c - d) % 7) <= 1 for c in chosen):
            continue
        chosen.append(d)
    for d in sorted(range(7), key=lambda i: -w[DAYS[i]]):   # cadence > 3: fill remaining best days
        if len(chosen) >= per_week:
            break
        if d not in chosen:
            chosen.append(d)
    return [DAYS[i] for i in sorted(chosen)]


def order_clips(items: list[dict]) -> list[dict]:
    """Strongest first, but don't post two neighbouring moments of the recording (or two of the same kind) in a row."""
    pool = sorted(items, key=lambda x: (-x["priority"], -x["score"]))
    out = []
    while pool:
        prev = out[-1] if out else None
        pick = None
        if prev:
            for x in pool:
                if abs(x["start_s"] - prev["start_s"]) >= 120 and x["kind"] != prev["kind"]:
                    pick = x
                    break
            if pick is None:
                pick = next((x for x in pool if abs(x["start_s"] - prev["start_s"]) >= 120), None)
        pick = pick or pool[0]
        pool.remove(pick)
        out.append(pick)
    return out


def _occupied(entries: list[dict], platform: str) -> list[datetime]:
    return [datetime.fromisoformat(e["planned_at"]) for e in entries
            if e["platform"] == platform and e.get("planned_at") and e["status"] != "cancelled"]


def _day_load(entries: list[dict]) -> dict[date, int]:
    load: dict[date, int] = {}
    for e in entries:
        if e.get("planned_at") and e["status"] != "cancelled":
            d = datetime.fromisoformat(e["planned_at"]).date()
            load[d] = load.get(d, 0) + 1
    return load


def slot_iter(platform: str, per_week: int, start: datetime, aud: ZoneInfo):
    days = weekly_days(platform, per_week)
    t = PLATFORM_PROFILE[platform]["time"]
    d = start.astimezone(aud).date()
    for _ in range(400):
        if DAYS[d.weekday()] in days:
            dt = datetime.combine(d, t, tzinfo=aud)
            if dt >= start:
                yield dt
        d += timedelta(days=1)


def plan(items: list[dict], existing: list[dict], cfg, *, now: datetime | None = None,
         max_posts_per_day: int = 2, platforms: list[str] | None = None) -> tuple[list[dict], dict]:
    """Return planned slots [{clip_id, platform, planned_at, reason}] and a strategy summary.
    `platforms`: only these (the job's choice); None = all."""
    mine, aud = zones(cfg)
    now = now or datetime.now(mine)
    start = now + timedelta(hours=cfg.start_after_hours)
    per_week = cadence(len(items), cfg)
    ordered = order_clips(items)
    taken = list(existing)
    planned = []
    gap = timedelta(hours=cfg.min_gap_hours)
    for platform in ("tiktok", "instagram", "youtube"):
        if platforms is not None and platform not in platforms:
            continue
        occ = _occupied(taken, platform)
        slots = slot_iter(platform, per_week, start, aud)
        for item in ordered:
            for dt in slots:
                load = _day_load(taken)
                if any(abs(dt - o) < gap for o in occ) or load.get(dt.date(), 0) >= max_posts_per_day:
                    continue
                if any(t["clip_id"] == item["clip_id"] and t.get("planned_at")
                       and datetime.fromisoformat(t["planned_at"]).date() == dt.date() for t in taken):
                    continue    # the same video on two platforms on the same day looks like spam
                prof = PLATFORM_PROFILE[platform]
                reason = (f"{DAYS[dt.weekday()]} {dt.strftime('%H:%M')} ({aud.key}): {prof['why']}. "
                          "Estimate: connect account analytics to use your own audience's activity.")
                e = {"clip_id": item["clip_id"], "platform": platform, "planned_at": dt.isoformat(),
                     "timezone": aud.key, "estimate": True, "slot_reason": reason}
                planned.append(e)
                taken.append({**e, "status": "ready_for_approval"})
                occ.append(dt)
                break
    last = max((datetime.fromisoformat(p["planned_at"]) for p in planned), default=start)
    summary = {
        "posts_per_week_per_platform": per_week,
        "weekly_days": {p: weekly_days(p, per_week) for p in PLATFORM_PROFILE},
        "post_times": {p: PLATFORM_PROFILE[p]["time"].strftime("%H:%M") for p in PLATFORM_PROFILE},
        "timezone": aud.key, "your_timezone": mine.key,
        "order": [i["clip_id"] for i in ordered],
        "first": min((p["planned_at"] for p in planned), default=None), "last": last.isoformat(),
        "estimates": True,
        "notes": [f"{len(items)} videos at {per_week} posts/week per platform: a sustainable pace that covers "
                  f"about {math.ceil(len(items) / per_week)} weeks instead of saturating your followers in a few days.",
                  "Each platform has its own days and hour, so the same video isn't posted everywhere at once.",
                  f"At least {cfg.min_gap_hours:.0f} h between posts on one platform; at most "
                  f"{max_posts_per_day} posts per day across all platforms.",
                  "Strongest clips first; neighbouring moments of the recording aren't posted back to back.",
                  "The same video never goes out on two platforms on the same day."],
    }
    return planned, summary


def free_slots(platform: str, entries: list[dict], cfg, start: datetime, days: int) -> list[str]:
    """Preferred slots in a window that nothing occupies yet (shown as 'available' in the dashboard)."""
    _, aud = zones(cfg)
    occ = _occupied(entries, platform)
    gap = timedelta(hours=cfg.min_gap_hours)
    out = []
    end = start + timedelta(days=days)
    for dt in slot_iter(platform, 7, start, aud):     # every day's preferred hour is a candidate slot
        if dt > end:
            break
        if not any(abs(dt - o) < gap for o in occ):
            out.append(dt.isoformat())
    return out


def conflicts(entries: list[dict], cfg, max_posts_per_day: int = 2) -> list[dict]:
    """Same-platform posts closer than min_gap, and overloaded days."""
    out = []
    gap = timedelta(hours=cfg.min_gap_hours)
    act = [e for e in entries if e.get("planned_at") and e["status"] not in ("cancelled", "failed")]
    for p in PLATFORM_PROFILE:
        xs = sorted((datetime.fromisoformat(e["planned_at"]), e["id"]) for e in act if e["platform"] == p)
        for (a, ia), (b, ib) in zip(xs, xs[1:]):
            if b - a < gap:
                out.append({"type": "too_close", "platform": p, "entries": [ia, ib],
                            "message": f"two {p} posts only {(b - a).total_seconds() / 3600:.1f} h apart"})
    load: dict[str, list[str]] = {}
    for e in act:
        load.setdefault(datetime.fromisoformat(e["planned_at"]).date().isoformat(), []).append(e["id"])
    for d, ids in load.items():
        if len(ids) > max_posts_per_day:
            out.append({"type": "busy_day", "date": d, "entries": ids,
                        "message": f"{len(ids)} posts on {d} (more than {max_posts_per_day})"})
    return out


def recommend_from_performance(entries: list[dict]) -> list[str]:
    """Placeholder until publishers record performance: returns advice once enough published posts have metrics."""
    pub = [e for e in entries if e["status"] == "published" and e.get("metrics")]
    if len(pub) < 9:
        return [f"Not enough performance data yet ({len(pub)} published posts with metrics; need ~9, three per "
                "platform) to adjust the schedule from your own results. Using industry estimates."]
    return []
