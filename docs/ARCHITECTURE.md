# Pantheon — Architecture & Feasibility

Status: v0.1 (Dec 2026). Stage 1 (Upload → ORION analysis → extraction) is implemented in this repo.
Everything else in this document is the design we will build next.

---

## 1. Feasibility verdict

| Stage | Feasible today? | How | Main caveat |
|---|---|---|---|
| Upload / ingest | ✅ Fully | Local folder or CLI; later a watched "inbox" folder | Disk space (see §9) |
| ORION – find the best moments | ✅ Feasible, with an honest limit | DSP audio features (librosa) + video features (OpenCV) find and score candidates. Claude then reviews them using the numbers and keyframes | **Claude cannot hear audio.** It reasons over measured features (notes/sec, pitch range, bends, vibrato, dynamics) plus images. It can't judge "this sounds emotional" the way a listener does. Your feedback over time calibrates the scoring |
| ORION – extraction | ✅ Fully | ffmpeg, frame-accurate re-encode | none |
| VULCAN – audio | ✅ Built, deterministic | Measure first; then DC removal, rumble high-pass and hiss reduction only when the measurements call for them; two-pass EBU R128 normalisation to −14 LUFS as one linear gain change with a −1 dBTP ceiling (ffmpeg). No automatic EQ: tone is the player's choice | "Make it sound better" has no single right answer. We measure first, apply conservative corrections, and keep an A/B copy. No AI regenerates the audio, ever |
| VULCAN – colour / 9:16 crop | ✅ Built | ffmpeg; exposure fixed only when clearly off; non-9:16 sources get a fixed crop placed by where the picture moves (hands, neck), or a blurred-fill "fit" when no crop keeps ≥80% of the movement. No MediaPipe dependency needed | Auto-crop from landscape to 9:16 can cut off the headstock or picking hand. We need a framing QC check, plus your approval in Mode A |
| MERLIN – captions and metadata | ✅ Fully | Claude with ORION's facts + your style guide | Must not invent facts (song name, gear). It only uses what ORION measured or what you put in your profile |
| ATHENA – Instagram | ✅ Fully automatable | Instagram API (Professional account) | Needs a Business/Creator account and a Meta app. Your own account works in Development mode without app review |
| APOLLO – YouTube | ✅ Fully | YouTube Data API v3 `videos.insert` | Since 2 Nov 2026 uploads from unaudited API projects may be public and use `publishAt` (YouTube Data API revision history). Uploads have their own 100/day bucket |
| ZEUS – TikTok | ⚠️ Partially | TikTok Content Posting API | **Unaudited apps can only post SELF_ONLY (private), to private accounts.** The audit is aimed at public apps with a compliant posting UI. A personal tool may not pass. Realistic paths are below |
| Reporting | ✅ Fully | Generated from the job ledger | none |

### Realistic publishing paths (decide before Phase 5)

| Platform | Option 1 (direct API, free) | Option 2 (no audit needed) | Option 3 (paid aggregator) |
|---|---|---|---|
| Instagram | Direct API: fully automatic | none | none |
| YouTube | Upload via API, public or scheduled with `publishAt` (no audit needed since 2 Nov 2026) | Personal-mode Google Cloud client (see README → APOLLO) | Ayrshare / upload-post / Blotato etc. post through their own audited apps |
| TikTok | "Upload to inbox" (draft) API: the video lands in your TikTok inbox and you tap Post (~30 s) | Apply for the Direct Post audit (uncertain for a personal tool) | Same aggregators: fully automatic, monthly fee |

**Mode B (automatic publishing)** is only fully reachable on Instagram today. On YouTube and TikTok it needs an audit or a paid aggregator.
I designed the publishers behind one interface (`Publisher.publish(package) -> PublishResult`), so switching from direct API to an aggregator later only swaps the adapter.

