"""Tests for openclaw_status.github — scouting logic (pure functions) + ETag cache."""
import json
import urllib.error

import pytest

from openclaw_status import github, config


# ── ETag caching in gh_rest ─────────────────────────────────────────────────

class _FakeResp:
    def __init__(self, body, etag=None):
        self._body = json.dumps(body).encode()
        self.headers = {"ETag": etag} if etag else {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_gh_rest_caches_etag_then_serves_304(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")
    monkeypatch.setattr(config, "ETAG_CACHE_FILE", tmp_path / "etag-cache.json")
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResp({"v": 1}, etag='"abc"')  # first fetch: 200 + ETag
        raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, None)

    monkeypatch.setattr(github.urllib.request, "urlopen", fake_urlopen)

    assert github.gh_rest("/repos/o/r/releases/latest") == {"v": 1}
    assert config.ETAG_CACHE_FILE.exists()
    # Second call → server says 304 Not Modified → served from cache, same data.
    assert github.gh_rest("/repos/o/r/releases/latest") == {"v": 1}
    assert calls["n"] == 2


def test_gh_rest_returns_none_without_token(monkeypatch):
    monkeypatch.setattr(config, "GITHUB_TOKEN", None)
    assert github.gh_rest("/anything") is None


# ── extract_closing_refs ─────────────────────────────────────────────────────

def test_closing_refs_matches_keywords_only():
    body = "Fixes #123 and closes #456. Resolves #789. See also #999 and PR #1000."
    assert github.extract_closing_refs(body) == {"123", "456", "789"}


def test_closing_refs_case_insensitive_and_variants():
    assert github.extract_closing_refs("FIX #1, fixed #2, close #3, resolved #4") == {"1", "2", "3", "4"}


def test_closing_refs_empty():
    assert github.extract_closing_refs("") == set()
    assert github.extract_closing_refs(None) == set()


def test_norm_release_closing_refs_from_raw_body():
    """closing_refs are extracted from the RAW body: the 'fixes #N' lines live in the
    PR-log tail that curated_changelog() drops, so re-parsing the stored body would miss
    them (the latent bug that left every issue's fixed_in inert)."""
    raw_body = (
        "### Fixes\n- Patch the thing (#42)\n\n"
        "## Pull requests\n- chore: tidy things up, fixes #777\n- feat: add x (#888)\n"
    )
    r = github._norm_release({"tag_name": "v1.2.3", "body": raw_body})
    # The closing ref from the dropped tail is captured...
    assert "777" in r["closing_refs"]
    # ...even though that line is NOT in the stored (curated) body.
    assert "fixes #777" not in r["body"].lower()
    # Bare "(#42)" / "(#888)" are not closing keywords, so they are not refs.
    assert "42" not in r["closing_refs"] and "888" not in r["closing_refs"]


def test_norm_release_changes_parsed_from_raw_body_opt_in():
    """with_changes=True stores the RAW-body parse as release["changes"] — like
    closing_refs, it must come from the raw body: the stored curated body is size-capped
    and a big release overflows it, silently losing whole sections from the counts.
    Opt-in: history entries (24 per collect) must not pay for or carry it."""
    raw_body = ("### Highlights\n\n#### Relay mode\n\n- routing via a relay account\n\n"
                "### Fixes\n\n- patched the crash\n")
    r = github._norm_release({"tag_name": "v9.9.9", "body": raw_body}, with_changes=True)
    assert [f["title"] for f in r["changes"]["features"]] == ["routing via a relay account"]
    assert [f["title"] for f in r["changes"]["fixes"]] == ["patched the crash"]
    # default (history entries) stays lean
    assert "changes" not in github._norm_release({"tag_name": "v9.9.9", "body": raw_body})


# ── is_diamond ───────────────────────────────────────────────────────────────

def test_is_diamond():
    assert github.is_diamond(["issue-rating: 🦞 diamond lobster", "bug"]) is True
    assert github.is_diamond(["bug", "regression"]) is False
    assert github.is_diamond([]) is False


# ── version relevance (any version_match tier but "none") ─────────────────────

def _relevant(text, version):
    return github.version_match(text, version) != "none"


def test_version_relevant_exact():
    assert _relevant("crash on 2026.6.1 at startup", "2026.6.1") is True
    assert _relevant("upgraded to v2026.6.1", "2026.6.1") is True


def test_version_relevant_series():
    # mentions the minor series but not the exact patch
    assert _relevant("broken since the 2026.6 line", "2026.6.1") is True


def test_version_relevant_negative():
    assert _relevant("old issue from 2025.1", "2026.6.1") is False
    assert _relevant("anything", "") is False
    assert _relevant("", "2026.6.1") is False


def test_version_relevant_series_not_substring():
    # The series "2026.6" must match as a whole number-token, not as a substring of a
    # different series ("2026.60"/"2026.66") or glued to other digits.
    assert _relevant("regression in 2026.60 build", "2026.6.6") is False
    assert _relevant("seen on 2026.66", "2026.6.6") is False
    assert _relevant("PR 12026.6 thousand", "2026.6.6") is False
    # …but a genuine series mention (and a same-series patch) still match.
    assert _relevant("broke in the 2026.6 series", "2026.6.6") is True
    assert _relevant("also affects 2026.6.1", "2026.6.6") is True


# ── impact_level ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("thumbs,comments,expected", [
    (10, 0, "high"), (0, 25, "high"), (15, 3, "high"),
    (3, 0, "medium"), (0, 8, "medium"), (1, 6, "medium"),
    (0, 7, "low"), (2, 2, "low"), (0, 0, "low"),
])
def test_impact_level(thumbs, comments, expected):
    assert github.impact_level(thumbs, comments) == expected


# ── is_feature / priority ────────────────────────────────────────────────────

def test_is_feature_by_label():
    assert github.is_feature("anything", ["enhancement"]) is True
    assert github.is_feature("x", ["P1", "bug"]) is False


