"""
Per-version issue ledger — accumulates the issues that affect each released version.

A released version is immutable: it won't be patched until the next release, so the
set of issues affecting it only grows. Re-deriving "known issues" from a fresh GitHub
scout every run made the list (and the verdict) flip-flop — a busy run surfaced 20
issues, a quiet one 7. The ledger fixes that: each run UPSERTS the version-relevant
issues it scouts (new ones added, existing ones updated — reactions only climb,
severity keeps its worst, fix-status fills in) and never drops them. Downstream reads
the accumulated set, so the Known-issues list and its counts are deterministic and
monotonic instead of a coin flip.

Fix detection is cheap by design: an issue is flagged fixed only when a release /
pre-release explicitly closes it or Clawsweeper says so — we never silently drop it.
A pre-release fix does NOT fix the *current* (released) version, so the issue stays,
flagged "fixed in next pre-release" — the page surfaces that as a staged-fix signal
while the verdict still treats the shipped release as carrying the issue.
"""

from openclaw_status import config, github, verdict
from openclaw_status.lib import load_json_or, now_iso, save_json


def load_ledger() -> dict:
    """Load the on-disk ledger, or {} if missing/corrupt."""
    data = load_json_or(config.ISSUE_LEDGER_FILE, {})
    return data if isinstance(data, dict) else {}


def _merge_fixed(prev, new):
    """Union of two fixed_in lists (each may be a str, list, or None)."""
    out = []
    for src in (prev, new):
        if isinstance(src, str):
            src = [src]
        for v in (src or []):
            if v and v not in out:
                out.append(v)
    return out


def is_version_relevant(it: dict) -> bool:
    """Whether a scouted issue affects the assessed release — i.e. what we accumulate.
    The complement (version-agnostic "ongoing majors") is kept only as LLM context,
    never added to this version's ledger or its known-issues count."""
    return bool(it.get("affects_version") or it.get("category") == "regression")


def _lean(it: dict, now: str, prev: dict | None) -> dict:
    """A compact, accumulating record for one issue.

    Reaction/comment counts are monotonic (max) — a quieter or partial re-scout can't
    walk a community-impact signal back. Label-derived fields (severity, category,
    affects_version), by contrast, track the *current* scout: they are pure functions of
    the issue's labels/text (github.derive_*), so re-deriving them each run lets a
    scoring-formula change or a maintainer re-label self-correct instead of freezing at a
    historical worst. first_seen is preserved, last_seen bumped.
    """
    prev = prev or {}
    return {
        "number": it.get("number"),
        "title": it.get("title") or prev.get("title", ""),
        "url": it.get("url") or prev.get("url", ""),
        # 1200 chars: enough for the analyst's tier-1 reading (repro + version info
        # often sits mid-body); older 600-char records heal as issues are re-scouted.
        "body": (it.get("body") or prev.get("body", ""))[:1200],
        "comments": max(int(it.get("comments") or 0), int(prev.get("comments") or 0)),
        "reactions": max(int(it.get("reactions") or 0), int(prev.get("reactions") or 0)),
        "created_at": it.get("created_at") or prev.get("created_at", ""),
        # Current scout's labels win when present (even if now empty — a removed label must
        # propagate so severity/category can re-derive); fall back to prev only if absent.
        # Store the FULL fetched set (GraphQL already caps it at labels(first:20)) — do NOT
        # truncate here: _rederive_stored recomputes severity/category/weight from these
        # STORED labels, so dropping a P0/impact:* label past index 6 would silently downgrade
        # a heavily-triaged critical. (The page's label-chip display caps separately in render.)
        "labels": it["labels"] if "labels" in it else (prev.get("labels") or []),
        # Re-derived from the current scout (not OR'd with prev) so a tightened match
        # walks a stale "affects this version" back; falls back to prev only if absent.
        "affects_version": bool(it["affects_version"]) if "affects_version" in it
                           else bool(prev.get("affects_version")),
        # Version specificity (exact/series/none) follows the same scout-wins rule:
        # the scout derives it from the FULL issue body, which the ledger truncates —
        # so the scouted value is authoritative and stored, not recomputed from the
        # truncated copy. Absent on both (pre-migration record) → filled in
        # _rederive_stored from the stored text as a one-time approximation.
        "version_match": it.get("version_match") or prev.get("version_match"),
        "impact": it.get("impact") or prev.get("impact"),
        # Who stands behind the P label (human/bot/bot-corroborated/unknown) — scout-wins
        # like the other label-derived inputs; _rederive_stored feeds it back into
        # derive_severity so a bot-triaged P0 stays discounted across runs. Absent on
        # pre-migration records → None → derive_severity trusts the label (fail-closed).
        "priority_provenance": it.get("priority_provenance") or prev.get("priority_provenance"),
        # Upstream state (scout-wins): searches only return open issues, so "closed"
        # can only arrive via the by-number refresh — and a reopened issue heals back
        # to open the next time any path returns it. Closed-as-completed records stay
        # in the ledger as relief (weight discount); noise closures never reach _lean
        # (dropped at admission).
        "state": it.get("state") or prev.get("state") or "open",
        "state_reason": it.get("state_reason") if "state_reason" in it else prev.get("state_reason"),
        "severity": it.get("severity") or prev.get("severity") or "medium",
        "category": it.get("category") or prev.get("category") or "active",
        "fixed_in": _merge_fixed(prev.get("fixed_in"), it.get("fixed_in")),
        "clawsweeper": it.get("clawsweeper") or prev.get("clawsweeper"),
        "first_seen": prev.get("first_seen", now),
        "last_seen": now,
    }