### Other real-world risks
- **Copyright:** a cover song, or playing over a commercial backing track, can get the clip muted, claimed or blocked on all three platforms. The API cannot prevent this. Original material is safe.
- **Platform policy drift:** limits change (the Instagram cap went 25 → 50 → 100 posts/24 h). Each publisher checks live limits before posting rather than hard-coding them.

---

## 2. Recommended architecture

**Not six LLMs chatting with each other.** That design is slow, expensive and non-deterministic. It is also hard to debug, and it puts a language model in the path of actions you can't undo (publishing).

Instead:

```
                ┌────────────────────────── Orchestrator (deterministic Python) ─────────────────────────┐
                │  job state machine · retries · QC gates · approval gate · ledger · report               │
                └───────┬──────────────┬───────────────┬────────────────┬──────────────────────────────────┘
 upload ──► ingest ──► ORION ───────► VULCAN ───────► MERLIN ─────────► [approval gate] ─► ATHENA / APOLLO / ZEUS ─► report
                      DSP+CV+Claude   DSP+CV          Claude              Mode A / Mode B     pure API code
```

- **The six agents are stages with typed contracts** (Pydantic models, JSON on disk). Each stage reads the previous stage's output file and writes its own. Any stage can be re-run, inspected or replaced on its own.
- **LLM only where judgment is needed:**
  - ORION: final ranking and description of candidate moments (the candidates themselves are found deterministically)
  - VULCAN: optional "second look" at framing; parameters are computed from measurements
  - MERLIN: captions, titles, hashtag decisions
  - ATHENA / APOLLO / ZEUS: **no LLM at all.** Publishing is plain, verifiable API code that executes MERLIN's package exactly.
- **Orchestrator:** a plain Python state machine, with state persisted in each job's `job.json`. That's enough for one creator. Temporal, Airflow, n8n or Managed Agents would add infrastructure without solving a problem we have. If you later run many jobs in parallel or on a server, the stage boundaries map directly onto a queue (e.g. RQ/Celery).
- **Idempotent stages:** a stage that is already `done` is skipped. A failed stage can be retried without redoing earlier work. Publishing writes a ledger *before* and *after* each upload, so a crash never causes a double post.

---

## 3. AI vs deterministic: who does what

| Task | Done by | Why |
|---|---|---|
| Probe/transcode/cut video | ffmpeg | Exact and fast |
| Onsets, notes/sec, pitch, bends, vibrato, dynamics, beats, sections | librosa (DSP) | Measurable, repeatable |
| Motion, sharpness, exposure | OpenCV | Measurable |
| Candidate windows aligned to phrases/beats | Deterministic algorithm | Guarantees clean cuts and ≤ 30 s |
| Deduplication across clips | Deterministic (overlap + feature distance), then Claude | Both "same time range" and "same musical idea" |
| "Which of these moments are worth posting, how many, why" | **Claude** (`claude-opus-5-5`, vision + feature tables) | Judgment |
| Loudness / EQ / limiter / colour correction | Deterministic DSP from measurements | Must never alter the performance |
| 9:16 crop | CV (hand/guitar detection) + rules | Deterministic; QC-checked |
| Captions, titles, hashtags | **Claude** | Language and judgment |
| Uploading, verifying, URLs | Platform APIs | Must be exact and auditable |
| Approval | **You** (Mode A), or rules (Mode B) | Your channel, your call |

---

## 4. Tools, APIs and services

