# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **"Best version to run today" rests on current evidence.** Only the latest release's issues
  were refreshed, so with near-daily releases an older version's evidence stopped about a day
  after it shipped, and "7 days in the field with no widespread breaker" described that first
  day. Each run now re-fetches the candidate's stored issues and searches for new reports
  naming it (about 10 s, no model calls), moving to the next older release if it no longer
  qualifies. A bug fixed in a later release still counts against the older one.
- **A new release is assessed at the next hourly check.** The pause meant for retrying a failed
  run also held back releases that came out within 6 h of the previous version's last run, by
  up to 5 h.
- **A validator reply that never says whether it agrees counts as a failed review.** It used to
  be published as "second model agreed"; now the fallback reviewer takes over. Odd field types
  in a reply no longer stop the run.
- **Archived pages get their fonts back,** and their JSON, llms.txt and past-verdict links work
  (they pointed inside `/archive/`). Applies to pages archived from now on.
- **"Catching up?" goes by version, not date,** so a maintenance release such as 2026.11.34 is
  no longer listed as newer than 2026.12.16.
- **The RSS feed announces a version once per answer,** not again on every re-assessment. Feed
  readers will show the current items as new one last time.
- "Operating system: macOS" in a bug report reaches the analyst intact; the prompt-injection
  filter used to cut "system:" out of it.
- A failed run no longer appears in `run-log.json` with the previous run's cost and verdict.
- The sitemap leaves out the current version's snapshot, which names the homepage as its
  canonical address. The footer no longer says "community chatter": the page reads reactions
  and comments on GitHub issues, nothing else.
- **Older archived pages get their fonts and links back.** Pages archived before this release
  looked for fonts, `latest.json` and other archived pages in the wrong folder. The next
  publish repairs them.

### Removed
- Unused code: `github.has_token`, `github.version_relevant`, `lib.sanitize_for_html`,
  `PipelineTimer.remaining`, `SourceStatus.has_failures`, `config.REPO_PATH`, the old
  `var DATA` page contract, a JSON-parsing fallback the main parser already covers, two page
  helpers and seven CSS variables.

### Changed
- **DeepSeek writes the assessment and `glm-5.3-flash` reviews it; they traded places.** The
  writer is now `~deepseek/deepseek-flash-latest`, which moves to each new DeepSeek Flash
  model without a code change; if one fails, the backup writer steps in as before. On one real
  payload, three runs of each order published the same verdict, but the new order took 2–3
  minutes instead of more than 4 and its first drafts were steadier (15 of 15 the same verdict,
  against 7 of 8). Both models caught 20 of 20 planted mistakes as reviewer. Cost stays at
  about $0.02 a run.
- **Longer replies are allowed** (64,000 tokens, was 32,000): one DeepSeek draft came within 7%
  of the old limit, and a reply that hits it is lost.
- **The log and `usage.json` record which model actually answered.**
- **`deploy/provision.sh` can set the site up on a box that serves other sites.** The site's
  Caddy settings now go in their own file, `/etc/caddy/sites/<domain>.caddy`, and the main
  `/etc/caddy/Caddyfile` becomes one line that imports that folder. The script replaces the
  main file only when it is Caddy's sample or this site's own older one, and stops otherwise.
  It now checks the settings with `caddy validate` before reloading, on their own and with
  the other sites. Nothing changes for an existing box until the script is rerun.

## [1.3.10] - 2026-11-10

### Changed
- **The green run summary reaches the alert channel only when the page's answer moves:** the
  first published run of a version, or a verdict that differs from that version's last
  published one. The summary now says which ("— new version", "— verdict ✅ → ⚠️").
  Re-assessing an unchanged verdict every 8–48 h had come to about 37 summaries in two weeks
  of near-daily releases. Problems are unaffected: blocked, failed, cost, slow-call and
  continuity notices still go out on every run, and a quiet run notes "🔕" in the journal.