def test_is_feature_by_title():
    assert github.is_feature("Feature Request: rename sessions", []) is True
    assert github.is_feature("[Feature]: collapse panel", []) is True
    assert github.is_feature("feat(cli): skills uninstall design proposal", []) is True
    assert github.is_feature("[Bug]: Telegram reconnect drain re-enters", []) is False
    assert github.is_feature("Regression: sidebar shown by default", []) is False


def test_is_feature_never_drops_a_guaranteed_severity_issue():
    # D07: an issue carrying a DEFECT signal (P0/P1/regression/bug:crash) is a real defect the
    # scout must NOT drop — even if its title matches a feature marker or it also bears a
    # feature/proposal label — or the guaranteed-inclusion backstop is defeated.
    assert github.is_feature("proposal: gateway P0 crash on boot", ["P0"]) is False
    assert github.is_feature("Crash on the feature request button", ["bug:crash", "P1"]) is False
    assert github.is_feature("data-loss on sync", ["P0", "proposal"]) is False
    assert github.is_feature("[Feature]: but it regressed", ["regression", "impact:security"]) is False


def test_an_impact_label_alone_does_not_rescue_a_feature_request():
    # The triage bot puts impact:* on feature requests that touch a harm AREA. One such
    # "[Feature]:" (P2 + impact:auth-provider, 0 👍) was floored to high and counted as a
    # credible blocker by the evidence gate; a popular one could have tripped the ⏸️ trigger.
    labels = ["P2", "clawsweeper:no-new-fix-pr", "impact:auth-provider"]
    assert github.is_feature("[Feature]: Support Luna Reserve in Codex harness", labels) is True
    assert github.is_feature("[Feature]: Expose toolPolicy for Talk sessions", ["impact:security"]) is True
    assert github.is_feature("anything", ["enhancement", "impact:data-loss"]) is True
    # …while the same labels on a defect keep it, and every impact label still gets its search.
    assert github.is_feature("[Bug]: provider auth loop after update", labels) is False
    assert set(github._SERIOUS_IMPACT) <= set(github._GUARANTEED_LABELS)


def test_is_feature_title_markers_are_prefix_anchored():
    # D07: a feature marker MID-title (ordinary bug prose) must not misfile the issue as a feature.
    assert github.is_feature("Crash when clicking the feature request button", []) is False
    assert github.is_feature("Feature request: dark mode", []) is True   # marker at the START still counts


def test_load_etag_cache_guards_non_dict_json(tmp_path, monkeypatch):
    # D20: a corrupt/non-object etag cache (null / [] / a bare scalar) must degrade to {} —
    # gh_rest calls cache.get() OUTSIDE its try, so a non-dict would crash the whole collect.
    monkeypatch.setattr(config, "ETAG_CACHE_FILE", tmp_path / "etag.json")
    for bad in ("null", "[]", '"a string"', "123"):
        (tmp_path / "etag.json").write_text(bad)
        assert github._load_etag_cache() == {}


def test_priority_of():
    assert github.priority_of(["P1", "impact:security"]) == "high"
    assert github.priority_of(["P2"]) == "medium"
    assert github.priority_of(["P3"]) == "low"
    assert github.priority_of(["bug"]) is None


# ── derive_severity (priority + impact model) ────────────────────────────────

def test_derive_severity_diamond_is_not_critical():
    # diamond lobster is a quality rating, NOT a severity
    assert github.derive_severity(["issue-rating: 🦞 diamond lobster"], 0, 0) == "low"


def test_derive_severity_from_priority():
    assert github.derive_severity(["P1"], 0, 0) == "high"
    assert github.derive_severity(["P2"], 0, 0) == "medium"
    assert github.derive_severity(["P3"], 0, 0) == "low"


def test_derive_severity_breakage_label_bumps_to_critical():
    assert github.derive_severity(["P1", "regression"], 0, 0) == "critical"
    assert github.derive_severity(["P2", "crash"], 0, 0) == "high"
    # the repo's real harm labels ride the same keyword bumps ("crash", "data-loss")
    assert github.derive_severity(["P2", "impact:crash-loop"], 0, 0) == "high"
    assert github.derive_severity(["P1", "impact:data-loss"], 0, 0) == "critical"


def test_a_bot_only_impact_label_cannot_hand_back_the_bot_notch():
    # The triage bot applies the P label AND the impact:* labels in one pass. Its P0 is worth
    # one level less — and "crash" / "data-loss" inside impact:crash-loop / impact:data-loss
    # used to bump it straight back to critical, which the evidence gate always counts.
    assert github.derive_severity(["P0", "impact:crash-loop"], 0, 0, "bot") == "high"
    assert github.derive_severity(["P0", "impact:data-loss", "impact:security"], 0, 0, "bot") == "high"
    # …a real breakage label still bumps, and so does the impact label once a person is behind
    # the issue (or provenance is unknown — trusted, fail-closed).
    assert github.derive_severity(["P0", "regression", "impact:crash-loop"], 0, 0, "bot") == "critical"
    assert github.derive_severity(["P0", "bug:crash"], 0, 0, "bot") == "critical"
    assert github.derive_severity(["P1", "impact:data-loss"], 0, 0, "bot-corroborated") == "critical"
    assert github.derive_severity(["P1", "impact:data-loss"], 0, 0, "human") == "critical"
    assert github.derive_severity(["P1", "impact:data-loss"], 0, 0, "unknown") == "critical"
    # The label still FLOORS at high, like every other serious harm area under a bot P label
    # (it used to read medium here: the bump branch pre-empted the floor).
    assert github.derive_severity(["P2", "impact:crash-loop"], 0, 0, "bot") == "high"
    assert github.derive_severity(["P2", "impact:auth-provider"], 0, 0, "bot") == "high"


def test_derive_severity_serious_impact_floors_at_high_not_critical():
    # serious harm area alone shouldn't push a P1 to critical
    assert github.derive_severity(["P1", "impact:auth-provider"], 0, 0) == "high"
    assert github.derive_severity(["P2", "impact:message-loss"], 0, 0) == "high"


