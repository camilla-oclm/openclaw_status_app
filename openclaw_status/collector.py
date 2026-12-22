"""
Data collector. Reads everything from the GitHub API (issues + releases, via the
token) plus the npm registry and the public Clawsweeper-state repo. Outputs
raw-data.json. No third-party data brokers.
"""

import json
import re
import sys
import time
import urllib.request

from openclaw_status import config, github, release_changes
from openclaw_status.lib import (
    sanitize, save_json, load_json_or, norm_rec, notify, now_iso, version_from_release,
    PipelineTimer,
)


def _refresh_ledger_issues(version: str, issues: list, release_date: str) -> list:
    """Re-fetch the current version's stored ledger issues the scout didn't return
    this run, so scout-wins re-derivation reaches ALL of them.

    The scout's searches are gated on `created:>=release_date`, so a stored issue
    created before the release (or one past every search's top-N) is otherwise never
    re-scouted: its labels, priority provenance, version match and engagement freeze
    at their stored state — and because severity fails closed on missing provenance,
    those frozen records would outrank freshly-rescored ones at the ledger cap
    forever. One extra batched GraphQL call heals them every run.

    Same admission filters as the scout (open, non-stale, non-feature). A failed
    batch (None) refreshes nothing — records keep their stored state, as today.
    """
    from openclaw_status import ledger
    seen = {i.get("number") for i in issues}
    stored = ledger.load_ledger().get(version, {}).get("issues", {})
    missing = [int(k) for k in stored if int(k) not in seen]
    if not missing:
        return issues
    nodes = github.fetch_issues_by_number(missing[:config.LEDGER_MAX_ISSUES_PER_VERSION])
    if nodes is None:
        print(f"  ⚠ ledger refresh unavailable ({len(missing)} stored issues keep last state)",
              file=sys.stderr)
        return issues
    refreshed = []
    for node in nodes:
        # Closed issues flow through too — the ledger needs to LEARN they closed
        # (completed → relief discount; not-planned/duplicate → dropped at merge).
        labels = [l.get("name", "") for l in (node.get("labels") or {}).get("nodes", [])]
        if "stale" in labels or github.is_feature(node.get("title", ""), labels):
            continue
        refreshed.append(github.normalize_node(node, release_date, version))
    closed = sum(1 for r in refreshed if r.get("state") == "closed")
    print(f"  ♻️  Ledger refresh: {len(refreshed)}/{len(missing)} stored issues re-fetched"
          f" ({closed} closed upstream)")
    return issues + refreshed


def _refresh_settled_versions(current: str, releases: list, now: str, deadline: float) -> list[str]:
    """Bring the evidence behind "best version to run today" up to date; returns the versions
    refreshed.

    The main scout only follows the latest release. With a new one almost every day, an older
    version's evidence would stop about a day after it shipped, and "7 days in the field, no
    widespread breaker" would really describe that first day. So walk the releases that could
    be the pick (verdict.recommended_version's own rules), newest first: re-fetch each one's
    stored issues, search for new reports naming it, and stop at the first that still
    qualifies, because nothing older is read. Starts no version after `deadline` and never
    raises: a failure leaves the stored evidence as it was."""
    from openclaw_status import ledger, verdict
    done = []
    try:
        held = ledger.load_ledger()
        eligible = {h.get("version") for h in load_json_or(config.HISTORY_FILE, [])
                    if norm_rec(h.get("recommendation") or "") != "⏸️"}
        for r in sorted(releases or [], key=lambda r: str(r.get("published_at") or ""), reverse=True):
            version, published = version_from_release(r), r.get("published_at") or ""
            if (r.get("prerelease") or version == current or version not in held
                    or version not in eligible):
                continue
            age = verdict.days_between(now, published)
            if age is None or age < verdict.SETTLED_MIN_DAYS:
                continue
            if time.time() > deadline:
                print("  ⚠ best-version refresh out of time — keeping the last evidence", file=sys.stderr)
                break
            found = github.search_version_issues(version, published)
            if found is None:
                print("  ⚠ best-version refresh unavailable — keeping the last evidence", file=sys.stderr)
                break
            print(f"  🕰️  Best-version candidate v{version} ({age}d old): {len(found)} reports name it")
            ledger.merge_version_issues(version, _refresh_ledger_issues(version, found, published),
                                        now, release_date=published, superseded=True)
            done.append(version)
            entry = ledger.load_ledger().get(version)
            if verdict.evidence_gate(verdict.superseded_issues(entry))["verdict"] != "⏸️":
                break
    except Exception as e:   # the pointer's upkeep must never cost the run
        print(f"  ⚠ best-version refresh failed: {e}", file=sys.stderr)
    return done