- **The icon wears the Plum Comet Labs look.** Same claw and status dot as before, now on the
  studio's dark rounded tile with its gradient rim: the claw in the blue-plum-pink gradient,
  the dot glowing gold like the comet's head. `web/logo.svg` (now a 64-unit tile) is still
  the one source; the favicon set, the full-bleed touch icon and the share card
  (`web/og.png`, 256 colours via libimagequant so the small logo keeps its colours) are
  re-rendered from it. The header shows the tile itself instead of a white claw in a teal
  circle. The badge keeps its plain claw.
- **The page wears the Plum Comet Labs look ("Comet"), like plumcometlabs.com.** Deep space
  with a still starfield and the studio's comet over the top of the page, in CSS only (the
  live, pointer-following comet stays on plumcometlabs.com, so this page stays light); the
  studio's fonts (Unbounded for headings and the status word, Space Grotesk for text, both
  self-hosted); glass cards, pink and plum accents, a gold focus ring.
  The answer is one column: the status word, much bigger, in its verdict's own gradient,
  then the meta line as pills and two buttons ("See why", "Pick your setup"); the setup card
  moves below it. Sections carry the studio's numbered labels, the header turns to glass on
  scroll and links to the studio, and the footer ends with the studio's row (About, Source,
  Discord). The verdict colours, every class and id the scripts use, and the page's order
  are unchanged.
- **One dark theme.** The light theme and its toggle are gone, as on the studio's site.

## [1.3.9] - 2026-09-21

### Changed
- **The validator seat moves to `deepseek/deepseek-v4.1-flash`, and it finally has a
  fallback.** Three of the last four runs published without a second-model review: the
  validator (`upstage/solar-pro4`) returned an empty reply once, then hit the 600 s
  wall-clock cap on two runs in a row while its endpoint was listed at 99.5% uptime — and
  with no second reviewer behind it, one bad call was enough to ship the analyst's read
  unreviewed. Replayed against that day's real collect, solar burned its entire 32k output
  budget reasoning and returned no content once, and needed 121–508 s when it did answer. In
  the same seeded-defect A/B (ten planted errors, a clean pass and a corrected sample),
  deepseek-v4.1-flash caught 10/10, raised no material flag on the corrected sample and
  finished 16 of 16 calls in 16–59 s, at about half a cent a call. Its calls carry a provider
  allowlist (`config.VALIDATOR_PROVIDER`: first-party, then two probed hosts, OpenRouter's
  pool fallback off) because the model fans out over 22 hosts, the same long tail that served
  the analyst's trickling and empty replies two weeks ago.
- **A validator call that fails, or a reply that can't be parsed, now hands the review to
  `config.VALIDATOR_FALLBACK_MODELS`** (`qwen/qwen3.7-plus`, the seat's previous holder and a
  fourth distinct provider, 10/10 in the same A/B). Only when every seat fails does the run
  publish flagged as unreviewed, exactly as before. A seat that was billed for an unusable
  reply is logged as discarded spend; a call that never completed is not counted.
  `assessment.json` names the model that actually reviewed, and `latest.json` gains
  `review.validator_fallback` so a fallback review is visible from outside the box.
  532 pytest.

## [1.3.8] - 2026-09-21

### Fixed
- **An environment variable in an issue title can no longer get every model reply thrown
  away as "XSS".** The assessment validator screens free text for inline event handlers, and
  that screen was a bare `on\w+\s*=` — no word boundary, no notion of what a handler is. It
  matched `ONS=` inside `OPENCLAW_ALLOW_OLDER_BINARY_DESTRUCTIVE_ACTIONS=1`, the variable
  named in the title of one of v2026.9.5's top-ranked issues, so any reply that quoted it was
  rejected as schema-invalid: the analyst's, the fallback model's and the refinement alike.
  Four scheduled runs in a row were hit — two published without the validator's corrections,
  one was written by the fallback model, and one failed outright when both models quoted the
  variable, leaving the page stale for sixteen hours. The same shape sits in `config=`,
  `connection=`, `context=` and `reasoning=`. The page is XSS-safe by construction (every
  field enters the DOM as text and the server-rendered fields are fully escaped), so this
  screen is a backstop where a false negative costs nothing and a false positive costs a
  run. It now needs `on` to start a word and to be followed by a real DOM event name; a bare
  `onerror=`, a handler inside a tag and a quoted attribute breakout are all still caught,
  as are `<script` and `javascript:`. All five rejected replies, kept by the forensics added
  in 1.1.1, validate clean. 525 pytest.