| Need | Choice | Status |
|---|---|---|
| Language/runtime | Python 3.10+ | available |
| Media engine | ffmpeg / ffprobe | available (Homebrew) |
| Audio analysis | librosa, numpy, scipy | available (pip) |
| Video analysis | OpenCV (headless); later MediaPipe Hands for crop | available (pip) |
| Audio processing (VULCAN) | ffmpeg `loudnorm`, `afftdn`, `equalizer`, `alimiter`; optionally Spotify `pedalboard` | available |
| LLM | Anthropic API, `claude-opus-5-5` (structured outputs + images) | available, needs an API key / `ant auth login` |
| Storage | Local filesystem (`GF_DATA_DIR`); optional S3/R2 later | available |
| Approval UI | Small local web app (FastAPI + HTML) | custom development (Phase 4) |
| Instagram | Instagram API with Instagram Login: `/{ig-id}/media` (REELS) → `media_publish`, resumable upload | available; needs a Meta developer app + Professional account |
| YouTube | YouTube Data API v3 `videos.insert` + OAuth 2.0 | available; public uploads and `publishAt` without audit since 2 Nov 2026 |
| TikTok | Content Posting API (inbox upload or Direct Post) | available; Direct Post public needs audit |
| Aggregator (optional) | Ayrshare / upload-post / Blotato | third-party, paid |
| Secrets | macOS Keychain via `keyring`, never in job files or logs | available |

---

## 5. Data flow & on-disk layout

Every job is a folder. Nothing is ever overwritten, which gives you traceability.

```
data/jobs/<job_id>/
  job.json                      # state machine: stages, attempts, errors, timestamps
  00_source/original.mp4        # read-only copy, sha256 recorded
  00_source/probe.json
  10_orion/
    features.json               # per-second audio/visual feature timeline
    candidates.json             # all scored candidate windows
    selection.json              # Claude/heuristic decision incl. rejected + reasons
    orion_output.json           # ← contract consumed by VULCAN
    keyframes/*.jpg
    clips/clip_01.mov …         # mezzanine: H.264 CRF 14 + 24-bit PCM audio
    report.md
  20_vulcan/  vulcan_output.json, clips/clip_01_9x16.mp4, settings per clip
  30_merlin/  merlin_output.json, packages/{instagram,youtube,tiktok}/clip_01.json, covers/*.jpg
  40_approval/ approvals.json
  50_publish/ ledger.jsonl (append-only), results.json
  report.md                     # Stage 7 final report
```

## 6. Contracts (inputs/outputs)

Defined as Pydantic models in `guitarflow/models.py`. Summary:

**ORION → VULCAN** (`orion_output.json`)
```json
{
  "job_id": "...", "source": {"path": "...", "sha256": "...", "duration_s": 312.4, "width": 1920, "height": 1080, "fps": 30.0},
  "selector": "claude|heuristic",
  "clips": [{
    "clip_id": "clip_01", "file": "10_orion/clips/clip_01.mov",
    "start_s": 141.36, "end_s": 168.02, "duration_s": 26.66,
    "title": "Fast legato run into a held bend",
    "description": "...", "techniques": [{"name": "string bend", "confidence": 0.7, "evidence": "pitch glide +2 st at 158.2s"}],
    "score": 86, "why_selected": "...",
    "features": {"notes_per_s": 9.4, "pitch_range_st": 19, "bends": 2, "vibrato_events": 3, "loudness_db": -18.2}
  }],
  "rejected": [{"candidate_id": "c07", "start_s": 20.0, "end_s": 41.0, "reason": "same riff as clip_02, weaker take"}],
  "warnings": []
}
```

**VULCAN → MERLIN** (`vulcan_output.json`): per clip the final file (1080×1920 H.264 High, AAC 48 kHz 256 kbps, −14 LUFS integrated, ≤ −1 dBTP), the before/after measurements, the exact filter chain used, the crop rectangle, and any issues it couldn't fix.

**MERLIN → publishers**: one package per clip per platform:
```json
{"platform": "instagram", "clip_id": "clip_01", "video_file": "...", "sha256": "...",
 "caption": "...", "hashtags": ["#guitar"], "cover": {"type": "frame", "time_ms": 4200, "file": "covers/clip_01.jpg"},
 "options": {"share_to_feed": true}, "visibility": "public", "requires_approval": true}
```
(YouTube adds `title`, `categoryId: 10`, `madeForKids: false`, `privacyStatus`. TikTok adds `privacy_level`, `disable_comment/duet/stitch`, `video_cover_timestamp_ms`.)

