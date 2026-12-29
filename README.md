# Pantheon

Upload one long guitar performance video → get short-form clips of its best moments, enhanced, captioned and
published to Instagram, YouTube and TikTok. Six agents do the work, and you choose which ones run for each video:

| Agent | Job | Can be switched off? |
|---|---|---|
| ORION | finds the best moments (clips ≤ 30 s) | yes: the whole video (≤ 3 min) or your own time ranges become the clips |
| VULCAN | loudness, clean-up, warm stage look, 9:16 framing | yes: clips stay as recorded (only converted to mp4) |
| MERLIN | captions, hashtags, covers, schedule, calendar, approval | yes: you get the finished videos only (no posting) |
| ATHENA | publishes Instagram Reels | yes, per video |
| APOLLO | publishes YouTube Shorts | yes, per video |
| ZEUS | sends videos to TikTok (drafts by default) | yes, per video |

A report closes every run (`90_report/report.md`). Design and platform limits: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
How the agents' development sessions share this folder: [docs/AGENTS.md](docs/AGENTS.md).

## Setup (once)

```bash
brew install ffmpeg
python3 -m venv .venv && .venv/bin/pip install -e .
```

For Claude-powered clip selection and captions (recommended), paste a Claude API key on the welcome page
(saved in the Keychain), or use `ant auth login` or `export ANTHROPIC_API_KEY=...`. Without credentials ORION uses its rule-based selector and
MERLIN writes simple template captions; both say so in the report.

**Connecting accounts:** the first time you open Pantheon (`pantheon`), a welcome page walks you through it. Each card
(Claude, Instagram, YouTube, TikTok) opens its guide next to a short form, and everything you paste goes only into the
macOS Keychain. The welcome page is always available under **Accounts** in the top bar. The guides for other
guitarists are in [docs/CONNECTING.md](docs/CONNECTING.md) and `docs/connect/`. Terminal alternative:
`pantheon connect instagram|youtube|tiktok`, then `pantheon accounts` to check.

## Desktop app (Pantheon.app)

`.venv/bin/python packaging/macos/build_app.py` builds `dist/Pantheon.app` and `dist/Pantheon.dmg` from what is
installed on this Mac: the Python in `.venv`, its packages, the `pantheon/` code and Homebrew's ffmpeg. Nothing is
downloaded. Every library is copied into the app and relinked, so the app runs on another Apple Silicon Mac without
Homebrew or Python. The build stops if anything still points outside the app. It takes under a minute; the app is
about 440 MB.

- The window (`packaging/macos/main.swift`) starts the bundled Python (`python -m pantheon app`) and shows
  http://127.0.0.1:8760. Links to other sites open in the default browser.
- Data and settings live in `~/Library/Application Support/Pantheon` (`PANTHEON_HOME`), separate from this project
  folder's `data/` and `config.local.json`. Sign-ins are shared with the project folder through the Keychain.
- The app's scheduler uses its own launchd label, `app.pantheon.scheduler`, and is switched on from the Calendar.
- **After replacing Pantheon.app with a new build, register the scheduler again**: macOS ties it to the old build's
  signature and otherwise refuses to start it (`OS_REASON_CODESIGNING`). Turn it off and on in the Calendar, or
  `launchctl bootout` + `bootstrap` the plist, then check that `scheduler_state.json` shows a new `last_tick_at`.

### Windows version (Pantheon-Windows.zip)

`.venv/bin/python packaging/windows/build_windows.py` assembles `dist/Pantheon-Windows.zip` on this Mac (about 260 MB
zipped). It downloads, into `build-cache/windows/`: Windows Python 3.12 (embeddable, python.org), Windows wheels of the
packages (PyPI) and FFmpeg (gyan.dev, checked against its SHA-256). **It can't be run or tested on a Mac.**

- `packaging/windows/launcher.pyw` starts the engine with the bundled `pythonw.exe` and opens it in Edge's app mode
  (its own profile), falling back to Chrome or the default browser. Data: `%LOCALAPPDATA%\Pantheon`.
- `pantheon/oscompat.py` holds what differs between the systems: file locks, "is this process alive", Trash/Recycle Bin.
  `publish/tokens.py` uses Windows Credential Manager; the scheduler uses a Windows scheduled task.
- On Windows the main screen says PC, Credential Manager and Recycle Bin instead of Mac, Keychain and Trash.