## [1.3.7] - 2026-09-21

### Fixed
- **A bot-only `impact:*` label can no longer hand back the bot's priority discount.** A P
  label the upstream triage bot applied with no human behind it counts one level lower. But
  the same triage pass also applies `impact:crash-loop` / `impact:data-loss`, and the words
  "crash" / "data-loss" inside those names matched the breakage keywords: a bot P0 dropped
  to high and was bumped straight back to critical — and the evidence gate counts every
  critical as a credible blocker, whoever stands behind it. On v2026.9.5 all 60 listed
  issues carried bot-only priorities, no issue had more than one 👍, and most of the gate's
  "credible" blockers were credible only through that pair of bot labels — the opposite of
  what the gate promises. Beside a bot-only priority an `impact:*` label now only floors at
  high. A `regression` / `bug:crash` label still bumps; so does the impact label when a
  person applied or took on the issue, or when provenance is unknown (trusted, fail-closed).
  Side effect, intended: a bot P2 with `impact:crash-loop` / `impact:data-loss` now reads
  high like every other serious harm area, instead of medium — the bump branch used to
  pre-empt the floor, so adding a crash-loop label could *lower* an issue. Replayed on one
  fixed scout of v2026.9.5 (170 issues, 151 bot-only): criticals in the top 60 go 9 → 3 and
  the gate from ⚠️ on 10 blockers to ⚠️ on 4 (two `regression`s, one `bug:crash`, one with
  real comment traffic); the six that leave are single-reporter reports with 1–3 comments,
  still listed at high. 510 pytest.

### Changed
- **README: gate update automation on `.status.key`, not `.recommendation`.** The recipe told
  scripts to update when `.recommendation` is ✅ — but inside the early-read window that field
  already carries the early read, and a day-0 ✅ only means nothing has been filed yet. Both
  times a release's first read was ✅ it lasted one run and the release ended at ⏸️, so the
  "strict" recipe would have installed both. `.status.key` is `wait` inside that window and
  `update` only for a ✅ past it; the permissive variant allow-lists `update` and `care`.
  Docs only — the API is unchanged.

## [1.3.6] - 2026-09-20

### Fixed
- **A feature request is no longer counted as a blocker because of an `impact:*` label.**
  The scout drops feature requests, with one backstop: an issue carrying a
  guaranteed-severity label was never treated as a feature, so a mis-titled breakage could
  not be lost. That list included the serious `impact:*` labels — but those name a harm
  *area*, and the upstream triage bot puts them on feature requests that merely touch the
  area. On v2026.9.5 a "[Feature]:" request tagged `impact:auth-provider` (P2, no
  reactions) was floored to high severity and sat in the evidence gate as one of three
  credible blockers; a second one tagged `impact:security` was on the page at high. With
  enough 👍 such a request would have met the widespread trigger and held a release at ⏸️.
  Now only a defect label — `regression`, `bug:crash`, `P0`, `P1` — overrides a feature
  title or label; every `impact:*` label keeps its guaranteed search. The ledger re-applies
  the filter to what it already stores, for every version (the best-version pointer counts
  the older versions' rows), so records admitted under the old rule leave on the next run
  instead of staying forever — nothing else revisits them once the scout stops returning
  them. Replayed on the live payload: 50 issues → 48, gate ⚠️ on two blockers instead of
  three. 509 pytest.

## [1.3.5] - 2026-09-19

### Fixed
- **A fresh release never shows a green light.** v2026.9.5 was the first release to earn a
  ✅ while still hours old, and the page contradicted itself: "Too new to call" stood over
  "so this is an early read: safe to update", an evidence-gate chip reading "Safe to update",
  eleven green platform ticks, and a setup panel headed "Safe to update" whose own text said
  the setup could not be cleared yet. The wait state had only ever been seen over a ⚠️, where
  the same words read as a caution. A fresh ✅ is the absence of bad news so far, so every
  surface that prints a verdict word now prints the wait word for it: the hero sentence says
  how many reports name the release and that none is a credible blocker yet — an early read,
  not an all-clear; the gate chip reads "No credible blocker yet"; the platform tiles, the
  setup panel and the per-component line show the hourglass in the info tone; the badge and
  the feed's current item read "too new to call"; the server-rendered verdict line, the
  structured-data answer and the llms.txt status line say "no credible blocker so far, not
  an all-clear yet". The rule is one function on each side (`verdict.shows_wait`,
  `shownVerdict` in the client) and is display-only: the recommendation in `latest.json`,
  the evidence gate and the per-setup softening rules are untouched, and a fresh ⚠️ or ⏸️
  keeps its own word everywhere. 507 pytest / 62 page UI checks.

