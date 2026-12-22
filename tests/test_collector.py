"""Tests for openclaw_status.collector — SourceStatus and status threading."""
import json


from openclaw_status import collector, config
from openclaw_status.collector import SourceStatus


# ── SourceStatus ────────────────────────────────────────────────────────────

def test_source_status_record_and_results():
    s = SourceStatus()
    s.record("npm", "ok", "2026.6.1", 0.5)
    assert s.results["npm"]["status"] == "ok"
    assert s.results["npm"]["detail"] == "2026.6.1"


def test_source_status_summary_has_icons():
    s = SourceStatus()
    s.record("npm", "ok")
    s.record("github", "failed")
    summary = s.summary()
    assert "✅" in summary
    assert "❌" in summary


# ── Regression: status threading (the global/local shadowing bug) ───────────

def test_fetch_github_issues_records_on_passed_status(monkeypatch):
    """fetch_github_issues must record into the SourceStatus it's given.

    Previously it recorded into a dead module-level global while collect()
    saved a shadowing local, so 'github_issues' never appeared in the output.
    """
    monkeypatch.setattr(collector.github, "scout_issues", lambda *a, **k: [])  # no live API
    status = SourceStatus()
    issues = collector.fetch_github_issues(status=status)
    assert issues == []
    assert "github_issues" in status.results
    assert status.results["github_issues"]["status"] == "empty"


def test_fetch_github_issues_no_status_does_not_crash(monkeypatch):
    monkeypatch.setattr(collector.github, "scout_issues", lambda *a, **k: [])
    # status defaults to None — must not raise
    assert collector.fetch_github_issues() == []


def test_fetch_github_issues_marks_degraded_on_partial_scout(monkeypatch):
    """M6 regression: when the broad post-release recency sweep failed but other searches
    returned issues, the source is recorded 'degraded' (not 'ok') so the assessment's
    thin-evidence floor caps confidence — an incomplete scout can't read as genuinely clean."""
    def fake_scout(release_date, version, coverage=None, **k):
        if coverage is not None:
            coverage.update(queries_total=5, queries_ok=4, broad_ok=False)
        return [{"number": 1, "affects_version": True}]
    monkeypatch.setattr(collector.github, "scout_issues", fake_scout)
    status = SourceStatus()
    collector.fetch_github_issues(status=status)
    assert status.results["github_issues"]["status"] == "degraded"


def test_fetch_github_issues_ok_on_full_scout(monkeypatch):
    def fake_scout(release_date, version, coverage=None, **k):
        if coverage is not None:
            coverage.update(queries_total=5, queries_ok=5, broad_ok=True)
        return [{"number": 1, "affects_version": True}]
    monkeypatch.setattr(collector.github, "scout_issues", fake_scout)
    status = SourceStatus()
    collector.fetch_github_issues(status=status)
    assert status.results["github_issues"]["status"] == "ok"


def test_fetch_github_issues_marks_failed_on_wholly_failed_scout(monkeypatch):
    """D01: scout_issues returns None when EVERY search failed. That must be recorded
    'failed', NOT the clean 'empty' — otherwise a dead scout reads as a clean release and
    the assessment can publish a false 'no known issues → update now'."""
    monkeypatch.setattr(collector.github, "scout_issues", lambda *a, **k: None)
    status = SourceStatus()
    issues = collector.fetch_github_issues(status=status)
    assert issues == []
    assert status.results["github_issues"]["status"] == "failed"


def test_fetch_github_issues_marks_failed_when_all_queries_dropped(monkeypatch):
    """D01: even when scout returns [] (not None), 0/N searches succeeding means every query
    failed — still 'failed', never a clean 'empty'."""
    def fake_scout(release_date, version, coverage=None, **k):
        if coverage is not None:
            coverage.update(queries_total=5, queries_ok=0, broad_ok=False)
        return []
    monkeypatch.setattr(collector.github, "scout_issues", fake_scout)
    status = SourceStatus()
    collector.fetch_github_issues(status=status)
    assert status.results["github_issues"]["status"] == "failed"