def test_derive_severity_from_reactions_when_no_priority():
    assert github.derive_severity(["impact:other"], 12, 0) == "high"
    assert github.derive_severity(["impact:other"], 4, 0) == "medium"
    assert github.derive_severity(["impact:other"], 0, 0) == "low"


def test_derive_severity_discounts_uncorroborated_bot_priority():
    # The triage bot hands out P0/P1 by the hundreds — a bot-only P label is worth
    # one level less, while human or corroborated labels keep full strength.
    assert github.derive_severity(["P0"], 0, 0, p_provenance="bot") == "high"
    assert github.derive_severity(["P1"], 0, 0, p_provenance="bot") == "medium"
    assert github.derive_severity(["P0"], 0, 0, p_provenance="human") == "critical"
    assert github.derive_severity(["P0"], 0, 0, p_provenance="bot-corroborated") == "critical"
    # Unknown provenance (timeline window exceeded / pre-migration record) trusts
    # the label — fail-closed toward severity.
    assert github.derive_severity(["P0"], 0, 0, p_provenance="unknown") == "critical"
    assert github.derive_severity(["P0"], 0, 0) == "critical"


def test_derive_severity_bot_notch_floors_at_engagement():
    # A loud community independently corroborates: the notched base never falls
    # below what engagement alone would justify.
    assert github.derive_severity(["P1"], 12, 0, p_provenance="bot") == "high"
    assert github.derive_severity(["P1"], 4, 0, p_provenance="bot") == "medium"
    # Breakage bumps still apply on top of the notched base.
    assert github.derive_severity(["P0", "regression"], 0, 0, p_provenance="bot") == "critical"
    assert github.derive_severity(["P1", "impact:message-loss"], 0, 0, p_provenance="bot") == "high"


def test_priority_provenance():
    tl = lambda nodes: {"timelineItems": {"nodes": nodes}}
    ev = lambda label, typename, login: {
        "label": {"name": label}, "actor": {"__typename": typename, "login": login}}
    # no P label at all → None (field doesn't apply)
    assert github.priority_provenance(["bug"], tl([])) is None
    # human-applied → full trust
    assert github.priority_provenance(
        ["P0"], tl([ev("P0", "User", "maintainer")])) == "human"
    # bot-applied, no human signal → "bot"
    assert github.priority_provenance(
        ["P0"], tl([ev("P0", "Bot", "clawsweeper")])) == "bot"
    # bot-applied but a human took it on (assignee / milestone) → corroborated
    node = tl([ev("P0", "Bot", "clawsweeper")])
    assert github.priority_provenance(["P0"], dict(node, assignees={"totalCount": 1})) == "bot-corroborated"
    assert github.priority_provenance(["P0"], dict(node, milestone={"title": "v2"})) == "bot-corroborated"
    # escalation: the LAST application of the EFFECTIVE (highest) P label decides —
    # a human P1 doesn't vouch for the bot's later P0
    assert github.priority_provenance(
        ["P0", "P1"], tl([ev("P1", "User", "maintainer"), ev("P0", "Bot", "clawsweeper")])) == "bot"
    # label event outside the fetched window (or actor gone) → unknown, trusted
    assert github.priority_provenance(["P0"], tl([])) == "unknown"
    assert github.priority_provenance(
        ["P0"], tl([{"label": {"name": "P0"}, "actor": None}])) == "unknown"


# ── categorize ───────────────────────────────────────────────────────────────

def test_categorize_diamond():
    assert github.categorize("2026-01-01", ["issue-rating: 🦞 diamond lobster"], False, "low", "2026-06-03") == "diamond_lobster"


def test_categorize_regression_requires_confirmation():
    # A CONFIRMED regression — `regression` label or a "regression" title — regardless of timing.
    assert github.categorize("2026-06-05", ["regression"], False, "low", "2026-06-03") == "regression"
    assert github.categorize("2026-06-05", ["bug"], True, "low", "2026-06-03",
                             title="Regression: build fails") == "regression"
    # Post-release + affects this version but NOT confirmed as a regression → post_release,
    # NOT "regression" (a bug filed after a release isn't automatically a regression).
    assert github.categorize("2026-06-05", ["bug"], True, "low", "2026-06-03") == "post_release"


def test_categorize_active_when_post_release_but_not_version_relevant():
    # post-release + high impact but NOT version-relevant and no regression label → active
    assert github.categorize("2026-06-05", ["bug"], False, "high", "2026-06-03") == "active"


def test_categorize_active_when_pre_release_or_irrelevant():
    assert github.categorize("2026-05-01", ["bug"], False, "low", "2026-06-03") == "active"
    assert github.categorize("2026-06-05", ["bug"], False, "low", "") == "active"


# ── normalize_node ───────────────────────────────────────────────────────────

def _node(**kw):
    base = {
        "number": 42, "title": "Crash on 2026.6.1 startup", "url": "https://x/42",
        "createdAt": "2026-06-05T10:00:00Z", "updatedAt": "2026-06-06T10:00:00Z",
        "author": {"login": "alice"},
        "comments": {"totalCount": 12},
        "reactions": {"totalCount": 22},
        "thumbsUp": {"totalCount": 15},
        "labels": {"nodes": [{"name": "bug"}, {"name": "regression"}]},
        "bodyText": "It crashes on 2026.6.1 every time.",
    }
    base.update(kw)
    return base


def test_normalize_node_full():
    n = github.normalize_node(_node(), release_date="2026-06-03", version="2026.6.1")
    assert n["number"] == 42
    assert n["reactions"] == 15           # thumbsUp, not total
    assert n["comments"] == 12
    assert n["author"] == "alice"
    assert n["affects_version"] is True
    assert n["impact"] == "high"          # 15 thumbs
    assert n["severity"] == "critical"    # 15👍→high, +regression label bump→critical
    assert n["category"] == "regression"  # regression label
    assert n["priority"] is None          # no P-label
    # Vestigial fields stay dropped (nothing reads them; they bloated raw-data/ledger).
    for dead in ("total_reactions", "snippet", "comments_data", "platform", "is_feature"):
        assert dead not in n
    assert n["source"] == "github_api"


