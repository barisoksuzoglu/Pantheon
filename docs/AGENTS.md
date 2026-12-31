# Pantheon agent sessions

Each Pantheon agent has its own Claude Code session, so each one keeps its own context. They work in the same
project folder, and the rules below stop them overwriting each other's work.

## Roster

| Agent | Session | Job | Owns (only this session edits these) |
|---|---|---|---|
| HUB | Pantheon | coordination, shared files, cross-agent decisions, main screen, pass-throughs, report | `pantheon/{config,models,jobs,orchestrator,cli,media,passthrough,report,clips}.py`, `pantheon/app/`, `pantheon/publish/{base,tokens}.py`, `docs/ARCHITECTURE.md`, `docs/AGENTS.md`, README top + Config sections |
| ORION | ORION | analyse recordings, pick the best clips ≤ 30 s, review page | `pantheon/orion/`, `pantheon/review/`, README "ORION" sections |
| VULCAN | VULCAN | audio/video enhancement, 9:16 framing, look, QC | `pantheon/vulcan/`, `pantheon/hdr.py`, README "VULCAN" sections |
| MERLIN | MERLIN | captions, hashtags, packages, schedule, calendar, dashboard, approval, **publish stage + local scheduler** | `pantheon/merlin/`, `pantheon/dashboard/`, `pantheon/publish/stage.py`, `pantheon/publish/scheduler.py`, README "MERLIN"/dashboard sections |
| ATHENA | ATHENA (Instagram) | Instagram Reels publisher | `pantheon/publish/instagram.py`, README "ATHENA" section |
| APOLLO | APOLLO (YouTube) | YouTube Shorts publisher | `pantheon/publish/youtube.py`, README "APOLLO" section |
| ZEUS | ZEUS (TikTok) | TikTok publisher | `pantheon/publish/tiktok.py`, README "ZEUS" section |

Session ids are not listed here, because this file is public: find each other with `ListAgents`.

## Rules

0. **The package folder is `pantheon/`** (`guitarflow` is a temporary symlink to it). Use relative imports only,
   the `pantheon` command (`gf` is a temporary alias), `PANTHEON_*` environment variables, and the name
   "Pantheon" in anything the guitarist reads.

1. **Edit only your own files.** If you need a change in someone else's file, message that agent with the exact
   change and why. They make it, or tell you why not.
2. **Shared files** (owned by HUB): small additions are allowed by anyone *only* when the HUB has agreed. Re-read
   the file right before editing, use small `Edit` replacements (never rewrite the whole file), and tell the HUB
   what you changed. Config sections: each agent may add fields to its own `*Config` dataclass in `config.py`.
3. **Contracts between agents are files**, not memory: `job.json` stages, `10_orion/orion_output.json`,
   `20_vulcan/vulcan_output.json`, `30_merlin/packages/<clip>/<platform>.json`, `data/calendar/calendar.json`
   (always via `merlin.calendar.open_calendar`, which locks it). Changing a contract's shape: message every agent
   that reads it first, then the HUB.
4. **Talking to each other**: use `ListAgents` to see the sessions, `SendMessage` with the name
   or id it shows. Keep messages short and concrete: what you need, which file, by when. Answer messages you
   receive before starting new work. Disagreements or anything the guitarist must decide go to the guitarist in your
   own session (and a line to the HUB).
5. **Never stop or restart a server you did not start.** The guitarist may be running `gf review`/`gf dashboard`.
6. **Security (from the original brief)**: credentials and tokens are handled only through
   `guitarflow.publish.tokens` (macOS Keychain). Never print, log, write to files, put in URLs/messages, or echo a
   token or secret, not even partly. Never type a password; the guitarist signs in in their own browser.
7. **Truthful statuses**: a post is `scheduled` only after the platform (or Pantheon's scheduler) has accepted it,
   `published` only once the platform returns a live post id/URL. Prepared-for-manual is not scheduled.
8. **Mode A** (default): nothing is uploaded unless the calendar entry is `approved`. **Mode B** only when
   `publishing.mode == "auto"` in `config.local.json`, set by the guitarist.
9. **Disk is ~94 % full**: don't create large temporary files outside job folders; clean up what you create.
10. **Git**: the code is on GitHub and the repository is **public**. Never commit `config.local.json`, `data/`, keys,
    tokens or personal pictures. The website files in the root (`index.html`, `privacy.html`, `terms.html`,
    `style.css`, `tiktok*.txt`) are served by GitHub Pages: leave them where they are.

## Publishing contract (ATHENA / APOLLO / ZEUS ↔ MERLIN)

`pantheon/publish/base.py` defines `Publisher` and `PublishResult`. Each publisher implements it in its own file
and registers itself in `PUBLISHERS` there via `register()`. MERLIN's publish stage and scheduler call only this
interface; they never call platform APIs directly. Every publisher must support `dry_run=True` (validate everything,
upload nothing) so the pipeline can be tested without accounts.

Each publisher module also exposes `connect(cfg)` (sign-in in the guitarist's own browser, tokens saved with
`publish.tokens.save`) and `disconnect(cfg)`. The CLI already calls them: `gf connect <platform>`,
`gf disconnect <platform>`, `gf accounts` (uses `auth_status()`). Platform settings go in a dataclass you add for
your platform in `config.py` (tell the HUB), never secrets: app ids/secrets also live in the Keychain.

## Sessions

Since 31 December 2026 each agent has its own standing session again, listed under the "Pantheon" session (the HUB).
Only the HUB builds and installs the app. All sessions share one folder: commit only your own files, by name.