def test_fetch_github_issues_marks_fixed_from_release_body(monkeypatch):
    issues = [{"number": 42, "affects_version": True}, {"number": 99, "affects_version": False}]
    monkeypatch.setattr(collector.github, "scout_issues", lambda *a, **k: issues)
    out = collector.fetch_github_issues(release_body="release notes — fixes #42", prerelease_body="")
    fixed = {i["number"]: i["fixed_in"] for i in out}
    assert fixed[42] == ["stable"]
    assert fixed[99] == []


def test_fetch_github_issues_uses_pre_extracted_closing_refs(monkeypatch):
    """Pre-extracted closing refs (from the raw body, via _norm_release) take precedence
    over the curated release_body — which no longer carries the 'fixes #N' tail. This is
    the path that fixes the latent inert-fixed_in bug."""
    issues = [{"number": 777, "affects_version": True}, {"number": 42, "affects_version": True}]
    monkeypatch.setattr(collector.github, "scout_issues", lambda *a, **k: issues)
    out = collector.fetch_github_issues(
        release_body="### Fixes\n- tidy things (#42)",   # curated body — no 'fixes #777'
        stable_closing_refs=["777"],                     # recovered from the dropped tail
    )
    fixed = {i["number"]: i["fixed_in"] for i in out}
    assert fixed[777] == ["stable"]   # picked up despite not being in release_body
    assert fixed[42] == []            # bare "(#42)" is not a closing keyword


# ── collect() end-to-end + the untested fetchers (D16) ───────────────────────

def _wire_collect(monkeypatch, tmp_path, *, npm, release):
    """Monkeypatch every external call collect() makes + ledger paths → tmp (hermetic)."""
    monkeypatch.setattr(config, "ISSUE_LEDGER_FILE", tmp_path / "issue-ledger.json")
    monkeypatch.setattr(config, "LEDGER_MAX_ISSUES_PER_VERSION", 60)
    monkeypatch.setattr(config, "LEDGER_KEEP_VERSIONS", 12)
    monkeypatch.setattr(collector, "fetch_npm_version", lambda: npm)
    monkeypatch.setattr(collector, "fetch_npm_downloads", lambda: None)  # hermetic — no live HTTP
    monkeypatch.setattr(collector.github, "list_releases", lambda n=30: [release] if release else [])
    monkeypatch.setattr(collector.github, "latest_release", lambda: release)
    monkeypatch.setattr(collector.github, "latest_prerelease", lambda *a, **k: None)
    monkeypatch.setattr(collector.github, "scout_issues", lambda *a, **k: [])
    monkeypatch.setattr(collector, "fetch_clawsweeper_state",
                        lambda: {"work_candidates": [], "recently_closed": [], "item_records": {}})
    # hermetic: the empty-source tripwire must not touch the real data/ state file
    monkeypatch.setattr(config, "SOURCE_EMPTY_FILE", tmp_path / "source-empty.json")


def test_collect_proceeds_when_release_ok(tmp_path, monkeypatch):
    """D16: with a usable release (+ npm) the completeness gate must PROCEED, wiring the
    sources + resolved version into raw-data (previously collect() was never driven e2e)."""
    release = {"tag": "v2026.6.11", "version": "2026.6.11", "body": "notes",
               "published_at": "2026-06-01T00:00:00Z", "prerelease": False}
    _wire_collect(monkeypatch, tmp_path, npm={"version": "2026.6.11"}, release=release)
    raw = collector.collect(output_path=tmp_path / "raw-data.json")
    assert not raw.get("pipeline_aborted")
    assert raw["target_version"] == "2026.6.11"
    assert raw["sources"]["latest_release"]["tag"] == "v2026.6.11"
    assert raw["source_status"]["github_release"]["status"] == "ok"


