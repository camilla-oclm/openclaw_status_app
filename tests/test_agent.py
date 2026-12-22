"""Tests for openclaw_status.agent — schema validation, conflict detection, diffing."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from openclaw_status import agent, config, lib


def _valid_assessment(**overrides):
    base = {
        "recommendation": "✅",
        "headline": "v1.0 is safe to update",
        "thesis": "This release is solid. " * 10,  # > 100 chars
        "confidence": "high",
        "evidence": {"for_updating": ["x"], "against_updating": [], "neutral": []},
        "known_issues": [],
        "sentiment_summary": "Mostly positive feedback from the community.",
    }
    base.update(overrides)
    return base


# ── prompt pins: thesis voice/audience ───────────────────────────────────────
# The thesis reaches the public page + llms-full.txt verbatim. Both thesis slots must
# carry the audience constraint so the copy describes the RELEASE, never the internal
# analyst/validator exchange (a live page once opened "The validator correctly
# identifies that the original analysis omitted…").

def test_analyst_thesis_slot_has_audience_constraint():
    assert "never mention this analysis process, the validator" in agent.SYSTEM_PROMPT


def test_changes_rule_keeps_fallback_guidance():
    # `changes` is overwritten by the deterministic changelog parser, but the analyst's
    # extraction stays the fallback for an unstructured body — the (slimmed) rule must
    # keep saying so, and the schema must keep the field.
    assert "recomputed deterministically" in agent.SYSTEM_PROMPT
    assert '"changes"' in agent._OUTPUT_SCHEMA


def test_refine_prompt_is_user_facing():
    assert "never mention the validator, the original analysis" in agent.REFINEMENT_PROMPT
    # The refine HEADLINE SLOT must not be primed to say "REFINED" to end users
    # (the prompt's own job description may still say "produce a REFINED assessment").
    assert "summary of the REFINED" not in agent.REFINEMENT_PROMPT
    # And the refine pass keeps the rule that critique goes into content, not copy.
    assert "user-facing copy about the RELEASE" in agent.REFINEMENT_PROMPT


# ── validate_assessment ─────────────────────────────────────────────────────

def test_validate_clean_assessment():
    assert agent.validate_assessment(_valid_assessment()) == []


def test_validate_missing_required_field():
    a = _valid_assessment()
    del a["headline"]
    errors = agent.validate_assessment(a)
    assert any("headline" in e for e in errors)


def test_validate_bad_recommendation():
    errors = agent.validate_assessment(_valid_assessment(recommendation="MAYBE"))
    assert any("Invalid recommendation" in e for e in errors)


def test_validate_bad_confidence():
    errors = agent.validate_assessment(_valid_assessment(confidence="certain"))
    assert any("Invalid confidence" in e for e in errors)


def test_validate_thesis_too_short():
    errors = agent.validate_assessment(_valid_assessment(thesis="too short"))
    assert any("too short" in e for e in errors)


def test_validate_thesis_too_long():
    errors = agent.validate_assessment(_valid_assessment(thesis="x" * 5001))
    assert any("too long" in e for e in errors)


def test_validate_non_string_primary_field_does_not_crash(monkeypatch):
    # D08: a non-string thesis/headline/sentiment_summary previously crashed len()/the XSS
    # regex with an uncaught TypeError, aborting before the billed primary spend was logged.
    # Now it fails CLEANLY as a validation error.
    for bad in ([("para1",), "list"], 42, {"k": "v"}):
        errors = agent.validate_assessment(_valid_assessment(thesis=bad))
        assert any("thesis must be a string" in e for e in errors)   # flagged, not raised


def test_validate_detects_xss_in_headline():
    errors = agent.validate_assessment(_valid_assessment(headline="<script>alert(1)</script>"))
    assert any("XSS" in e for e in errors)


def test_validate_detects_onclick_handler():
    errors = agent.validate_assessment(
        _valid_assessment(sentiment_summary='cool onerror=alert(1) stuff here for testing')
    )
    assert any("XSS" in e for e in errors)


@pytest.mark.parametrize("payload", [
    "cool onerror=alert(1) stuff",                      # bare handler
    "<img src=x onerror=alert(1)>",                     # inside a tag
    'x" onmouseover="alert(1)',                         # attribute breakout, spaced
    'x"onfocus=alert(1) autofocus',                     # attribute breakout, unspaced
    "ONCLICK = 'steal()'",                              # case + spaces around =
    "<svg onload=alert(1)>", "onpointerdown=x", "onanimationend=x", "onbeforeunload=x",
])
def test_validate_still_detects_real_event_handlers(payload):
    body = "A thesis long enough to pass the length floor, which is one hundred characters of text. "
    errors = agent.validate_assessment(_valid_assessment(thesis=body + payload))
    assert any("XSS pattern detected in thesis" in e for e in errors), payload


@pytest.mark.parametrize("prose", [
    # The one that broke production: "ONS=" inside an env var from a top-ranked issue's title.
    # Every reply quoting it was rejected — analyst, fallback and refinement, four scheduled
    # runs in a row (2026-09-20/21), one of them a failed run.
    "the documented escape hatch OPENCLAW_ALLOW_OLDER_BINARY_DESTRUCTIVE_ACTIONS=1 does not work (#152791)",
    # …and the same shape sitting in that week's issue bodies, waiting to be quoted.
    "handshake never finishes. conn=ad442a",
    "the 'gpt-5.6-sol[context=272k,reasoning=medium]' selector",
    "start it with --config=/etc/openclaw.json or OPENCLAW_CONFIG=/tmp/c.json",
    "set connection=keep-alive and session=abc; version one = the old default",
    # words that merely START with "on" are not handlers either
    "the wizard at ?onboarding=1, the --only=prod flag, ONBOARDING=1, once=true, ongoing=2",
])
def test_validate_does_not_mistake_ordinary_assignments_for_event_handlers(prose):
    body = "A thesis long enough to pass the length floor, which is one hundred characters of text. "
    for field in ("thesis", "headline", "sentiment_summary", "gate_departure_reason"):
        a = _valid_assessment(**{field: (body + prose) if field == "thesis" else prose})
        assert agent.validate_assessment(a) == [], (field, prose)


def test_validate_detects_xss_in_nested_known_issues():
    a = _valid_assessment(known_issues=[{"number": 1, "title": "<script>alert(1)</script>"}])
    errors = agent.validate_assessment(a)
    assert any("known_issues" in e for e in errors)


def test_validate_nested_no_false_positive_on_equals():
    # The nested check must NOT use the on*= handler pattern — ordinary prose like
    # "one =" would otherwise be flagged and needlessly block deploy.
    a = _valid_assessment(evidence={"for_updating": ["version one = good now"],
                                    "against_updating": [], "neutral": []})
    assert agent.validate_assessment(a) == []


# ── _detect_conflicts ───────────────────────────────────────────────────────

def test_detect_conflict_fixed_in_clawsweeper_but_open():
    issues = [{"number": 5, "clawsweeper": {"fixed_release": "2026.6.2", "decision": "close"},
               "fixed_in": []}]
    conflicts = agent._detect_conflicts(issues, {})
    assert len(conflicts) == 1
    assert conflicts[0]["number"] == 5


def test_detect_conflict_stable_fix_but_keep_open():
    issues = [{"number": 7, "clawsweeper": {"fixed_release": "unknown", "decision": "keep_open"},
               "fixed_in": ["stable"]}]
    conflicts = agent._detect_conflicts(issues, {})
    assert len(conflicts) == 1
    assert conflicts[0]["number"] == 7


def test_detect_no_conflict():
    issues = [{"number": 9, "clawsweeper": None, "fixed_in": []}]
    assert agent._detect_conflicts(issues, {}) == []


# ── _compute_assessment_diff ────────────────────────────────────────────────

def test_diff_recommendation_changed(tmp_path, monkeypatch):
    prev = tmp_path / "assessment.json"
    prev.write_text(json.dumps({"assessment": {
        "recommendation": "✅", "confidence": "high", "headline": "old",
        "known_issues": [{"number": 1}],
    }}))
    monkeypatch.setattr(config, "ASSESSMENT_FILE", prev)
    new = {"recommendation": "⏸️", "confidence": "high", "headline": "old",
           "known_issues": [{"number": 1}]}
    diff = agent._compute_assessment_diff(new)
    assert diff is not None
    assert diff["recommendation_changed"] is True
    assert diff["old_recommendation"] == "✅"
    assert diff["new_recommendation"] == "⏸️"


def test_diff_none_when_identical(tmp_path, monkeypatch):
    payload = {"recommendation": "✅", "confidence": "high", "headline": "same",
               "known_issues": [{"number": 1}]}
    prev = tmp_path / "assessment.json"
    prev.write_text(json.dumps({"assessment": payload}))
    monkeypatch.setattr(config, "ASSESSMENT_FILE", prev)
    assert agent._compute_assessment_diff(dict(payload)) is None


def test_diff_detects_new_and_resolved_issues(tmp_path, monkeypatch):
    prev = tmp_path / "assessment.json"
    prev.write_text(json.dumps({"assessment": {
        "recommendation": "✅", "confidence": "high", "headline": "h",
        "known_issues": [{"number": 1}, {"number": 2}],
    }}))
    monkeypatch.setattr(config, "ASSESSMENT_FILE", prev)
    new = {"recommendation": "✅", "confidence": "high", "headline": "h",
           "known_issues": [{"number": 2}, {"number": 3}]}
    diff = agent._compute_assessment_diff(new)
    assert diff is not None
    assert diff["new_issues"] == [3]
    assert diff["resolved_issues"] == [1]


# ── build_context ───────────────────────────────────────────────────────────

def test_build_context_includes_version_and_issue():
    raw = {
        "target_version": "2026.6.1",
        "sources": {
            "latest_release": {"tag": "v2026.6.1", "published_at": "2026-06-01T00:00:00Z",
                               "body": "### Fixes\n- fixed thing (#42)"},
            "latest_prerelease": None,
            "github_issues": [{"number": 99, "title": "crash on launch", "category": "regression",
                               "severity": "critical", "url": "https://x/99"}],
            "clawsweeper": {},
            "changelog": "",
            "releases_page": "",
            "reddit": [],
        },
    }
    ctx = agent.build_context(raw)
    assert "2026.6.1" in ctx
    assert "#99" in ctx
    assert "crash on launch" in ctx


def _raw_with_n_issues(n):
    return {
        "target_version": "2026.6.1",
        "sources": {
            "latest_release": {"tag": "v2026.6.1", "published_at": "2026-06-01T00:00:00Z"},
            "latest_prerelease": None,
            "github_issues": [
                {"number": i, "title": f"issue number {i}", "category": "active",
                 "severity": "high", "url": f"https://x/{i}"}
                for i in range(1, n + 1)
            ],
            "clawsweeper": {},
        },
    }


def test_build_context_caps_issues_to_top_n(monkeypatch):
    # Feed more issues than the cap: only the top-N (by their pre-ranked order)
    # reach the prompt, but the header still reports the true total.
    monkeypatch.setattr(config, "MAX_ISSUES_IN_CONTEXT", 3)
    ctx = agent.build_context(_raw_with_n_issues(5))
    assert "5 total" in ctx
    assert "Showing the top 3" in ctx
    for n in (1, 2, 3):
        assert f"### #{n} " in ctx
    for n in (4, 5):
        assert f"### #{n} " not in ctx


def test_build_context_feeds_fixes_section_past_a_long_changelog():
    # Regression: the changelog used to be head-sliced at 3000 chars, so the ### Fixes
    # section (which sits after Highlights + a long contributor tail) never reached the
    # analyst — fixes rendered as 0. The section-aware feed must include it regardless.
    body = (
        "## 1.2.3\n\n### Highlights\n\n"
        + "- **Feature:** " + ("x" * 4000) + " (#1)\n\n"      # > 3000 chars of Highlights
        + "### Fixes\n\n- Storage and migrations: avoid WAL on network FS (#42)\n"
    )
    raw = {
        "target_version": "1.2.3",
        "sources": {
            "latest_release": {"tag": "v1.2.3", "published_at": "2026-06-01T00:00:00Z",
                               "body": body},
            "latest_prerelease": None, "github_issues": [], "clawsweeper": {},
        },
    }
    ctx = agent.build_context(raw)
    assert "Storage and migrations" in ctx     # the fix survives despite the long Highlights


# ── _cap_fresh_confidence ───────────────────────────────────────────────────

_FRESH_RELEASE = {"tag": "v2026.6.9", "published_at": "2026-06-21T01:00:00Z"}


def test_cap_fresh_confidence_high_to_medium_when_fresh():
    a = {"confidence": "high"}
    capped = agent._cap_fresh_confidence(a, "2026.6.9", "2026-06-21T08:00:00Z", _FRESH_RELEASE)
    assert capped is True
    assert a["confidence"] == "medium"          # never trips the low-confidence deploy guard


def test_cap_fresh_confidence_leaves_medium_and_low_alone():
    for level in ("medium", "low"):
        a = {"confidence": level}
        assert agent._cap_fresh_confidence(a, "2026.6.9", "2026-06-21T08:00:00Z", _FRESH_RELEASE) is False
        assert a["confidence"] == level


def test_cap_fresh_confidence_no_cap_once_release_is_old():
    a = {"confidence": "high"}
    # assessed 10 days after publish → outside the fresh window → analyst's high stands
    assert agent._cap_fresh_confidence(a, "2026.6.9", "2026-07-01T08:00:00Z", _FRESH_RELEASE) is False
    assert a["confidence"] == "high"


def test_build_context_no_truncation_note_when_under_cap(monkeypatch):
    monkeypatch.setattr(config, "MAX_ISSUES_IN_CONTEXT", 30)
    ctx = agent.build_context(_raw_with_n_issues(4))
    assert "Showing the top" not in ctx
    for n in (1, 2, 3, 4):
        assert f"### #{n} " in ctx


# ── _cap_thin_evidence_confidence ────────────────────────────────────────────

def test_cap_thin_evidence_when_validator_unreviewed():
    a = {"confidence": "high"}
    reason = agent._cap_thin_evidence_confidence(a, validator_unreviewed=True, scout_degraded=False)
    assert reason == "validator unavailable"
    assert a["confidence"] == "medium"          # single-model → never "high"


def test_cap_thin_evidence_when_scout_degraded():
    a = {"confidence": "high"}
    reason = agent._cap_thin_evidence_confidence(a, validator_unreviewed=False, scout_degraded=True)
    assert reason == "issue scout was incomplete"
    assert a["confidence"] == "medium"


def test_cap_thin_evidence_no_cap_when_full_evidence():
    a = {"confidence": "high"}
    assert agent._cap_thin_evidence_confidence(
        a, validator_unreviewed=False, scout_degraded=False) is None
    assert a["confidence"] == "high"            # a fully-reviewed, fully-scouted high stands


# ── _degraded_input_reason: fail closed on a wholly-failed scout (D01) ────────

def test_degraded_input_fails_closed_on_failed_scout_with_no_issues():
    # A wholly-failed scout (source_status github_issues 'failed') that left NO cached ledger
    # issues must fail closed — never publish a clean verdict over a scout that saw nothing.
    raw = {"target_version": "2026.6.11",
           "sources": {"latest_release": {"tag": "v2026.6.11"}, "github_issues": []},
           "source_status": {"github_issues": {"status": "failed"}}}
    assert agent._degraded_input_reason(raw, "2026.6.11") is not None


def test_degraded_input_proceeds_when_failed_scout_has_cached_issues():
    # If the scout failed but the ledger still carries issues, proceed (there IS evidence —
    # not a false-clean); confidence is capped by _cap_thin_evidence_confidence instead.
    raw = {"target_version": "2026.6.11",
           "sources": {"latest_release": {"tag": "v2026.6.11"},
                       "github_issues": [{"number": 1, "affects_version": True}]},
           "source_status": {"github_issues": {"status": "failed"}}}
    assert agent._degraded_input_reason(raw, "2026.6.11") is None


def test_degraded_input_proceeds_on_clean_empty_scout():
    # A genuinely clean release (scout 'empty', 0 issues) is NOT degraded — it must assess.
    raw = {"target_version": "2026.6.11",
           "sources": {"latest_release": {"tag": "v2026.6.11"}, "github_issues": []},
           "source_status": {"github_issues": {"status": "empty"}}}
    assert agent._degraded_input_reason(raw, "2026.6.11") is None


def test_cap_thin_evidence_leaves_medium_and_low_alone():
    for level in ("medium", "low"):
        a = {"confidence": level}
        assert agent._cap_thin_evidence_confidence(
            a, validator_unreviewed=True, scout_degraded=True) is None
        assert a["confidence"] == level


# ── _degraded_input_reason / fail closed on degraded collection ──────────────

def _good_raw():
    return {"target_version": "1.0",
            "sources": {"latest_release": {"tag": "v1.0"}, "github_issues": []}}


def test_degraded_input_none_when_usable():
    assert agent._degraded_input_reason(_good_raw(), "1.0") is None


@pytest.mark.parametrize("mutate,version", [
    (lambda r: r.update(pipeline_aborted=True, abort_reason="timeout after npm"), "1.0"),
    (lambda r: r.update(sources={}), "1.0"),
    (lambda r: r.update(sources={"latest_release": {}}), "1.0"),  # release without a tag
    (lambda r: None, ""),          # empty version
    (lambda r: None, "unknown"),   # unresolved version
])
def test_degraded_input_flags_bad_collections(mutate, version):
    raw = _good_raw()
    mutate(raw)
    assert agent._degraded_input_reason(raw, version) is not None


def test_pipeline_fails_closed_on_aborted_collection_without_spending(tmp_path, monkeypatch):
    """H3 regression: a timed-out/aborted collect (pipeline_aborted, empty sources) must NOT
    drive the LLM — the pipeline returns success:False before any openrouter_call, so the
    last good page is kept rather than overwritten with a verdict over empty data."""
    monkeypatch.setattr(config, "ASSESSMENT_FILE", tmp_path / "assessment.json")
    monkeypatch.setattr(agent, "openrouter_call",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no LLM on degraded input")))
    raw = {"target_version": "", "sources": {}, "pipeline_aborted": True,
           "abort_reason": "timeout after npm"}
    result = agent.run_assessment_pipeline(raw=raw)
    assert result["success"] is False
    assert "degraded input" in result["error"]
    assert not config.ASSESSMENT_FILE.exists()   # nothing published / overwritten


def test_build_context_includes_ongoing_majors_as_context():
    raw = _raw_with_n_issues(2)
    raw["sources"]["ongoing_majors"] = [
        {"number": 555, "severity": "critical", "title": "old major bug",
         "reactions": 99, "category": "diamond_lobster"},
    ]
    ctx = agent.build_context(raw)
    assert "Ongoing Majors" in ctx
    assert "#555" in ctx
    assert "NOT specific to this release" in ctx


def test_build_context_continuity_is_symmetric_not_a_lock():
    raw = _raw_with_n_issues(2)
    assert "Continuity" not in agent.build_context(raw)  # no prior verdict → no anchor
    ctx = agent.build_context(raw, {"recommendation": "⏸️", "confidence": "high",
                                     "assessed_at": "2026-06-10T00:00:00+00:00"})
    assert "Continuity" in ctx
    assert "⏸️" in ctx  # prior verdict surfaced for continuity
    # Holds against NOISE only...
    assert "NOISE" in ctx
    # ...but the verdict must still track the current broken-state and can move DOWN
    # when severity worsens — not a one-directional "keep". Guards the symmetric-anchor
    # fix against a regression back to a sticky verdict.
    assert "BROKEN" in ctx
    assert "DOWNGRADE" in ctx
    assert "KEEP the previous verdict" not in ctx


def test_build_context_pre_release_framed_as_staged_fix():
    # With no pre-release, the context just says there is none (no retired 🔄 copy).
    ctx = agent.build_context(_raw_with_n_issues(2))  # latest_prerelease is None
    assert "no pre-release ahead of the current stable" in ctx
    assert "🔄" not in ctx
    # When an ahead-of-stable pre-release exists, it's framed as a STAGED fix that
    # does not lift the verdict (the fix isn't shipped yet).
    raw = _raw_with_n_issues(2)
    raw["sources"]["latest_prerelease"] = {"tag": "v2026.6.9-beta.1",
                                           "published_at": "2026-06-18T00:00:00Z"}
    ctx2 = agent.build_context(raw)
    assert "v2026.6.9-beta.1" in ctx2
    assert "staged fix" in ctx2 and "🔄" not in ctx2


def test_normalize_recommendation_collapses_retired_wait():
    # 🔄 "wait for next release" is retired (3-verdict rubric ✅/⚠️/⏸️). Any stray 🔄
    # — model output or old history — collapses to ⏸️.
    assert agent._norm_rec("🔄") == "⏸️"
    for v in ("✅", "⚠️", "⏸️"):
        assert agent._norm_rec(v) == v
    a = {"recommendation": "🔄"}
    assert agent._normalize_recommendation(a) is True
    assert a["recommendation"] == "⏸️"
    a = {"recommendation": "⚠️"}
    assert agent._normalize_recommendation(a) is False
    assert a["recommendation"] == "⚠️"


def test_validate_assessment_rejects_retired_wait_verdict():
    # 🔄 is no longer a valid recommendation.
    base = {"recommendation": "🔄", "headline": "h", "thesis": "t", "confidence": "medium"}
    assert any("recommendation" in e.lower() for e in agent.validate_assessment(base))
    base["recommendation"] = "⏸️"
    assert not any("recommendation" in e.lower() for e in agent.validate_assessment(base))


# ── model config ────────────────────────────────────────────────────────────

def test_fallback_models_have_valid_slug_shape():
    # An OpenRouter slug is exactly provider/model (one slash). The old config
    # shipped a double-prefixed "openrouter/deepseek/deepseek-v4-flash" that 400s.
    assert config.FALLBACK_MODELS, "expected at least one fallback"
    for fb in config.FALLBACK_MODELS:
        assert set(fb) >= {"model", "reasoning"}
        assert fb["model"].count("/") == 1, f"bad slug: {fb['model']}"


def test_fallbacks_do_not_repeat_primary():
    # No point falling back to the model that just failed.
    assert config.PRIMARY_MODEL not in {fb["model"] for fb in config.FALLBACK_MODELS}


def test_validator_fallbacks_are_distinct_seats():
    # A second reviewer has to differ from the validator that just failed AND from every
    # model that can write the analysis — otherwise the "independent review" is the failed
    # seat retried, or the analyst grading itself.
    slugs = [fb["model"] for fb in config.VALIDATOR_FALLBACK_MODELS]
    for fb in config.VALIDATOR_FALLBACK_MODELS:
        assert set(fb) >= {"model", "reasoning"}
        assert fb["model"].count("/") == 1, f"bad slug: {fb['model']}"
    assert len(slugs) == len(set(slugs))
    writers = {config.PRIMARY_MODEL, *(fb["model"] for fb in config.FALLBACK_MODELS)}
    assert not set(slugs) & (writers | {config.VALIDATOR_MODEL})


def test_assessment_max_tokens_exceeds_default():
    # The whole point is to clear the 4k openrouter_call default that truncated JSON.
    assert config.ASSESSMENT_MAX_TOKENS > 4000


# ── append_history ──────────────────────────────────────────────────────────

def test_append_history_writes_entry(tmp_path, monkeypatch):
    hist = tmp_path / "history.json"
    monkeypatch.setattr(config, "HISTORY_FILE", hist)
    agent.append_history("1.0", _valid_assessment(headline="first"), {"cost_usd": 0.001})
    data = json.loads(hist.read_text())
    assert len(data) == 1
    assert data[0]["version"] == "1.0"
    assert data[0]["recommendation"] == "✅"


def test_append_history_dedupes_same_version(tmp_path, monkeypatch):
    hist = tmp_path / "history.json"
    monkeypatch.setattr(config, "HISTORY_FILE", hist)
    agent.append_history("1.0", _valid_assessment(), {"cost_usd": 0.001})
    agent.append_history("1.0", _valid_assessment(recommendation="⏸️"), {"cost_usd": 0.001})
    data = json.loads(hist.read_text())
    assert len(data) == 1
    assert data[0]["recommendation"] == "⏸️"


def test_append_history_records_issue_counts(tmp_path, monkeypatch):
    # The per-release counts power the release-health trend chart on the frontend.
    hist = tmp_path / "history.json"
    monkeypatch.setattr(config, "HISTORY_FILE", hist)
    a = _valid_assessment(known_issues=[
        {"severity": "high", "category": "regression"},
        {"severity": "medium", "category": "regression"},
        {"severity": "low", "category": "active"},
    ])
    agent.append_history("1.0", a, {"cost_usd": 0.0})
    e = json.loads(hist.read_text())[0]
    assert e["issues"] == 3
    assert e["regressions"] == 2
    assert e["high"] == 1


# ── append_timeline (per-run series for the Trends charts) ───────────────────

def test_append_timeline_appends_every_run(tmp_path, monkeypatch):
    tl = tmp_path / "timeline.json"
    monkeypatch.setattr(config, "TIMELINE_FILE", tl)
    a = _valid_assessment(known_issues=[
        {"severity": "critical", "category": "regression"},
        {"severity": "high", "category": "regression"},
        {"severity": "medium", "category": "active"},
        {"severity": "low", "category": "active"},
    ])
    # Same version twice — unlike append_history this must NOT dedupe (it's a time series).
    agent.append_timeline("1.0", a, {"cost_usd": 0.02, "latency_ms": 120000})
    agent.append_timeline("1.0", a, {"cost_usd": 0.03, "latency_ms": 90000})
    rows = json.loads(tl.read_text())
    assert len(rows) == 2                          # appended, not deduped
    e = rows[0]
    assert e["version"] == "1.0" and e["issues"] == 4 and e["regressions"] == 2
    assert e["critical"] == 1 and e["high"] == 1 and e["medium"] == 1 and e["low"] == 1
    assert e["cost_usd"] == 0.02 and e["latency_ms"] == 120000
    assert "t" in e


def test_append_timeline_prunes_to_keep(tmp_path, monkeypatch):
    tl = tmp_path / "timeline.json"
    monkeypatch.setattr(config, "TIMELINE_FILE", tl)
    monkeypatch.setattr(config, "TIMELINE_KEEP", 5)
    for _ in range(8):
        agent.append_timeline("1.0", _valid_assessment(), {"cost_usd": 0.01, "latency_ms": 1000})
    assert len(json.loads(tl.read_text())) == 5


# ── shared assessed_at (one run stamp across output / history / timeline) ──────

def _recent_stamp():
    # A day old, not a fixed date: append_history/append_timeline drop entries past
    # their 90-day window, so a hard-coded stamp starts failing once it ages out.
    return (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0).isoformat()


def test_append_history_uses_passed_assessed_at(tmp_path, monkeypatch):
    # The pipeline threads its single assessed_at so the history entry, the timeline
    # point, and assessment.json all carry the SAME instant (no 3-way now() drift).
    hist = tmp_path / "history.json"
    monkeypatch.setattr(config, "HISTORY_FILE", hist)
    stamp = _recent_stamp()
    agent.append_history("1.0", _valid_assessment(), {"cost_usd": 0.0}, assessed_at=stamp)
    assert json.loads(hist.read_text())[0]["assessed_at"] == stamp


def test_append_timeline_uses_passed_assessed_at(tmp_path, monkeypatch):
    tl = tmp_path / "timeline.json"
    monkeypatch.setattr(config, "TIMELINE_FILE", tl)
    stamp = _recent_stamp()
    agent.append_timeline("1.0", _valid_assessment(), {"cost_usd": 0.0, "latency_ms": 0},
                          assessed_at=stamp)
    assert json.loads(tl.read_text())[0]["t"] == stamp


# ── soft continuity/count contradiction (non-overriding) ──────────────────────

def _prev(rec, high, version="1.0"):
    return {"version": version, "recommendation": rec, "high": high}


def _ki(n_high):
    return [{"severity": "high", "category": "active"} for _ in range(n_high)]


def test_continuity_flags_upgrade_without_evidence_improving():
    # Verdict eased ⏸️ → ✅ but the high/critical count did NOT fall → soft flag.
    prev = _prev("⏸️", high=3)
    a = _valid_assessment(recommendation="✅", known_issues=_ki(3))
    note = agent._continuity_contradiction(prev, a)
    assert note and "⏸️→✅" in note and "3→3" in note


def test_continuity_silent_when_high_count_falls():
    # An upgrade justified by fewer high issues (debunked/downgraded) is NOT flagged.
    prev = _prev("⏸️", high=3)
    a = _valid_assessment(recommendation="⚠️", known_issues=_ki(1))
    assert agent._continuity_contradiction(prev, a) is None


def test_continuity_silent_on_downgrade():
    # Getting MORE cautious can never contradict continuity.
    prev = _prev("⚠️", high=1)
    a = _valid_assessment(recommendation="⏸️", known_issues=_ki(5))
    assert agent._continuity_contradiction(prev, a) is None


def test_continuity_silent_when_verdict_unchanged():
    prev = _prev("⚠️", high=2)
    a = _valid_assessment(recommendation="⚠️", known_issues=_ki(2))
    assert agent._continuity_contradiction(prev, a) is None


def test_continuity_silent_without_prev():
    a = _valid_assessment(recommendation="✅", known_issues=_ki(3))
    assert agent._continuity_contradiction(None, a) is None


def test_continuity_normalizes_retired_verdict():
    # A prior 🔄 (retired) reads as ⏸️, so ⏸️→⚠️ with a flat high count still flags.
    prev = _prev("🔄", high=2)
    a = _valid_assessment(recommendation="⚠️", known_issues=_ki(2))
    note = agent._continuity_contradiction(prev, a)
    assert note and "⏸️→⚠️" in note


def test_continuity_silent_when_prev_count_missing():
    # No comparable prior count → nothing to contradict (fail open).
    prev = {"version": "1.0", "recommendation": "⏸️"}   # no "high"
    a = _valid_assessment(recommendation="✅", known_issues=_ki(3))
    assert agent._continuity_contradiction(prev, a) is None


# ── budget gate ─────────────────────────────────────────────────────────────

def test_budget_gate_aborts_without_spending(tmp_path, monkeypatch):
    # Today's spend already exceeds the daily limit → pipeline must refuse to start
    # and make NO LLM call.
    usage = tmp_path / "usage.json"
    usage.write_text(json.dumps([
        {"timestamp": lib.now_iso(), "cost_usd": 99.0, "success": True},
    ]))
    monkeypatch.setattr(config, "USAGE_LOG_FILE", usage)

    def _boom(*a, **k):
        raise AssertionError("openrouter_call must not run when the budget gate trips")
    monkeypatch.setattr(agent, "openrouter_call", _boom)

    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [],
        "clawsweeper": {}, "release_history": [],
    }}
    result = agent.run_assessment_pipeline(raw=raw)
    assert result["success"] is False
    assert "budget exceeded" in result["error"]


def test_budget_gate_emits_no_real_webhook_post(tmp_path, monkeypatch):
    # The budget gate calls notify(); the suite must never POST to a real webhook,
    # even when the dev's .env populated ALERT_WEBHOOK_URL (the autouse
    # _no_real_webhook fixture nulls it). Spy on the network to prove no POST.
    usage = tmp_path / "usage.json"
    usage.write_text(json.dumps([
        {"timestamp": lib.now_iso(), "cost_usd": 99.0, "success": True},
    ]))
    monkeypatch.setattr(config, "USAGE_LOG_FILE", usage)
    monkeypatch.setattr(agent, "openrouter_call",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no LLM")))
    posted = []
    monkeypatch.setattr(lib.urllib.request, "urlopen",
                        lambda *a, **k: posted.append(a))

    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [],
        "clawsweeper": {}, "release_history": [],
    }}
    result = agent.run_assessment_pipeline(raw=raw)
    assert result["success"] is False
    assert posted == []  # no webhook POST happened


def _raw_sources():
    return {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [],
        "clawsweeper": {}, "release_history": [],
    }}


def test_schema_invalid_primary_retries_on_fallback_then_refines_clean(tmp_path, monkeypatch):
    """A primary that PARSES but fails the assessment schema (thesis too short here; on the
    box on 2026-09-08 it was well-formed JSON with no recommendation/headline/thesis) is a
    failed attempt: the fallback model gets the same prompt and the run continues from ITS
    assessment. The published validation_errors describe the final (refined) assessment,
    the deploy gate passes, and the discarded primary's spend is still logged."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(config, "PARSE_FAILURE_DIR", tmp_path / "pf")

    primary = _valid_assessment(thesis="too short")          # < 100 chars → schema-invalid
    fallback = _valid_assessment(headline="fallback wrote this")
    refined = _valid_assessment(headline="refined")
    review = {"agrees": False, "critique": "thesis is too thin", "suggested_recommendation": "✅"}
    seen = []

    def fake_call(model, system, user, **kw):
        seen.append(model)
        if "VALIDATOR" in system:                            # validator step
            parsed, cost = review, 0.002
        elif "previously produced an assessment" in system:  # refinement step
            parsed, cost = refined, 0.003
        elif model == config.PRIMARY_MODEL:                  # primary: parses, invalid
            parsed, cost = dict(primary), 0.031
        else:                                                # fallback model: clean
            parsed, cost = fallback, 0.014
        return {"success": True, "parsed": parsed, "model": model, "content": "{...}",
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": cost, "latency_ms": 1}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    result = agent.run_assessment_pipeline(raw=_raw_sources())
    assert result["success"] is True
    assert seen[:2] == [config.PRIMARY_MODEL, config.FALLBACK_MODELS[0]["model"]]

    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["refined"] is True
    assert saved["assessment"]["headline"] == "refined"
    assert saved["validation_errors"] == []      # the clean REFINED assessment
    assert saved["pipeline_steps"][0]["model"] == config.FALLBACK_MODELS[0]["model"]
    assert config.HISTORY_FILE.exists()          # deployable → folded into the persistent record
    log = json.loads(config.USAGE_LOG_FILE.read_text())
    discarded = [e for e in log if e["cost_usd"] == 0.031]
    assert len(discarded) == 1 and discarded[0]["success"] is False   # billed, discarded, logged
    assert result["usage"]["api_calls"] == 4     # invalid primary + fallback + validator + refine


def test_schema_invalid_refinement_keeps_primary_and_publishes(tmp_path, monkeypatch, capsys):
    """The 2026-09-08 00:52Z run: the refinement call returned JSON that parsed but had no
    recommendation/headline/thesis. It was accepted, the deploy guard blocked the page, and
    the last good page stood for 12 h. Now that output is a failed refinement: the validated
    primary ships, its spend is logged, and the raw text is kept for forensics."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(config, "PARSE_FAILURE_DIR", tmp_path / "pf")
    primary = _valid_assessment(headline="the primary")
    review = {"agrees": False, "critique": "thin", "suggested_recommendation": "⏸️"}
    bad_refine = {"known_issues": [], "changes": [], "evidence": {"for_updating": []}}

    def fake_call(model, system, user, **kw):
        if "VALIDATOR" in system:
            return {"success": True, "parsed": review, "model": model,
                    "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.02, "latency_ms": 1}}
        if "previously produced an assessment" in system:
            return {"success": True, "parsed": dict(bad_refine), "model": model,
                    "content": '{"known_issues": [], "changes": []}',
                    "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.05, "latency_ms": 1,
                              "provider": "Wafer", "finish_reason": "stop"}}
        return {"success": True, "parsed": primary, "model": model,
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.03, "latency_ms": 1}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    result = agent.run_assessment_pipeline(raw=_raw_sources())
    assert result["success"] is True
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["refined"] is False
    assert saved["assessment"]["headline"] == "the primary"
    assert saved["validation_errors"] == []
    assert config.HISTORY_FILE.exists()                              # published, not blocked
    costs = [e["cost_usd"] for e in json.loads(config.USAGE_LOG_FILE.read_text())]
    assert 0.05 in costs                                             # the refine's spend logged
    kept = list((tmp_path / "pf").glob("*.txt"))
    assert len(kept) == 1
    text = kept[0].read_text()
    assert text.startswith(f"# model: {config.PRIMARY_MODEL}\n# reason: refinement: schema-invalid — "
                           "Missing required field: recommendation; Missing required field: headline; "
                           "Missing required field: thesis (provider: Wafer, finish: stop)\n\n")
    assert text.endswith('{"known_issues": [], "changes": []}')
    out = capsys.readouterr().out
    assert "Refinement unusable (refinement: schema-invalid" in out


def test_schema_invalid_primary_output_is_a_failed_attempt(tmp_path, monkeypatch, capsys):
    """_step_primary on its own: a schema-invalid primary counts as a failed attempt (raw text
    kept, journal names it), the fallback is tried, and both attempts are on the record."""
    monkeypatch.setattr(config, "PARSE_FAILURE_DIR", tmp_path / "pf")
    good = _valid_assessment()
    calls = []

    def fake_call(model, system, user, **kw):
        calls.append(model)
        if model == config.PRIMARY_MODEL:
            return {"success": True, "parsed": {"known_issues": []}, "model": model,
                    "content": '{"known_issues": []}',
                    "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.01, "latency_ms": 1,
                              "provider": "Phala", "finish_reason": ""}}
        return {"success": True, "parsed": good, "model": model,
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.01, "latency_ms": 1}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    res = agent._step_primary("ctx")
    assert calls == [config.PRIMARY_MODEL, config.FALLBACK_MODELS[0]["model"]]
    assert res["parsed"] == good
    assert [a["model"] for a in res["attempts"]] == calls
    kept = list((tmp_path / "pf").glob("*.txt"))
    assert len(kept) == 1
    assert "(provider: Phala, finish: ?)" in kept[0].read_text()
    assert "Primary model failed: analyst: schema-invalid — Missing required field" in capsys.readouterr().out


def test_reject_if_invalid_leaves_failed_and_clean_results_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PARSE_FAILURE_DIR", tmp_path / "pf")
    failed = {"success": False, "parsed": {}, "error": "boom", "usage": {}}
    unparseable = {"success": True, "parsed": {"error": "Failed to parse JSON"}, "usage": {}}
    clean = {"success": True, "parsed": _valid_assessment(), "content": "x", "usage": {}}
    retired = {"success": True, "parsed": _valid_assessment(recommendation="🔄"), "usage": {}}
    not_an_object = {"success": True, "parsed": [1, 2], "content": "[1, 2]", "usage": {}}
    assert agent._reject_if_invalid(failed, "m", "analyst") == []
    assert agent._reject_if_invalid(unparseable, "m", "analyst") == []
    assert agent._reject_if_invalid(clean, "m", "analyst") == []
    assert "error" not in clean["parsed"]
    assert agent._reject_if_invalid(retired, "m", "analyst") == []      # 🔄 → ⏸️, not a failure
    assert retired["parsed"]["recommendation"] == "⏸️"
    errs = agent._reject_if_invalid(not_an_object, "m", "analyst")
    assert errs == ["Response is not a JSON object (got list)"]
    assert not_an_object["parsed"]["error"].startswith("analyst: schema-invalid — Response is not a JSON object")
    assert not (tmp_path / "pf").exists() or len(list((tmp_path / "pf").glob("*.txt"))) == 1


def test_split_thesis_reply_is_accepted_not_a_failed_attempt(tmp_path, monkeypatch):
    """The 2026-09-10/11 shape end to end: a complete assessment whose thesis came out as
    consecutive bare strings parses to the assessment (paragraphs joined by a blank line)
    and passes the schema check — it no longer sends the analyst step to the fallback."""
    from openclaw_status import lib
    monkeypatch.setattr(config, "PARSE_FAILURE_DIR", tmp_path / "pf")
    p1 = "First paragraph: the top blockers form a coherent cluster of upgrade failures (#142585)."
    p2 = "Second paragraph: after a successful upgrade, #143131 deletes gateway.auth silently."
    p3 = "Third paragraph: the recommendation stays at the prior verdict; nothing is staged."
    good = _valid_assessment()
    good["thesis"] = p1
    raw = json.dumps(good, ensure_ascii=False, indent=2)
    assert raw.count(f'"thesis": "{p1}"') == 1
    raw = raw.replace(f'"thesis": "{p1}"', f'"thesis": "{p1}",\n  "{p2}",\n  "{p3}"')
    assert raw.count(p2) == 1
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)

    parsed = lib.extract_json(raw)
    assert parsed["thesis"] == f"{p1}\n\n{p2}\n\n{p3}"
    result = {"success": True, "parsed": parsed, "model": config.PRIMARY_MODEL,
              "content": raw, "usage": {}}
    assert agent._reject_if_invalid(result, config.PRIMARY_MODEL, "analyst") == []
    assert result["parsed"]["recommendation"] == good["recommendation"]
    assert not (tmp_path / "pf").exists()


def test_blocked_deploy_alerts_instead_of_green_summary(tmp_path, monkeypatch):
    """A run the deploy guard refuses (low confidence here) must reach the channel as a 🛑
    "NOT PUBLISHED" notice — never as the green run summary. 2026-09-08: a blocked run went
    out as "✅ OpenClaw Status — v2026.9.2 ?" and the stale page sat unnoticed for 12 h."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    sent = []
    monkeypatch.setattr(agent, "notify", lambda text: sent.append(text) or True)
    primary = _valid_assessment(confidence="low")
    review = {"agrees": True, "critique": "fine"}

    def fake_call(model, system, user, **kw):
        parsed = review if "VALIDATOR" in system else primary
        return {"success": True, "parsed": parsed, "model": model,
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.01, "latency_ms": 1}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    result = agent.run_assessment_pipeline(raw=_raw_sources())
    assert result["success"] is True                     # the assessment ran; the page didn't move
    assert not config.HISTORY_FILE.exists()
    blocked = [m for m in sent if m.startswith("🛑 OpenClaw Status — v1.0 assessed but NOT PUBLISHED")]
    assert len(blocked) == 1
    assert "confidence is 'low'" in blocked[0]
    assert "The live page is unchanged" in blocked[0]
    assert "this run $0.0200" in blocked[0]
    assert not any(m.startswith("✅ OpenClaw Status —") for m in sent)


def test_refinement_header_names_its_trigger(monkeypatch, capsys):
    """The step-3 header used to say "validator disagreed" even when the validator AGREED and
    only a material mis-tag forced the pass (2026-09-09 10:52Z run)."""
    monkeypatch.setattr(agent, "openrouter_call",
                        lambda *a, **k: {"success": False, "parsed": {}, "model": "m",
                                         "usage": {}, "error": "x"})
    agent._step_refinement("ctx", _valid_assessment(), {"agrees": True},
                           reason="validator agreed but flagged a material mis-tag")
    assert "STEP 3/3 — Refinement (validator agreed but flagged a material mis-tag)" in capsys.readouterr().out
    agent._step_refinement("ctx", _valid_assessment(), {"agrees": False})
    assert "STEP 3/3 — Refinement (validator disagreed)" in capsys.readouterr().out


def test_minor_miscat_skips_refine_material_forces_it(tmp_path, monkeypatch):
    """The materiality gate end-to-end: a validator that AGREES but flags a mis-tag on a
    low-ranked non-blocker must NOT trigger the refinement call — the flag stays visible
    in the published review and the run reports the agreement the validator actually
    stated. The same flag on a tier-1 issue must still force the refine."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")

    issues = ([{"number": n, "title": f"blocker {n}", "severity": "critical",
                "affects_version": True} for n in range(1, 9)]
              + [{"number": 30, "title": "minor glitch", "severity": "medium"}])
    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": issues,
        "clawsweeper": {}, "release_history": [],
    }}

    def make_fake(review, steps):
        def fake_call(model, system, user, **kw):
            if "VALIDATOR" in system:
                steps.append("validator")
                parsed = dict(review)
            elif "previously produced an assessment" in system:
                steps.append("refine")
                parsed = _valid_assessment()
            else:
                steps.append("primary")
                parsed = _valid_assessment()
            return {"success": True, "parsed": parsed, "model": model,
                    "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1}}
        return fake_call

    # minor mis-tag on the low-ranked medium → refine step never called
    steps = []
    monkeypatch.setattr(agent, "openrouter_call", make_fake(
        {"agrees": True, "critique": "categorizations sound",
         "miscategorized_issues": ["#30: windows -> macos"]}, steps))
    assert agent.run_assessment_pipeline(raw=raw)["success"] is True
    assert steps == ["primary", "validator"]
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["refined"] is False
    assert saved["validator_agrees"] is True     # the agreement the validator itself stated
    assert saved["validator_review"]["miscategorized_issues"] == ["#30: windows -> macos"]

    # the same dispute on a tier-1 issue → still refines
    steps = []
    monkeypatch.setattr(agent, "openrouter_call", make_fake(
        {"agrees": True, "critique": "categorizations sound",
         "miscategorized_issues": ["#3: windows -> macos"]}, steps))
    assert agent.run_assessment_pipeline(raw=raw)["success"] is True
    assert steps == ["primary", "validator", "refine"]
    assert json.loads(config.ASSESSMENT_FILE.read_text())["refined"] is True


# ── run-completion summary message ───────────────────────────────────────────

def test_discarded_primary_spend_is_logged_and_counted(tmp_path, monkeypatch):
    """M5: a primary that HTTP-succeeds but parse-fails, then a fallback succeeds — the
    primary's real billed cost must still reach the usage log / budget tracker and the run's
    reported total, not vanish because only the final attempt is returned."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    valid = _valid_assessment()

    def fake_call(model, system, user, **kw):
        if model == config.PRIMARY_MODEL:                       # billed, but unparseable
            return {"success": True, "parsed": {"error": "unparseable"}, "model": model,
                    "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.04, "latency_ms": 1}}
        return {"success": True, "parsed": valid, "model": model,   # fallback succeeds
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.03, "latency_ms": 1}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [], "clawsweeper": {}, "release_history": [],
    }}
    result = agent.run_assessment_pipeline(raw=raw, single_call=True)
    assert result["success"] is True

    costs = sorted(e.get("cost_usd", 0) for e in json.loads(config.USAGE_LOG_FILE.read_text()))
    assert 0.04 in costs and 0.03 in costs           # discarded primary AND kept fallback logged
    assert result["usage"]["cost_usd"] == pytest.approx(0.07)   # run total includes both