def test_normalize_node_priority_and_feature():
    node = _node(labels={"nodes": [{"name": "P2"}, {"name": "enhancement"}]},
                 title="[Feature]: add thing", thumbsUp={"totalCount": 0})
    n = github.normalize_node(node, release_date="2026-06-03", version="2026.6.1")
    assert n["priority"] == "medium"      # P2
    assert n["severity"] == "medium"      # P2, no serious-impact bump
    # is_feature is a scout-time FILTER (features never reach storage), not a stored field.
    assert github.is_feature("[Feature]: add thing", ["P2", "enhancement"]) is True


def test_normalize_node_handles_missing_fields():
    n = github.normalize_node({"number": 1, "title": "x", "createdAt": ""}, version="9.9.9")
    assert n["reactions"] == 0
    assert n["severity"] == "low"
    assert n["affects_version"] is False
    assert n["category"] == "active"


# ── ranking ──────────────────────────────────────────────────────────────────

def test_rank_key_orders_critical_relevant_high_impact_first():
    a = {"severity": "low", "affects_version": False, "reactions": 0, "comments": 0}
    b = {"severity": "critical", "affects_version": True, "reactions": 5, "comments": 2}
    c = {"severity": "high", "affects_version": True, "reactions": 30, "comments": 10}
    ordered = sorted([a, b, c], key=github.rank_key)
    assert ordered[0] is b   # critical + version-relevant first
    assert ordered[1] is c   # high + version-relevant
    assert ordered[2] is a


def test_rank_key_version_relevance_lifts_high_above_offversion_critical():
    # a high issue confirmed in THIS version outranks a critical about another version
    off_version_critical = {"severity": "critical", "affects_version": False, "reactions": 9, "comments": 9}
    version_high = {"severity": "high", "affects_version": True, "reactions": 1, "comments": 0}
    ordered = sorted([off_version_critical, version_high], key=github.rank_key)
    assert ordered[0] is version_high
    # ...but a version-relevant LOW still cannot outrank a real critical
    version_low = {"severity": "low", "affects_version": True, "reactions": 0, "comments": 0}
    assert sorted([off_version_critical, version_low], key=github.rank_key)[0] is off_version_critical


# ── releases ─────────────────────────────────────────────────────────────────

def test_norm_release():
    raw = {"tag_name": "v2026.6.1", "name": "2026.6.1", "published_at": "2026-06-03T00:00:00Z",
           "body": "notes", "html_url": "https://x/r", "prerelease": False, "draft": False}
    r = github._norm_release(raw)
    assert r["tag"] == "v2026.6.1"
    assert r["version"] == "2026.6.1"   # clean version, no leading "v"
    assert r["prerelease"] is False
    assert r["body"] == "notes"
    assert github._norm_release(None) is None


def test_latest_prerelease_picks_newest_nondraft():
    releases = [
        {"tag": "v2026.6.2-beta.1", "prerelease": True, "draft": False, "published_at": "2026-06-09"},
        {"tag": "v2026.6.2-beta.2", "prerelease": True, "draft": False, "published_at": "2026-06-11"},
        {"tag": "v2026.6.3-beta.draft", "prerelease": True, "draft": True, "published_at": "2026-06-12"},
        {"tag": "v2026.6.1", "prerelease": False, "draft": False, "published_at": "2026-06-03"},
    ]
    pre = github.latest_prerelease(releases)
    assert pre["tag"] == "v2026.6.2-beta.2"   # newest non-draft pre-release


def test_latest_prerelease_none_when_no_prereleases():
    assert github.latest_prerelease([{"tag": "v1", "prerelease": False, "draft": False}]) is None


def test_latest_prerelease_drops_beta_of_shipped_stable():
    # A pre-release of the already-shipped stable (base == stable) is the beta
    # that PRECEDED it, not a future release — it must not be surfaced as a
    # newer "staged fix" signal.
    releases = [
        {"tag": "v2026.6.8-beta.2", "prerelease": True, "draft": False, "published_at": "2026-06-16"},
        {"tag": "v2026.6.8", "prerelease": False, "draft": False, "published_at": "2026-06-16"},
    ]
    assert github.latest_prerelease(releases, stable={"tag": "v2026.6.8"}) is None
    # accepts a bare tag string too
    assert github.latest_prerelease(releases, stable="v2026.6.8") is None


def test_latest_prerelease_keeps_beta_ahead_of_stable():
    # A pre-release whose base version is strictly higher than the stable is a
    # genuine next-release beta and is kept.
    releases = [
        {"tag": "v2026.6.8-beta.2", "prerelease": True, "draft": False, "published_at": "2026-06-16"},
        {"tag": "v2026.6.9-beta.1", "prerelease": True, "draft": False, "published_at": "2026-06-18"},
        {"tag": "v2026.6.8", "prerelease": False, "draft": False, "published_at": "2026-06-16"},
    ]
    pre = github.latest_prerelease(releases, stable={"tag": "v2026.6.8"})
    assert pre["tag"] == "v2026.6.9-beta.1"


def test_release_base_nums_ignores_prerelease_suffix():
    assert github._release_base_nums("v2026.6.8-beta.2") == (2026, 6, 8)
    assert github._release_base_nums("v2026.6.9") == (2026, 6, 9)
    assert github._release_base_nums("v2026.6.9") > github._release_base_nums("v2026.6.8-beta.2")


# ── API guards (no token) ────────────────────────────────────────────────────

def test_no_token_means_unavailable(monkeypatch):
    monkeypatch.setattr(config, "GITHUB_TOKEN", None)
    assert github.gh_graphql("query{}") is None
    assert github.gh_rest("/rate_limit") is None
    assert github.search_issues("repo:x is:issue") is None
    assert github.scout_issues("2026-06-03", "2026.6.1") is None


def _scout_node(num, title, labels, thumbs=0, created="2026-06-25T00:00:00Z", body=""):
    return {"number": num, "title": title, "url": f"https://gh/{num}",
            "bodyText": body, "createdAt": created, "updatedAt": created,
            "labels": {"nodes": [{"name": l} for l in labels]},
            "reactions": {"totalCount": thumbs}, "thumbsUp": {"totalCount": thumbs},
            "comments": {"totalCount": 0}, "author": {"login": "u"}}