def test_collect_aborts_when_npm_and_release_both_fail(tmp_path, monkeypatch):
    """D16: the completeness gate — if BOTH npm and the GitHub release fail, collect() must
    abort (pipeline_aborted) rather than drive the LLM over empty data."""
    _wire_collect(monkeypatch, tmp_path, npm=None, release=None)
    raw = collector.collect(output_path=tmp_path / "raw-data.json")
    assert raw.get("pipeline_aborted") is True


class _NpmResp:
    def __init__(self, payload): self._p = payload
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return json.dumps(self._p).encode()


def test_fetch_npm_version_parses_version(monkeypatch):
    monkeypatch.setattr(collector.urllib.request, "urlopen",
                        lambda *a, **k: _NpmResp({"version": "9.9.9", "name": "openclaw"}))
    assert collector.fetch_npm_version() == {"version": "9.9.9", "name": "openclaw"}


def test_fetch_npm_version_returns_none_on_error(monkeypatch):
    def boom(*a, **k):
        raise OSError("network down")
    monkeypatch.setattr(collector.urllib.request, "urlopen", boom)
    assert collector.fetch_npm_version() is None


def test_fetch_clawsweeper_state_parses_readme_tables(monkeypatch):
    readme = (
        "### Work Candidates\n"
        "| Repository | Issue | Title | Priority | Reviewed |\n"
        "|---|---|---|---|---|\n"
        "| openclaw/openclaw | #10 | Gateway crash | high | 2026-06-01 |\n"
        "\n### Recently Closed\n"
        "| Repository | Issue | Title | Reason | Closed |\n"
        "|---|---|---|---|---|\n"
        "| openclaw/openclaw | #11 | Old bug | fixed | 2026-05-01 |\n"
    )
    monkeypatch.setattr(collector.github, "fetch_raw", lambda *a, **k: readme)
    st = collector.fetch_clawsweeper_state()
    assert st["work_candidates"][0]["number"] == 10
    assert st["work_candidates"][0]["priority"] == "high"
    assert st["recently_closed"][0]["number"] == 11


# ── label-drift alert wiring ─────────────────────────────────────────────────

def _drift_scout(n_unknown, n_plain):
    mk = lambda i, labels: {"number": i, "labels": labels}
    return ([mk(i, ["P1", "impact:ux-release-blocker"]) for i in range(n_unknown)]
            + [mk(100 + i, ["P1"]) for i in range(n_plain)])


