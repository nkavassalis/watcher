# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed

- **Whole-project logic review fix stack (PRs 1–9, 2026-12-08).** The
  condition edge trigger now keys off the last check that actually
  *evaluated* the page (a timeout between two "in stock" verdicts no longer
  re-sends the alert); re-fits and url edits start a fresh hash baseline and
  the edit sheet only re-fits on a real url/intent change (renaming kept
  throwing the detector away); the rung-4 LLM rescue is onboarding-only via a
  thread-local opt-in (it was firing on every challenged poll, violating the
  zero-LLM poll invariant) and its wall cap now bounds each LLM call; JS
  skeletons are never judged, refitted, or fitted to; onboarding retries
  transient failures (fetch blips, challenges, skeletons, LLM outage) over
  ~7.75 h of backoff instead of landing in `needs_review` on the first
  hiccup, while deterministic failures still go straight to a human; two
  blind strikes must be ≥ min(interval, 1 h) apart and `check_once` is
  serialized per watch (a double-click on check-now could fire an LLM re-fit
  or double-email); the cross-check now rejects specs that are blind on day
  one and needles that only live in theme JavaScript/CSS; condition specs
  require ≥1 present needle; hash watches never diff an outage interstitial
  or a skeleton (that emailed "changed" in and back out); the watchdog runs
  on its own `HealthMonitor` thread with a scheduler-heartbeat stall alarm
  (a hung tick used to silence the alarms meant to report it), health-marker
  writes are compare-and-set; fetches have a total download deadline and a
  size cap (requests' timeout is per read).

- **Thinking-model token starvation.** `chat_json` carried its own
  `max_tokens=1200` that silently overrode `llm.max_tokens`, and the rescue
  passed 200 — a thinking model spent the whole budget on reasoning and
  returned no answer on every attempt (deterministic, not a flake). Both now
  defer to `llm.max_tokens`; `llm.timeout_seconds` default raised 90 → 300
  (thinking models need minutes); budget exhaustion raises a named error
  that says to raise the knob.

### Added

- **Watch health watchdog.** Every state in which a watch cannot possibly
  fire now emails exactly once per episode: `needs_review` (including
  onboarding failure — a watch could sit there silently for days),
  `not_checked` (last check over 2× the user's interval + 2h, host not
  blocked), `blind_streak` (5 consecutive challenged/blocked/error/unreal
  checks), and `shell_only` (a JS-skeleton page while the rendering browser
  is unavailable). Edge-triggered via a per-watch alert column, re-arms on
  recovery, ignores the per-watch email toggle (operational alert), silent
  for paused watches, and never double-mails an episode a re-fit alert
  already announced.

- **Self-healing detectors.** If a condition watch finds neither its "met"
  nor its "not yet" signal on two consecutive real polls (the site redesigned
  around the detector), Watcher marks it stale, re-fits the detector with the
  LLM, and **emails you the outcome** — always, including failures, and
  regardless of the per-watch email toggle. Page outages and bot walls never
  count toward staleness and a re-fit that meets one alerts instead of
  fitting garbage; the old detector survives every failed re-fit; a second
  staleness inside 24 hours goes to `needs_review` for a human rather than
  burning more LLM calls.

- Watches have a display `name`. The onboarding LLM pass auto-guesses one
  (product/page title + intent, <= 60 chars) for unnamed watches; a
  user-typed name always wins and survives re-fits, and clearing it hands the
  name back to the guesser. Additive DB migrations backfill old rows.
- `scripts/setup.sh`: idempotent one-shot setup — venv, both requirements
  files, `core.hooksPath` (a local setting that does not survive cloning),
  `config.json` seeded from the new `config.example.json`, and Playwright
  Chromium ensured via a real launch test (`--no-browser` / `--force-browser`).

### Fixed

- **Thinking models could never onboard certain pages.** A reply budget of
  1200 tokens, all of which qwen3.8-flash-next spent on its chain of thought
  (`finish_reason: length`, zero answer) — the watch died with a misleading
  "flaky reply" error, deterministically, on every attempt. `llm.max_tokens`
  (default 4000) now sizes the budget, budget-exhausted-without-answer
  raises a named error that says exactly that, and `llm.chat` also reads the
  vLLM `reasoning` key when `content` is empty.
- **JS-rendered pages watched a static skeleton.** A 200 whose HTML is big
  but whose visible text is ~nothing (client-side-rendered shell) stopped the
  fetch ladder at rung 0, so a hash watch on a Canada Post tracking page
  reported "no change" hourly for 15 days while the parcel moved and was
  delivered. Shells now escalate to the browser rungs (rendered DOM), with
  the shell as fallback when the browser is unavailable. Also hardened the
  browser-missing fallback in `fetch()` (a broken module no longer escapes
  the "never raises" promise).
- `pytest.ini` was never committed — the seeder's `.gitignore` `*.ini` pattern
  silently ate it, so clones ran the whole suite un-deselected with no `ui`
  marker registered. Now un-ignored and tracked.
- Hermetic `PUT /api/settings` wrote the repo's real `./config.json` — the
  file the live instance boots from — clobbering it with test values
  (2026-11-15). `create_app` now refuses implicit-config writes under
  `WATCHER_TEST_MODE` (set by conftest), fixtures pass an explicit tmp
  config path, and a tripwire test asserts `./config.json` never changes.
- A single flaky LLM reply (empty content from vLLM, seen live 2026-11-15)
  aborted onboarding to `needs_review`; it is now retried once as feedback,
  and `llm.chat` falls back to `reasoning_content` when `content` is empty.
- Settings Save no longer persists an env-provided `llm.api_key` to disk.
- The edit sheet no longer silently clobbers off-preset intervals (e.g. a
  120-min watch created via the API): the frequency select gains the
  watch's actual option instead of snapping to the first preset.

### Changed

- Check verdicts are now human sentences: `not yet — still shows: <needle>` /
  `not yet — waiting for: <needle>` / `yes — found: <needle>` instead of the
  cryptic `blocked by:` / `trigger condition met` (raw needles stay in the
  `matched_json` column for debugging).
- Watch rows label their parts: `WATCHING FOR: <intent>` and `Check daily ·
  last: …`; previously the intent floated unlabelled.
- New edit sheet (✎): change URL, intent, frequency, and the email toggle.
  Changing URL/intent re-fits the detector automatically; manual re-fit is an
  explicit "Re-fit detector" button inside the same sheet (the separate row
  button is gone).

## [0.1.0] — 2026-11-15

Initial release.

### Added

- Watch CRUD: URL + plain-English intent + per-watch check frequency
  (default daily) with email-notify toggle.
- LLM-assisted onboarding: one OpenAI-compatible chat call drafts a
  deterministic detection spec (`present`/`absent` literal needles or
  `hash` mode); a `current_met` cross-check with one feedback round refuses
  specs whose verdict disagrees with the model's own reading of the page.
- Deterministic polling: in-process scheduler evaluates stored specs with
  zero LLM calls; edge-triggered Gmail notifications (dep-free OAuth-token
  send, sparky-style).
- Bot-check ladder: per-host cookie jar → one delayed browser-header retry →
  persistent-context headless Chromium (optional) → consent-rule clicks →
  hard-gated LLM rescue (click-seen-text / wait / give_up only). 403/429
  pauses a host with doubling backoff; challenges keep the user interval.
- Admin web UI (no auth — LAN/perimeter only, see README warning): watch
  list with status glyphs, per-watch check history, check-now / re-fit /
  pause / resume, and a settings panel (LLM endpoint, notify address,
  default frequency) with masked, non-editable secrets.
- Test tiers: 97 hermetic tests (fake fetcher, fake LLM, fake page objects,
  fake Gmail) + 7 Playwright browser tests driving the real app against a
  local stub shop and stub LLM.