## [1.3.4] - 2026-09-12

### Fixed
- **A thesis split into bare strings no longer sends the run to the fallback model.** Two
  analyst calls since 1.3.3 (2026-09-10 and 09-11, both served by the model's first-party
  host) wrote a complete, correct assessment but emitted the multi-paragraph `thesis` as
  consecutive strings — `"thesis": "para 1", "para 2", "para 3",` — so the document was not
  JSON. The strict parse failed, the brace scan returned the first sub-object that parsed
  on its own (`evidence`), the schema check rejected it, and minimax wrote the run at up
  to five times the cost. The JSON extractor now folds a bare string sitting in key
  position into the string value before it, joined with a blank line, before its other
  repairs. The fold is narrow — only after `,` inside an object, only when the previous
  value was a string; array elements and a bare string after a number or a nested
  container are left alone, so real garbage still fails closed. Both raw replies from the
  box become valid assessments with this fold alone. The 2026-09-08 reply that 1.3.3 was
  written for had the identical symptom; its text was not kept, but it was almost
  certainly the same shape — a model habit, not a host defect, so the host allowlist
  (kept: it did remove the empty-reply and `finish_reason=error` hosts) never addressed it.

### Changed
- The thesis hint in the analyst and refinement prompts says the 2-4 paragraphs are ONE
  JSON string, with the paragraphs separated by `\n\n` inside it, never as extra strings
  after it.

## [1.3.3] - 2026-09-09

### Fixed
- **A model reply that parses but isn't an assessment no longer blocks the page.** On
  2026-09-08 a refinement call came back as well-formed JSON with no recommendation,
  headline or thesis. It was accepted, the deploy guard refused the result ten minutes
  later, and the last good page stood for twelve hours. Such a reply is now a failed
  attempt where it happens: the analyst step moves on to its fallback model, the
  refinement step keeps the validated first pass, and the raw text is kept in
  `data/parse-failures/` like an unparseable reply's is.
- **A run the deploy guard refuses is reported as one.** The channel used to get the green
  run summary (with a `?` for the verdict) and nothing else. It now gets a 🛑 "assessed but
  NOT PUBLISHED" notice naming the reason, and the green summary only goes out for a run
  that actually changed the page.

### Changed
- **The analyst's calls are pinned to an allowlist of hosts.** glm-5.3-flash's OpenRouter
  pool had grown from two hosts to twenty, and the box's usage log split cleanly: every
  failure in the 09-08/09 window (an empty reply, a `finish_reason=error`, the JSON above)
  came from the long tail, while Z.AI, NextBit and Novita had a clean record. The analyst
  and refinement calls now try those three in that order with OpenRouter's own fallback
  off; anything they can't serve goes to the fallback seat as before.
- The refinement step's journal header names its trigger — "validator disagreed", or
  "validator agreed but flagged a material mis-tag" — instead of always saying the former.

## [1.3.2] - 2026-09-05

### Changed
- **The status word is set in Instrument Serif.** The A/B from the type phase, decided:
  "Safe to update", "Update with care", "Skip this version" and "Too new to call" now read in
  an editorial serif (Instrument Serif, regular, a 14 KB latin subset shipped with its OFL
  text and preloaded), at 1.16× the display size so it holds the same line, against the
  grotesk everywhere else. Nothing else on the page changes. README heroes re-shot.