**Publisher → report**: `{platform, clip_id, status: published|draft|private|failed|skipped, url, platform_media_id, verified_at, error}`.

## 7. Error handling, QC, verification

- **Per-stage status:** `pending → running → done | failed | needs_review`. Attempts and the last error are recorded in `job.json`. `pantheon run <job>` resumes from the first stage that isn't done.
- **Retries:** network/API calls use exponential backoff (the Anthropic SDK has this built in). Deterministic failures (bad input, schema mismatch) fail fast with a clear message; retrying won't help.
- **QC gates (automatic, before handing off):**
  - ORION: every clip is ≤ 30.0 s, not silent, starts and ends at a phrase/beat boundary, has no >50 % overlap with another clip, and its file duration matches the requested duration within 1 frame.
  - VULCAN: loudness within ±1 LU of target, true peak ≤ −1 dBTP, A/V sync drift < 1 frame, output is 1080×1920, crop keeps the detected hands in frame.
  - MERLIN: caption length within platform limits, no hashtags > platform cap, no claims not grounded in ORION facts or your profile.
  - A failed gate marks the clip `needs_review`. Nothing is silently dropped.
- **Publishing safety:** before upload, check the file's sha256 matches the package, that the account ID matches the configured account, and the live quota/limit. After upload, poll status until it's published/processed, fetch the permalink, and record it in the append-only ledger. The ledger is checked first on every run, so a retry never double-posts.
- **Secrets:** OAuth tokens live in macOS Keychain (`keyring`). Logs and job files store only account IDs/usernames.

## 8. Implementation plan

| Phase | Deliverable | Test |
|---|---|---|
| **1 (done)** | Project skeleton, job store, ingest, ORION analysis + candidate scoring + Claude/heuristic selection + extraction, ORION report | Synthetic test video with known "good" sections; then your real recordings |
| 2 | Tune ORION on 3–5 of your real videos; add a feedback file (👍/👎 per clip) that adjusts scoring weights | You judge the picks |
| 3 | VULCAN: loudness/EQ/limiter, colour stats + correction, 9:16 crop with hand tracking, QC gates, A/B preview | Listen/watch A/B; measured LUFS/peaks |
| 4 | MERLIN + style profile (your tone, banned phrases, gear list) + local approval dashboard (Mode A) | Review packages in the dashboard |
| 5 | ATHENA (Instagram) end-to-end, then APOLLO, then ZEUS (path chosen per §1), with ledger and verification | Post to a test/private account first |
| 6 | Stage 7 report, inbox-folder watcher (launchd), Mode B switch with per-platform guards | Full run from dropping a file to published links |

## 9. Machine notes
- Apple M4 / 16 GB is plenty. Analysis of a 10-minute video takes on the order of a minute or two.
- **Disk: only ~18 GB free.** A 4K phone video is several GB, and each job keeps the original plus mezzanine clips. Set `GF_DATA_DIR` to an external drive, or clean old jobs with `pantheon clean`, before processing many videos.

## MERLIN as built (Dec 2026)

- **Packages**: `30_merlin/packages/<clip>/<platform>.json` hold the exact copy, cover timestamp and platform
  settings each publisher will send (Instagram REELS + thumb_offset; YouTube title/description/tags, category 10,
  publishAt when audited; TikTok caption, privacy, video_cover_timestamp_ms).
- **Central calendar**: `data/calendar/calendar.json`, one entry per clip × platform across all jobs, locked
  read-modify-write shared by pipeline and dashboard. Statuses: draft, ready_for_approval, approved, scheduled,
  published, failed, cancelled. `scheduled` only after a platform or Pantheon's own scheduler confirms.