def _rederive_stored(store: dict, release_date: str, version: str = "") -> None:
    """Re-derive the derived fields (severity, category, importance weight) for EVERY
    accumulated issue, not just the ones re-scouted this run, then drop any that fall
    out of relevance. These are pure functions of fields the ledger already stores —
    so recomputing them each run lets a scoring-formula change or a maintainer
    re-label self-correct across the whole ledger, instead of freezing on entries that
    happen not to surface in a given run's top-N scout.
    """
    for key in list(store.keys()):
        rec = store[key]
        labels = rec.get("labels") or []
        rec["severity"] = github.derive_severity(
            labels, rec.get("reactions", 0), rec.get("comments", 0),
            rec.get("priority_provenance"))
        rec["category"] = github.categorize(
            rec.get("created_at", ""), labels, bool(rec.get("affects_version")),
            rec.get("impact") or "low", release_date, rec.get("title", ""))
        if not rec.get("version_match"):
            # Pre-migration record never scouted since the field landed: approximate
            # from the stored (truncated) text once; scouted values overwrite later.
            vm = github.version_match(
                (rec.get("title") or "") + " " + (rec.get("body") or ""), version)
            if vm == "none" and rec.get("affects_version"):
                # The stored flag came from the FULL body at scout time; the truncated
                # copy may have lost the mention — trust the flag as a series floor.
                vm = "series"
            rec["version_match"] = vm
        rec["weight"] = github.importance_weight(rec)
        if not is_version_relevant(rec) or github.closed_as_noise(rec):
            del store[key]   # irrelevant to this release, or upstream-closed as not-a-defect


def _drop_features(entry: dict) -> None:
    """Re-apply the scout's feature filter to one version's stored entry.

    Features never reach storage — but a record admitted under an older, looser rule
    would otherwise stay forever: the scout no longer returns it and the by-number
    refresh skips it, so nothing revisits it, while the evidence gate and the
    best-version pointer keep counting it as a blocker."""
    store = entry.get("issues") or {}
    for key in [k for k, rec in store.items()
                if github.is_feature(rec.get("title", ""), rec.get("labels") or [])]:
        del store[key]
        (entry.get("closures") or {}).pop(key, None)