def test_scout_fresh_window_ranks_by_recency_not_reactions(monkeypatch):
    # On a fresh release every issue sits at ~0 reactions, so the post-release window must
    # be fetched by RECENCY (else the limit cut drops severe regressions arbitrarily), and
    # confirmed-breakage labels must get their own guaranteed searches.
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")
    seen_queries = []

    def fake_search(q, limit, timeout=30):
        seen_queries.append(q)
        if "label:regression" in q:
            return [_scout_node(101, "Build breaks on startup", ["regression"], thumbs=0)]
        if 'label:"bug:crash"' in q:
            return []
        if "label:P1" in q:
            return [_scout_node(102, "P1 thing", ["P1"], thumbs=0)]
        # plain post-release recency window + all-open reactions
        return [_scout_node(200, "Some minor cosmetic glitch", ["bug"], thumbs=1)]

    monkeypatch.setattr(github, "search_issues", fake_search)
    out = github.scout_issues("2026-06-24", "2026.6.10")

    # The post-release window is fetched newest-first, not by reactions.
    fresh = [q for q in seen_queries if "created:>=2026-06-24" in q]
    assert fresh and all("sort:created-desc" in q for q in fresh)
    assert not any("created:>=2026-06-24" in q and "sort:reactions" in q for q in seen_queries)
    # Confirmed-breakage labels get dedicated guaranteed searches.
    assert any("label:regression" in q for q in fresh)
    assert any('label:"bug:crash"' in q for q in fresh)
    # The zero-reaction confirmed regression survives and outranks the 1-thumb cosmetic bug.
    nums = [i["number"] for i in out]
    assert 101 in nums
    assert nums.index(101) < nums.index(200)


def test_scout_reports_coverage_and_flags_broad_failure(monkeypatch):
    # M6: a dropped broad post-release sweep (the only un-triaged-breakage catcher) must be
    # reported via `coverage` so the caller can fail closed, even though other searches
    # succeed and the function still returns a (partial) list.
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")

    def is_broad(q):
        return ("created:>=2026-06-24" in q and "sort:created-desc" in q
                and "label:regression" not in q and 'label:"bug:crash"' not in q
                and "label:P1" not in q)

    def fake_search(q, limit, timeout=30):
        if is_broad(q):
            return None                      # the broad recency sweep transiently fails
        return [_scout_node(1, "x", ["bug"])]

    monkeypatch.setattr(github, "search_issues", fake_search)
    cov = {}
    out = github.scout_issues("2026-06-24", "2026.6.10", coverage=cov)
    assert out is not None                   # other queries returned issues — looks "clean"…
    assert cov["broad_ok"] is False          # …but the critical broad sweep was dropped
    assert cov["queries_ok"] < cov["queries_total"]


def test_scout_coverage_all_ok_when_every_query_succeeds(monkeypatch):
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")
    monkeypatch.setattr(github, "search_issues",
                        lambda q, limit, timeout=30: [_scout_node(1, "x", ["bug"])])
    cov = {}
    github.scout_issues("2026-06-24", "2026.6.10", coverage=cov)
    assert cov["broad_ok"] is True
    assert cov["queries_ok"] == cov["queries_total"]


def test_scout_parallel_keeps_first_query_dedup_winner(monkeypatch):
    # The searches now run concurrently; aggregation must still walk the ORIGINAL query
    # order, so when two searches return the same issue number, the broad sweep's node
    # (query #1) wins — byte-identical to the old serial loop.
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")

    def is_broad(q):
        # every query carries "-label:enhancement" — broad = no OTHER label filter
        return ("created:>=" in q and "sort:created-desc" in q
                and "label:" not in q.replace("-label:enhancement", ""))

    def fake_search(q, limit, timeout=30):
        if is_broad(q):
            return [_scout_node(300, "broad wins", ["bug"])]
        if "label:regression" in q:
            return [_scout_node(300, "label version", ["regression"])]
        return []

    monkeypatch.setattr(github, "search_issues", fake_search)
    out = github.scout_issues("2026-06-24", "2026.6.10")
    assert [i["number"] for i in out] == [300]
    assert out[0]["title"] == "broad wins"


def test_scout_raising_query_counts_as_dropped_not_fatal(monkeypatch):
    # A query that RAISES (not just returns None) is converted to a dropped query by the
    # parallel runner — coverage reflects the drop and the scout still returns the rest
    # (the serial loop would have crashed the whole collect).
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")

    def fake_search(q, limit, timeout=30):
        if "label:P0" in q:
            raise RuntimeError("boom")
        return [_scout_node(1, "x", ["bug"])]

    monkeypatch.setattr(github, "search_issues", fake_search)
    cov = {}
    out = github.scout_issues("2026-06-24", "2026.6.10", coverage=cov)
    assert out is not None
    assert cov["queries_ok"] == cov["queries_total"] - 1


def test_scout_guarantees_p0_and_impact_searches(monkeypatch):
    # H2: P0 (the most-severe priority) and the serious-impact labels each get a dedicated
    # recency search in the post-release window — not just regression/crash/P1.
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")
    seen = []
    monkeypatch.setattr(github, "search_issues",
                        lambda q, limit, timeout=30: seen.append(q) or [])
    github.scout_issues("2026-06-24", "2026.6.10")
    fresh = [q for q in seen if "created:>=2026-06-24" in q]
    assert any("label:P0" in q and "sort:created-desc" in q for q in fresh)
    # The exact names matter: GitHub label search is exact-match, so these must be
    # the repo's REAL labels (impact:data-loss, not a bare impact:data; crash-loop
    # exists and marks the boot-brick class of harm).
    for lbl in ("impact:security", "impact:data-loss", "impact:crash-loop",
                "impact:message-loss", "impact:session-state", "impact:auth-provider"):
        assert any(f'label:"{lbl}"' in q for q in fresh), f"no guaranteed search for {lbl}"