- **Scheduling strategy** (`merlin/schedule.py`): per-platform weekday weights and hours from 2026 studies
  (estimates until analytics exist), sustainable cadence (default 3/week/platform), ≥20 h gap per platform,
  ≤2 posts/day overall, strongest clips first, neighbouring recording moments not back to back, never the same
  video on two platforms the same day. Conflicts and free slots are computed for the dashboard.
- **Native scheduling reality**: YouTube `publishAt` (after audit only); Instagram and TikTok APIs have none, so
  their publishers will use a local scheduler (launchd job) at the planned time.
- **Approval gate**: the `approval` stage waits (⏸) until every entry of the job is approved/cancelled;
  Mode B creates entries already approved.
- **Dashboard** (`pantheon dashboard`, 127.0.0.1:8770): month/week/day/upcoming views, platform filters, drag-and-drop,
  editing, approval, conflicts, free slots, content library.

## Agent choices per job and the closing report (Dec 2026)

- Each job stores `options` in `job.json`: which agents run (ORION, VULCAN, MERLIN) and which platforms
  (ATHENA/APOLLO/ZEUS). Rules (`jobs.normalise_options`): publishing needs MERLIN; no platform → MERLIN skipped.
- A switched-off agent still leaves a contract-valid output (`passthrough.py`), so the next agents run unchanged:
  ORION off → whole video (≤ 3 min) or the guitarist's own time ranges (`selector: "manual"`); VULCAN off →
  unenhanced H.264/AAC copies (`settings.passthrough`). MERLIN off → MERLIN, approval and publish are skipped.
- Changing a job's choices (`orchestrator.apply_options`) resets the earliest affected stage and everything after;
  MERLIN keeps approved/edited/published posts.
- `pantheon run <job> --only <stage>` runs one agent on its own (refuses if an earlier stage isn't done).
- The report stage (`report.py`) writes `90_report/report.md` + `report.json`; an interim report is written every
  time a run stops (waiting, failed, missing stage), so there is always a current account.
- Main screen: `pantheon` (127.0.0.1:8760, `app/`): upload or local path, agent switches, job list with live log,
  Change agents, Resume, Move to Trash; Calendar (dashboard :8770) and Review run inside the same process.

## Clip check between ORION and VULCAN (Dec 2026)

The guitarist asked to judge clips instead of posts (one clip becomes up to three posts). New stage `clips`
(HUB, `pantheon/clips.py`) between `orion` and `vulcan`; STAGES is now
ingest, orion, clips, vulcan, merlin, approval, publish, report. Older jobs get `clips: skipped` ("made before the
clip check existed") when loaded, if VULCAN had already started.

- Waits (like the approval gate) until every ORION clip has a decision: main screen → Clips tab, or
  `pantheon clips <job>`. Decisions: `15_clips/decisions.json` (keyed by clip id, valid only while the clip's
  range is unchanged, so an ORION re-run asks again).
- On Continue: the full ORION result is kept in `10_orion/orion_output.all.json`; `orion_output.json` is rewritten
  with the approved clips only (clip ids unchanged) and the rejected ones appended to its `rejected` list with
  reason "you rejected this clip on the Clips page". Rejected clip files and previews are deleted, and any
  unlocked calendar entries of rejected clips are cancelled (covers a check done after MERLIN already ran).
  VULCAN and MERLIN need no change: they read `orion_output.json`.
- Every clip rejected: vulcan, merlin, approval and publish are skipped ("you rejected every clip").
- `publishing.clip_check_approves_posts` (default true): just before the approval gate, the orchestrator approves
  this job's `draft` / `ready_for_approval` entries of approved clips through MERLIN's `approve_many` (same checks
  as the dashboard's bulk approve: planned time in the future, TikTok constraints), logs "approved because you
  approved its clip", and marks them `clip_check_released` so a post the guitarist later sends back to review stays
  there. Mode A still holds: a person approved the content (the clip); captions can be edited in the Calendar
  before the planned time.
- `publishing.clip_check: false` skips the stage; it is also skipped when ORION is off (the guitarist chose the
  ranges).