### Linux version (Pantheon-Linux.tar.gz)

`.venv/bin/python packaging/linux/build_linux.py` assembles `dist/Pantheon-Linux.tar.gz` on this Mac (about 380 MB;
64-bit Intel/AMD, glibc 2.28+). It downloads, into `build-cache/linux/`: Python 3.12 from python-build-standalone,
manylinux wheels (PyPI) plus `secretstorage` for the keyring, and BtbN's static FFmpeg, each checked against its
published SHA-256. **It can't be run or tested on a Mac.**

- `packaging/linux/launcher.py` (run by the `pantheon` script) opens a Chromium-family browser in app mode, or a tab
  in the default browser. The page pings `/api/ping`; the engine stops once no page is open and nothing is
  processing. Data: `~/.local/share/Pantheon`. First run writes `~/.local/share/applications/pantheon.desktop`.
- Sign-ins: the Secret Service keyring (GNOME Keyring/KWallet) via `secretstorage`, never a file. Trash: the
  freedesktop.org Trash. Scheduler: a systemd user timer, else cron.
  It never replaces the project folder's `com.pantheon.scheduler`.
- Don't run the app and `pantheon` from the project folder at the same time: they use the same ports.
- It is signed ad hoc (no Apple Developer ID), so friends approve it once under System Settings → Privacy &
  Security → Open Anyway. See [docs/INSTALLING.md](docs/INSTALLING.md), which is also in the .dmg as
  "Read me first".

## Use: the main screen

```bash
.venv/bin/pantheon                      # opens http://127.0.0.1:8760
```

- **New recording**: drop one or several videos (they share the agent choices; `app.parallel_recordings` of them,
  2 by default, are processed at the same time and the rest queue), or one long video (or give the path of a file already on this Mac, optionally *moved*
  instead of copied to save disk space), switch agents on or off, and press Start. The screen explains what will
  happen with your choice and blocks impossible ones (e.g. publishing without MERLIN, a 30-minute video with
  ORION off and no time ranges). Your agent choice is remembered.