def _label_drift_alert(issues: list, now: str) -> dict:
    """Ping Discord (once per label, remembered in LABEL_DRIFT_FILE) when labels the
    severity model doesn't know start trending on the scout. Observability only —
    returns the current offenders and never raises into the collect path."""
    try:
        drift = github.label_drift(issues)
        if not drift:
            return {}
        state = load_json_or(config.LABEL_DRIFT_FILE, {})
        new = {l: c for l, c in drift.items() if l not in state}
        if new:
            listing = ", ".join(f'"{sanitize(l, 60)}" on {c}/{len(issues)}' for l, c in new.items())
            notify("🏷️ OpenClaw Status: unrecognized label(s) trending on scouted issues — "
                   f"{listing}. If a label carries severity/impact meaning, teach it to the "
                   "taxonomy in openclaw_status/github.py; otherwise this stays a one-time note.")
            state.update({l: now for l in new})
            save_json(config.LABEL_DRIFT_FILE, state)
        print(f"  🏷️ Label drift: {len(drift)} unknown trending label(s)"
              f" ({len(new)} newly alerted)")
        return drift
    except Exception as e:   # never let observability break the collect
        print(f"  ⚠ label-drift check failed: {e}", file=sys.stderr)
        return {}


# Sources where "empty" is a normal state of the world, not a health signal — no
# staged prerelease is business as usual, so an empty streak there means nothing.
_EMPTY_IS_NORMAL = ("prerelease",)


def _source_empty_alert(status, now: str) -> dict:
    """Ping Discord (once per streak, remembered in SOURCE_EMPTY_FILE) when a source
    returns no data for SOURCE_EMPTY_RUNS consecutive completed collects.

    "failed" surfaces loudly, but "empty" is indistinguishable run-to-run from a
    legitimately quiet source — when clawsweeper moved records/** off its git state
    branch (2026-07-29) every fetch 404'd for a week without a peep. A streak of
    empties on a source that normally has data means the upstream path or format
    drifted. Recovery ("ok") drops the entry, so a later new streak re-pings once.
    Observability only — never raises into the collect."""
    try:
        state = load_json_or(config.SOURCE_EMPTY_FILE, {})
        new_state, pinged = {}, []
        for name, info in status.results.items():
            if name in _EMPTY_IS_NORMAL or info.get("status") != "empty":
                continue   # non-empty (or excluded) → entry drops, streak resets
            prev = state.get(name) or {}
            streak = int(prev.get("streak") or 0) + 1
            alerted = bool(prev.get("alerted"))
            if streak >= config.SOURCE_EMPTY_RUNS and not alerted:
                pinged.append(f'"{sanitize(name, 60)}" ({streak} collects)')
                alerted = True
            new_state[name] = {"streak": streak, "alerted": alerted,
                               "since": prev.get("since") or now}
        if pinged:
            notify("📡 OpenClaw Status: source(s) with no data for "
                   f"{config.SOURCE_EMPTY_RUNS}+ consecutive collects — {', '.join(pinged)}. "
                   "A normally-populated source going quiet usually means its upstream "
                   "path or format moved. One-time note; re-arms if the source recovers.")
        if new_state != state:
            save_json(config.SOURCE_EMPTY_FILE, new_state)
        if new_state:
            print("  📡 Empty-source streaks: "
                  + ", ".join(f"{n}×{v['streak']}" for n, v in new_state.items())
                  + (f" ({len(pinged)} newly alerted)" if pinged else ""))
        return new_state
    except Exception as e:   # never let observability break the collect
        print(f"  ⚠ empty-source check failed: {e}", file=sys.stderr)
        return {}