## [1.3.1] - 2026-09-05

### Changed
- **The page comes alive as you scroll.** Sections used to fade in as whole blocks, and only
  during the first two seconds after load; after that nothing moved. Now a section fades in
  when it reaches the viewport, and the things inside it arrive one by one, 40 ms apart, as
  they scroll into view: the stat tiles, the why cards, the flip-condition tripwires, the
  analyst's paragraphs, the evidence cards, the component rows and both meter grids (each
  meter fills as its own card appears), the trends charts, the changelog rows, the
  track-record rows, the timeline entries and the known-issue rows — including rows that
  appear later through a filter or a tab switch. The safety net is visibility-based instead
  of a global timer: without IntersectionObserver everything shows at once; anything on
  screen the observer missed is revealed 1.8 s after render and after every scroll or resize;
  focusing a control reveals its row; printing reveals the whole page. Reduced motion still
  turns all of it off, and screenshots and the contrast audit run with it off.

## [1.3.0] - 2026-09-05

The premium craft pass: four phases on the page's type, motion, brand and charts, a contrast
audit that now runs as a test, and the client rebuilt as Svelte components compiled into the
template. The DOM contract, the data keys and every public surface (JSON, feed, badge,
llms.txt) are unchanged.

### Changed
- **The page client is now Svelte** (design pass, phase 5 — an architecture change with the same
  page). The 2,100-line hand-built client is a set of Svelte 5 components under `web-src/`
  (Hero, Setup, best version, Why, flip conditions, the evidence toggle with its tabs, Impact,
  Changes, Trends charts, track record, history, the issues list) over plain modules for the
  verdict machinery, formatting, chart geometry and state. Vite compiles them into one inline
  script that `tools/build.py` writes into the template between marker lines; the deploy box
  still needs only Python, the served page still loads nothing external, and archives stay
  single files. The DOM contract is unchanged: a structural diff of the rendered page against
  the previous client is identical at rest and with the evidence open, screenshots are
  pixel-identical across the standard set, and every suite passes untouched. `package.json` and
  the lockfile are committed (pinned toolchain, `npm ci`); CI gained a `client-build` job that
  rebuilds the bundle and fails when the template has drifted from the source.