def test_label_drift_alert_pings_once_and_remembers(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LABEL_DRIFT_FILE", tmp_path / "label-drift.json")
    sent = []
    monkeypatch.setattr(collector, "notify", lambda text: sent.append(text) or True)
    issues = _drift_scout(10, 10)
    drift = collector._label_drift_alert(issues, "2026-07-16T00:00:00+00:00")
    assert drift == {"impact:ux-release-blocker": 10}
    assert len(sent) == 1 and "impact:ux-release-blocker" in sent[0]
    # state remembers: same offender next run → no second ping
    drift = collector._label_drift_alert(issues, "2026-07-16T01:00:00+00:00")
    assert drift == {"impact:ux-release-blocker": 10}
    assert len(sent) == 1
    state = json.loads((tmp_path / "label-drift.json").read_text())
    assert "impact:ux-release-blocker" in state


def test_label_drift_alert_never_raises_into_collect(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LABEL_DRIFT_FILE", tmp_path / "label-drift.json")
    monkeypatch.setattr(collector, "notify",
                        lambda text: (_ for _ in ()).throw(RuntimeError("webhook down")))
    # a broken webhook (or any internal error) must degrade to a stderr note, not a raise
    assert collector._label_drift_alert(_drift_scout(10, 10), "2026-07-16T00:00:00+00:00") == {}


# ── empty-source tripwire wiring ─────────────────────────────────────────────

def _empty_status(**sources):
    st = collector.SourceStatus()
    for name, status in sources.items():
        st.record(name, status)
    return st


def test_source_empty_alert_pings_once_per_streak_then_rearms(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_EMPTY_FILE", tmp_path / "source-empty.json")
    monkeypatch.setattr(config, "SOURCE_EMPTY_RUNS", 3)
    sent = []
    monkeypatch.setattr(collector, "notify", lambda text: sent.append(text) or True)
    # two empty collects: the streak builds silently
    for i in range(2):
        state = collector._source_empty_alert(_empty_status(clawsweeper="empty"), f"t{i}")
        assert sent == []
    assert state["clawsweeper"]["streak"] == 2
    # third consecutive empty → exactly one ping, remembered across further empties
    collector._source_empty_alert(_empty_status(clawsweeper="empty"), "t2")
    assert len(sent) == 1 and "clawsweeper" in sent[0]
    collector._source_empty_alert(_empty_status(clawsweeper="empty"), "t3")
    assert len(sent) == 1
    # recovery drops the entry entirely…
    state = collector._source_empty_alert(_empty_status(clawsweeper="ok"), "t4")
    assert state == {}
    # …so a NEW death streak re-pings once
    for i in range(3):
        collector._source_empty_alert(_empty_status(clawsweeper="empty"), f"t{5 + i}")
    assert len(sent) == 2


def test_source_empty_alert_ignores_normal_empty_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_EMPTY_FILE", tmp_path / "source-empty.json")
    monkeypatch.setattr(config, "SOURCE_EMPTY_RUNS", 3)
    sent = []
    monkeypatch.setattr(collector, "notify", lambda text: sent.append(text) or True)
    # no staged prerelease is a normal state of the world, never a health signal
    for i in range(5):
        state = collector._source_empty_alert(_empty_status(prerelease="empty"), f"t{i}")
    assert sent == [] and state == {}


def test_source_empty_alert_prunes_vanished_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_EMPTY_FILE", tmp_path / "source-empty.json")
    sent = []
    monkeypatch.setattr(collector, "notify", lambda text: sent.append(text) or True)
    # a zombie entry for a source that no longer exists (e.g. the retired
    # clawsweeper_records) must drop out instead of lingering forever
    (tmp_path / "source-empty.json").write_text(
        json.dumps({"clawsweeper_records": {"streak": 99, "alerted": False, "since": "t0"}}))
    state = collector._source_empty_alert(_empty_status(npm="ok"), "t1")
    assert state == {} and sent == []
    assert json.loads((tmp_path / "source-empty.json").read_text()) == {}


def test_source_empty_alert_never_raises_into_collect(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_EMPTY_FILE", tmp_path / "source-empty.json")
    monkeypatch.setattr(config, "SOURCE_EMPTY_RUNS", 1)
    monkeypatch.setattr(collector, "notify",
                        lambda text: (_ for _ in ()).throw(RuntimeError("webhook down")))
    assert collector._source_empty_alert(_empty_status(npm="empty"), "t0") == {}


# ── ledger refresh (stored issues the searches can't reach) ──────────────────

def _refresh_node(number, state="OPEN", labels=("P0",), title="[Bug]: x"):
    return {
        "number": number, "title": title, "url": f"https://x/{number}",
        "state": state, "createdAt": "2026-07-10T00:00:00Z",
        "author": {"login": "a"}, "comments": {"totalCount": 0},
        "reactions": {"totalCount": 0}, "thumbsUp": {"totalCount": 0},
        "labels": {"nodes": [{"name": l} for l in labels]},
        "assignees": {"totalCount": 0}, "milestone": None,
        "timelineItems": {"nodes": [
            {"label": {"name": labels[0]}, "actor": {"__typename": "Bot", "login": "clawsweeper"}}]},
        "bodyText": "crashes on 2026.7.1",
    }


def _seed_ledger(tmp_path, monkeypatch, version, numbers):
    from openclaw_status import ledger
    monkeypatch.setattr(config, "ISSUE_LEDGER_FILE", tmp_path / "issue-ledger.json")
    ledger.merge_version_issues(
        version,
        [{"number": n, "title": f"issue {n}", "severity": "critical", "category": "post_release",
          "reactions": 0, "comments": 0, "affects_version": True, "impact": "low",
          "labels": ["P0"], "fixed_in": []} for n in numbers],
        release_date="2026-07-13")


def test_refresh_ledger_issues_refetches_only_unseen(tmp_path, monkeypatch):
    _seed_ledger(tmp_path, monkeypatch, "2026.7.1", [1, 2, 3])
    asked = []
    monkeypatch.setattr(collector.github, "fetch_issues_by_number",
                        lambda nums, **k: (asked.extend(nums),
                                           [_refresh_node(n) for n in nums])[1])
    scouted = [{"number": 1, "labels": []}]
    out = collector._refresh_ledger_issues("2026.7.1", scouted, "2026-07-13")
    assert sorted(asked) == [2, 3]                       # only what the scout missed
    nums = sorted(i["number"] for i in out)
    assert nums == [1, 2, 3]
    ref = next(i for i in out if i["number"] == 2)
    assert ref["priority_provenance"] == "bot"           # provenance now reaches stored records
    assert ref["severity"] == "high"                     # bot P0 discounted on the refresh path


def test_refresh_ledger_issues_filters_and_fails_safe(tmp_path, monkeypatch):
    _seed_ledger(tmp_path, monkeypatch, "2026.7.1", [2, 3, 4, 5])
    monkeypatch.setattr(collector.github, "fetch_issues_by_number",
                        lambda nums, **k: [
                            _refresh_node(2, state="CLOSED"),
                            _refresh_node(3, labels=("stale",)),
                            _refresh_node(4, labels=("enhancement",), title="[Feature]: y"),
                            _refresh_node(5),
                        ])
    out = collector._refresh_ledger_issues("2026.7.1", [], "2026-07-13")
    # stale/feature parity with the scout; CLOSED flows through so the ledger can
    # learn the closure (relief or drop happens at merge time)
    assert [i["number"] for i in out] == [2, 5]
    assert next(i for i in out if i["number"] == 2)["state"] == "closed"
    # API unavailable → nothing refreshed, nothing lost, no raise
    monkeypatch.setattr(collector.github, "fetch_issues_by_number", lambda nums, **k: None)
    assert collector._refresh_ledger_issues("2026.7.1", [], "2026-07-13") == []
    # nothing missing → no call at all
    monkeypatch.setattr(collector.github, "fetch_issues_by_number",
                        lambda nums, **k: (_ for _ in ()).throw(AssertionError("must not call")))
    scouted = [{"number": n} for n in (2, 3, 4, 5)]
    assert collector._refresh_ledger_issues("2026.7.1", scouted, "2026-07-13") is scouted


def test_fetch_npm_downloads(monkeypatch):
    monkeypatch.setattr(collector.urllib.request, "urlopen",
                        lambda *a, **k: _NpmResp({"downloads": 1956582, "package": "openclaw"}))
    assert collector.fetch_npm_downloads() == 1956582
    def boom(*a, **k):
        raise OSError("network down")
    monkeypatch.setattr(collector.urllib.request, "urlopen", boom)
    assert collector.fetch_npm_downloads() is None            # fail-soft, never gates


# ── _fold_hotfix_chain (stacked same-base hotfixes → one assessed release) ───

def test_fold_hotfix_chain_merges_counts_refs_and_body():
    release = {"version": "2026.7.1-2", "prerelease": False,
               "body": "### Fixes\n- **npm plugin updates:** accept singleton-array metadata. (#108336)",
               "changes": {"breaking": [], "features": [],
                           "fixes": [{"title": "npm plugin updates", "verified": True}]},
               "closing_refs": ["108336"]}
    sibling = {"version": "2026.7.1-1", "prerelease": False,
               "body": "### Fixes\n- **Codex progress replies:** keep turns running. (#106961)",
               "closing_refs": ["106961"]}
    base = {"version": "2026.7.1", "prerelease": False,
            "body": "### Highlights\n- big launch feature"}
    versions = collector._fold_hotfix_chain(release, [release, sibling, base])
    assert versions == ["2026.7.1-1", "2026.7.1-2"] == release["hotfix_chain"]
    # chain order (oldest first), and the base's Highlights must NOT fold in
    assert [f["title"] for f in release["changes"]["fixes"]] == [
        "Codex progress replies", "npm plugin updates"]
    assert release["changes"]["features"] == []
    assert release["closing_refs"] == ["106961", "108336"]
    assert "Codex progress replies" in release["body"] and "npm plugin updates" in release["body"]


def test_fold_hotfix_chain_noop_for_plain_release():
    release = {"version": "2026.7.1",
               "changes": {"breaking": [], "fixes": [], "features": []}, "body": "### Fixes\n- x"}
    assert collector._fold_hotfix_chain(release, [release]) == []
    assert "hotfix_chain" not in release
    assert [f["title"] for f in release["changes"]["fixes"]] == []   # untouched


# ── _refresh_settled_versions (evidence behind "best version to run today") ──

NOW = "2026-07-24T00:00:00+00:00"
LATER = float("inf")
RELEASES = [{"tag": "v2026.7.4", "published_at": "2026-07-23T00:00:00Z"},                       # latest
            {"tag": "v2026.7.3", "published_at": "2026-07-20T00:00:00Z"},                       # too young
            {"tag": "v2026.7.2", "published_at": "2026-07-14T00:00:00Z"},                       # rated skip
            {"tag": "v2026.7.2-beta.1", "published_at": "2026-07-13T12:00:00Z", "prerelease": True},
            {"tag": "v2026.7.1", "published_at": "2026-07-13T00:00:00Z"},
            {"tag": "v2026.7.0", "published_at": "2026-07-10T00:00:00Z"},
            {"tag": "v2026.6.9", "published_at": "2026-07-01T00:00:00Z"}]


def _seed_versions(tmp_path, monkeypatch):
    versions = [r["tag"][1:] for r in RELEASES if not r.get("prerelease")]
    for v in versions:
        _seed_ledger(tmp_path, monkeypatch, v, [1])
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    config.HISTORY_FILE.write_text(json.dumps(
        [{"version": v, "recommendation": "⏸️" if v == "2026.7.2" else "⚠️"} for v in versions]))
    monkeypatch.setattr(collector.github, "fetch_issues_by_number",
                        lambda nums, **k: [_refresh_node(n) for n in nums])


def test_best_version_candidates_get_fresh_evidence(tmp_path, monkeypatch):
    from openclaw_status import ledger
    _seed_versions(tmp_path, monkeypatch)
    asked = []

    def search(version, published):
        asked.append(version)
        if version != "2026.7.1":
            return []
        # A megathread filed after 7.1's day as the latest, and already fixed in a later release.
        node = {**_refresh_node(9, title="Gateway down on 2026.7.1", state="CLOSED"),
                "stateReason": "COMPLETED", "thumbsUp": {"totalCount": 30}}
        return [collector.github.normalize_node(node, published, version)]
    monkeypatch.setattr(collector.github, "search_version_issues", search)
    # 7.1 no longer qualifies, so the walk goes on to 7.0 and stops there: 6.9 is never read.
    assert collector._refresh_settled_versions("2026.7.4", RELEASES, NOW, LATER) == ["2026.7.1", "2026.7.0"]
    assert asked == ["2026.7.1", "2026.7.0"]
    held = ledger.load_ledger()
    assert set(held["2026.7.1"]["issues"]) == {"1", "9"} and set(held["2026.7.3"]["issues"]) == {"1"}


def test_best_version_refresh_never_costs_the_run(tmp_path, monkeypatch):
    from openclaw_status import ledger
    _seed_versions(tmp_path, monkeypatch)
    before = ledger.load_ledger()

    def boom(v, d):
        raise RuntimeError("unexpected shape")
    for search in (lambda v, d: None, boom):                                   # API down · a surprise
        monkeypatch.setattr(collector.github, "search_version_issues", search)
        assert collector._refresh_settled_versions("2026.7.4", RELEASES, NOW, LATER) == []
    assert collector._refresh_settled_versions("2026.7.4", RELEASES, NOW, 0) == []   # out of time
    assert ledger.load_ledger() == before