- **Your recordings**: every job with its agents as chips (done, running, waiting, skipped, failed), the live
  log, Report, Review clips, Calendar, **Change agents** (redoes only the affected steps; approved, edited and
  published posts are kept), Resume, and Move to Trash (cancels the job's unpublished posts).
- **Clips** tab (the number on it = clips waiting): after ORION, each clip is shown with its video. Approve the
  ones you want posted, reject the rest, then press Continue. Approved clips go on to VULCAN and MERLIN, and
  their posts (one per platform) are **approved with them**, so you don't approve each post again; rejected
  clips are deleted, and any posts already made from them are cancelled. From the terminal:
  `pantheon clips <job> --approve 1 3 --reject 2 --go`. Turn this off with `publishing.clip_check: false`
  (or keep the check but approve posts one by one with `publishing.clip_check_approves_posts: false`).
- **Calendar** tab: the publishing calendar and approvals (also on its own: `pantheon dashboard`, port 8770).
  Posts approved with their clip can still be edited, sent back to review or cancelled here before they go out.
- **Review** tab ("Rate clips (ORION)"): rate ORION's picks so it learns your taste and compare VULCAN's finished videos with the original cuts.
- **Report** tab: the run report for a recording.
- The disk meter turns red when space is short; uploads are refused when the video wouldn't fit.

Uploading a video that is already in Pantheon reuses that job (no second copy) and applies your new choices.

## Use: the command line

```bash
.venv/bin/pantheon process ~/Movies/take.mov                     # every agent
.venv/bin/pantheon process take.mov --skip vulcan zeus           # switch agents off for this video
.venv/bin/pantheon process take.mov --skip orion --clips "1:20-1:45, 12:03-12:30"   # your own clips
.venv/bin/pantheon process take.mov --skip merlin                # finished videos only, no posting
.venv/bin/pantheon run <job> --use vulcan                        # switch an agent back on (redoes what depends on it)
.venv/bin/pantheon run <job> --only vulcan                       # run one agent on its own
.venv/bin/pantheon run <job> --redo orion                        # re-run a stage (and resume)
.venv/bin/pantheon list | status <job> | accounts | scheduler status
```

`PANTHEON_DATA_DIR=/Volumes/External/pantheon` keeps all jobs on another drive (the old `GF_DATA_DIR` still
works). The old `gf` command still works for now and does the same as `pantheon`.

### The calendar dashboard

- **Calendar**: month, week and day views; filter by Instagram / YouTube / TikTok; drag a post to another day
  (time stays the same) or edit its date and time; days with too many posts and free preferred slots are marked.
- **Upcoming**: everything still to come, in order.
- **Post details**: video, cover, caption / title / description / tags (editable), publishing setup, the planned
  time and why it was chosen, history, and links to the package and files. Approve, send back, cancel or restore.
- **Library**: every original recording, extracted cut, finished video, package and published link.
- Dashed cards are only planned in Pantheon; solid cards are actually scheduled on the platform.

Review ORION's picks and teach it your taste:

```bash
.venv/bin/pantheon review <job-id-prefix>     # opens http://127.0.0.1:8765: rate clips, mark missed moments
.venv/bin/pantheon feedback <job-id-prefix>   # compares liked / disliked / missed moments on ORION's features
```

Feedback is saved in `data/jobs/<job_id>/feedback/` (it survives ORION re-runs). Once VULCAN has run, the same
page shows the finished videos at the top with a Finished / Original cut switch and a "Match loudness" option.

Output for each job is in `data/jobs/<job_id>/`. Open `10_orion/report.md` to see what was selected, why, what
was rejected, and keyframes. The clips are in `10_orion/clips/`, and the machine-readable contract for the next
stage is `10_orion/orion_output.json`.

VULCAN writes the finished 1080×1920 masters to `20_vulcan/clips/`, with `20_vulcan/report.md` listing every
decision it made per clip and the measurement behind it, and `20_vulcan/vulcan_output.json` for MERLIN. Clips you
rated Skip in the review aren't processed (set `"vulcan": {"skip_review_rejected": false}` to process all), unless
you later approved them on the Clips page: that later decision wins, and the report notes it.

Test without a real recording: `.venv/bin/python tools/make_test_video.py samples/test_performance.mp4`
generates a 112 s synthetic performance with known good sections (two solos) and known traps (dull
passages, a repeated riff).

MERLIN writes per clip `30_merlin/packages/<clip>/{instagram,youtube,tiktok}.json` (exact copy and platform
settings), `cover.jpg` and `copy.json`, and adds the posts to the shared calendar `data/calendar/calendar.json`.
After MERLIN the pipeline pauses at **approval** (⏸) until every post of the job is approved or cancelled in the
dashboard (Mode A). With `"publishing": {"mode": "auto"}` (Mode B) posts are created already approved.

## Config

Optional `config.local.json` (git-ignored):

```json
{ "data_dir": "/Volumes/External/guitarflow",
  "orion": { "min_clip_s": 10, "llm_effort": "high" },
  "vulcan": { "target_lufs": -14, "look": "warm_stage", "framing": "auto", "denoise": "auto" },
  "merlin": { "artist_name": "", "gear": ["Les Paul"], "language": "en", "audience_timezone": "Europe/Istanbul",
              "posts_per_week": "auto", "base_hashtags": ["#guitar", "#guitarist"] },
  "publishing": { "mode": "approval", "clip_check": true, "clip_check_approves_posts": true } }
```

Or env vars: `PANTHEON_DATA_DIR`, `PANTHEON_USE_LLM=auto|always|never` (the old `GF_*` names still work).

## Known limitations (ORION)
- Claude does not hear the audio. It judges from measured features plus keyframes.
- Pitch stats (register, range) get unreliable on very fast passages (≳10 notes/s) and on chords. Note density,
  bends and vibrato on sustained notes are more reliable.
- Pinch harmonics are detected from audio (one high partial ≥24 dB above everything under 1 kHz, ≥1.5 kHz, held
  at a stable pitch). The bar is strict, so it misses some quiet ones rather than mistaking bright notes for squeals.
- Rakes are not detected yet: on a high-gain tone they look like ordinary pick attacks. A detector needs a few
  labelled examples (timestamps) to calibrate against.
- Technique labels beyond that (tapping, sweeps, legato) aren't detected from audio yet. Claude may infer them
  from frames, but only with stated evidence.
- Review feedback is matched to clips by time range, not clip id, and judgements on moments that a re-run no
  longer shows are kept in `feedback/orion_feedback.json` (marked `from_earlier_run`).

## Known limitations (VULCAN)
- One master for all three platforms (1080×1920, H.264, AAC 256 kbps, −14 LUFS, ≤ −1 dBTP). All three normalise
  playback to about −14 LUFS, so separate per-platform versions wouldn't sound different.
- Loudness is a single fixed gain change (loudnorm linear mode): your dynamics and tone are untouched. There is no
  automatic EQ, compression or "enhancement" of the guitar sound; that is the player's tone, not a defect.
- Noise reduction only runs when background noise can be measured in pauses. A continuous take with no gaps
  gets none, because any reduction would remove guitar rather than noise.
- Colour: exposure is only corrected when clearly off; on top of that every clip gets the chosen colour grade
  (`look`: `warm_stage` by default, or `clean_pop`, `moody`, `none`). `looks_preview.png` compares them.
- HDR video (iPhone HLG/Dolby Vision, HDR10) is converted to standard colour (SDR) first (`pantheon/hdr.py`), with a
  curve tuned to match Apple's own converter. Dolby Vision's per-scene data isn't used, only its HLG picture.
- Framing for non-9:16 sources is a fixed crop placed where the hands and guitar move. If no crop keeps ≥80% of
  that movement, the full frame goes on a blurred 9:16 fill instead and the clip is flagged for your eye.
  Landscape guitar shots usually end up as "fit", because the neck spans the width of the frame.

## Known limitations (MERLIN)
- Captions are written by Claude only when you're signed in (`ant auth login`, or `ANTHROPIC_API_KEY`). Without
  it MERLIN uses short templates, flagged in the dashboard. Copy only states what's in your profile (`merlin`
  config) or measured in the clip; gear and names are never guessed.