- **Charts, light theme, contrast (design pass, phase 4).** The Trends charts draw
  monotone-cubic curves (through every run, never overshooting; stacked severity bands are
  clamped so they can't cross) over gradient area fills, with quieter dotted axes, legends as
  chips, the tracking-cap line as a tagged annotation, and one shared hover tip per chart —
  date, each series' value and the version assessed, snapped to the nearest run. Impact
  meters carry a tone gradient with an end cap; the verdict-by-component line is a compact
  table (glyph · component · verdict · count). The light theme gets its parity pass: glass on
  paper, a softer mesh, shadows tinted toward the page's blue. A **contrast audit** is now a
  browser suite (`tests/browser/contrast.test.js`): it samples every visible text run on the
  rendered page in both themes and asserts WCAG AA (4.5:1, or 3:1 for large text) — 232 runs
  per theme at this release, all passing; the browser suites share a fixture module.
- **Brand (design pass, phase 3).** One logomark for everything: a lobster claw drawn as an
  open C — a thick upper jaw, a thinner lower one, a hinge at the wrist — holding the status
  dot, on a dark rounded tile. `web/logo.svg` is the source; the header mark, the favicon
  set (`favicon.ico` 16/32/48, `logo-16/32/64/512.png`), the touch icon and the badge's mark
  are the same geometry, and the PNGs are rendered from the SVG by the screenshot tool
  (`tools/shot.cjs … --transparent`). The share image `web/og.png` is now a screenshot of
  `tools/og-card.html` — the page's fonts, mesh, mark and verdict glyphs — so it follows the
  design system and is reproducible with one command. The badge takes the page's card colour
  for its label segment, the claw mark in the accent, and verdict tones deepened for white
  text (`#1f8a5b` / `#a8782a` / `#c4404f`). README heroes re-shot from the new page.
- **Motion (design pass, phase 2).** One small vocabulary: an out-quint ease for settles,
  a spring (`linear()` where the browser has it, out-quint otherwise) for lifts, three
  durations (120 / 200 / 420 ms). The entrance is orchestrated — eyebrow and title, then the
  answer with a spring, then the line and the meta line, the setup card rising alongside with
  its tiles cascading 30 ms apart, the bento row last. The stat numerals count up the first
  time they render (a registered CSS integer interpolated from a starting style; the tile's
  real value stays as text, so nothing that reads the page sees a difference). Cards and tiles
  lift with a shadow on hover, compact controls press down for a beat, one focus-ring token.
  The long-tail tab switch goes through the View Transitions API where it exists (a root
  crossfade; nothing is named, so no thousands-of-pixels panel is ever snapshotted), with the
  same synchronous path otherwise, for the initial tab and for deep links; the evidence toggle
  stays synchronous and lets its sections fade in as before. `prefers-reduced-motion: reduce`
  still turns every animation, transition and view transition off, and nothing is gated on an
  animation finishing.
- **Type system (design pass, phase 1 — ships as 1.3.0-pre).** The page's text is now set
  in Inter (self-hosted, variable weight and optical size, the subset staged in the previous
  entry), with Space Grotesk kept for the status word, version numbers, titles and tiles. A
  metric-matched fallback (`Inter Fallback`, Arial re-proportioned with `size-adjust` and the
  ascent/descent overrides) means the swap to the web font moves nothing on screen; only the
  text face is preloaded. One six-step text scale, line-height by role (display / body / UI),
  optical sizing on, tabular numerals wherever figures line up. Body copy grows to 16 px.
- **Verdict glyphs of our own.** The four verdict marks (safe / care / skip / too new) are now
  inline stroke SVGs drawn in the page's icon language and tinted by their surface's tone,
  in the hero mark, the platform tiles, the best-version chips, the per-setup badge and rows,
  the verdict-by-component line, the track-record paths and the past-verdicts timeline. The
  emoji stays in the DOM as visually hidden text beside each glyph — it is the data key shared
  with the JSON API, llms.txt, the badge and RSS, and the browser suites read it back unchanged.
- **Less chrome.** The hero's chip row is one quiet meta line (confidence · fix staged ·
  second-model review · evidence gate) with the review expander kept; uppercase mono labels
  are down to three roles (the hero eyebrow, section kickers, table heads) and every other
  label is sentence case in the text face; platform tiles carry their tone in the glyph and a
  2 px bar behind a hairline border; the header's "release health" tag is gone; more air
  between the answer, the bento row and the evidence toggle. Blur surfaces drop from three to
  two.

### Added
- `tools/preview.py --css FILE` injects an override stylesheet into the preview for A/B variants.
- **Dev tooling for the design pass** (nothing here ships in the page). `tools/preview.py`
  builds `web/proto/preview.html` from the real template plus a real payload (the live
  `latest.json` by default) through render's own injectors; `tools/shot.cjs` screenshots it
  with puppeteer-core and a system Chromium (viewport, device-pixel ratio, theme, evidence
  open/closed, scroll and click targets, animations off by default; fails on an uncaught page
  error); `tools/subset_font.py` cuts a variable font down to a self-hosted woff2. The
  subsetter needs the new `requirements-dev.txt` (fontTools), which the deploy box and CI
  never install. All three are documented in `tests/browser/README.md`.
- **Inter staged, not yet used.** `web/fonts/Inter-var.woff2` — Inter 4.1, variable
  (weight 400–800, the whole optical-size axis), latin plus the everyday slice of
  latin-ext, 63 KB — with its OFL text next to it, ahead of the type-system work. The page
  does not reference it yet. Space Grotesk's OFL text now ships next to its woff2 as well.

## [1.2.0] - 2026-09-03