# ═══════════════════════════════════════════════════════════════════════════
#  Source status tracking
# ═══════════════════════════════════════════════════════════════════════════

class SourceStatus:
    """Track which sources succeeded, failed, or returned no data."""

    def __init__(self):
        self.results = {}  # source_name -> {status, detail, duration_s}

    def record(self, name: str, status: str, detail: str = "", duration_s: float = 0):
        """status: 'ok', 'empty', 'failed'"""
        self.results[name] = {"status": status, "detail": detail, "duration_s": duration_s}

    def summary(self) -> str:
        lines = []
        for name, info in self.results.items():
            icon = {"ok": "✅", "empty": "⚠️", "failed": "❌"}.get(info["status"], "❓")
            lines.append(f"  {icon} {name}: {info['status']} {info['detail']}")
        return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════
#  npm
# ═══════════════════════════════════════════════════════════════════════════

def fetch_npm_version() -> dict | None:
    print("📦 Checking npm registry...")
    url = f"https://registry.npmjs.org/{config.NPM_PACKAGE}/latest"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "openclaw-status"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        return {"version": data.get("version", ""), "name": data.get("name", "")}
    except Exception as e:
        print(f"  ⚠ npm fetch failed: {e}", file=sys.stderr)
        return None


def fetch_npm_downloads() -> int | None:
    """Weekly download count — the DENOMINATOR for verdict calibration (an issue list
    that always holds the 60 worst reports means nothing without install scale).
    Fail-soft: None just omits the line from the calibration context; it never gates
    the run and is deliberately NOT a source_status entry."""
    url = f"https://api.npmjs.org/downloads/point/last-week/{config.NPM_PACKAGE}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "openclaw-status"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        return int(data.get("downloads") or 0) or None
    except Exception as e:
        print(f"  ⚠ npm downloads fetch failed: {e}", file=sys.stderr)
        return None


# ═══════════════════════════════════════════════════════════════════════════
#  Clawsweeper-state (public repo README + per-issue records)
# ═══════════════════════════════════════════════════════════════════════════

def fetch_clawsweeper_state() -> dict:
    """Parse the clawsweeper-state README for work candidates and recently closed."""
    print("🧹 Fetching clawsweeper-state...")
    result = {"work_candidates": [], "recently_closed": [], "item_records": {}}

    md = github.fetch_raw("openclaw", "clawsweeper-state", "main", "README.md")
    if not md:
        return result

    def _parse_table(heading: str, key_reason: str) -> list[dict]:
        rows = []
        m = re.search(rf"### {heading}.*?\n\| Repository.*?\n((?:\|.*\n)*)", md, re.DOTALL)
        if not m:
            return rows
        for line in m.group(1).strip().split("\n"):
            if not line.strip() or "|" not in line:
                continue
            cols = [c.strip() for c in line.split("|")[1:-1]]
            if len(cols) < 5:
                continue
            num = re.search(r"#(\d+)", cols[1])
            if not num:
                continue
            rows.append({
                "number": int(num.group(1)),
                "title": sanitize(cols[2], 200),
                # sanitize like every other community string (D10) — this reason/priority text
                # reaches the analyst prompt via build_context and must be injection-stripped.
                key_reason: sanitize(cols[3], 60).lower() if cols[3] else "unknown",
                ("reviewed_at" if key_reason == "priority" else "closed_at"):
                    cols[4] if len(cols) > 4 else "",
            })
        return rows

    result["work_candidates"] = _parse_table("Work Candidates", "priority")
    result["recently_closed"] = _parse_table("Recently Closed", "reason")
    print(f"  Found {len(result['work_candidates'])} work candidates, "
          f"{len(result['recently_closed'])} recently closed")
    return result