def test_scout_no_release_date_includes_p0(monkeypatch):
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")
    seen = []
    monkeypatch.setattr(github, "search_issues",
                        lambda q, limit, timeout=30: seen.append(q) or [])
    github.scout_issues("", "2026.6.10")          # no release date
    assert any("label:P0" in q for q in seen)


def test_scout_surfaces_unpopular_p0_outside_broad_cut(monkeypatch):
    """H2 failure scenario: a P0 data-loss issue with 0 reactions, crowded out of the broad
    recency results and lacking a regression/crash label, must still enter the scout via the
    guaranteed P0 search — and be scored 'critical'."""
    monkeypatch.setattr(config, "GITHUB_TOKEN", "tok")

    def is_unlabeled(q):                            # broad sweep / all-open: no positive label
        return "label:" not in q.replace("-label:enhancement", "")

    def fake_search(q, limit, timeout=30):
        if "label:P0" in q:                         # the only search that returns the critical
            return [_scout_node(555, "Data loss on sync", ["P0", "impact:data-loss"], thumbs=0)]
        if is_unlabeled(q):                         # broad/all-open: 25 newer, noisier issues
            return [_scout_node(n, f"noise {n}", ["bug"], thumbs=0) for n in range(600, 625)]
        return []

    monkeypatch.setattr(github, "search_issues", fake_search)
    out = github.scout_issues("2026-06-24", "2026.6.10")
    nums = [i["number"] for i in out]
    assert 555 in nums                              # the unpopular P0 is captured…
    crit = next(i for i in out if i["number"] == 555)
    assert crit["severity"] == "critical"           # …and correctly scored as critical


# ── version specificity + importance weight ──────────────────────────────────

def test_version_match_levels():
    v = "2026.6.11"
    assert github.version_match("broken on v2026.6.11 at boot", v) == "exact"
    assert github.version_match("started in 2026.6.9, still broken", v) == "series"
    assert github.version_match("no versions mentioned here", v) == "none"
    # token boundaries: a longer patch number isn't THIS version — and since .110 is
    # a NEWER same-series patch, it pins nothing here (the direction rule below);
    # a different series ("2026.60") isn't relevant at all
    assert github.version_match("seen on 2026.6.110", v) == "none"
    assert github.version_match("this is about 2026.60 only", v) == "none"
    assert github.version_match("regressed in v2026.6.1", v) == "series"
    assert _relevant("the 2026.6 series has this bug", v) is True
    assert _relevant("nothing relevant", v) is False


def test_version_match_prerelease_tier():
    # The repo's beta program auto-embeds build strings in the issue template, so a
    # beta-cycle report must NOT count as naming the stable release "exactly".
    v = "2026.7.1"
    assert github.version_match("crashes on 2026.7.1-beta.6", v) == "prerelease"
    assert github.version_match("from v2026.7.1-beta.2 to v2026.7.1-beta.5+", v) == "prerelease"
    assert github.version_match("repro on 2026.7.1-rc1", v) == "prerelease"
    assert github.version_match("nightly build 2026.7.1-rc", v) == "prerelease"
    # A bare stable mention anywhere wins over the beta mentions around it.
    assert github.version_match("upgraded 2026.7.1-beta.2 -> 2026.7.1, still broken", v) == "exact"
    # A prose hyphen after the version is NOT a build tag.
    assert github.version_match("the 2026.7.1-preinstalled image works", v) == "exact"
    assert github.version_match("the 2026.7.1-related refactor", v) == "exact"
    # A beta of a NEWER patch is the next release's line — no match at all (the
    # direction rule: see test_version_match_newer_series_versions_pin_nothing).
    assert github.version_match("seen on 2026.7.2-beta.1", v) == "none"
    # Pre-release mentions still make the issue version-relevant (admission + the
    # client's conservative blocker logic both key off affects_version).
    assert _relevant("crashes on 2026.7.1-beta.6", v) is True


def test_version_match_newer_series_versions_pin_nothing():
    # Finding 3 of the 2026-07-31 eval, confirmed live 2026-08-17: a mention of a
    # strictly NEWER same-series version ("v2026.7.2", "2026.7.2-beta.2") is about
    # the NEXT release's line — it must not make the issue read as affecting the
    # assessed one. Beta-only reports were entering the ledger as affects_version
    # via exactly this path, polluting the analyst context (burning refine passes)
    # and falsely pinning per-setup verdicts.
    v = "2026.7.1"
    assert github.version_match("v2026.7.2 STRICT migration fails", v) == "none"
    assert github.version_match("repro on 2026.7.2-beta.2", v) == "none"
    assert github.version_match("the 2026.7.10 nightly shows it too", v) == "none"
    assert _relevant("repro on 2026.7.2-beta.2", v) is False
    # …but an OLDER same-series mention still counts (a regression seen earlier in
    # the series may persist into this release)…
    assert github.version_match("broke in 2026.7.0, still broken", v) == "series"
    # …one older mention qualifies even with newer ones alongside…
    assert github.version_match("broke in 2026.7.0, still in 2026.7.2-beta.1", v) == "series"
    # …and a bare series mention stays a series match.
    assert github.version_match("everything since 2026.7 does this", v) == "series"


def test_version_match_hotfix_chain_ordering():
    # Assessing a "-N" hotfix re-release (the folded chain): the chain's base and
    # earlier twins are OLDER builds of this version family (series), its own betas
    # rank below the stables (series), but a later twin or the next patch is newer —
    # no match. Strictly-numeric "-N" = hotfix, same convention as hotfix_chain.
    v = "2026.7.1-2"
    assert github.version_match("crash on 2026.7.1-2 exactly", v) == "exact"
    assert github.version_match("seen on 2026.7.1", v) == "series"
    assert github.version_match("seen on 2026.7.1-1", v) == "series"
    assert github.version_match("seen in 2026.7.1-beta.5", v) == "series"
    assert github.version_match("only on 2026.7.1-3", v) == "none"
    assert github.version_match("fails on 2026.7.2-beta.2", v) == "none"