### Changed
- **The look.** A new design system for the answer-first page 1.1.0 introduced. A
  floating glass header carries section links (Answer · Best version · Why · Evidence)
  that light up as you scroll. The answer is set in the open, on a verdict-tinted mesh
  canvas with a fading dot grid: the status word large, in a gradient of its verdict
  colour, next to its glyph; beside it the per-platform strip becomes a **platform
  matrix** card — one tile per platform and channel with its verdict at a glance, a
  colour bar for the tone, an accent ring when picked. The best-version card and the
  "why" pair sit side by side as a bento row on desktop; the flip conditions read as a
  numbered grid; the long-tail tabs are a segmented control; cards, meters, issue rows
  and tiles share one translucent-surface recipe with a hairline top highlight. The light
  theme is reworked to match. Motion is a staggered fade-in of the answer and a pulse
  on the eyebrow dot, both behind `prefers-reduced-motion`. No new dependency or asset:
  the page is still one self-contained HTML file with the self-hosted Space Grotesk.
  Every id and class the client JS, the SSR fallback and the browser suites address is
  unchanged, so the suites pass untouched (496 pytest / 31 per-setup / 56 page UI).
- README screenshots re-shot from the new page.

## [1.1.1] - 2026-09-02

### Fixed
- **A model copying a Windows path into its JSON took the whole run down.** Issue
  #136123's body carries `C:\Users\…`; the analyst *and* the fallback both wrote it into a
  string verbatim, `\U` is not a JSON escape, both responses were rejected, and the
  scheduled run failed with nothing to publish (the last good page stood). `extract_json`
  now repairs the two defects strict `json.loads` rejects outright — a backslash that begins
  no escape sequence (doubled, text kept verbatim) and a raw control character inside a
  string — but only after a strict parse has failed, so well-formed output is never
  rewritten. The brace scan that isolates the document from surrounding prose now tries
  every `{` start (bounded) instead of only the first, so a quoted `${ENV_VAR}` placeholder
  in leading commentary can't hide the real object, and an inlined `<think>…</think>`
  block (a host that puts the reasoning in `content`) is dropped before parsing. Garbage
  still fails closed.
- **Parse failures are now diagnosable.** The full text of any response `extract_json`
  rejects is kept under `data/parse-failures/` (newest `config.PARSE_FAILURE_KEEP` files);
  until now the journal carried only the reason and the error dict a 1,000-char head. Every
  usage record also carries the OpenRouter host that served the call (`provider`) and why
  the generation stopped (`finish_reason`) — a failure that only ever happens on the
  production box, on a model fanned out over twenty hosts, was unreadable without them.

## [1.1.0] - 2026-09-02

The answer-first release. User feedback on 1.0 was blunt: too much data to navigate,
and in nine assessed releases the page never once named a version as safe. Both are
structural, so this release changes what the page *is*, not just how it looks.

### Added
- **Deterministic evidence gate** (`openclaw_status/verdict.py`): the verdict now starts
  from a floor computed in code — open high/critical issues confirmed for the version
  that a person or the community stands behind. ✅ is the expected verdict when the
  gate is clear; the analyst may only be *more* cautious, with a cited
  `gate_departure_reason` (new schema field), and the pipeline enforces the floor after
  the model answers. Persisted in `assessment.json` and published as `evidence_gate`.
- **Best version to run today** (`recommended_version` in `latest.json`, `llms.txt`, SSR
  and the page): the newest assessed release that has been in the field ≥ 7 days,
  wasn't rated skip, and shows no widespread breaker in its own ledger — so the site
  always names a concrete version, with a pinned `npm install` command.
- **Plain-language `status`** (`update` / `care` / `skip` / `wait`): "Too new to call"
  replaces the verdict word inside a release's fresh window; the wait state carries the
  early-read label it stands in for.
- Tests: `tests/test_verdict.py` (26) plus gate/floor/departure coverage in the agent
  and render suites; the page UI suite grew to 56 checks.