def test_refine_unparseable_billed_spend_is_logged(tmp_path, monkeypatch):
    """D09: a refine call that HTTP-succeeds (billed) but returns unparseable JSON must still
    have its cost logged. Previously it fell to the fallback-to-primary branch and its spend
    vanished from the usage log / budget gate — the only billed path that dropped its money."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    primary = _valid_assessment()
    review = {"agrees": False, "critique": "thin", "suggested_recommendation": "⏸️"}

    def fake_call(model, system, user, **kw):
        if "VALIDATOR" in system:                                    # validator disagrees → refine
            return {"success": True, "parsed": review, "model": model,
                    "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.02, "latency_ms": 1}}
        if "previously produced an assessment" in system:            # refine: billed, unparseable
            return {"success": True, "parsed": {"error": "unparseable"}, "model": model,
                    "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.05, "latency_ms": 1}}
        return {"success": True, "parsed": primary, "model": model,  # primary succeeds
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.03, "latency_ms": 1}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [], "clawsweeper": {}, "release_history": [],
    }}
    result = agent.run_assessment_pipeline(raw=raw)
    assert result["success"] is True                                 # falls back to the primary
    costs = [e.get("cost_usd", 0) for e in json.loads(config.USAGE_LOG_FILE.read_text())]
    assert 0.05 in costs                                             # the refine's billed spend was logged


def test_run_summary_message_includes_run_and_total_cost():
    msg = agent._run_summary_message("2026.6.6", "⏸️", 0.022, 0.13, 0.45, 7)
    assert "v2026.6.6" in msg
    assert "⏸️" in msg
    assert "7 known issues" in msg
    assert "this run $0.0220" in msg   # the cost of this run
    assert "today $0.13" in msg        # running daily total
    assert "month $0.45" in msg        # running monthly total


def test_run_summary_message_singular_issue():
    assert "(1 known issue)" in agent._run_summary_message("1.0", "✅", 0.0, 0.0, 0.0, 1)


def test_run_summary_message_names_its_reason():
    msg = agent._run_summary_message("1.1", "⚠️", 0.01, 0.02, 0.3, 2, reason="verdict ✅ → ⚠️")
    assert msg.startswith("✅ OpenClaw Status — v1.1 ⚠️ — verdict ✅ → ⚠️ (2 known issues) · ")


def test_summary_reason_only_for_a_new_version_or_a_changed_verdict():
    assert agent._summary_reason(None, "⚠️") == "new version"
    assert agent._summary_reason({"version": "1.0"}, "⚠️") == "new version"   # no verdict on record
    assert agent._summary_reason({"recommendation": "⚠️"}, "⚠️") is None
    assert agent._summary_reason({"recommendation": "⚠️"}, "✅") == "verdict ⚠️ → ✅"
    assert agent._summary_reason({"recommendation": "🔄"}, "⏸️") is None      # retired 🔄 reads as ⏸️


def test_pipeline_sends_summary_only_on_new_version_or_verdict_change(tmp_path, monkeypatch):
    """2026-10-28: a green summary per re-assessment came to ~37 in two weeks of near-daily
    releases. A published run now speaks up only when the page's answer moves; problems
    (blocked, failed, cost, slow, continuity) still alert on every run."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    sent = []
    monkeypatch.setattr(agent, "notify", lambda text: sent.append(text) or True)
    verdict = {"now": "✅"}
    monkeypatch.setattr(agent, "openrouter_call", lambda model, *a, **kw: {
        "success": True, "parsed": _valid_assessment(recommendation=verdict["now"]), "model": model,
        "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1}})

    def raw(version):
        return {"target_version": version, "sources": {
            "latest_release": {"tag": f"v{version}", "published_at": "2026-01-01T00:00:00Z"},
            "latest_prerelease": None, "github_issues": [], "clawsweeper": {}, "release_history": [],
        }}

    def summaries():
        return [m for m in sent if m.startswith("✅ OpenClaw Status —")]

    assert agent.run_assessment_pipeline(raw=raw("1.0"), single_call=True)["success"] is True
    assert len(summaries()) == 1 and "v1.0 ✅ — new version" in summaries()[-1]
    assert agent.run_assessment_pipeline(raw=raw("1.0"), single_call=True)["success"] is True
    assert len(summaries()) == 1                       # same version, same verdict: quiet
    verdict["now"] = "⚠️"
    assert agent.run_assessment_pipeline(raw=raw("1.0"), single_call=True)["success"] is True
    assert len(summaries()) == 2 and "v1.0 ⚠️ — verdict ✅ → ⚠️" in summaries()[-1]
    assert agent.run_assessment_pipeline(raw=raw("1.1"), single_call=True)["success"] is True
    assert len(summaries()) == 3 and "v1.1 ⚠️ — new version" in summaries()[-1]


def test_validator_disagrees_triggers_refine():
    # explicit disagreement → refine
    assert agent._validator_disagrees({"agrees": False}) is True
    # clean agreement → no refine
    assert agent._validator_disagrees({"agrees": True}) is False
    assert agent._validator_disagrees({"agrees": True, "miscategorized_issues": []}) is False
    # a concrete mis-categorization overrides a soft "agrees" — the validator can't
    # rubber-stamp the analyst's labels (e.g. the #92843 macOS-tagged-Windows class).
    # Without ranking context every mis-cat is material (the fail-closed default).
    assert agent._validator_disagrees(
        {"agrees": True, "miscategorized_issues": ["#92843: windows -> macos"]}) is True
    # a failed/unreviewed validator never forces a refine
    assert agent._validator_disagrees({"agrees": False, "unreviewed": True}) is False


# Ranked ledger list for the materiality gate: 8 tier-1 entries (ranks 1-8), then
# mid/tail entries — one high-severity non-tier-1 (blocker class) and two mediums.
_RANKED = (
    [{"number": n, "severity": "critical"} for n in range(1, 9)]
    + [{"number": 21, "severity": "high"},
       {"number": 30, "severity": "medium"},
       {"number": 31, "severity": "medium"}]
)


def _miscat(entries):
    return {"agrees": True, "miscategorized_issues": entries}


def test_validator_disagrees_material_only_with_ranking():
    d = agent._validator_disagrees
    # explicit disagreement refines regardless of the ranking gate
    assert d({"agrees": False}, _RANKED) is True
    # THE new skip: a platform/category tag dispute on a low-ranked non-blocker —
    # its published severity/category are ledger-derived and it can't pin a setup
    assert d(_miscat(["#30: windows -> macos (report is about a Mac host)"]), _RANKED) is False
    assert d(_miscat(["#31: post_release -> active (predates the release)"]), _RANKED) is False
    assert d(_miscat(["#30: medium -> low (cosmetic glitch)"]), _RANKED) is False
    # tier-1 (verdict-driving) issue → material even for a "minor" tag
    assert d(_miscat(["#3: linux -> macos"]), _RANKED) is True
    # blocker-class (high/critical) anywhere in the list → material: its platform
    # tags decide per-setup pinning (the #92843 class)
    assert d(_miscat(["#21: windows -> macos"]), _RANKED) is True
    # claimed upgrade INTO the blocker/regression class → material wherever it ranks
    assert d(_miscat(["#30: medium -> should be critical (data loss)"]), _RANKED) is True
    assert d(_miscat(["#31: post_release -> regression (worked in prior release)"]), _RANKED) is True
    # ONE material entry among minor ones is enough
    assert d(_miscat(["#30: windows -> macos", "#2: medium -> low"]), _RANKED) is True


def test_validator_disagrees_materiality_fails_closed():
    d = agent._validator_disagrees
    # no "#N" reference → can't identify the issue → refine
    assert d(_miscat(["the crash issue is tagged windows but is macOS"]), _RANKED) is True
    # unknown issue number (not in the ranked list) → refine
    assert d(_miscat(["#999: windows -> macos"]), _RANKED) is True
    # no "->" separator (unparseable shape) → refine
    assert d(_miscat(["#30 severity overstated"]), _RANKED) is True
    # empty ranked list → nothing resolvable → refine
    assert d(_miscat(["#30: windows -> macos"]), []) is True
    # a mention of the blocker class only on the LEFT (analyst's label) of the arrow
    # is a DOWNGRADE claim on a ledger-medium issue — skippable, not an upgrade
    assert d(_miscat(["#30: high -> medium (single report)"]), _RANKED) is False
    # ...but "critical/high/regression" anywhere on the RIGHT stays material
    assert d(_miscat(["#30: medium -> high"]), _RANKED) is True


# ── flip conditions ("what would change this verdict") ──────────────────────

def test_prompt_asks_for_flip_conditions():
    # The schema carries the field and the rules explain it (concrete, direction-named,
    # evidence-cited) — the page's falsifiability tripwires depend on both.
    assert '"flip_conditions"' in agent._OUTPUT_SCHEMA
    assert "flip_conditions" in agent.SYSTEM_PROMPT
    assert "naming the direction" in agent.SYSTEM_PROMPT
    # The shared schema flows to the refine pass too.
    assert '"flip_conditions"' in agent.REFINEMENT_PROMPT


def test_validate_detects_xss_in_flip_conditions():
    a = _valid_assessment()
    a["flip_conditions"] = ["fine", "<script>alert(1)</script> lands a fix"]
    errors = agent.validate_assessment(a)
    assert any("flip_conditions" in e for e in errors)


def test_validate_flip_conditions_optional():
    # Absent on older assessments / terse fallback models — must not block a deploy.
    a = _valid_assessment()
    a.pop("flip_conditions", None)
    assert agent.validate_assessment(a) == []


# ── compact validator review (the ⚖︎-chip expander payload) ──────────────────

def test_compact_review_none_when_unreviewed_or_junk():
    assert agent._compact_validator_review({"unreviewed": True, "agrees": True}) is None
    assert agent._compact_validator_review(None) is None
    assert agent._compact_validator_review("nope") is None


def test_compact_review_screens_and_caps():
    review = {
        "agrees": True,
        "critique": "  solid   work\n overall  ",
        "confidence_in_review": "high",
        "suggested_recommendation": "🔄",          # retired glyph → normalized ⏸️
        "miscategorized_issues": [
            "#1: windows -> macos",
            "<script>alert(1)</script>",           # XSS → dropped, doesn't block
            "x" * 500,                             # over-long → truncated
            "#4", "#5", "#6", "#7",                # beyond cap of 5 (after the drop)
        ],
        "missed_issues": ["#42"],
        "logical_errors": [123],                   # junk type → stringified
        "overruled_claims": [],
    }
    d = agent._compact_validator_review(review)
    assert d["critique"] == "solid work overall"
    assert d["suggested_recommendation"] == "⏸️"
    assert d["confidence"] == "high"
    assert "#1: windows -> macos" in d["miscategorized_issues"]
    assert all("<script" not in s for s in d["miscategorized_issues"])
    assert len(d["miscategorized_issues"]) == 5
    assert max(len(s) for s in d["miscategorized_issues"]) <= 240
    assert d["missed_issues"] == ["#42"]
    assert d["logical_errors"] == ["123"]


def test_compact_review_drops_non_verdict_suggestion_and_xss_critique():
    d = agent._compact_validator_review(
        {"agrees": False, "critique": "<script>x</script>", "suggested_recommendation": "null"})
    assert d["critique"] == ""                     # screened out, not blocking
    assert d["suggested_recommendation"] == ""


def test_pipeline_persists_validator_review(tmp_path, monkeypatch):
    """The compact review must land in assessment.json (render ships it as review.detail)."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    valid = _valid_assessment()
    review = {"agrees": True, "critique": "checked the labels, sound",
              "confidence_in_review": "high", "suggested_recommendation": None,
              "miscategorized_issues": [], "missed_issues": ["#77"]}

    def fake_call(model, system, user, **kw):
        parsed = review if "VALIDATOR" in system else valid
        return {"success": True, "parsed": parsed, "model": model,
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [], "clawsweeper": {}, "release_history": [],
    }}
    assert agent.run_assessment_pipeline(raw=raw)["success"] is True
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["validator_review"]["critique"] == "checked the labels, sound"
    assert saved["validator_review"]["missed_issues"] == ["#77"]


_TIMEOUT = "call exceeded wall-clock budget (600s)"
_USAGE = {"tokens_in": 1, "tokens_out": 1, "latency_ms": 1}


def _pipeline_files(tmp_path, monkeypatch):
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(config, "PARSE_FAILURE_DIR", tmp_path / "pf")


def test_validator_timeout_hands_the_review_to_the_fallback_seat(tmp_path, monkeypatch, capsys):
    """The 2026-09-21 07:19Z and 09:17Z runs: solar-pro4 hit the 600 s wall-clock cap and the
    analyst's read published UNREVIEWED both times. Now the next validator seat reviews it:
    the run is validated, the record names the model that actually reviewed, and the
    timed-out call (never billed) is not counted as an API call."""
    _pipeline_files(tmp_path, monkeypatch)
    fallback = config.VALIDATOR_FALLBACK_MODELS[0]["model"]
    review = {"agrees": True, "critique": "sound", "missed_issues": ["#77"]}
    validators = []

    def fake_call(model, system, user, **kw):
        if "VALIDATOR" in system:
            validators.append(model)
            if model == config.VALIDATOR_MODEL:
                return {"success": False, "parsed": {}, "model": model, "usage": {},
                        "error": _TIMEOUT}
            return {"success": True, "parsed": review, "model": model,
                    "usage": {**_USAGE, "cost_usd": 0.008}}
        return {"success": True, "parsed": _valid_assessment(), "model": model,
                "usage": {**_USAGE, "cost_usd": 0.005}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    result = agent.run_assessment_pipeline(raw=_raw_sources())
    assert result["success"] is True
    assert validators == [config.VALIDATOR_MODEL, fallback]
    assert result["usage"]["api_calls"] == 2             # analyst + the review that happened

    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["validator_unreviewed"] is False
    assert saved["validator_fallback"] is True
    assert saved["validator_model"] == fallback
    assert saved["validator_review"]["missed_issues"] == ["#77"]
    assert [s["model"] for s in saved["pipeline_steps"]] == [config.PRIMARY_MODEL, fallback]
    out = capsys.readouterr().out
    assert f"Validator failed: {_TIMEOUT}" in out        # the journal line ops greps for
    assert f"Fallback validator {fallback} reviewed" in out
    assert "UNREVIEWED" not in out


def test_validator_unparseable_reply_is_billed_then_the_fallback_seat_reviews(tmp_path, monkeypatch):
    """The 2026-09-20 17:39Z shape: solar answered in 5 s with nothing parseable. That reply
    was billed, so its spend is logged as a discarded attempt; the fallback seat's
    disagreement then drives the refine exactly as the validator's own would have."""
    _pipeline_files(tmp_path, monkeypatch)
    review = {"agrees": False, "critique": "thin", "suggested_recommendation": "⏸️"}

    def fake_call(model, system, user, **kw):
        if "VALIDATOR" in system:
            if model == config.VALIDATOR_MODEL:
                return {"success": True, "parsed": {"error": "Failed to parse JSON"},
                        "model": model, "usage": {**_USAGE, "cost_usd": 0.0004}}
            return {"success": True, "parsed": review, "model": model,
                    "usage": {**_USAGE, "cost_usd": 0.008}}
        if "previously produced an assessment" in system:
            return {"success": True, "parsed": _valid_assessment(headline="refined"),
                    "model": model, "usage": {**_USAGE, "cost_usd": 0.006}}
        return {"success": True, "parsed": _valid_assessment(), "model": model,
                "usage": {**_USAGE, "cost_usd": 0.005}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    result = agent.run_assessment_pipeline(raw=_raw_sources())
    assert result["usage"]["api_calls"] == 4             # analyst + solar (junk) + qwen + refine
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["refined"] is True and saved["validator_fallback"] is True
    assert saved["assessment"]["headline"] == "refined"
    log = json.loads(config.USAGE_LOG_FILE.read_text())
    junk = [e for e in log if e["cost_usd"] == 0.0004]
    assert len(junk) == 1 and junk[0]["success"] is False
    assert junk[0]["model"] == config.VALIDATOR_MODEL


def test_every_validator_seat_failing_still_publishes_unreviewed(tmp_path, monkeypatch, capsys):
    """The fail-hard contract survives the fallback: when no seat produces a review the
    analyst's read ships flagged UNREVIEWED, never as an agreement — and the record does not
    credit a fallback reviewer that reviewed nothing."""
    _pipeline_files(tmp_path, monkeypatch)
    validators = []

    def fake_call(model, system, user, **kw):
        if "VALIDATOR" in system:
            validators.append(model)
            return {"success": False, "parsed": {}, "model": model, "usage": {},
                    "error": _TIMEOUT}
        return {"success": True, "parsed": _valid_assessment(), "model": model,
                "usage": {**_USAGE, "cost_usd": 0.005}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    result = agent.run_assessment_pipeline(raw=_raw_sources())
    assert result["success"] is True
    assert validators == [config.VALIDATOR_MODEL,
                          *(fb["model"] for fb in config.VALIDATOR_FALLBACK_MODELS)]
    assert result["usage"]["api_calls"] == 1
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["validator_unreviewed"] is True
    assert saved["validator_fallback"] is False
    assert saved["validator_model"] == config.VALIDATOR_MODEL
    assert saved["refined"] is False
    assert "Marking as UNREVIEWED" in capsys.readouterr().out


def test_healthy_validator_never_wakes_the_fallback_seat(monkeypatch):
    """The fallback costs ~8× the validator — it must run only when the validator failed.
    And an empty VALIDATOR_FALLBACK_MODELS is the old single-seat behaviour."""
    calls = []

    def fake_call(model, system, user, **kw):
        calls.append(model)
        if fail:
            return {"success": False, "parsed": {}, "model": model, "usage": {}, "error": "boom"}
        return {"success": True, "parsed": {"agrees": True, "critique": ""}, "model": model,
                "usage": {**_USAGE, "cost_usd": 0.001}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    fail = False
    res = agent._step_validator("ctx", _valid_assessment())
    assert calls == [config.VALIDATOR_MODEL]
    assert [a["model"] for a in res["attempts"]] == calls
    assert res["parsed"]["agrees"] is True and "unreviewed" not in res["parsed"]

    calls.clear()
    fail = True
    monkeypatch.setattr(config, "VALIDATOR_FALLBACK_MODELS", [])
    res = agent._step_validator("ctx", _valid_assessment())
    assert calls == [config.VALIDATOR_MODEL]
    assert res["success"] is False and res["parsed"]["unreviewed"] is True
    assert res["parsed"]["fail_reason"] == "boom"


def test_pipeline_validator_review_none_in_single_call(tmp_path, monkeypatch):
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    valid = _valid_assessment()
    monkeypatch.setattr(agent, "openrouter_call", lambda *a, **kw: {
        "success": True, "parsed": valid, "model": "m",
        "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1}})
    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [], "clawsweeper": {}, "release_history": [],
    }}
    assert agent.run_assessment_pipeline(raw=raw, single_call=True)["success"] is True
    assert json.loads(config.ASSESSMENT_FILE.read_text())["validator_review"] is None


# ── latency watch (slow-model heads-up) ──────────────────────────────────────

def test_latency_watch_quiet_under_threshold():
    steps = [{"step": "primary", "model": "m1", "usage": {"latency_ms": 150_000}},
             {"step": "validator", "model": "m2",
              "usage": {"latency_ms": config.SLOW_CALL_WARN_S * 1000 - 1}}]
    assert agent._latency_watch(steps) is None
    assert agent._latency_watch([]) is None
    assert agent._latency_watch(None) is None


def test_latency_watch_flags_slow_steps_with_names():
    warn_s = config.SLOW_CALL_WARN_S
    steps = [{"step": "primary", "model": "deepseek/deepseek-v4-pro",
              "usage": {"latency_ms": (warn_s + 1) * 1000}},
             {"step": "validator", "model": "qwen/qwen3.7-plus",
              "usage": {"latency_ms": 5_000}},
             {"step": "refinement", "model": "deepseek/deepseek-v4-pro",
              "usage": {"latency_ms": (warn_s + 112) * 1000}}]
    msg = agent._latency_watch(steps)
    assert f"primary (deepseek/deepseek-v4-pro) took {warn_s + 1}s" in msg
    assert "refinement" in msg and f"{warn_s + 112}s" in msg
    assert "validator" not in msg                       # the fast step isn't named
    assert "slow model calls" in msg                    # plural form
    assert f"≥{config.SLOW_CALL_WARN_S}s" in msg


def test_latency_watch_tolerates_missing_usage():
    assert agent._latency_watch([{"step": "primary", "model": "m"}]) is None


def test_pipeline_notifies_on_slow_call(tmp_path, monkeypatch):
    """A slow (but successful) primary must fire the latency heads-up webhook."""
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")
    valid = _valid_assessment()
    monkeypatch.setattr(agent, "openrouter_call", lambda *a, **kw: {
        "success": True, "parsed": valid, "model": "m",
        "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0,
                  "latency_ms": config.SLOW_CALL_WARN_S * 1000 + 1}})
    sent = []
    monkeypatch.setattr(agent, "notify", lambda text: sent.append(text) or True)
    raw = {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": [], "clawsweeper": {}, "release_history": [],
    }}
    assert agent.run_assessment_pipeline(raw=raw, single_call=True)["success"] is True
    assert any("🐢 slow model call" in m for m in sent)


# ── tiered issue reading (rank/weight-aware context) ─────────────────────────

def test_build_context_reads_issues_in_tiers(monkeypatch):
    monkeypatch.setattr(config, "MAX_ISSUES_IN_CONTEXT", 30)
    monkeypatch.setattr(config, "CONTEXT_TIER_TOP", 2)
    monkeypatch.setattr(config, "CONTEXT_TIER_MID", 2)
    raw = _raw_with_n_issues(6)
    for idx, it in enumerate(raw["sources"]["github_issues"]):
        it.update(weight=80 - idx,
                  version_match="exact" if idx == 0 else "series",
                  body="body text " * 60,
                  url=f"https://x/{it['number']}")
    ctx = agent.build_context(raw)
    # the tier map + the do-not-treat-equally instruction
    assert "TIER 1 (rank 1-2)" in ctx
    assert "TIER 2 (rank 3-4)" in ctx
    assert "TIER 3 (rank 5+)" in ctx
    assert "NOT equal evidence" in ctx
    # tier 1: full detail — URL, weight, multi-line body, exact-version flag
    assert "URL: https://x/1" in ctx
    assert "weight 80" in ctx
    assert "Body:\nbody text" in ctx
    assert "NAMES THIS EXACT VERSION" in ctx
    # tier 2: compact — keeps the ### header and a single-line body, drops the URL
    assert "### #3 " in ctx
    assert "URL: https://x/3" not in ctx
    assert "Body: body text" in ctx
    # tier 3: one-line bullet, no ### header. Assert the STRUCTURE (a "- #5" bullet carrying
    # severity + weight + version-match) rather than the exact bracket punctuation, so a benign
    # reformat ("w76" → "weight 76", reordering) doesn't fail a behaviourally-intact build (D27).
    assert "### #5 " not in ctx
    tier3_line = next((l for l in ctx.splitlines() if l.lstrip().startswith("- #5")), "")
    assert tier3_line, "tier-3 issue #5 must appear as a one-line bullet"
    assert "high" in tier3_line and "76" in tier3_line and "series" in tier3_line


def test_build_context_flags_prerelease_mentions(monkeypatch):
    # A beta-cycle report is presented as such — not as naming the stable exactly —
    # and the header counts it separately so volume can't masquerade as confirmation.
    monkeypatch.setattr(config, "MAX_ISSUES_IN_CONTEXT", 30)
    monkeypatch.setattr(config, "CONTEXT_TIER_TOP", 2)
    monkeypatch.setattr(config, "CONTEXT_TIER_MID", 2)
    raw = _raw_with_n_issues(6)
    for idx, it in enumerate(raw["sources"]["github_issues"]):
        it.update(weight=80 - idx,
                  version_match="prerelease" if idx < 5 else "exact",
                  body="body text " * 60,
                  url=f"https://x/{it['number']}")
    ctx = agent.build_context(raw)
    assert "5 name only its pre-release builds" in ctx
    assert "names only a PRE-RELEASE build" in ctx          # tier-1 full-detail flag
    tier3_line = next((l for l in ctx.splitlines() if l.lstrip().startswith("- #5")), "")
    assert "prerelease" in tier3_line                        # tier-3 compact marker


def test_build_context_captions_newer_build_mentions(monkeypatch):
    # An issue matched via an older/at-level mention but whose body ALSO names
    # strictly-newer builds gets the direction caption ("check which build the
    # defect is actually reported on") — the recurring class where a beta-line
    # repro or a "not in stable X" negation read as confirmation and the analyst
    # filed next-line defects against this stable, burning a refine every run.
    # A clean match stays uncaptioned so genuine exact evidence isn't diluted.
    monkeypatch.setattr(config, "MAX_ISSUES_IN_CONTEXT", 30)
    monkeypatch.setattr(config, "CONTEXT_TIER_TOP", 2)
    monkeypatch.setattr(config, "CONTEXT_TIER_MID", 2)
    raw = _raw_with_n_issues(3)                              # target 2026.6.1
    beta_repro, negation, clean = raw["sources"]["github_issues"]
    beta_repro.update(weight=80, version_match="series",
                      body="After upgrading to 2026.6.2-beta.2 the gateway fails; "
                           "was fine on 2026.6.1-beta.1.")
    negation.update(weight=79, version_match="exact",
                    body="Present in 2026.7.1-beta.1, not in stable 2026.6.1.")
    clean.update(weight=78, version_match="exact",
                 body="Crashes on 2026.6.1 at boot, every time.")
    ctx = agent.build_context(raw)
    assert "ALSO names newer build(s) 2026.6.2-beta.2" in ctx
    assert "ALSO names newer build(s) 2026.7.1-beta.1" in ctx
    assert ctx.count("ALSO names newer build") == 2          # the clean match: no caption
    assert "which build the defect is actually reported on" in ctx


def test_prompt_pins_tiered_weighting():
    # Rule 9: the analyst must weigh by rank/tier, not treat issues equally.
    assert "do NOT treat them as equal evidence" in agent.SYSTEM_PROMPT
    assert "TIER-1 top blockers" in agent.SYSTEM_PROMPT
    # The validator must check the verdict rests on the top-ranked evidence.
    assert "TOP-RANKED EVIDENCE" in agent.VALIDATOR_PROMPT


# ── calibration (prevalence-grounded verdicts) ───────────────────────────────

def test_build_context_renders_calibration_block():
    raw = _raw_with_n_issues(3)
    for idx, it in enumerate(raw["sources"]["github_issues"]):
        it["reactions"] = [12, 2, 0][idx]
    raw["calibration"] = {
        "npm_weekly_downloads": 1956582,
        "closures": {"tracked_total": 91, "closed_completed": 28, "closed_noise": 3},
        "prior_versions": {"2026.6.11": {"tracked_total": 60, "closed_completed": 41,
                                         "closed_noise": 5}},
    }
    ctx = agent.build_context(raw)
    assert "## Calibration" in ctx
    assert "~1,956,582 npm downloads" in ctx
    assert "14 total 👍" in ctx and "max 12" in ctx and "1 issue(s) with ≥10 👍" in ctx
    assert "of 91 issues ever tracked, 28 already closed as completed" in ctx
    assert "2026.6.11: 60 tracked / 41 fixed" in ctx
    assert "the issue COUNT is not a between-release signal" in ctx


def test_build_context_calibration_degrades_gracefully():
    # No calibration dict at all (old raw-data, failed fetches): the engagement facts
    # and the cap note still render — they come from the issue list itself.
    ctx = agent.build_context(_raw_with_n_issues(3))
    assert "## Calibration" in ctx
    assert "npm downloads" not in ctx
    assert "ever tracked" not in ctx
    assert "total 👍" in ctx
    assert "not a between-release signal" in ctx


def test_prompts_pin_earned_hold_calibration():
    # Rule 15: a ⏸️ must be earned by a concrete trigger, and the validator checks
    # calibration in BOTH directions.
    assert "a ⏸️ must be EARNED" in agent.SYSTEM_PROMPT
    assert "## Calibration" in agent.SYSTEM_PROMPT
    assert "does not block ✅" in agent.SYSTEM_PROMPT
    assert "CHECK THE VERDICT IS CALIBRATED" in agent.VALIDATOR_PROMPT
    assert "both directions are" in agent.VALIDATOR_PROMPT


def test_primary_provider_is_an_allowlist_without_pool_fallback():
    """2026-09-09: glm-5.3-flash's OpenRouter pool had grown to 20 hosts and every failure in
    the box's usage log came from the tail (Phala, StreamLake, Wafer). The pin is an ordered
    allowlist of the hosts with a clean record, first-party first, and OpenRouter's own
    fallback to the rest of the pool is OFF — the app's fallback SEAT (a different model)
    is the safety net, not a lottery ticket on another host."""
    pin = config.PRIMARY_PROVIDER
    assert pin["allow_fallbacks"] is False
    # The list belongs to the model in the seat. A "~…-latest" alias still names its
    # provider before the slash.
    assert pin["order"][0] == config.PRIMARY_MODEL.lstrip("~").split("/")[0]
    assert all(s == s.lower() and "/" not in s and " " not in s for s in pin["order"]), "slugs, not display names"


def test_validator_provider_is_an_allowlist_without_pool_fallback():
    """Same contract as the analyst's pin: first-party first, pool fallback OFF, the fallback
    validator SEAT is the safety net."""
    pin = config.VALIDATOR_PROVIDER
    assert pin["allow_fallbacks"] is False
    assert pin["order"][0] == config.VALIDATOR_MODEL.lstrip("~").split("/")[0]
    assert all(s == s.lower() and "/" not in s and " " not in s for s in pin["order"]), "slugs, not display names"
    assert config.VALIDATOR_FALLBACK_MODELS, "a fail-fast pin needs a seat to fail over to"


def test_provider_prefs_ride_primary_seats_only(monkeypatch):
    """config.PRIMARY_PROVIDER (the OpenRouter provider-routing pin — an allowlist since
    2026-09-09, see the config comment) must ride ONLY the two PRIMARY_MODEL
    call sites: analyst and refine. The validator carries its OWN allowlist
    (config.VALIDATOR_PROVIDER, 2026-09-21); both fallback seats keep default routing —
    every seat's provider pool is different, so a pin never leaks across seats."""
    calls = []
    valid = _valid_assessment()

    def fake_call(model, system, user, **kw):
        calls.append((model, kw.get("provider")))
        if model == config.PRIMARY_MODEL:
            return {"success": False, "parsed": {}, "model": model, "usage": {},
                    "error": "boom"}
        return {"success": True, "parsed": {**valid, "agrees": True}, "model": model,
                "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.01,
                          "latency_ms": 1}}

    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    agent._step_primary("ctx")
    assert calls[0] == (config.PRIMARY_MODEL, config.PRIMARY_PROVIDER)
    assert calls[1][0] == config.FALLBACK_MODELS[0]["model"]
    assert calls[1][1] is None                       # fallback: default routing

    calls.clear()
    agent._step_validator("ctx", valid)
    assert calls == [(config.VALIDATOR_MODEL, config.VALIDATOR_PROVIDER)]   # its own allowlist

    calls.clear()
    with monkeypatch.context() as m:
        m.setattr(config, "VALIDATOR_MODEL", config.PRIMARY_MODEL)           # a seat fake_call fails
        agent._step_validator("ctx", valid)
    assert calls[1] == (config.VALIDATOR_FALLBACK_MODELS[0]["model"], None)  # default routing

    calls.clear()
    agent._step_refinement("ctx", valid, {"agrees": False})
    assert calls[0] == (config.PRIMARY_MODEL, config.PRIMARY_PROVIDER)


# ── evidence gate (deterministic floor; see verdict.py) ───────────────────────

def test_build_context_states_the_evidence_gate_before_the_issues():
    raw = _raw_with_n_issues(3)
    iss = raw["sources"]["github_issues"]
    iss[0].update(severity="critical", affects_version=True, priority_provenance="bot", impact="low")
    iss[1].update(severity="high", affects_version=True, priority_provenance="bot", impact="low")  # ambient
    iss[2].update(severity="high", affects_version=True, priority_provenance="human", impact="low")
    ctx = agent.build_context(raw)
    assert "## Evidence gate" in ctx
    assert "Gate verdict: ⚠️ — 2 credible blocking issues" in ctx
    assert "Credible blockers" in ctx and "#1" in ctx and "#3" in ctx
    assert ctx.index("## Evidence gate") < ctx.index("## Open Issues")
    assert "never be LESS cautious than the gate" in ctx


def test_build_context_gate_is_update_when_nothing_credible():
    raw = _raw_with_n_issues(2)   # bot-labeled? no provenance → but affects_version absent → none
    ctx = agent.build_context(raw)
    assert "Gate verdict: ✅ — No credible blocking issue" in ctx


def test_prompts_pin_the_gate_contract():
    assert "## Evidence gate" in agent.SYSTEM_PROMPT
    assert "gate_departure_reason" in agent.SYSTEM_PROMPT
    assert "Gate ✅ (no credible blocker): your recommendation is ✅" in agent.SYSTEM_PROMPT
    assert "honest default" not in agent.SYSTEM_PROMPT          # ⚠️ is no longer the default
    assert "a page that never says so is useless" in agent.SYSTEM_PROMPT
    assert "gate_departure_reason" in agent._OUTPUT_SCHEMA
    assert "at most 140 characters" in agent.SYSTEM_PROMPT       # headline is the hero one-liner
    assert 'CHECK THE VERDICT AGAINST THE "## Evidence gate"' in agent.VALIDATOR_PROMPT
    assert "Evidence gate" in agent.REFINEMENT_PROMPT


def test_validate_screens_departure_reason_like_other_prose():
    errors = agent.validate_assessment(_valid_assessment(gate_departure_reason="<script>x</script>"))
    assert any("gate_departure_reason" in e for e in errors)
    a = _valid_assessment(gate_departure_reason=["not", "a", "string"])
    errors = agent.validate_assessment(a)
    assert any("gate_departure_reason must be a string" in e for e in errors)
    assert isinstance(a["gate_departure_reason"], str)


def _pipeline_raw(issues):
    return {"target_version": "1.0", "sources": {
        "latest_release": {"tag": "v1.0", "published_at": "2026-01-01T00:00:00Z"},
        "latest_prerelease": None, "github_issues": issues, "clawsweeper": {}, "release_history": [],
    }}


def _isolate_files(tmp_path, monkeypatch):
    for name in ("ASSESSMENT_FILE", "HISTORY_FILE", "TIMELINE_FILE", "USAGE_LOG_FILE",
                 "ISSUE_LEDGER_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")


def test_pipeline_raises_a_verdict_below_the_gate_floor(tmp_path, monkeypatch):
    """The model says ✅ while the ledger carries a credible critical → published ⚠️, the
    record says the floor moved it, and the alert names it."""
    _isolate_files(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(agent, "notify", lambda text: sent.append(text) or True)
    monkeypatch.setattr(agent, "openrouter_call", lambda *a, **kw: {
        "success": True, "parsed": _valid_assessment(recommendation="✅"), "model": "m",
        "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1}})
    crit = {"number": 41, "title": "gateway crash-loops after upgrade", "severity": "critical",
            "category": "post_release", "affects_version": True, "state": "open",
            "priority_provenance": "bot", "impact": "low", "url": "https://x/41"}
    assert agent.run_assessment_pipeline(raw=_pipeline_raw([crit]), single_call=True)["success"] is True
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["assessment"]["recommendation"] == "⚠️"
    assert saved["evidence_gate"]["verdict"] == "⚠️"
    assert saved["evidence_gate"]["blockers"] == [41]
    assert saved["evidence_gate"]["floor_applied"] is True
    assert saved["evidence_gate"]["departure"] == {"departed": False, "reason": ""}
    assert saved["primary_recommendation"] == "✅"            # the raw model read is kept
    assert any("raised to the evidence-gate floor" in t for t in sent)


def test_pipeline_records_a_justified_departure_above_the_gate(tmp_path, monkeypatch):
    _isolate_files(tmp_path, monkeypatch)
    monkeypatch.setattr(agent, "notify", lambda text: True)
    a = _valid_assessment(recommendation="⏸️", gate_departure_reason="upgrade-path cluster #41 #42, no staged fix")
    monkeypatch.setattr(agent, "openrouter_call", lambda *a_, **kw: {
        "success": True, "parsed": a, "model": "m",
        "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1}})
    assert agent.run_assessment_pipeline(raw=_pipeline_raw([]), single_call=True)["success"] is True
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["assessment"]["recommendation"] == "⏸️"    # more cautious is allowed…
    assert saved["evidence_gate"]["verdict"] == "✅"
    assert saved["evidence_gate"]["floor_applied"] is False
    assert saved["evidence_gate"]["departure"] == {          # …and recorded with its reason
        "departed": True, "reason": "upgrade-path cluster #41 #42, no staged fix"}


def test_pipeline_gate_agreeing_verdict_is_untouched(tmp_path, monkeypatch):
    _isolate_files(tmp_path, monkeypatch)
    monkeypatch.setattr(agent, "notify", lambda text: True)
    monkeypatch.setattr(agent, "openrouter_call", lambda *a, **kw: {
        "success": True, "parsed": _valid_assessment(recommendation="✅"), "model": "m",
        "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1}})
    assert agent.run_assessment_pipeline(raw=_pipeline_raw([]), single_call=True)["success"] is True
    saved = json.loads(config.ASSESSMENT_FILE.read_text())
    assert saved["assessment"]["recommendation"] == "✅"
    assert saved["evidence_gate"] == {"verdict": "✅", "blockers": [], "widespread": [], "serious": [],
                                      "blocker_count": 0,
                                      "reason": "No credible blocking issue is confirmed for this version.",
                                      "floor_applied": False,
                                      "departure": {"departed": False, "reason": ""}}


# ── a malformed validator reply is a failed review ────────────────────────────

def test_check_review_shapes():
    ok = agent._check_review({"agrees": "False", "critique": None, "logical_errors": "one", "missed_issues": None})
    assert ok["agrees"] is False and ok["critique"] == ""
    assert ok["logical_errors"] == ["one"] and ok["missed_issues"] == []
    for bad in ([], "text", None, {}, {"critique": "fine"}, {"agrees": None}, {"agrees": "maybe"}):
        assert "error" in agent._check_review(bad), bad
    assert agent._check_review({"error": "Failed to parse JSON"}) == {"error": "Failed to parse JSON"}


def test_validator_reply_without_a_verdict_is_never_published_as_agreement(tmp_path, monkeypatch):
    """A reply that never said "agrees" used to publish as "second model agreed"."""
    _pipeline_files(tmp_path, monkeypatch)
    seats = []

    def fake_call(model, system, user, **kw):
        if "VALIDATOR" in system:
            seats.append(model)
            return {"success": True, "parsed": {"critique": "looks at the wrong thing"},
                    "model": model, "usage": {**_USAGE, "cost_usd": 0.001}}
        return {"success": True, "parsed": _valid_assessment(), "model": model,
                "usage": {**_USAGE, "cost_usd": 0.005}}
    monkeypatch.setattr(agent, "openrouter_call", fake_call)

    assert agent.run_assessment_pipeline(raw=_raw_sources())["success"] is True
    assert seats == [config.VALIDATOR_MODEL, config.VALIDATOR_FALLBACK_MODELS[0]["model"]]
    assert json.loads(config.ASSESSMENT_FILE.read_text())["validator_unreviewed"] is True


def test_writer_and_reviewer_come_from_different_providers():
    # An alias can move to any model of its family, so compare providers, not slugs.
    maker = lambda slug: slug.lstrip("~").split("/")[0]
    assert maker(config.PRIMARY_MODEL) != maker(config.VALIDATOR_MODEL)


def test_the_journal_names_the_writer_behind_a_latest_alias(monkeypatch, capsys):
    monkeypatch.setattr(config, "PRIMARY_MODEL", "~deepseek/deepseek-flash-latest")
    monkeypatch.setattr(agent, "openrouter_call", lambda model, *a, **kw: {
        "success": True, "model": model, "parsed": _valid_assessment(),
        "usage": {"tokens_in": 1, "tokens_out": 1, "cost_usd": 0.01, "latency_ms": 1,
                  "served_model": "deepseek/deepseek-v9-flash"}})
    agent._step_primary("ctx")
    assert "Written by: deepseek/deepseek-v9-flash" in capsys.readouterr().out


def test_the_journal_names_the_model_behind_a_latest_alias(monkeypatch, capsys):
    def reply(served):
        monkeypatch.setattr(agent, "openrouter_call", lambda model, *a, **kw: {
            "success": True, "model": model, "parsed": {"agrees": True}, "usage": {"served_model": served}})
        agent._step_validator("ctx", _valid_assessment())
        return capsys.readouterr().out
    monkeypatch.setattr(config, "VALIDATOR_MODEL", "~deepseek/deepseek-flash-latest")
    assert "Reviewed by: deepseek/deepseek-v9-flash" in reply("deepseek/deepseek-v9-flash")
    monkeypatch.setattr(config, "VALIDATOR_MODEL", "deepseek/deepseek-v9-flash")
    assert "Reviewed by" not in reply("deepseek/deepseek-v9-flash")          # nothing to add


def test_validator_disagreement_with_odd_fields_does_not_crash_the_run(monkeypatch):
    monkeypatch.setattr(agent, "openrouter_call", lambda model, *a, **kw: {
        "success": True, "model": model, "usage": {},
        "parsed": {"agrees": False, "critique": None, "logical_errors": [{"flaw": "x"}]}})
    out = agent._step_validator("ctx", _valid_assessment())
    assert out["parsed"]["agrees"] is False and out["parsed"]["critique"] == ""