def test_newer_mentions_inventories_strictly_newer_builds():
    # The direction facts version_match() collapses away: every concrete token
    # STRICTLY newer than the assessed version — the next patch and its betas, a
    # later "-N" twin, a later series — in first-seen order, deduped. At-or-below
    # mentions (the assessed version itself, its betas, older builds, the bare
    # series) never appear: they're what legitimately matched.
    v = "2026.7.1-2"
    txt = ("Regression: present in 2026.8.1-beta.1 and 2026.7.2-beta.7, not in "
           "stable 2026.7.1-2; was fine on 2026.7.1 / 2026.7.1-beta.9 / 2026.6.11; "
           "the 2026.7 line; again 2026.7.2-beta.7")
    assert github.newer_mentions(txt, v) == ["2026.8.1-beta.1", "2026.7.2-beta.7"]
    assert github.newer_mentions("2026.7.1-2 or 2026.7.1-beta.9 or 2026.7", v) == []
    assert github.newer_mentions("fixed by the 2026.7.1-3 re-release", v) == ["2026.7.1-3"]
    assert github.newer_mentions("v2026.7.2 STRICT migration fails", v) == ["2026.7.2"]


def test_newer_mentions_ignores_dates_junk_and_unparseable_versions():
    v = "2026.7.1"
    # A dotted DATE zero-pads its month — must not read as a 2026.8.x build.
    assert github.newer_mentions("logged on 2026.08.17 during startup", v) == []
    assert github.newer_mentions("node 24.15.0 required; port 19999; no builds", v) == []
    assert github.newer_mentions("anything at all", "") == []
    assert github.newer_mentions("", v) == []
    # The inventory is a caption, not a dump — capped at 4 distinct tokens.
    many = " ".join(f"2026.7.{p}" for p in range(2, 9))
    assert len(github.newer_mentions(many, v)) == 4


def test_importance_weight_discriminates_within_a_severity():
    base = {"severity": "high", "category": "post_release", "reactions": 3, "comments": 2}
    exact = github.importance_weight(dict(base, version_match="exact"))
    prerel = github.importance_weight(dict(base, version_match="prerelease"))
    series = github.importance_weight(dict(base, version_match="series"))
    none = github.importance_weight(dict(base, version_match="none"))
    assert exact > prerel > series > none            # version specificity separates equals
    regr = github.importance_weight(dict(base, version_match="series", category="regression"))
    assert regr > series                             # confirmed regression outranks post-release
    fixed = github.importance_weight(dict(base, version_match="series", fixed_in=["v9.9"]))
    assert fixed < series - 20                       # a staged fix stops driving the verdict
    kept = github.importance_weight(dict(base, version_match="series",
                                         clawsweeper={"decision": "keep_open"}))
    assert kept > series                             # expert keep-open bumps


def test_importance_weight_falls_back_to_affects_version_flag():
    # Older ledger records / fixtures carry only the boolean — treated as a series match.
    w_flag = github.importance_weight({"severity": "high", "affects_version": True})
    w_series = github.importance_weight({"severity": "high", "version_match": "series"})
    assert w_flag == w_series


def test_rank_key_engagement_orders_within_a_tier_never_across():
    # A loud lower-tier issue can NOT cross above a quiet top-tier one…
    quiet_top = {"severity": "critical", "version_match": "exact", "reactions": 0, "comments": 0}
    loud_mid = {"severity": "high", "version_match": "series", "reactions": 80, "comments": 40}
    assert sorted([loud_mid, quiet_top], key=github.rank_key)[0] is quiet_top
    # …but WITHIN the same weight, engagement decides the order.
    a = {"severity": "high", "version_match": "series", "reactions": 9, "comments": 0, "number": 2}
    b = {"severity": "high", "version_match": "series", "reactions": 2, "comments": 0, "number": 1}
    assert sorted([b, a], key=github.rank_key)[0] is a


# ── label-drift tripwire ─────────────────────────────────────────────────────

def _drift_issues(n, labels):
    return [{"number": i, "labels": labels} for i in range(n)]


def test_label_drift_flags_unknown_trending_label():
    # 20 issues, an unknown impact:* member on 10 of them (50% ≥ 15%, 10 ≥ 5)
    issues = (_drift_issues(10, ["P1", "impact:ux-release-blocker"])
              + _drift_issues(10, ["P1"]))
    drift = github.label_drift(issues)
    assert drift == {"impact:ux-release-blocker": 10}


def test_label_drift_known_families_and_members_pass():
    issues = _drift_issues(20, [
        "P0", "impact:data-loss", "regression", "bug:crash", "stale",
        "clawsweeper:brand-new-marker",       # whole family known
        "issue-rating: 🐚 platinum hermit",   # rating family, any member fine
        "channel: shiny-new-chat", "app: visionos", "platform: quantum",
    ])
    assert github.label_drift(issues) == {}


def test_label_drift_adjudicated_impact_member_stays_quiet():
    # impact:* is member-exact, but impact:ux-friction (2026-07-18 ping) and
    # impact:other (2026-08-05 ping) were adjudicated benign — bot-applied breadth
    # labels with no severity meaning. Trending again must NOT re-ping, while a
    # genuinely new impact:* member still does.
    issues = (_drift_issues(24, ["P2", "impact:ux-friction", "impact:other"])
              + _drift_issues(6, ["P2"]))
    assert github.label_drift(issues) == {}
    # …and neither must ever gain severity meaning on the way in.
    assert "impact:ux-friction" not in github._SERIOUS_IMPACT
    assert "impact:other" not in github._SERIOUS_IMPACT


def test_label_drift_thresholds():
    # Below the share floor → quiet (3/30 = 10% < 15%)…
    issues = _drift_issues(3, ["mystery:label"]) + _drift_issues(27, ["bug"])
    assert github.label_drift(issues) == {}
    # …below the absolute-count floor → quiet even at high share (3/10 = 30% but < 5)
    issues = _drift_issues(3, ["mystery:label"]) + _drift_issues(7, ["bug"])
    assert github.label_drift(issues) == {}
    # empty scout → quiet
    assert github.label_drift([]) == {}