- Posting times are estimates from 2026 industry studies until account analytics are connected (needs the
  publishing agents and account authorisation). Every planned time says why it was chosen.
- Native scheduling: only YouTube offers it through its API (upload private + `publishAt`). Instagram's and
  TikTok's publishing APIs have no scheduling field, so Pantheon's own scheduler publishes them (this Mac must be
  on and awake at the time). A post is only marked Scheduled once a platform or that scheduler has really accepted it.
- Default cadence: 3 posts a week per platform, different days and hours per platform, at least 20 h between posts
  on one platform, at most 2 posts a day overall, never the same video on two platforms on one day.

## MERLIN: publishing and Pantheon's scheduler

Only posts you approved are sent (Mode A). For each one, at the `publish` stage and on every scheduler check:
- time reached, or you pressed **Publish now** → the platform's publisher posts it;
- time in the future → the platform's own scheduler if it has one (YouTube), otherwise the post is **held by
  Pantheon's scheduler**, which needs to be installed:

```bash
pantheon scheduler install
```

(or **Turn on** in the Calendar's "Scheduler is off" bar; **Turn off** is in the Scheduler badge's details). That adds
a launchd agent for your user (`~/Library/LaunchAgents/com.pantheon.scheduler.plist`, or `app.pantheon.scheduler.plist`
for Pantheon.app via `PANTHEON_SCHEDULER_LABEL`; it asks first). If Pantheon was moved, the Calendar says the scheduler
can't start and offers **Repair** (the same as installing again).
On Windows the same switch creates a Task Scheduler task ("Pantheon scheduler", every 5 min while the PC is on and
awake) that runs `scheduler_tick.pyw` (next to `data/`, or in `PANTHEON_HOME`) with `pythonw.exe`, so no console
window opens; Turn off deletes the task and that file.
On Linux it's a systemd user timer (`~/.config/systemd/user/pantheon-scheduler.{service,timer}`, runs while you're
logged in and the computer is on and awake); without a systemd user session it adds one crontab line tagged
`# pantheon-scheduler` instead, and Turn off removes only that line.
Every 5 minutes while the Mac is awake it publishes what's due, retries temporary errors (5 min → 2 h, max 5
times), checks uploads still processing, and applies changes you made to posts already scheduled on a platform.
`pantheon scheduler status` shows what it holds; `pantheon scheduler uninstall` removes it (held posts go back to "approved").
Check everything without uploading: `pantheon scheduler dry-run` (or the Dry run button on a post).