### Changed
- **The page.** The hero is the answer: a status word, one sentence naming which
  platforms should wait, and a **per-platform verdict strip** (the conservative
  per-setup verdict rendered for every surface) that doubles as the setup picker.
  Then the best version to run today, a "why" pair (credible blockers vs. what the
  release brings), and the flip conditions. Everything else — full reasoning, the
  second-model review, metric tiles, Impact meters, changelog, Trends, track record,
  past verdicts and the filterable known-issues list — sits behind one "Show the full
  evidence" toggle. Desktop page height dropped from ~6,600 px to ~2,500 px, mobile
  from ~10,600 px to ~4,300 px. The signal panel (gauge, platform sparkbars, risk
  sparkline), the fresh-release banner and the old "safest version" bar are gone;
  their facts moved into the answer.
- **Analyst rubric.** ⚠️ is no longer "the honest default": rule 15 and the
  recommendation guidelines now start from the Evidence gate, and the validator flags a
  departure from it with no cited reason as a logical error. The headline is asked for
  as one plain sentence ≤ 140 characters (it is now the hero's analyst line).
- One name per verdict on every surface, sourced from `verdict.STATUS`: **Safe to
  update / Update with care / Skip this version** (badge, RSS, llms, SSR, page).
  "Update now" and "Update with precautions" are retired spellings.

### Fixed
- In single-call mode the recorded `primary_recommendation` could be rewritten by a
  later in-place edit of the same dict; the model's first read is now captured up front.

## [1.0.0] - 2026-07-09

The first stable release. OpenClaw Status watches the
`openclaw/openclaw` repo, scouts and scores post-release bug reports, has two
independent LLM providers argue out a verdict, and renders a single decision
page — "should you update?" — plus machine surfaces (`latest.json`, `feed.xml`,
`badge.svg`, `llms.txt`, SSR + JSON-LD). It self-hosts on Ubuntu via `deploy/`
(a systemd tick timer + Caddy auto-HTTPS).

A full pre-1.0 release-gate review (33 findings) has been addressed — the changes
below.

### Added
- MIT `LICENSE` + README License section, this `CHANGELOG`, and an
  `APP_VERSION` / `__version__` constant surfaced as `latest.json`'s `app_version`.
- CI now runs the Node browser suites (per-setup verdict + page UI) on a
  Node+Chromium job, gating merges — the client runtime was previously untested
  in CI.
- Test coverage for the render happy path + all sibling artifacts, `collect()`
  end-to-end and the npm/clawsweeper fetchers, and the CLI wrappers/dispatch.
- `issues_capped` in `latest.json`: `true` when the known-issues list is
  saturated at the per-version ledger cap; the page, llms and SSR count
  surfaces then read "60+" so a pinned count doesn't read as "nothing new".

### Security
- The inline assessment-data `<script>` now escapes every `<` (not just `</`),
  closing a `<!--<script` breakout in a hostile GitHub issue title that could
  break the page. XML surfaces (feed/sitemap/badge) strip XML-illegal control
  bytes. Clawsweeper record fields are sanitized before the analyst prompt.
  `llms.txt` frames third-party text as data, not instructions.

### Fixed
- Verdict correctness: a wholly-failed issue scout now fails closed instead of
  reading as a clean release; `parallel_fetch` can't miscount coverage on a
  duplicate query; the ledger no longer truncates severity-bearing labels; a
  component-only, platform-empty blocker no longer false-spares a stack (server
  + client); the channel regex no longer false-fires on ordinary prose; the
  guaranteed-inclusion scout no longer drops a severe issue as a "feature".
- Cost/robustness: every billed LLM attempt is logged (non-string output and
  unparseable refine no longer drop spend); the pipeline lock race is closed and
  atomic writes are crash-durable; a corrupt etag cache degrades gracefully; the
  archive snapshot is best-effort (can't freeze the live page); the new-release
  scheduler backs off to bound a runaway.
- Frontend/consumer: the copy-link chip shares the actual picked stack; the
  per-component verdict is exposed to assistive tech; the documented permissive
  update-gate recipe is fail-closed.

### Changed
- `requirements.txt` dependencies are upper-bounded to block a breaking major.
- Docs corrected: PAT scope (`Contents: Read-only`), the adaptive cadence
  (8/12/24h), the webhook payload key, and the module layout.

[1.0.0]: https://github.com/camilla-oclm/openclaw_status_app/releases/tag/v1.0.0