def test_label_drift_counts_an_issue_once_per_label():
    # Duplicate label entries on one issue must not double-count.
    issues = _drift_issues(6, ["mystery:label", "Mystery:Label"]) + _drift_issues(14, ["bug"])
    assert github.label_drift(issues) == {"mystery:label": 6}


# ── fetch_issues_by_number (ledger refresh) ──────────────────────────────────

def test_fetch_issues_by_number_batches_one_call(monkeypatch):
    calls = []
    def fake_graphql(q, variables=None, timeout=30, tolerate=()):
        calls.append((q, tolerate))
        return {"repository": {
            "i0": {"number": 7, "state": "OPEN"},
            "i1": None,                        # deleted/transferred → null alias
            "i2": {"number": 42, "state": "CLOSED"},
        }}
    monkeypatch.setattr(github, "gh_graphql", fake_graphql)
    nodes = github.fetch_issues_by_number([42, 7, 7, 9])   # dedup + one call
    assert len(calls) == 1
    q, tolerate = calls[0]
    assert "NOT_FOUND" in tolerate                          # partial data survives
    for n in (7, 9, 42):
        assert f"issue(number: {n})" in q
    assert q.count("issue(number:") == 3                    # deduped
    # null aliases dropped; caller sees the found nodes (state filtering is theirs)
    assert sorted(n["number"] for n in nodes) == [7, 42]


def test_fetch_issues_by_number_empty_and_unavailable(monkeypatch):
    assert github.fetch_issues_by_number([]) == []
    monkeypatch.setattr(github, "gh_graphql", lambda *a, **k: None)
    assert github.fetch_issues_by_number([1, 2]) is None    # API down → no refresh


# ── closed-state handling ────────────────────────────────────────────────────

def test_normalize_node_captures_state_and_reason():
    n = github.normalize_node(_node(state="CLOSED", stateReason="COMPLETED"),
                              release_date="2026-06-03", version="2026.6.1")
    assert n["state"] == "closed" and n["state_reason"] == "completed"
    # search-path nodes (always open, no reason requested historically) default clean
    n = github.normalize_node(_node(), release_date="2026-06-03", version="2026.6.1")
    assert n["state"] == "open" and n["state_reason"] is None


def test_closed_as_noise_only_for_not_planned_and_duplicate():
    assert github.closed_as_noise({"state": "closed", "state_reason": "not_planned"}) is True
    assert github.closed_as_noise({"state": "closed", "state_reason": "duplicate"}) is True
    assert github.closed_as_noise({"state": "closed", "state_reason": "completed"}) is False
    assert github.closed_as_noise({"state": "closed", "state_reason": None}) is False
    assert github.closed_as_noise({"state": "open", "state_reason": "not_planned"}) is False
    assert github.closed_as_noise({}) is False


def test_importance_weight_closed_relief_applies_once():
    base = {"severity": "critical", "category": "post_release", "version_match": "exact"}
    open_w = github.importance_weight(dict(base))
    closed_w = github.importance_weight(dict(base, state="closed"))
    fixed_w = github.importance_weight(dict(base, fixed_in=["v9.9"]))
    both_w = github.importance_weight(dict(base, state="closed", fixed_in=["v9.9"]))
    assert closed_w == open_w - 25 == fixed_w
    assert both_w == closed_w                # relief never stacks


# ── hotfix_chain (stacked same-base stable re-releases) ─────────────────────

def test_hotfix_chain_collects_same_base_stables_oldest_first():
    rel = {"version": "2026.7.1-2", "prerelease": False}
    releases = [
        {"version": "2026.7.2-beta.7", "prerelease": True},   # beta ≠ hotfix suffix
        {"version": "2026.7.1-1", "prerelease": False},
        {"version": "2026.7.1", "prerelease": False},         # the base is not a member
        {"version": "2026.6.9", "prerelease": False},
    ]
    chain = github.hotfix_chain(rel, releases)
    assert [r["version"] for r in chain] == ["2026.7.1-1", "2026.7.1-2"]
    assert chain[-1] is rel      # the target itself, even though absent from the list


def test_hotfix_chain_empty_for_plain_release_and_beta_target():
    assert github.hotfix_chain({"version": "2026.7.1"}, []) == []
    # "-beta.7" is a prerelease suffix, not a numeric hotfix suffix
    assert github.hotfix_chain({"version": "2026.7.2-beta.7"}, []) == []
    assert github.hotfix_chain(None, []) == []


def test_hotfix_chain_ignores_newer_draft_and_prerelease_siblings():
    rel = {"version": "2026.7.1-1", "prerelease": False}
    releases = [
        {"version": "2026.7.1-2", "prerelease": False},               # newer than target
        {"version": "2026.7.1-3", "prerelease": False, "draft": True},
        {"version": "2026.7.1-1-beta.1", "prerelease": True},
    ]
    assert [r["version"] for r in github.hotfix_chain(rel, releases)] == ["2026.7.1-1"]


def test_search_version_issues_keeps_only_exact_defect_reports(monkeypatch):
    queries = []
    nodes = [_scout_node(1, "Crash on 2026.6.8", ["P1"], thumbs=20),
             _scout_node(2, "Crash on 2026.6.80", ["P1"]),                  # a different version
             _scout_node(3, "[Feature]: nicer 2026.6.8 banner", []),
             _scout_node(4, "Old crash on 2026.6.8", ["stale"])]
    nodes[0]["state"], nodes[0]["stateReason"] = "CLOSED", "COMPLETED"
    monkeypatch.setattr(github, "search_issues", lambda q, limit: queries.append(q) or nodes)
    got = github.search_version_issues("2026.6.8", "2026-06-20T10:00:00Z")
    assert [(i["number"], i["state"], i["version_match"]) for i in got] == [(1, "closed", "exact")]
    assert '"2026.6.8" created:>=2026-06-20 ' in queries[0] and "is:open" not in queries[0]
    monkeypatch.setattr(github, "search_issues", lambda q, limit: None)
    assert github.search_version_issues("2026.6.8") is None                  # unavailable ≠ clean