In the dashboard: dashed = only planned, solid blue = held by Pantheon (this Mac publishes it), solid green =
scheduled on the platform itself or published. Each post shows its link once live, errors with a Retry button,
⏰ when its time passed while the Mac slept, and ⇄ when a change still has to reach the platform. The header shows
each account (from `pantheon connect`) and when the scheduler last ran.

- **Mac asleep or off**: nothing is published then. On wake, posts up to 3 h late are published late; later ones
  wait for you (Publish now or a new time). `merlin.missed_post = "ask"` always asks; `merlin.late_window_hours`
  sets the window.
- **No double posts**: every upload is claimed in the calendar first and written to the job's
  `50_publish/ledger.jsonl` before and after. If an upload is cut off halfway (crash, sleep), Pantheon doesn't
  know whether it arrived: the post is marked failed with "check the app", and is never retried on its own.
- **TikTok** in drafts mode (default): the video lands in your TikTok inbox and you finish it in the app. The
  dashboard has Copy caption, and Mark as posted myself / Dismiss for drafts it can't follow. In direct mode the
  post screen follows TikTok's rules: you pick the audience for every post (no default), comments/duets/stitches off
  until ticked, content disclosure, and TikTok's Music Usage Confirmation.
- A post sent to TikTok drafts shows as **In TikTok drafts**: not published until you post it in the app. Pantheon
  checks every few minutes and marks it published when it appears publicly; otherwise use Mark as posted myself.
- Re-running a job can change what a clip holds (new time ranges, ORION redone, VULCAN on/off). Approved posts whose
  video changed go back to **Ready for approval**. A post already scheduled on YouTube keeps the old video there
  until you cancel it or keep it, and posts already published are left alone.
- Only the platforms you chose for a job get posts. Switching one off later stops them: they're never sent, and
  re-running MERLIN cancels them (posts already on a platform's own schedule stay until you cancel them).
- Settings (`merlin` in `config.local.json`): `missed_post`, `late_window_hours`, `publish_max_retries`,
  `scheduler_interval_min`. Tests: `.venv/bin/python tests/test_merlin_publish.py` (fake publishers, no uploads).
- A dashboard you started before this update must be restarted (Ctrl+C, `pantheon dashboard`) to get these features.

## ATHENA: Instagram Reels publisher

`pantheon/publish/instagram.py` posts an approved calendar entry as a Reel through Meta's official Content Publishing
API (v27.0). Instagram's API has no scheduling, so Pantheon's own scheduler publishes at the planned time (this Mac
must be on, awake and online). First real Reel: 2026-12-13, https://www.instagram.com/reel/Dg51QNdgOEb/

**Your setup (2026-12-13):** **Unified login**, posting as **@barisoksuzoglu**
(`"instagram": {"login": "unified", "account_handle": "barisoksuzoglu"}` in `config.local.json`). The video goes
straight from this Mac to Meta ("resumable upload"): no public link, no Facebook Page. The Meta app belongs to a free
business portfolio. No App Review is needed to post to your own account.

**Connecting:** on Pantheon's welcome page, use the **Instagram** card (fields **Access token**, optional
**Instagram username**). The full step-by-step guide for someone starting from zero (Creator account, business
portfolio, Meta app, Unified login, tester invite, Generate token) is in [docs/connect/instagram.md](docs/connect/instagram.md).
The token is checked with Meta once and stored only in the macOS Keychain (service `pantheon.instagram`). The
alternative in Terminal is `pantheon connect instagram` (same checks); `pantheon disconnect instagram` removes it.
For apps: `connect_form` / `connect_start` / `connect_progress` / `disconnect_app` in `instagram.py`.

**What happens on publish:** check the 24 h post limit (Meta reports 100 for your account) → create a Reels
container (caption, share_to_feed, cover = video frame at `thumb_offset_ms`) → upload the mp4 → wait for processing
(checked every 20 s, up to 5 min, then the scheduler keeps checking) → publish → read the live link. A post is
marked `published` only once Instagram returns its id and link. Retries reuse a finished upload, and Instagram can
publish an upload only once, so a retry can't post twice.

**Checks before upload (also in dry runs):** caption ≤ 2,200 characters, ≤ 30 hashtags, ≤ 20 @mentions; MP4/MOV,
H.264/HEVC, 4:2:0 progressive, 23–60 fps, width ≤ 1,920 px, 3 s–15 min, ≤ 300 MB, ≤ 25 Mbps, AAC ≤ 48 kHz stereo,
index at the start of the file.