# Per-issue clawsweeper records (decision, fixed_release) — RETIRED 2026-08-05.
# Clawsweeper moved records/** off its git state branch into a private Cloudflare
# record store ("never checked out or written" — clawsweeper docs/state-storage.md;
# the legacy git projection was removed 2026-07-29), so the raw fetch 404'd on every
# issue. The ledger carries forward records collected before the cutover (decision /
# fixed_release keep rendering and weighting); new issues honestly show decision
# "unknown". NOTE: the results/<org>/issue-*.md files in that repo are repair-run
# ledgers, NOT review records — repointing at them would invent meaning.


# ═══════════════════════════════════════════════════════════════════════════
#  GitHub issues
# ═══════════════════════════════════════════════════════════════════════════

def fetch_github_issues(release_body: str = "", prerelease_body: str = "", release_date: str = "",
                        version: str = "", status: "SourceStatus | None" = None,
                        stable_closing_refs=None, prerelease_closing_refs=None) -> list[dict]:
    """Scout the repo for issues impacting the assessed version (see github.py),
    then mark which ones the release/pre-release explicitly closes.

    `*_closing_refs` are the issue numbers the release/pre-release body says it fixes,
    pre-extracted from the RAW body in github._norm_release (the "fixes #N" lines live in
    the PR-log tail that curation drops, so they're gone from `release_body` by the time it
    reaches here). When omitted, we fall back to parsing the bodies for backward compatibility.
    """
    t0 = time.time()
    print("🐛 Scouting GitHub issues...")

    coverage = {}
    issues = github.scout_issues(release_date, version, coverage=coverage)
    # scout_issues returns None when EVERY search failed (a wholly-failed scout — GitHub
    # search down, token revoked, secondary rate-limit on all queries). Capture that before
    # coercing to [], so a broken scout is recorded distinctly from a genuinely clean release.
    scout_failed = issues is None
    if issues is None:
        print("  ❌ GitHub API unavailable (no token?) — no issues collected", file=sys.stderr)
        issues = []

    # Cross-reference fixes: an issue is "fixed" only if the release/pre-release
    # body explicitly closes it (fixes/closes/resolves #N) — not any bare #N,
    # which is usually a PR number. Prefer the refs pre-extracted from the raw body
    # (see github._norm_release); fall back to parsing the passed bodies.
    stable_fixed = set(map(str, stable_closing_refs)) if stable_closing_refs is not None \
        else github.extract_closing_refs(release_body)
    prerelease_fixed = set(map(str, prerelease_closing_refs)) if prerelease_closing_refs is not None \
        else github.extract_closing_refs(prerelease_body)
    for item in issues:
        num_str = str(item["number"])
        item["fixed_in"] = []
        if num_str in stable_fixed:
            item["fixed_in"].append("stable")
        if num_str in prerelease_fixed:
            item["fixed_in"].append("prerelease")

    elapsed = time.time() - t0
    n_relevant = sum(1 for i in issues if i.get("affects_version"))
    print(f"  Found {len(issues)} issues ({n_relevant} reference this version)")
    # A partial scout (the broad recency sweep dropped, or some searches failed) is recorded
    # "degraded"; a WHOLLY-failed scout (every search failed / scout returned None) is "failed".
    # Crucially this is decided REGARDLESS of issue count — dropping the old `issues and` guard,
    # which let a wholly-failed scout with zero results record as a genuinely clean "empty".
    # The assessment then fails closed on "failed" with no cached ledger issues, or caps
    # confidence otherwise — see agent._degraded_input_reason / _cap_thin_evidence_confidence.
    broad_ok = coverage.get("broad_ok")
    queries_ok = coverage.get("queries_ok", 0)
    queries_total = coverage.get("queries_total", 0)
    some_failed = queries_ok < queries_total
    wholly_failed = scout_failed or (queries_total > 0 and queries_ok == 0)
    degraded = broad_ok is False or (broad_ok is None and some_failed)
    if status is not None:
        if wholly_failed:
            status.record("github_issues", "failed",
                          f"scout wholly failed ({queries_ok}/{queries_total} searches ok) "
                          f"— no usable issue data", elapsed)
        elif degraded:
            status.record("github_issues", "degraded",
                          f"{len(issues)} issues — PARTIAL scout "
                          f"({queries_ok}/{queries_total} searches ok)", elapsed)
        else:
            status.record("github_issues", "ok" if issues else "empty",
                          f"{len(issues)} issues ({n_relevant} version-relevant)", elapsed)
    return issues