def merge_version_issues(version: str, scouted: list, now: str | None = None,
                         release_date: str = "", superseded: bool = False) -> list:
    """Upsert the version-relevant scouted issues into the ledger for `version` and
    return the accumulated, ranked list (the new source of truth for known issues).

    Issues not surfaced by this run's scout are kept as-is (still open) — an immutable
    released version doesn't lose issues just because a later, noisier search didn't
    return them in its top-N. Their label-derived fields are still refreshed each run
    (see `_rederive_stored`) so stale severities/categories can't linger.

    `superseded` marks a refresh of an older release (collector._refresh_settled_versions).
    It leaves the entry's last_seen alone, which orders the pruning and must keep meaning
    "last time this was the assessed release", and the cap keeps widespread issues first:
    closing one takes 25 points off its weight, but the older release still carries it.
    """
    if not version:
        return scouted
    now = now or now_iso()
    ledger = load_ledger()
    entry = ledger.setdefault(version, {"first_seen": now, "issues": {}})
    prev_run = entry.get("last_seen")   # previous run's timestamp (None on the first run)
    store = entry["issues"]
    # Closure memory: {issue number: state_reason} for every issue ever observed closed
    # for this version. Survives the 60-cap (a relieved completed-closure that falls out
    # of the store must still count toward maintenance velocity — see closure_stats).
    closures = entry.setdefault("closures", {})

    for it in scouted:
        num = it.get("number")
        if num is None:
            continue
        key = str(num)
        if not is_version_relevant(it):
            # Re-scouted this run but no longer relevant to THIS release (e.g. a version
            # mention a tightened match no longer counts) — drop the stale entry. Issues
            # we simply didn't see this run are still left untouched below (an immutable
            # release doesn't lose an open issue just because a noisier search missed it).
            store.pop(key, None)
            closures.pop(key, None)
            continue
        if github.closed_as_noise(it):
            # Upstream says it was never a real defect (not-planned / duplicate) — an
            # explicit maintainer verdict, not a search artifact, so the never-drop
            # principle doesn't shield it. Closed-as-COMPLETED stays (relief, not noise).
            store.pop(key, None)
            closures[key] = it.get("state_reason") or "not_planned"
            continue
        store[key] = _lean(it, now, store.get(key))
        if store[key].get("state") == "closed":
            closures[key] = store[key].get("state_reason") or "completed"
        else:
            closures.pop(key, None)   # reopened — no longer a closure

    entry["refreshed_at" if superseded else "last_seen"] = now
    _rederive_stored(store, release_date, version)   # self-correct the whole accumulated set
    for stored in ledger.values():   # every version: the best-version pointer reads the older ones
        _drop_features(stored)

    # Cap per version (keep the highest-ranked) so the ledger / prompt can't grow without
    # bound, then prune to the most-recently-seen versions.
    items = sorted(store.values(), key=github.rank_key)
    if superseded:
        items.sort(key=lambda i: not verdict.is_widespread(i))   # stable: rank order within each group
    if len(items) > config.LEDGER_MAX_ISSUES_PER_VERSION:
        items = items[: config.LEDGER_MAX_ISSUES_PER_VERSION]
        entry["issues"] = {str(i["number"]): i for i in items}

    _prune_versions(ledger)
    save_json(config.ISSUE_LEDGER_FILE, ledger)

    # Return copies flagged "new since the previous run" (transient — never persisted).
    return [dict(it, is_new=bool(prev_run and it.get("first_seen", "") > prev_run)) for it in items]


def _prune_versions(ledger: dict) -> None:
    """Keep only the most-recently-seen LEDGER_KEEP_VERSIONS versions."""
    if len(ledger) <= config.LEDGER_KEEP_VERSIONS:
        return
    ordered = sorted(ledger.items(), key=lambda kv: kv[1].get("last_seen", ""), reverse=True)
    for v, _ in ordered[config.LEDGER_KEEP_VERSIONS:]:
        ledger.pop(v, None)


def _fixed_label(fixed_in):
    """Friendly display string for a fixed_in list (or None if not fixed)."""
    if isinstance(fixed_in, str):
        fixed_in = [fixed_in]
    fixed_in = fixed_in or []
    if not fixed_in:
        return None
    joined = " ".join(str(f).lower() for f in fixed_in)
    if any(t in joined for t in ("prerelease", "pre-release", "beta", "rc", "next")):
        return "next pre-release"
    return "this release"


def closure_stats(version: str) -> dict:
    """Maintenance-velocity numbers for the calibration context: how many issues we
    ever tracked for `version` and how upstream resolved them. Reads the closure
    memory (which survives the per-version cap) plus the live store."""
    entry = load_ledger().get(version) or {}
    closures = entry.get("closures") or {}
    store = entry.get("issues") or {}
    completed = sum(1 for r in closures.values() if (r or "completed") == "completed")
    return {
        "tracked_total": len(set(store) | set(closures)),
        "closed_completed": completed,
        "closed_noise": len(closures) - completed,
    }


def display_known_issues(accumulated: list) -> list:
    """Shape the accumulated ledger issues into the assessment's known_issues list —
    the deterministic, monotonic set the page renders (replaces the model's hand-pick)."""
    out = []
    for it in accumulated:
        cs = it.get("clawsweeper")
        out.append({
            "number": it.get("number"),
            "title": it.get("title", ""),
            "severity": it.get("severity", "medium"),
            "category": it.get("category", "active"),
            "clawsweeper_decision": cs.get("decision", "unknown") if isinstance(cs, dict) else "unknown",
            "fixed_in": _fixed_label(it.get("fixed_in")),
            "reactions": it.get("reactions", 0),
            "impact": it.get("impact"),
            "affects_version": bool(it.get("affects_version")),
            "version_match": it.get("version_match") or ("series" if it.get("affects_version") else "none"),
            "weight": int(it.get("weight") or github.importance_weight(it)),
            # Disclosed so the page/API can tell a human-triaged P0 from a bot guess
            # (severity already reflects the discount — see github.derive_severity).
            "priority_provenance": it.get("priority_provenance"),
            # "open" or "closed" (only closed-as-COMPLETED is retained — the page badges
            # it "fix merged upstream"; noise closures are dropped at merge time).
            "state": it.get("state", "open"),
            "first_seen": it.get("first_seen"),
            "is_new": bool(it.get("is_new")),
        })
    return out