**Performance:** `metrics()` reads views, reach, likes, comments, shares, saves, reposts, average and total watch time
and skip rate. Meta says these can lag up to 48 h.

**Other routes the code supports (not used):** `"login": "instagram"` (Instagram Login). Meta takes videos only by
public link there, so Pantheon opens a temporary Cloudflare quick tunnel (`brew install cloudflared`) for the few
minutes Instagram needs, or uses your own host via `public_base_url`, and then `cover.jpg` is sent as the cover.
Meta's dashboard didn't offer this route for your app.

**Known limitations (ATHENA):**
- `cover.jpg` itself isn't sent with Unified login: the API takes a cover image only as a public link. The cover is
  the video frame at `thumb_offset_ms`, which MERLIN sets to the same moment as `cover.jpg`.
- Music from Instagram's library can't be added through the API; the clip's own audio is used.
- The token's lifetime is set in the Meta app's login configuration. If it ever expires, `pantheon accounts` says so
  and posts fail with "run `pantheon connect instagram` again", and nothing is posted twice.

## APOLLO: YouTube Shorts publisher

`pantheon/publish/youtube.py`: YouTube Data API v3 and YouTube Analytics API over plain HTTPS. Your sign-in and
your app's client ID/secret live only in the macOS Keychain (`pantheon.youtube`). Nothing secret is printed,
logged or written to files.