# ═══════════════════════════════════════════════════════════════════════════
#  Main collection entry point
# ═══════════════════════════════════════════════════════════════════════════

def _fold_hotfix_chain(release: dict, all_releases: list) -> list[str]:
    """Fold a stacked same-base hotfix chain (github.hotfix_chain) into the assessed
    release IN PLACE: merged fix/feature/breaking buckets, the union of closing refs,
    and the joined changelog bodies the analyst reads — the newest tag's own notes are
    only a sliver of what an updater from the base actually receives. Returns the chain
    versions, [] when the release isn't a stacked hotfix (release then untouched)."""
    chain = github.hotfix_chain(release, all_releases)
    if len(chain) < 2:
        return []
    release["hotfix_chain"] = [r.get("version", "") for r in chain]
    release["changes"] = release_changes.merge_changes([
        r.get("changes") or release_changes.parse_changelog(r.get("body") or "")
        for r in chain])
    release["closing_refs"] = sorted({ref for r in chain for ref in r.get("closing_refs") or []})
    release["body"] = "\n\n".join(
        (r.get("body") or "").strip() for r in chain).strip()[:20000]
    return release["hotfix_chain"]


def collect(output_path=None) -> dict:
    """Run the full collection pipeline. Returns the raw data dict and saves to disk.

    Guards: a pipeline timeout (PipelineTimer), a completeness gate (abort if the
    critical sources fail), and issue de-duplication.
    """
    output_path = output_path or config.RAW_DATA_FILE
    now = now_iso()
    source_status = SourceStatus()

    print(f"\n{'='*60}")
    print("OpenClaw Status — Data Collection")
    print(f"Time: {now}")
    print(f"{'='*60}\n")

    timer = PipelineTimer(timeout=config.COLLECT_TIMEOUT_S)
    timer.__enter__()

    try:
        # 1. npm — "ok" only with a usable version. A payload that comes back without one
        # is "empty", not "ok", so the completeness gate can't count a versionless npm as a
        # live critical source.
        npm = fetch_npm_version()
        npm_ver = (npm or {}).get("version", "")
        source_status.record(
            "npm",
            "ok" if npm_ver else ("empty" if npm else "failed"),
            npm_ver or ("registry returned no version" if npm else ""),
        )
        if timer.check():
            return _save_partial(output_path, source_status, now, "timeout after npm")

        # 2. Stable release + recent release history (one release list, reused)
        print("📦 Fetching releases...")
        all_releases = github.list_releases(30)
        release = github.latest_release()
        source_status.record("github_release", "ok" if release else "failed",
                             release.get("tag", "?") if release else "")
        chain_versions = _fold_hotfix_chain(release, all_releases) if release else []
        if chain_versions:
            print(f"  🔗 Stacked hotfix chain: {' + '.join(chain_versions)} — "
                  f"{len(release['changes']['fixes'])} fixes across the chain")
        if timer.check():
            return _save_partial(output_path, source_status, now, "timeout after release")

        # 3. Pre-release — most recent non-draft pre-release that is actually AHEAD
        # of the stable. A beta of the already-shipped stable (v2026.6.8-beta.2 vs
        # v2026.6.8) is not a "next release" to wait for, so it's filtered out.
        prerelease = github.latest_prerelease(all_releases, stable=release)
        if prerelease:
            print(f"  Found pre-release: {prerelease['tag']}")
        else:
            print("  No pre-release found")
        source_status.record("prerelease", "ok" if prerelease else "empty",
                             prerelease.get("tag", "") if prerelease else "")

        # Determine the version being assessed
        version = version_from_release(release) if release else ""
        if not version:
            version = (npm or {}).get("version", "")
        print(f"\n📌 Target version: {version or 'unknown'}")
        if prerelease:
            print(f"📌 Pre-release: {prerelease['tag']} (fixes pending in stable)")
        print()

        # 4. Release history (for the timeline / highlights + the "catching up" changelog).
        # Keep a wide window so enough STABLE releases survive (the recent list is often
        # dominated by beta pre-releases, which the changelog section filters out).
        release_history = []
        for r in all_releases[:24]:
            release_history.append({
                "tag": r["tag"], "published_at": r["published_at"],
                "prerelease": r["prerelease"], "body": (r.get("body") or "")[:2500],
            })
        source_status.record("release_history", "ok" if release_history else "empty",
                             f"{len(release_history)} releases")
        if timer.check():
            return _save_partial(output_path, source_status, now, "timeout after release history")

        # 5. Clawsweeper state
        clawsweeper = fetch_clawsweeper_state()
        source_status.record("clawsweeper", "ok" if clawsweeper.get("work_candidates") else "empty")
        if timer.check():
            return _save_partial(output_path, source_status, now, "timeout after clawsweeper")

        # 6. GitHub issues
        issues = fetch_github_issues(
            release_body=release.get("body", "") if release else "",
            prerelease_body=prerelease.get("body", "") if prerelease else "",
            release_date=release.get("published_at", "") if release else "",
            version=version,
            status=source_status,
            stable_closing_refs=release.get("closing_refs") if release else None,
            prerelease_closing_refs=prerelease.get("closing_refs") if prerelease else None,
        )

        # 7. (retired) Per-issue clawsweeper record enrichment — see the retirement
        # note in the clawsweeper-state section. Scouted issues no longer carry a
        # "clawsweeper" key; the ledger merge keeps any dict collected pre-cutover.
    finally:
        timer.__exit__(None, None, None)

    # ── DATA COMPLETENESS GATE ──
    # Critical sources: npm OR github_release must be ok; otherwise abort.
    npm_ok = source_status.results.get("npm", {}).get("status") == "ok"
    release_ok = source_status.results.get("github_release", {}).get("status") == "ok"
    if not npm_ok and not release_ok:
        print("\n❌ DATA COMPLETENESS GATE: Both npm and github_release failed!", file=sys.stderr)
        print("   Aborting pipeline — insufficient data for LLM assessment.", file=sys.stderr)
        raw = {
            "collected_at": now,
            "target_version": "",
            "sources": {
                "npm": npm, "latest_release": release, "latest_prerelease": prerelease,
                "changelog": "", "release_history": [], "clawsweeper": {}, "github_issues": [],
            },
            "meta": {"collector_version": "2.0.0", "repo": f"{config.REPO_OWNER}/{config.REPO_NAME}"},
            "source_status": source_status.results,
            "pipeline_aborted": True,
            "abort_reason": "Both npm and github_release sources failed",
        }
        save_json(output_path, raw)
        print(f"💾 Saved aborted raw data to: {output_path}")
        return raw

    # Issues already arrive de-duplicated by number — github.scout_issues dedups across its
    # three searches and drops None-numbered nodes — and the per-version ledger below upserts
    # by number, so the ledger is the single dedup point. No separate pass is needed here.

    # ── Per-version issue ledger ──
    # A released version is immutable, so its known-issue set only grows. Upsert the
    # version-relevant issues into the ledger and use the accumulated, ranked set as
    # github_issues — so the known-issues list and the verdict stop flip-flopping
    # run-to-run (see openclaw_status/ledger.py).
    from openclaw_status import ledger
    # Taxonomy drift check on the FRESH scout (not the ledger accumulation — the
    # point is what the repo looks like right now).
    _label_drift_alert(issues, now)
    # Refresh stored issues the searches can't reach, so scout-wins re-derivation
    # (severity provenance, version tiers, engagement) covers the WHOLE ledger entry.
    issues = _refresh_ledger_issues(
        version, issues, release.get("published_at", "") if release else "")
    before = len(issues)
    # Version-agnostic "ongoing majors" — high-impact open issues that don't reference
    # this version and aren't post-release regressions. The ledger doesn't track them
    # (we focus on the current release), but they're handed to the analyst as context.
    ongoing_majors = sorted(
        (i for i in issues
         if not ledger.is_version_relevant(i) and i.get("state") != "closed"),
        key=github.rank_key,
    )[:12]
    issues = ledger.merge_version_issues(
        version, issues, now, release_date=release.get("published_at", "") if release else "")
    print(f"  📒 Ledger: {before} scouted → {len(issues)} accumulated "
          f"(+{len(ongoing_majors)} ongoing majors as context) for v{version or '?'}")
    _refresh_settled_versions(version, all_releases, now, deadline=min(
        time.time() + config.SETTLED_REFRESH_BUDGET_S, timer.start_time + config.COLLECT_TIMEOUT_S))

    # ── Calibration inputs (deterministic; grounds the verdict in prevalence) ──
    # A severity-seeking scout over a very large user base ALWAYS returns an alarming
    # top-60 — without install scale and maintenance velocity the analyst has no way
    # to tell "normal ambient churn" from "this release is actually worse". All
    # fail-soft: a missing piece omits its context line, never gates the run.
    prior = [v for v in ledger.load_ledger() if v != version]
    calibration = {
        "npm_weekly_downloads": fetch_npm_downloads(),
        "closures": ledger.closure_stats(version),
        "prior_versions": {v: ledger.closure_stats(v) for v in prior[-4:]},
    }

    def _counts(items, key):
        counts = {}
        for item in items:
            counts[item.get(key, "unknown")] = counts.get(item.get(key, "unknown"), 0) + 1
        return counts

    raw = {
        "collected_at": now,
        "target_version": version,
        "calibration": calibration,
        "sources": {
            "npm": npm,
            "latest_release": release,
            "latest_prerelease": prerelease,
            "changelog": release.get("body", "") if release else "",
            "release_history": release_history,
            "clawsweeper": clawsweeper,
            "github_issues": issues,
            "ongoing_majors": ongoing_majors,
        },
        "meta": {
            "collector_version": "2.0.0",
            "repo": f"{config.REPO_OWNER}/{config.REPO_NAME}",
            "sources_count": {"github_issues": len(issues)},
            "issue_categories": _counts(issues, "category"),
            "issue_severities": _counts(issues, "severity"),
            "version_relevant": sum(1 for i in issues if i.get("affects_version")),
        },
        "source_status": source_status.results,
    }

    # Source-health tripwire runs only on a COMPLETED collect — aborted/partial
    # runs return earlier, and a timeout is not evidence a source is dead.
    _source_empty_alert(source_status, now)

    print(f"\n{'='*60}")
    print("Collection complete:")
    print(source_status.summary())
    cats = _counts(issues, "category")
    if cats:
        print(f"  📊 Categories: {', '.join(f'{k}:{v}' for k, v in cats.items())}")
    print(f"{'='*60}\n")

    save_json(output_path, raw)
    print(f"💾 Saved to: {output_path}")
    print(f"   Size: {output_path.stat().st_size:,} bytes")
    return raw


def _save_partial(output_path, source_status, now, reason):
    """Save partial results when the pipeline times out or aborts early."""
    print(f"  ⚠ Saving partial results: {reason}", file=sys.stderr)
    raw = {
        "collected_at": now,
        "target_version": "",
        "sources": {},
        "meta": {"collector_version": "2.0.0", "repo": f"{config.REPO_OWNER}/{config.REPO_NAME}"},
        "source_status": source_status.results,
        "pipeline_aborted": True,
        "abort_reason": reason,
    }
    save_json(output_path, raw)
    return raw