**Setup (once, about 15 minutes):** connect YouTube on Pantheon's welcome page. The step-by-step guide for a
guitarist starting from zero is [docs/connect/youtube.md](docs/connect/youtube.md). In short: make your own Google app
in **Personal mode** (<https://console.cloud.google.com/auth/overview/personal>, type **Desktop app**, Download JSON),
turn on **YouTube Data API v3** and **YouTube Analytics API**, choose the JSON on the welcome page, click Connect and
allow every permission in the browser. Personal mode avoids the 7-day sign-in expiry of "Testing" apps and the
"unverified app" screen, and only the creating Google account can sign in. `pantheon connect youtube` does the same
from Terminal. Disconnecting (welcome page, or `pantheon disconnect youtube`) revokes the sign-in at Google; "forget
app" (or a second `pantheon disconnect youtube`) also removes the client id/secret.

Welcome-page functions in `youtube.py` (HUB routes `/api/connect/youtube…`): `connect_form(cfg)` (one field,
`client_json`, kind `file`), `connect_start(cfg, fields)` → `{"ok", "state": "browser", "url"}` (the loopback
listener runs in a daemon thread; a second start cancels the first), `connect_progress(cfg)` →
`{"state": "browser"|"connected"|"failed", "error", "account", "warnings"}`, and `disconnect_app(cfg, forget_app)`.
During connect Pantheon checks that the channel exists (Brand Accounts: pick the channel on Google's chooser), that
the Data API is on, and warns if the Analytics API is off or the channel isn't phone-verified (needed for custom
thumbnails). A failed reconnect never replaces a working sign-in.

**What happens on publish:** check the 24 h post limit (Meta reports 100 for your account) → create a Reels
container (caption, share_to_feed, cover = video frame at `thumb_offset_ms`) → upload the mp4 → wait for processing
(checked every 20 s, up to 5 min, then the scheduler keeps checking) → publish → read the live link. A post is
marked `published` only once Instagram returns its id and link. Retries reuse a finished upload, and Instagram can
publish an upload only once, so a retry can't post twice.

**Checks before upload (also in dry runs):** caption ≤ 2,200 characters, ≤ 30 hashtags, ≤ 20 @mentions; MP4/MOV,
H.264/HEVC, 4:2:0 progressive, 23–60 fps, width ≤ 1,920 px, 3 s–15 min, ≤ 300 MB, ≤ 25 Mbps, AAC ≤ 48 kHz stereo,
index at the start of the file.

**Performance:** `metrics()` reads views, reach, likes, comments, shares, saves, reposts, average and total watch time
and skip rate. Meta says these can lag up to 48 h.

**Other routes the code supports (not used):** `"login": "instagram"` (Instagram Login). Meta takes videos only by
public link there, so Pantheon opens a temporary Cloudflare quick tunnel (`brew install cloudflared`) for the few
minutes Instagram needs, or uses your own host via `public_base_url`, and then `cover.jpg` is sent as the cover.
Meta's dashboard didn't offer this route for your app.

**Known limitations (ATHENA):**
- `cover.jpg` itself isn't sent with Unified login: the API takes a cover image only as a public link. The cover is
  the video frame at `thumb_offset_ms`, which MERLIN sets to the same moment as `cover.jpg`.
- Music from Instagram's library can't be added through the API; the clip's own audio is used.
- The token's lifetime is set in the Meta app's login configuration. If it ever expires, `pantheon accounts` says so
  and posts fail with "run `pantheon connect instagram` again", and nothing is posted twice.

## APOLLO: YouTube Shorts publisher

`pantheon/publish/youtube.py`: YouTube Data API v3 and YouTube Analytics API over plain HTTPS. Your sign-in and
your app's client ID/secret live only in the macOS Keychain (`pantheon.youtube`). Nothing secret is printed,
logged or written to files.

**Setup (once, about 10 minutes, with the Google account that owns the channel):**
1. Open <https://console.cloud.google.com/auth/overview/personal> ("Personal mode"). It creates a project and an
   OAuth client in one step. Choose client type **Desktop app**, then **Download JSON**. Personal mode lets only
   your own Google account sign in. It avoids the 7-day sign-in expiry of "Testing" apps and the "unverified app"
   screen. It can't be switched to another type later, which doesn't matter for personal use.
2. In APIs & Services → Library, enable **YouTube Data API v3** and **YouTube Analytics API** (if onboarding didn't).
3. Run `pantheon connect youtube`. Drag the downloaded JSON into the terminal (it goes to the Keychain, and Pantheon
   offers to delete the file). Then sign in in your browser and allow the permissions: upload, manage your videos
   (needed to reschedule or cancel), and read analytics.
4. `pantheon accounts` should show `youtube ✓ <your channel>`. `pantheon disconnect youtube` revokes the sign-in. Run it a
   second time to also remove the app credentials.

**What happens on publish:** resumable upload in 8 MB chunks. A dropped connection resumes from the last byte
YouTube confirmed. If the process stops mid-upload, the next run resumes the same session (its address is kept in
the Keychain), so a crash never creates a second video. Pantheon then waits up to 2 minutes for processing,
sets `cover.jpg` as the Short's custom thumbnail, and reports the `youtube.com/shorts/<id>` link. A post is marked
`published` only once YouTube reports the video processed. If YouTube keeps a video private that should be public,
it is reported as "published (private)". An entry that already has a video id is never uploaded again.

**Scheduling:** native. The video is uploaded private with `status.publishAt`, and YouTube makes it public at that
time even if your Mac is off. Moving the time or editing the title/description/tags updates the video in place
(no re-upload). Cancelling keeps it as a private video in YouTube Studio (or deletes it with
`"cancel_action": "delete"`). With `"native_scheduling": false`, Pantheon's own scheduler publishes at the time
instead (the Mac must be awake).

**Checks before upload (also in dry runs):** title 1–100 characters, description ≤ 5,000 characters, no `<` `>`;
tags ≤ 500 characters in total (a tag with a space counts 2 extra); made-for-kids declared; video vertical or
square, ≤ 3 minutes (that's what makes it a Short; `#Shorts` isn't required), with audio; thumbnail JPEG/PNG
≤ 50 MB. Paid product placement is declared `false` explicitly, because since 16 Nov 2026 it no longer defaults to
false.

**Quota (per Google Cloud project per day, reset at midnight Pacific):** 100 uploads (1 unit each, their own
bucket) and 10,000 units for everything else. One post uses about 60 units (thumbnail 50, status checks 1 each),
and a reschedule or copy edit uses 50. When the quota runs out the post is retried after the reset. A channel's own
daily upload limit (not published, varies by channel) is reported and retried later.

**Metrics:** `videos.list` statistics (views, likes, comments; near real time, 1 unit) plus YouTube Analytics
(views, likes, comments, shares, minutes watched, average view duration and percentage, subscribers gained). Analytics
data is typically 48–72 h behind.

**Config** (`config.local.json` → `"youtube"`): `native_scheduling` (true), `set_thumbnail` (true),
`notify_subscribers` (true), `wait_processed_s` (120), `cancel_action` (`keep_private` | `delete`),
`upload_chunk_mb` (8), `redirect_port` (0 = any).

**Known limitations (APOLLO):**
- Google's docs don't say explicitly that `publishAt` scheduling applies to Shorts. The first scheduled post
  confirms it. If YouTube ignores the time, the result says so and the video stays private.
- Custom thumbnails need a verified channel (phone verification). Without one the post still goes out with
  YouTube's own frame.
- A video published with "publish now" may show YouTube's own frame for a minute or two until processing ends and
  the thumbnail is set.
- No `#Shorts` or music-library features: the clip's own audio is used.
- Brand Account channels: pick the channel on Google's chooser while connecting. Personal-mode support for Brand
  Accounts isn't documented; Pantheon refuses a sign-in that has no channel.

**Sources (checked 2026-12-13):** [revision history](https://developers.google.com/youtube/v3/revision_history)
(2 Nov 2026: unaudited uploads no longer locked private; 3 Nov 2026: Shorts thumbnails; 1 Jun 2026: upload quota
bucket), [quota costs](https://developers.google.com/youtube/v3/determine_quota_cost),
[videos resource](https://developers.google.com/youtube/v3/docs/videos),
[resumable upload](https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol),
[OAuth for desktop apps](https://developers.google.com/identity/protocols/oauth2/native-app),
[Personal mode](https://support.google.com/cloud/answer/15549945),
[thumbnails.set](https://developers.google.com/youtube/v3/docs/thumbnails/set),
[Shorts length](https://support.google.com/youtube/answer/15424877),
[Analytics metrics](https://developers.google.com/youtube/analytics/metrics),
[quota audits](https://developers.google.com/youtube/v3/guides/quota_and_compliance_audits) (only needed for more
quota).

## ZEUS: TikTok publisher

`guitarflow/publish/tiktok.py` (Content Posting API, Login Kit for Desktop, Display API). Facts checked against
developers.tiktok.com on 2026-12-13.

**Two modes** (`"tiktok": {"mode": ...}` in `config.local.json`):

| | `inbox` (default): TikTok drafts | `direct`: Direct Post |
|---|---|---|
| What happens | the video lands in your TikTok inbox; you paste the caption, choose who sees it and post it in the app | Pantheon posts it |
| Before TikTok's audit | works; you choose any audience in the app | **private only ("Only me")**, and your account must be set to private while posting |
| Status shown | "Sent to TikTok drafts" (never "published") until the video appears publicly | published / published privately |
| Limits | 5 drafts waiting per 24 h | ~15 posts/day per account |

TikTok's audit (needed for public direct posts) requires a public website, privacy policy and terms, and TikTok's
rules say apps "must not be for private or personal use", so a one-person tool will most likely not pass. Drafts mode
is the practical way to post publicly. TikTok has no scheduling API: Pantheon's scheduler uploads at the planned
time (in drafts mode you then finish the post in the app).

**Setup:** follow [docs/connect/tiktok.md](docs/connect/tiktok.md) (a TikTok **Sandbox** developer app, no review),
then connect on Pantheon's welcome page → **TikTok** (fields *Client key*, *Client secret*, *Your TikTok username*).
`pantheon connect tiktok` / `pantheon disconnect tiktok` do the same in Terminal. Keys and sign-in live only in the
macOS Keychain.

Config keys (`"tiktok"` section): `mode` (inbox|direct), `account_handle` (your @name without @, for post links),
`audited` (true only after TikTok approves an audit), `redirect_port` (8723), `scopes`, `wait_for_status_s` (90),
`chunk_mb` (10).

### Known limitations (ZEUS)
- Drafts uploads carry no caption: copy it from the dashboard. TikTok reports when you've posted a draft; public
  posts then get their link (after TikTok's review, usually a minute). A draft posted non-publicly shows as
  "posted, not public" after 12 h, with no link. A deleted draft can't be detected: dismiss it in the dashboard.
- Sandbox (tested 2026-12-14): `video.upload` works (first real drafts upload succeeded). `video.list` is refused
  (no TikTok view counts) and `user.info.profile` is not granted, so post links use `tiktok.account_handle`.
- Private posts get no id or link from TikTok, and the Display API reports metrics for public videos only.
- Sign-in lasts 180 days (access tokens refresh every 2 h automatically); then run `pantheon connect tiktok` again.
- The TikTok app's Client secret is stored on this Mac (Keychain). TikTok recommends a server, which a personal
  desktop tool doesn't have.
