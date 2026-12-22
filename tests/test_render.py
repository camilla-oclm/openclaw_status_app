"""Tests for openclaw_status.render — deploy guard, markdown sanitize, smoke test, injection, archive."""
import os

import pytest

from openclaw_status import config, render


# ── _can_deploy ─────────────────────────────────────────────────────────────

def test_can_deploy_ok():
    ok, reasons = render._can_deploy(
        {"version": "2026.6.1", "assessment": {"confidence": "high"}, "validation_errors": []})
    assert ok is True
    assert reasons == []


def test_can_deploy_blocks_low_confidence():
    ok, reasons = render._can_deploy(
        {"version": "2026.6.1", "assessment": {"confidence": "low"}, "validation_errors": []})
    assert ok is False
    assert any("low" in r for r in reasons)


def test_can_deploy_blocks_validation_errors():
    ok, reasons = render._can_deploy(
        {"version": "2026.6.1", "assessment": {"confidence": "high"},
         "validation_errors": ["bad field"]}
    )
    assert ok is False
    assert any("validation error" in r for r in reasons)


@pytest.mark.parametrize("version", ["", "unknown"])
def test_can_deploy_blocks_empty_or_unknown_version(version):
    # Fail closed: a degraded/aborted collection yields an empty or 'unknown' assessed
    # version — publishing it would label a verdict against a blank release.
    ok, reasons = render._can_deploy(
        {"version": version, "assessment": {"confidence": "high"}, "validation_errors": []})
    assert ok is False
    assert any("version" in r for r in reasons)


# ── render_assessment_page fail-closed (keep last good page) ─────────────────

def test_render_keeps_previous_page_on_aborted_collection(tmp_path):
    """H3/M2: render runs unconditionally after collect+assess, so an aborted collection
    (pipeline_aborted, empty target_version) must keep the previously-published page rather
    than rendering a stale verdict against blank data."""
    out = tmp_path / "index.html"
    out.write_text("GOOD PAGE")
    assessment_raw = {"version": "2.0", "assessment": {"confidence": "high"}, "validation_errors": []}
    raw = {"pipeline_aborted": True, "target_version": "", "sources": {}}
    result = render.render_assessment_page(assessment_raw, raw, output_path=str(out))
    assert result == ""
    assert out.read_text() == "GOOD PAGE"          # untouched


def test_render_keeps_previous_page_on_stale_assessment(tmp_path):
    """M2: a standalone render after a NEWER collect (assessment still for the old release)
    must not publish the stale verdict labelled against the freshly-collected version."""
    out = tmp_path / "index.html"
    out.write_text("GOOD PAGE")
    assessment_raw = {"version": "1.9", "assessment": {"confidence": "high"}, "validation_errors": []}
    raw = {"target_version": "2.0", "sources": {"latest_release": {"tag": "v2.0"}}}
    result = render.render_assessment_page(assessment_raw, raw, output_path=str(out))
    assert result == ""
    assert out.read_text() == "GOOD PAGE"


def test_render_keeps_previous_page_when_smoke_test_fails(tmp_path, monkeypatch):
    """M7: the product's core trust invariant — a freshly-rendered page that FAILS the smoke
    test must NOT overwrite the previously-published page. Forces smoke_test_html to fail and
    asserts the existing page is left byte-unchanged."""
    out = tmp_path / "index.html"
    out.write_text("GOOD PAGE")
    monkeypatch.setattr(config, "WEB_DIR", tmp_path)               # temp render file lands here
    monkeypatch.setattr(render, "smoke_test_html",
                        lambda path, expected_version="": {"pass": False,
                            "checks": [{"name": "forced", "passed": False, "detail": "test"}]})
    assessment_raw = {"version": "2.0", "validation_errors": [],
                      "assessment": {"confidence": "high", "recommendation": "✅", "known_issues": []}}
    raw = {"target_version": "2.0", "sources": {"latest_release": {"tag": "v2.0"}}}
    result = render.render_assessment_page(assessment_raw, raw, output_path=str(out))
    assert result == ""
    assert out.read_text() == "GOOD PAGE"                          # last good page untouched


def test_render_assessment_page_happy_path_emits_all_surfaces(tmp_path, monkeypatch):
    """D15: only the 3 fail-closed branches were tested. A VALID assessment must render
    index.html AND every documented sibling machine surface, pass smoke, and archive the
    prior page — a regression that drops or mis-paths a sibling (especially latest.json, the
    public API the README's update-gate curls) would otherwise ship undetected."""
    monkeypatch.setattr(config, "WEB_DIR", tmp_path)                   # tmp render file + siblings land here
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    monkeypatch.setattr(config, "TIMELINE_FILE", tmp_path / "timeline.json")
    out = tmp_path / "index.html"
    out.write_text(_page("2026.6.10"))                                # a prior, version-tagged page to archive
    assessment_raw = {
        "version": "2026.6.11", "validation_errors": [],
        "assessed_at": "2026-06-07T00:00:00+00:00",
        "assessment": {"confidence": "high", "recommendation": "✅",
                       "headline": "No blocking issues", "thesis": "Clean release.",
                       "known_issues": [], "evidence": {}, "changes": {}},
    }
    raw = {"target_version": "2026.6.11", "sources": {"latest_release": {"tag": "v2026.6.11"}}}

    result = render.render_assessment_page(assessment_raw, raw, output_path=str(out))

    assert result != ""                                               # published, not fail-closed
    for name in ("index.html", "latest.json", "feed.xml", "badge.svg",
                 "llms.txt", "llms-full.txt", "robots.txt", "sitemap.xml"):
        assert (tmp_path / name).exists(), f"missing sibling artifact: {name}"
    import json
    lj = json.loads((tmp_path / "latest.json").read_text())           # latest.json is valid JSON…
    assert lj["recommendation"] == "✅"                                # …carrying the published verdict…
    assert lj["version"] == "2026.6.11"                               # …for the assessed version
    assert (tmp_path / "archive" / "2026.6.10.html").exists()         # the prior page was archived by its version


def test_render_publishes_even_if_archive_backup_fails(tmp_path, monkeypatch):
    """D11: archiving the OUTGOING page is a non-critical snapshot. If it raises (e.g. a
    root-owned archive file → PermissionError) the primary publish must still proceed — a
    backup hiccup must never freeze the live page on the last verdict."""
    monkeypatch.setattr(config, "WEB_DIR", tmp_path)
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    monkeypatch.setattr(config, "TIMELINE_FILE", tmp_path / "timeline.json")

    def boom(*a, **k):
        raise PermissionError("archive/<v>.html is root-owned")
    monkeypatch.setattr(render, "_backup_existing", boom)

    out = tmp_path / "index.html"
    out.write_text("PREVIOUS PAGE")
    assessment_raw = {"version": "2026.6.11", "validation_errors": [],
                      "assessed_at": "2026-06-07T00:00:00+00:00",
                      "assessment": {"confidence": "high", "recommendation": "✅",
                                     "headline": "ok", "thesis": "Clean release.",
                                     "known_issues": [], "evidence": {}, "changes": {}}}
    raw = {"target_version": "2026.6.11", "sources": {"latest_release": {"tag": "v2026.6.11"}}}
    result = render.render_assessment_page(assessment_raw, raw, output_path=str(out))
    assert result != ""                                # published despite the backup failure
    assert (tmp_path / "latest.json").exists()


# ── verdict-label consistency across surfaces ───────────────────────────────

def test_verdict_text_and_label_name_the_same_verdict():
    """L3: the badge/feed verdict text and the SSR/llms/page label must name the SAME verdict
    (modulo case) — they once diverged ('update with care' vs 'Update with precautions')."""
    for rec in ("✅", "⚠️", "⏸️"):
        assert render._VERDICT_TEXT[rec][0].lower() == render._VERDICT_LABEL[rec].lower()


# ── _deep_sanitize_markdown ─────────────────────────────────────────────────

def test_deep_sanitize_unescapes_markdown():
    assert render._deep_sanitize_markdown("a\\_b\\*c") == "a_b*c"


def test_deep_sanitize_recurses():
    out = render._deep_sanitize_markdown({"k": ["a\\_b", {"n": "x\\*y"}]})
    assert out == {"k": ["a_b", {"n": "x*y"}]}


# ── smoke_test_html ─────────────────────────────────────────────────────────

def _good_html(version="2026.6.1"):
    pad = "content " * 200  # push well over 1KB
    return (
        "<!DOCTYPE html><html><head><title>t</title></head>"
        f"<body><div>VERSION {version} {pad}</div></body></html>"
    )


def test_smoke_passes_on_valid_html(tmp_path):
    p = tmp_path / "index.html"
    p.write_text(_good_html())
    result = render.smoke_test_html(str(p), expected_version="2026.6.1")
    assert result["pass"] is True


def test_smoke_fails_on_missing_version(tmp_path):
    p = tmp_path / "index.html"
    p.write_text(_good_html(version="1.0.0"))
    result = render.smoke_test_html(str(p), expected_version="9.9.9")
    assert result["pass"] is False
    assert any(c["name"] == "version_present" and not c["passed"] for c in result["checks"])


def test_smoke_fails_on_tiny_file(tmp_path):
    p = tmp_path / "index.html"
    p.write_text("<html></html>")
    result = render.smoke_test_html(str(p))
    assert result["pass"] is False


def test_smoke_fails_on_unbalanced_tags(tmp_path):
    p = tmp_path / "index.html"
    p.write_text("<html><head></head><body><div>" + ("x " * 400) + "</body></html>")
    result = render.smoke_test_html(str(p))
    assert result["pass"] is False
    assert any(c["name"] == "tag_balance" and not c["passed"] for c in result["checks"])


def test_smoke_missing_file(tmp_path):
    result = render.smoke_test_html(str(tmp_path / "nope.html"))
    assert result["pass"] is False


# ── _inject_data ────────────────────────────────────────────────────────────

def _parse_injected_json(html):
    import re, json
    m = re.search(r'<script id="assessment-data" type="application/json">(.*?)</script>',
                  html, re.DOTALL)
    body = m.group(1).replace("<\\/", "</")  # undo the </ escaping, like a browser
    return json.loads(body)


def test_inject_json_script_contract():
    tpl = '<html><body><script id="assessment-data" type="application/json">\n{}\n</script></body></html>'
    out = render._inject_data(tpl, {"version": "2026.6.1", "recommendation": "✅"})
    data = _parse_injected_json(out)
    assert data["version"] == "2026.6.1"
    assert data["recommendation"] == "✅"


def test_inject_escapes_script_close_in_data():
    tpl = '<script id="assessment-data" type="application/json">{}</script>'
    out = render._inject_data(tpl, {"thesis": "evil </script><script>alert(1)</script>"})
    # The raw injected text must not contain an unescaped </script> from the data
    body = out.split('application/json">', 1)[1].rsplit("</script>", 1)[0]
    assert "</script>" not in body
    # ...but it round-trips back to the original string
    assert _parse_injected_json(out)["thesis"] == "evil </script><script>alert(1)</script>"


def test_inject_escapes_all_lt_blocks_comment_script_breakout():
    # D02: escaping only "</" let a hostile issue title like "<!--<script" enter the
    # HTML script-data-double-escaped state (no "</" needed) and swallow the document,
    # so the page never hydrated. Every "<" must be escaped to <.
    payload = "<!--<script foo crashes on v2026.6.11"
    tpl = ('<html><body>'
           '<script id="assessment-data" type="application/json">{}</script>'
           '<script>run()</script></body></html>')
    out = render._inject_data(tpl, {"thesis": payload})
    body = out.split('application/json">', 1)[1].split("</script>", 1)[0]
    assert "<" not in body                                  # no markup can start inside the data zone
    assert _parse_injected_json(out)["thesis"] == payload   # round-trips through JSON.parse / json.loads


def test_inject_no_marker_returns_unchanged():
    tpl = "<html><body>no data slot here</body></html>"
    assert render._inject_data(tpl, {"version": "1.0"}) == tpl


# ── archive / per-version snapshots ─────────────────────────────────────────

def _page(version, extra=None):
    """A realistic rendered page: data injected via the production contract, so
    `</script>` inside string values is escaped just like the real renderer does."""
    data = {"version": version, "thesis": "danger </script><script>x</script>"}
    if extra:
        data.update(extra)
    tpl = '<html><body><script id="assessment-data" type="application/json">{}</script></body></html>'
    return render._inject_data(tpl, data)


def test_page_version_reads_injected_version(tmp_path):
    p = tmp_path / "index.html"
    p.write_text(_page("2026.6.6"))  # version survives even past an escaped </script>
    assert render._page_version(str(p)) == "2026.6.6"


def test_page_version_none_without_data_block(tmp_path):
    p = tmp_path / "index.html"
    p.write_text("<html><body>legacy, no injected data</body></html>")
    assert render._page_version(str(p)) is None


def test_page_version_rejects_path_traversal(tmp_path):
    p = tmp_path / "index.html"
    p.write_text(_page("../../etc/passwd"))  # contains "/" → not a safe filename
    assert render._page_version(str(p)) is None


def test_backup_archives_by_version(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "ARCHIVE_KEEP", 30)
    out = tmp_path / "index.html"
    out.write_text(_page("2026.6.6"))

    assert render._backup_existing(str(out)) == "2026.6.6"
    snap = tmp_path / "archive" / "2026.6.6.html"
    assert snap.exists()
    assert snap.stat().st_mode & 0o004  # world-readable for the static file server
    assert render._archived_versions() == ["2026.6.6"]
    assert not (tmp_path / "index.html.prev").exists()  # no stale .prev when archived


def test_backup_falls_back_to_prev_when_version_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    out = tmp_path / "index.html"
    out.write_text("<html><body>legacy page, no version</body></html>")

    assert render._backup_existing(str(out)) is None
    assert (tmp_path / "index.html.prev").exists()
    assert not (tmp_path / "archive").exists()


def test_backup_no_existing_page_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    assert render._backup_existing(str(tmp_path / "missing.html")) is None


def test_prune_keeps_newest_by_mtime(tmp_path, monkeypatch):
    arch = tmp_path / "archive"
    arch.mkdir()
    monkeypatch.setattr(config, "ARCHIVE_DIR", arch)
    monkeypatch.setattr(config, "ARCHIVE_KEEP", 3)
    for i in range(5):
        f = arch / f"v{i}.html"
        f.write_text("x")
        os.utime(f, (1000 + i, 1000 + i))  # v4 newest, v0 oldest

    render._prune_archive()
    assert sorted(p.name for p in arch.glob("*.html")) == ["v2.html", "v3.html", "v4.html"]


def test_archived_versions_empty_when_dir_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "does-not-exist")
    assert render._archived_versions() == []


# ── latest.json (runtime-fetch payload) ─────────────────────────────────────

def test_write_latest_json_sibling_of_page(tmp_path):
    import json
    out = tmp_path / "index.html"
    data = {"version": "2026.6.6", "recommendation": "⏸️", "thesis": "x </script> y"}
    render._write_latest_json(data, str(out))
    sibling = tmp_path / "latest.json"
    assert sibling.exists()
    # Round-trips exactly (no </ escaping — it's a real .json file, not inlined HTML).
    assert json.loads(sibling.read_text()) == data
    assert sibling.stat().st_mode & 0o004  # world-readable for the static file server


def test_make_world_readable_widens_to_644(tmp_path):
    p = tmp_path / "x.html"
    p.write_text("hi")
    os.chmod(p, 0o600)
    render._make_world_readable(str(p))
    assert os.stat(p).st_mode & 0o044 == 0o044  # group + world read


def test_build_data_injects_archived_versions(tmp_path, monkeypatch):
    arch = tmp_path / "archive"
    arch.mkdir()
    (arch / "2026.6.1.html").write_text("x")
    (arch / "2026.5.28.html").write_text("x")
    monkeypatch.setattr(config, "ARCHIVE_DIR", arch)
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")

    data = render._build_assessment_data({"assessment": {}, "version": "2026.6.6"}, {"sources": {}})
    assert sorted(data["archived_versions"]) == ["2026.5.28", "2026.6.1"]


def test_app_version_surfaced_and_in_sync():
    import openclaw_status
    # Single source of truth: the two constants must never drift.
    assert config.APP_VERSION == openclaw_status.__version__
    # Surfaced additively in latest.json (no schema_version bump needed).
    data = render._build_assessment_data({"assessment": {}, "version": "2026.6.6"}, {"sources": {}})
    assert data["app_version"] == config.APP_VERSION


def test_issue_count_shows_plus_when_ledger_cap_saturates(monkeypatch):
    # At the per-version ledger cap the count pins there while the composition keeps
    # churning, so every count surface must read "N+" — and plain "N" below the cap.
    monkeypatch.setattr(config, "LEDGER_MAX_ISSUES_PER_VERSION", 3)
    issues = [{"number": n, "title": f"issue {n}", "severity": "low"} for n in (1, 2, 3)]

    capped = render._build_assessment_data(
        {"assessment": {"known_issues": issues}, "version": "2.0"}, {"sources": {}})
    assert capped["issues_capped"] is True
    assert capped["issues_cap"] == 3   # cap VALUE fed to the client (chart saturation mark)
    assert render._issue_count_label(capped) == "3+"
    assert "## Known issues (3+)" in render._llms_full_md(capped)
    assert "Known issues (3+)" in render._seo_body(capped)

    below = render._build_assessment_data(
        {"assessment": {"known_issues": issues[:2]}, "version": "2.0"}, {"sources": {}})
    assert below["issues_capped"] is False
    assert below["issues_cap"] == 3    # value is always present; the boolean carries state
    assert render._issue_count_label(below) == "2"
    assert "## Known issues (2)" in render._llms_full_md(below)


def test_norm_platforms_keeps_known_tokens_and_drops_junk():
    assert render._norm_platforms(["Linux", "WIN", "osx", "discord", "haxxor"]) == \
        ["linux", "windows", "macos", "discord"]
    assert render._norm_platforms(["all", "all"]) == ["all"]       # dedup
    assert render._norm_platforms("linux") == []                   # not a list
    assert render._norm_platforms(None) == []
    # mobile tokens + device-name aliases
    assert render._norm_platforms(["iOS", "iPhone", "Android"]) == ["ios", "android"]
    # web + channel surfaces: first-class whatsapp; long-tail names alias to the bucket
    assert render._norm_platforms(["Web-UI", "WhatsApp", "Matrix", "MSTeams"]) == \
        ["web", "whatsapp", "other-channel"]
    assert render._norm_platforms(["whatsapp-web", "other-channel"]) == ["whatsapp", "other-channel"]


def test_derive_platforms_from_text():
    # specific surface by keyword (title/body/labels)
    assert render._derive_platforms({"title": "Docker self-hosted deploy fails"}) == ["linux"]
    assert render._derive_platforms({"title": "x", "body": "crashes on Windows only"}) == ["windows"]
    assert render._derive_platforms({"title": "Discord bot offline"}) == ["discord"]
    assert render._derive_platforms({"title": "x", "labels": [{"name": "platform:macos"}]}) == ["macos"]
    # mobile app surfaces (real repo shapes: title keyword or `app: ios` label)
    assert render._derive_platforms({"title": "contacts.add crashes the iOS app"}) == ["ios"]
    assert render._derive_platforms({"title": "x", "labels": [{"name": "app: android"}]}) == ["android"]
    assert render._derive_platforms({"title": "node offline when run under Termux"}) == ["android"]
    # serious core regression naming no surface -> "all"
    assert render._derive_platforms({"title": "memory index reindex race"},
                                    severity="critical", category="regression") == ["all"]
    # a channel-specific crash is NOT "all" — it now lands in the long-tail bucket
    assert render._derive_platforms({"title": "msteams channel crash-loop"},
                                    severity="critical", category="regression") == ["other-channel"]
    # benign, unattributed -> nothing
    assert render._derive_platforms({"title": "typo in docs"}, severity="low") == []


def test_derive_platforms_channel_long_tail():
    # distinctive channel keywords in free text land in the generic bucket;
    # WhatsApp is first-class (68 open titled issues at ground-truth time)
    assert render._derive_platforms({"title": "MSTeams adapter drops attachments"}) == ["other-channel"]
    assert render._derive_platforms({"title": "WhatsApp (Baileys) session logout loop"}) == ["whatsapp"]
    assert render._derive_platforms({"title": "Web UI settings pane renders blank"}) == ["web"]
    # common-word channel names are LABEL-only — prose never fires them...
    assert render._derive_platforms({"title": "SIGTERM signal handler race"}) == []
    assert render._derive_platforms({"title": "permission matrix rework"}) == []
    # ...but the authoritative `channel: X` label does
    assert render._derive_platforms(
        {"title": "messages stuck", "labels": [{"name": "channel: matrix"}]}) == ["other-channel"]
    assert render._derive_platforms(
        {"title": "x", "labels": [{"name": "channel: signal"}]}) == ["other-channel"]
    # first-class channel labels keep their own token (never bucketed)
    assert render._derive_platforms(
        {"title": "x", "labels": [{"name": "channel: telegram"}]}) == ["telegram"]
    assert render._derive_platforms(
        {"title": "x", "labels": [{"name": "channel: whatsapp-web"}]}) == ["whatsapp"]


def test_derive_platforms_channel_signal_no_false_fire_on_prose():
    # N2: _CHANNEL_SIGNAL was unanchored and matched common words INSIDE ordinary prose
    # ("AbortSignal", "permission matrix", "message channel"), wrongly suppressing the
    # cross-cutting ["all"] fallback for a genuine core regression — a per-setup false-spare.
    # With severity/category set the fallback gate IS reached, so these must resolve to ["all"].
    for title in ("Gateway auth hangs on AbortSignal timeout",
                  "permission matrix rework breaks auth for every session",
                  "core worker drops the message channel for all users"):
        assert render._derive_platforms({"title": title}, severity="critical",
                                        category="regression") == ["all"], title
    # A DISTINCTIVE channel name in free text still suppresses "all" (it IS channel-specific,
    # here via the other-channel platform signal)...
    assert render._derive_platforms({"title": "msteams adapter core crash-loop"},
                                    severity="critical", category="regression") == ["other-channel"]
    # ...and a `channel:` label still buckets, never "all".
    assert render._derive_platforms(
        {"title": "session drops", "labels": [{"name": "channel: signal"}]},
        severity="critical", category="regression") == ["other-channel"]


def test_derive_platforms_no_substring_false_positives():
    # regression (issue #92843): a macOS report whose body mentions
    # `tools.exec.security` must NOT be tagged Windows — `\.exe` is a file
    # extension, not the `.exe` buried inside `.exec`.
    macos_exec = {"title": '`security: "allowlist"` exec agents lose network access',
                  "body": 'macOS host, single-gateway. Some agents tools.exec.security: '
                          '"allowlist", others run unrestricted (full).'}
    assert render._derive_platforms(macos_exec) == ["macos"]
    # a genuine Windows .exe is still caught
    assert render._derive_platforms({"title": "x", "body": "openclaw.exe crashes on launch"}) \
        == ["windows"]
    # tokens only fire as whole words, never as substrings of a larger one
    assert render._derive_platforms({"title": "x", "body": "the winner takes the macports route"}) == []
    assert render._derive_platforms({"title": "grapple with the syntax"}) == []
    # `ios`/`android` never fire buried inside a longer word (bios, NixOS, androidx)
    assert render._derive_platforms({"title": "x", "body": "check the BIOS settings on NixOS"}) == []
    assert render._derive_platforms({"title": "x", "body": "migrate off the androidx shim"}) == []


def test_derive_platform_impact_from_tags():
    issues = [
        {"platforms": ["linux"], "severity": "critical"},   # linux ← critical
        {"platforms": ["all"], "severity": "high"},          # everyone ← high floor
        {"platforms": ["discord"], "severity": "medium"},    # discord-specific medium
    ]
    pi = render._derive_platform_impact(issues)
    assert pi["linux"] == "high"          # critical → "high" bucket
    assert pi["discord"] == "high"        # max(medium-specific, high-from-all) → high
    assert pi["windows"] == "high"        # inherits the cross-cutting "all" high
    assert pi["ios"] == "high"            # mobile surfaces inherit "all" too
    # a mobile-only tag surfaces on its own row
    assert render._derive_platform_impact(
        [{"platforms": ["android"], "severity": "medium"}]) == {"android": "medium"}
    # web / whatsapp / the long-tail bucket each get their own row
    assert render._derive_platform_impact(
        [{"platforms": ["other-channel"], "severity": "high"},
         {"platforms": ["whatsapp"], "severity": "medium"}]) == \
        {"whatsapp": "medium", "other-channel": "high"}
    # worst-severity bucketing without an "all" floor
    pi2 = render._derive_platform_impact([{"platforms": ["slack"], "severity": "low"}])
    assert pi2 == {"slack": "low"}        # only slack hit, low; others absent
    # no platform tags anywhere -> {} so the caller falls back to the analyst's value
    assert render._derive_platform_impact([{"severity": "critical"}]) == {}
    assert render._derive_platform_impact([]) == {}


def test_build_derives_platforms_when_analyst_absent():
    raw = {"sources": {"github_issues": [
        {"number": 7, "title": "Docker build broken", "severity": "high", "category": "regression"}]}}
    assessment = {"assessment": {"known_issues": [
        {"number": 7, "title": "Docker build broken", "severity": "high", "category": "regression"}]},
        "version": "2.0"}
    ki = render._build_assessment_data(assessment, raw)["known_issues"][0]
    assert ki["platforms"] == ["linux"]   # derived, no analyst tag present


def test_derive_components_from_labels_and_keywords():
    # authoritative repo label wins
    assert "sessions" in render._derive_components({"title": "x", "labels": ["impact:session-state"]})
    assert "auth" in render._derive_components({"title": "x", "labels": ["impact:auth-provider"]})
    assert "channels" in render._derive_components({"title": "x", "labels": ["impact:message-loss"]})
    # keyword detection
    assert render._derive_components({"title": "Gateway worker memory leak"})[:2] == ["memory", "gateway"] or \
        set(render._derive_components({"title": "Gateway worker memory leak"})) == {"memory", "gateway"}
    assert "models" in render._derive_components({"title": "DeepSeek prompt cache broken"})
    assert "tasks" in render._derive_components({"title": "Isolated cron fails"})
    # capped at 2, ordered by priority
    many = render._derive_components({"title": "auth keyed-store plugin self-hosted deploy channel"})
    assert len(many) == 2 and many[0] == "auth"
    # nothing recognizable
    assert render._derive_components({"title": "typo in readme"}) == []


def test_norm_components_drops_junk():
    assert render._norm_components(["Gateway", "models", "nope"]) == ["gateway", "models"]
    assert render._norm_components("gateway") == []


def test_build_attaches_components():
    raw = {"sources": {"github_issues": [
        {"number": 9, "title": "Gateway restart loses session", "labels": ["impact:session-state"]}]}}
    a = {"assessment": {"known_issues": [{"number": 9, "title": "Gateway restart loses session"}]}, "version": "2.0"}
    ki = render._build_assessment_data(a, raw)["known_issues"][0]
    assert "sessions" in ki["components"] and "gateway" in ki["components"]


def test_build_passes_issue_platforms_through():
    raw = {"sources": {"github_issues": [{"number": 7}]}}
    assessment = {"assessment": {"known_issues": [
        {"number": 7, "title": "boom", "severity": "high", "platforms": ["Linux", "all", "nope"]}
    ]}, "version": "2.0"}
    ki = render._build_assessment_data(assessment, raw)["known_issues"][0]
    assert ki["platforms"] == ["linux", "all"]


def test_build_tags_untagged_blocker_as_all():
    """A high-severity issue that resolves to no platform AND no component must NOT
    silently vanish from the per-setup read — it gets tagged 'all' so it surfaces in the
    cross-cutting row and blocks a false 'you're spared'. tag_source records it was untagged."""
    raw = {"sources": {"github_issues": [
        {"number": 50, "title": "App freezes randomly after upgrade", "severity": "high"}]}}
    a = {"assessment": {"known_issues": [
        {"number": 50, "title": "App freezes randomly after upgrade",
         "severity": "high", "category": "post_release"}]}, "version": "2.0"}
    ki = render._build_assessment_data(a, raw)["known_issues"][0]
    assert ki["platforms"] == ["all"]
    assert ki["tag_source"] == "untagged"


def test_build_tags_component_only_platform_empty_blocker_as_all():
    """D03: a serious blocker that derives a COMPONENT but NO platform (e.g. impact:security
    → auth, whose title names no OS) must still reach 'all'. The guard previously required
    `not comps` too, so such an issue shipped platforms=[] and false-spared a platform-only
    picker. A component is a subsystem, not a platform — so it is cross-cutting ACROSS
    platforms, and keeps its component tag so it pins on both axes."""
    raw = {"sources": {"github_issues": [
        {"number": 60, "title": "Sensitive data exposed in error response", "severity": "critical",
         "labels": [{"name": "impact:security"}], "affects_version": True}]}}
    a = {"assessment": {"known_issues": [
        {"number": 60, "title": "Sensitive data exposed in error response",
         "severity": "critical", "category": "post_release"}]}, "version": "2.0"}
    ki = render._build_assessment_data(a, raw)["known_issues"][0]
    assert ki["platforms"] == ["all"]          # no platform derived → cross-cutting
    assert "auth" in ki["components"]           # component still recorded (pins that axis too)


def test_build_does_not_force_all_on_nonblocking_untagged():
    """The guard only fires for blockers — a low-severity untagged issue stays untagged
    (forcing 'all' on everything would saturate every platform meter with noise)."""
    raw = {"sources": {"github_issues": [
        {"number": 51, "title": "Minor visual glitch sometimes", "severity": "low"}]}}
    a = {"assessment": {"known_issues": [
        {"number": 51, "title": "Minor visual glitch sometimes",
         "severity": "low", "category": "active"}]}, "version": "2.0"}
    ki = render._build_assessment_data(a, raw)["known_issues"][0]
    assert ki["platforms"] == []
    assert ki["tag_source"] == "untagged"


def test_build_tag_source_analyst_vs_derived():
    raw = {"sources": {"github_issues": [
        {"number": 7, "title": "Docker build broken", "severity": "high", "category": "regression"},
        {"number": 8, "title": "Discord delivery flaky", "severity": "high"}]}}
    a = {"assessment": {"known_issues": [
        {"number": 7, "title": "Docker build broken", "severity": "high", "category": "regression"},
        {"number": 8, "title": "Discord delivery flaky", "severity": "high",
         "platforms": ["discord"]}]}, "version": "2.0"}
    ki = {i["number"]: i for i in render._build_assessment_data(a, raw)["known_issues"]}
    assert ki[7]["tag_source"] == "derived"    # no analyst tag → derived from text
    assert ki[8]["tag_source"] == "analyst"    # analyst supplied platforms


def test_build_surfaces_raw_labels_and_created_at():
    raw = {"sources": {"github_issues": [
        {"number": 9, "title": "boom", "labels": ["bug", "P1", "impact:message-loss"],
         "created_at": "2026-06-01T12:00:00Z"}]}}
    a = {"assessment": {"known_issues": [{"number": 9, "title": "boom"}]}, "version": "2.0"}
    ki = render._build_assessment_data(a, raw)["known_issues"][0]
    assert ki["labels"] == ["bug", "P1", "impact:message-loss"]
    assert ki["created_at"] == "2026-06-01T12:00:00Z"


def test_build_surfaces_review_outcome():
    """The dual-model review outcome is surfaced so the verdict isn't taken on faith."""
    assessment_raw = {
        "assessment": {"recommendation": "⏸️", "known_issues": []},
        "version": "2.0",
        "validator_model": "qwen",
        "validator_agrees": False,
        "refined": True,
        "primary_recommendation": "⚠️",
        "validator_critique": "Missed a critical regression in #123.",
    }
    rv = render._build_assessment_data(assessment_raw, {"sources": {}})["review"]
    assert rv["validated"] is True
    assert rv["refined"] is True
    assert rv["primary_recommendation"] == "⚠️" and rv["agreed"] is False
    assert "critical regression" in rv["critique"]


def test_build_review_single_call_not_validated():
    assessment_raw = {"assessment": {"recommendation": "✅", "known_issues": []},
                      "version": "2.0", "validator_model": None}
    rv = render._build_assessment_data(assessment_raw, {"sources": {}})["review"]
    assert rv["validated"] is False


def test_build_review_unreviewed_validator_not_marked_validated():
    """H1 regression: when the validator call FAILED (validator_unreviewed), the page must
    NOT claim a passed dual-model review ("2nd model agreed") — no second model actually ran.
    `validated` must be False even though a validator_model is configured, and `unreviewed`
    True so the template can show the explicit 'single-model' state."""
    assessment_raw = {
        "assessment": {"recommendation": "⏸️", "known_issues": []},
        "version": "2.0",
        "validator_model": "qwen",          # configured…
        "validator_agrees": True,           # …and "agrees" defaults True on a failed call
        "validator_unreviewed": True,       # …but the call never produced a real review
    }
    rv = render._build_assessment_data(assessment_raw, {"sources": {}})["review"]
    assert rv["validated"] is False         # the chip's gate — no false "2nd model agreed"
    assert rv["unreviewed"] is True
    assert rv["validator_fallback"] is False


def test_build_review_carries_the_validator_fallback_flag():
    """A review done by a fallback validator seat is still a real second-model review
    (`validated`), and latest.json says which kind it was — the only off-box tell."""
    assessment_raw = {
        "assessment": {"recommendation": "⏸️", "known_issues": []},
        "version": "2.0", "validator_model": "qwen/x", "validator_agrees": True,
        "validator_unreviewed": False, "validator_fallback": True,
    }
    rv = render._build_assessment_data(assessment_raw, {"sources": {}})["review"]
    assert rv["validated"] is True and rv["unreviewed"] is False
    assert rv["validator_fallback"] is True
    # records written before the field existed
    del assessment_raw["validator_fallback"]
    rv = render._build_assessment_data(assessment_raw, {"sources": {}})["review"]
    assert rv["validator_fallback"] is False


def test_build_detects_workaround_signal():
    raw = {"sources": {"github_issues": [
        {"number": 1, "title": "crash on start", "body": "No fix yet, but as a workaround you can downgrade."},
        {"number": 2, "title": "slow boot", "body": "just slow, nothing notable here"},
    ]}}
    a = {"assessment": {"known_issues": [
        {"number": 1, "title": "crash on start"}, {"number": 2, "title": "slow boot"}]}, "version": "2.0"}
    ki = {i["number"]: i for i in render._build_assessment_data(a, raw)["known_issues"]}
    assert ki[1]["has_workaround"] is True
    assert ki[2]["has_workaround"] is False


def test_build_exposes_schema_version_and_release_urls():
    raw = {"sources": {
        "latest_release": {"tag": "v2.0", "url": "https://gh/r/v2.0", "published_at": "2026-06-12T00:00:00Z"},
        "latest_prerelease": {"tag": "v2.1-beta", "url": "https://gh/r/v2.1-beta", "published_at": "2026-06-14T00:00:00Z"},
    }}
    data = render._build_assessment_data({"assessment": {}, "version": "2.0"}, raw)
    assert data["schema_version"] == render.SCHEMA_VERSION
    assert data["latest_release"]["url"] == "https://gh/r/v2.0"
    assert data["latest_release"]["version"] == "2.0"   # populated, not null
    assert data["latest_prerelease"]["url"] == "https://gh/r/v2.1-beta"


def test_build_normalizes_retired_wait_verdict():
    # A retired 🔄 (old data / stray model output) renders as ⏸️ so the page only
    # ever shows the 3 supported verdicts (no orphaned glyph / broken risk bar).
    assert render._norm_rec("🔄") == "⏸️"
    assert render._norm_rec("⚠️") == "⚠️"
    data = render._build_assessment_data(
        {"assessment": {"recommendation": "🔄"}, "version": "2.0"}, {"sources": {}})
    assert data["recommendation"] == "⏸️"


# ── release freshness (just-dropped → preliminary verdict) ───────────────────

def test_within_fresh_window_basic():
    lr = {"tag": "v2026.6.8", "published_at": "2026-06-16"}
    assert render._within_fresh_window("2026.6.8", "2026-06-16T10:00:00+00:00", lr) is True
    # outside the publish-date window
    assert render._within_fresh_window("2026.6.8", "2026-06-20", lr) is False
    # not the latest release
    assert render._within_fresh_window("2026.6.6", "2026-06-16", lr) is False
    # unknown publish date
    assert render._within_fresh_window("2026.6.8", "2026-06-16",
                                       {"tag": "v2026.6.8", "published_at": ""}) is False


def test_release_freshness_fresh_within_window():
    ki = [{"affects_version": True}, {"affects_version": False}, {"affects_version": False}]
    f = render._release_freshness(
        "2026.6.8", "2026-06-16T10:00:00+00:00",
        {"tag": "v2026.6.8", "published_at": "2026-06-16"}, ki)
    assert f["fresh"] is True
    assert f["days_since_release"] == 0
    assert f["version_specific_issues"] == 1
    assert f["carried_over_issues"] == 2


def test_release_freshness_expires_after_window():
    # FRESH_RELEASE_DAYS days after publish is still fresh; one day past is not.
    edge = render._release_freshness(
        "2026.6.8", "2026-06-18", {"tag": "v2026.6.8", "published_at": "2026-06-16"}, [])
    past = render._release_freshness(
        "2026.6.8", "2026-06-19", {"tag": "v2026.6.8", "published_at": "2026-06-16"}, [])
    assert config.FRESH_RELEASE_DAYS == 2
    assert edge["fresh"] is True and edge["days_since_release"] == 2
    assert past["fresh"] is False and past["days_since_release"] == 3


def test_release_freshness_requires_matching_version_and_known_date():
    # The assessed page must be about the latest release, with a parseable publish date.
    mismatch = render._release_freshness(
        "2026.6.6", "2026-06-16", {"tag": "v2026.6.8", "published_at": "2026-06-16"}, [])
    no_date = render._release_freshness(
        "2026.6.8", "2026-06-16", {"tag": "v2026.6.8", "published_at": ""}, [])
    assert mismatch["fresh"] is False
    assert no_date["fresh"] is False and no_date["days_since_release"] is None


def test_release_freshness_clamps_future_publish_to_zero():
    # A publish date "after" the assessment clock shouldn't go negative — treat as same-day.
    f = render._release_freshness(
        "2026.6.8", "2026-06-16", {"tag": "v2026.6.8", "published_at": "2026-06-17"}, [])
    assert f["fresh"] is True and f["days_since_release"] == 0


def test_release_freshness_retires_after_max_runs():
    # Even inside the publish-date window, the banner retires once the version has been
    # assessed MORE than FRESH_RELEASE_MAX_RUNS times (the 4th run ≈ 24h at 6h cadence) —
    # by then enough version-specific bugs are filed that "early read" is stale.
    lr = {"tag": "v2026.6.8", "published_at": "2026-06-16"}
    assert config.FRESH_RELEASE_MAX_RUNS == 3
    third = render._release_freshness("2026.6.8", "2026-06-16", lr, [], run_count=3)
    fourth = render._release_freshness("2026.6.8", "2026-06-16", lr, [], run_count=4)
    assert third["fresh"] is True and third["runs_assessed"] == 3
    assert fourth["fresh"] is False and fourth["runs_assessed"] == 4
    # run_count=0 means "unknown" (e.g. no timeline yet) and must NOT retire the banner.
    assert render._release_freshness("2026.6.8", "2026-06-16", lr, [], run_count=0)["fresh"] is True


def test_build_exposes_freshness():
    raw = {"sources": {"latest_release": {
        "tag": "v9.9", "url": "https://gh/r/v9.9", "published_at": "2026-06-16T00:00:00Z"}}}
    data = render._build_assessment_data(
        {"assessment": {}, "version": "9.9", "assessed_at": "2026-06-16T12:00:00+00:00"}, raw)
    assert data["freshness"]["fresh"] is True


def test_seo_body_includes_fresh_note_only_when_fresh():
    base = {"version": "2026.6.8", "recommendation": "⚠️", "known_issues": []}
    fresh = render._seo_body({**base, "freshness": {
        "fresh": True, "days_since_release": 0, "version_specific_issues": 0}})
    stale = render._seo_body({**base, "freshness": {"fresh": False}})
    assert "Fresh release." in fresh and "Back up before you update" in fresh
    assert "Fresh release." not in stale


def test_fresh_note_direction_matches_verdict():
    # The fresh "early read" caveat must cohere with the verdict's direction. On a skip,
    # "the verdict firms up" wrongly implies it might flip to a green light — the evidence is
    # early but already negative, so the case for waiting only firms as reports accumulate.
    fr = {"fresh": True, "days_since_release": 0, "version_specific_issues": 25}
    skip = render._seo_body({"version": "2026.6.10", "recommendation": "⏸️",
                             "known_issues": [], "freshness": fr})
    soft = render._seo_body({"version": "2026.6.10", "recommendation": "⚠️",
                             "known_issues": [], "freshness": fr})
    # Skip: the list grows / waiting firms — NOT "the verdict firms up" (which reads as a flip).
    assert "the case for waiting only gets firmer" in skip
    assert "grows rather than shrinks" in skip
    # Non-skip: stays provisional (could degrade as reports arrive).
    assert "treat this as provisional" in soft
    assert "grows rather than shrinks" not in soft


# ── shareable artifacts + changelog ──────────────────────────────────────────

def test_extract_highlights_pulls_bullets():
    body = "intro\n### Highlights\n- First thing (#1)\n- Second thing\n### Fixes\n- not this\n"
    hl = render._extract_highlights(body)
    assert hl[0].startswith("First thing")
    assert "Second thing" in hl
    assert all("not this" not in h for h in hl)


def test_extract_highlights_unwraps_md_links():
    # Highlights feed the "Catching up?" bullets, rendered as plain text — raw
    # "[#N](url)" markdown must not reach the page (the live leak this pins).
    body = ("### Highlights\n"
            "- Reply chains fixed. [#82909](https://github.com/openclaw/openclaw/pull/82909)\n")
    assert render._extract_highlights(body) == ["Reply chains fixed. #82909"]


def test_extract_highlights_truncates_on_word_boundary():
    # A long bullet must not be sliced mid-word; it gets an ellipsis instead.
    long = "word " * 80  # ~400 chars, well over the 240 cap
    body = "### Highlights\n- " + long + "\n"
    h = render._extract_highlights(body)[0]
    assert len(h) <= 241          # 240 cap + the ellipsis
    assert h.endswith("…")
    assert h.replace("…", "").endswith("word")   # cut landed on a word boundary, not "wo…"


def test_xml_escape_strips_illegal_control_chars():
    import xml.etree.ElementTree as ET
    # D31: XML 1.0 forbids C0 controls except tab/LF/CR — they cannot be entity-encoded,
    # so _xml_escape must DROP them. The five predefined entities stay escaped, and the
    # legal whitespace is preserved.
    esc = render._xml_escape("a\x00b\x01c\x0bd\x0ce\x1ff")
    assert esc == "abcdef"                                   # every illegal control byte removed
    assert render._xml_escape("tab\tnl\ncr\r") == "tab\tnl\ncr\r"   # legal whitespace kept
    assert render._xml_escape("<a & b>") == "&lt;a &amp; b&gt;"     # entities still escaped
    # The escaped output is genuinely well-formed inside an element.
    ET.fromstring(f"<x>{render._xml_escape('bad\x0bvalue<')}</x>")


def test_write_feed_wellformed_with_control_char(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET
    # A control byte in an LLM headline (the reachable untrusted path into <description>)
    # must not make feed.xml unparseable — the whole-document break D31 warns about.
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    out = tmp_path / "index.html"
    data = {"version": "2.0", "recommendation": "⏸️", "archived_versions": [],
            "version_history": [{"version": "2.0", "recommendation": "⏸️",
                                 "headline": "vertical\x0btab and null\x00 in headline",
                                 "assessed_at": "2026-06-14T00:00:00+00:00"}]}
    render._write_feed(data, str(out))
    feed = (tmp_path / "feed.xml").read_text()
    ET.fromstring(feed)                                      # raises ParseError if the control byte leaked


def test_write_feed_emits_rss(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    out = tmp_path / "index.html"
    data = {"version": "2.0", "recommendation": "⏸️", "archived_versions": [],
            "version_history": [{"version": "2.0", "recommendation": "⏸️", "headline": "skip",
                                 "assessed_at": "2026-06-14T00:00:00+00:00"}]}
    render._write_feed(data, str(out))
    feed = (tmp_path / "feed.xml").read_text()
    assert "<rss" in feed and "<item>" in feed
    assert "OpenClaw v2.0: skip this version" in feed
    assert (tmp_path / "feed.xml").stat().st_mode & 0o004   # world-readable for Caddy


def test_feed_item_id_changes_only_with_the_answer(tmp_path, monkeypatch):
    import re
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    def guid(rec, at):
        render._write_feed({"version": "2.0", "version_history": [
            {"version": "2.0", "recommendation": rec, "assessed_at": at}]}, str(tmp_path / "index.html"))
        return re.search(r"<guid[^>]*>(.*?)</guid>", (tmp_path / "feed.xml").read_text()).group(1)
    first = guid("⚠️", "2026-06-14T00:00:00+00:00")
    assert guid("⚠️", "2026-06-14T08:00:00+00:00") == first == "v2.0-update-with-care"   # same answer
    assert guid("⏸️", "2026-06-14T16:00:00+00:00") == "v2.0-skip-this-version"           # a new one


def test_feed_links_are_individually_addressable(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    out = tmp_path / "index.html"
    data = {"version": "2.0", "recommendation": "🔄", "archived_versions": ["1.9"],
            "version_history": [
                {"version": "2.0", "recommendation": "🔄", "headline": "now", "assessed_at": "2026-06-14T03:00:00+00:00"},
                {"version": "1.9", "recommendation": "⏸️", "headline": "old", "assessed_at": "2026-06-13T00:00:00+00:00"},
                {"version": "1.5", "recommendation": "✅", "headline": "older", "assessed_at": "2026-06-10T00:00:00+00:00"},
            ]}
    render._write_feed(data, str(out))
    feed = (tmp_path / "feed.xml").read_text()
    assert "https://example.test/archive/1.9.html" in feed                   # snapshotted past → archive
    assert "https://github.com/openclaw/openclaw/releases/tag/v1.5" in feed   # un-snapshotted past → GH release


def test_write_badge_emits_svg(tmp_path):
    out = tmp_path / "index.html"
    render._write_badge({"version": "2.0", "recommendation": "⏸️"}, str(out))
    svg = (tmp_path / "badge.svg").read_text()
    assert svg.startswith("<svg")
    assert "OpenClaw v2.0" in svg and "skip this version" in svg
    assert "#c4404f" in svg   # the skip tone (render._VERDICT_TEXT)


def test_write_llms_emits_agent_layer(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    out = tmp_path / "index.html"
    data = {
        "version": "2.0", "recommendation": "⏸️", "confidence": "high",
        "assessed_at": "2026-06-14T00:00:00+00:00",
        "headline": "Skip it for now.", "thesis": "Multiple regressions.",
        "evidence": {"against_updating": ["build breaks #123"]},
        "known_issues": [{"number": 123, "title": "Build fails", "severity": "high",
                          "category": "regression", "reactions": 9}],
        "changes": {"features": [{"title": "New GUI"}], "fixes": [], "breaking": []},
        "platform_impact": {"windows": "high"}, "sentiment_summary": "grumpy",
    }
    render._write_llms(data, str(out))

    txt = (tmp_path / "llms.txt").read_text()
    assert txt.startswith("# ClawStat.us")
    assert "Skip this version" in txt and "OpenClaw v2.0" in txt
    assert "https://example.test/llms-full.txt" in txt and "https://example.test/latest.json" in txt
    assert (tmp_path / "llms.txt").stat().st_mode & 0o004   # world-readable for Caddy

    full = (tmp_path / "llms-full.txt").read_text()
    assert "# ClawStat.us — OpenClaw v2.0" in full
    assert "## Why this verdict" in full and "Multiple regressions." in full
    assert "#123" in full and "Build fails" in full and "unfixed" in full   # regression w/o fix
    assert "New GUI" in full and "windows: high" in full


def test_inject_seo_fills_title_meta_jsonld_and_ssr():
    tpl = ('<html><head><title>x</title><!--SEO-HEAD--></head>'
           '<body><main><div id="app"><!--SSR--></div></main></body></html>')
    data = {"version": "2.0", "recommendation": "⏸️", "confidence": "high",
            "headline": "Skip it for now.", "thesis": "Multiple regressions.\n\nSecond para.",
            "known_issues": [{"number": 123, "title": "Boom", "severity": "high"}],
            "assessed_at": "2026-06-14T00:00:00+00:00"}
    out = render._inject_seo(tpl, data)
    assert "<title>Should you update OpenClaw v2.0? Skip this version — ClawStat.us</title>" in out
    assert 'name="description"' in out and 'property="og:title"' in out and 'name="twitter:card"' in out
    assert 'rel="canonical"' in out and 'application/ld+json' in out
    assert "<h1>Should you update OpenClaw v2.0? — Skip this version</h1>" in out
    assert "Multiple regressions." in out and "Second para." not in out  # only first thesis para
    assert "#123" in out and "Boom" in out
    assert "<!--SSR-->" not in out and "<!--SEO-HEAD-->" not in out


def test_seo_escapes_untrusted_text():
    data = {"version": "2.0", "recommendation": "⏸️",
            "headline": "<script>alert(1)</script>",
            "known_issues": [{"number": 1, "title": "<img src=x onerror=alert(1)>", "severity": "high"}]}
    body, head = render._seo_body(data), render._seo_head(data)
    assert "<script>alert" not in body and "&lt;script&gt;" in body     # headline escaped in body
    assert "<img src=x" not in body and "&lt;img" in body               # issue title escaped in body
    assert "<script>alert" not in head and "&lt;script&gt;" in head     # headline reused in head meta, escaped
    # JSON-LD can't be broken out of its <script> even with a hostile version string.
    ld = render._json_ld({"version": "x</script><script>evil", "recommendation": "⏸️"})
    assert ld.count("</script>") == 1                  # only the real closing tag
    assert "\\u003c/script" in ld                      # the hostile one was \u-escaped


def test_seo_includes_evergreen_targeting():
    data = {"version": "2026.6.6", "recommendation": "⏸️", "confidence": "medium",
            "headline": "Skip this version.", "known_issues": []}
    # Evergreen, version-agnostic Q&A in the JSON-LD (matches generic search intent).
    ld = render._json_ld(data)
    assert "Should I update OpenClaw?" in ld
    assert "How do I know if a new OpenClaw release is safe to update to?" in ld
    assert "Should you update OpenClaw v2026.6.6?" in ld   # version-specific still present
    # Evergreen copy in the crawlable server-rendered body.
    body = render._seo_body(data)
    assert "Is the latest OpenClaw update safe" in body
    assert "whether you should update OpenClaw" in body and "wait for the next one" in body


def test_archive_self_canonicalizes_past_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "ARCHIVE_KEEP", 30)
    out = tmp_path / "index.html"
    # An existing page built for v1.9 with the usual homepage canonical/og:url.
    page = ('<html><head><link rel="canonical" href="https://example.test/">'
            '<meta property="og:url" content="https://example.test/">'
            '<script id="assessment-data" type="application/json">{"version": "1.9"}</script>'
            '</head><body></body></html>')
    out.write_text(page)

    # Rendering a *newer* version (2.0) archives v1.9 → it must self-canonicalise.
    assert render._backup_existing(str(out), new_version="2.0") == "1.9"
    arch = (tmp_path / "archive" / "1.9.html").read_text()
    assert '<link rel="canonical" href="https://example.test/archive/1.9.html">' in arch
    assert '<meta property="og:url" content="https://example.test/archive/1.9.html">' in arch

    # Re-rendering the *same* version keeps canonical → "/" (snapshot == homepage).
    out.write_text(page.replace('"1.9"', '"2.0"'))
    assert render._backup_existing(str(out), new_version="2.0") == "2.0"
    arch2 = (tmp_path / "archive" / "2.0.html").read_text()
    assert '<link rel="canonical" href="https://example.test/">' in arch2


def test_archived_snapshot_reaches_the_sites_own_files(tmp_path, monkeypatch):
    # The real template, one folder down: every relative file link must climb out of archive/,
    # or the snapshot loses its fonts and its JSON / llms.txt links 404.
    import re
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    out = tmp_path / "index.html"
    out.write_text(render._inject_data(config.TEMPLATE_FILE.read_text(encoding="utf-8"),
                                       {"version": "1.9", "headline": 'see href="latest.json"'}))
    render._backup_existing(str(out), new_version="2.0")
    snap = (tmp_path / "archive" / "1.9.html").read_text(encoding="utf-8")
    assert 'href="../fonts/' in snap and "url(../fonts/" in snap and 'href="../latest.json"' in snap
    assert not re.search(r'(?:href="|url\()(?:fonts/|latest\.json|llms)', snap)
    assert _parse_injected_json(snap)["headline"] == 'see href="latest.json"'   # data untouched


def test_older_snapshots_get_their_links_repaired(tmp_path, monkeypatch):
    # Pages archived before 2026-12-22: no fonts, and dead links to the site's files and to
    # the other snapshots.
    arch = tmp_path / "archive"
    arch.mkdir()
    monkeypatch.setattr(config, "ARCHIVE_DIR", arch)
    old = arch / "1.7.html"
    old.write_text('<link href="fonts/A.woff2"><a href="latest.json">'
                   '<script>Q(n,`href`,`archive/${e}.html`);fetch(`latest.json`)</script>')
    os.utime(old, (1000, 1000))
    out = tmp_path / "index.html"
    for _ in range(2):                                              # a second pass changes nothing
        out.write_text(_page("1.9"))
        render._backup_existing(str(out), new_version="2.0")
        assert old.read_text() == (
            '<link href="../fonts/A.woff2"><a href="../latest.json">'
            # The fetch stays as it was: it would load today's verdict into the old page.
            '<script>Q(n,`href`,`../archive/${e}.html`);fetch(`latest.json`)</script>')
        assert old.stat().st_mtime == 1000                          # still pruned by its real age


def test_the_current_page_script_builds_its_own_archive_links():
    # siteRoot() adds the "../" at view time; the snapshot repair must not add a second one.
    assert "`archive/${" not in config.TEMPLATE_FILE.read_text(encoding="utf-8")


def test_timeline_from_history_maps_fields():
    h = {"version": "2.0", "assessed_at": "2026-06-14T00:00:00+00:00", "recommendation": "⏸️",
         "confidence": "high", "issues": 10, "regressions": 7, "high": 6, "cost_usd": 0.05}
    r = render._timeline_from_history(h)
    assert r["version"] == "2.0" and r["issues"] == 10 and r["regressions"] == 7
    # history only stores combined high+critical, no med/low split → approximate
    assert r["high"] == 6 and r["low"] == 4 and r["critical"] == 0 and r["medium"] == 0
    assert r["cost_usd"] == 0.05 and r["approx"] is True


def test_write_sitemap_and_robots(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    out = tmp_path / "index.html"
    render._write_sitemap({"assessed_at": "2026-06-14T00:00:00+00:00",
                           "version": "2.1", "archived_versions": ["2.1", "2.0", "1.9"]}, str(out))
    sm = (tmp_path / "sitemap.xml").read_text()
    assert "<loc>https://example.test/</loc>" in sm
    assert "archive/2.0.html" in sm and "archive/1.9.html" in sm
    assert "archive/2.1.html" not in sm        # the current version IS the homepage
    assert (tmp_path / "sitemap.xml").stat().st_mode & 0o004
    render._write_robots(str(out))
    assert "Sitemap: https://example.test/sitemap.xml" in (tmp_path / "robots.txt").read_text()


def test_build_data_extracts_stable_release_history(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    raw = {"sources": {"release_history": [
        {"tag": "v2.0", "published_at": "2026-06-10T00:00:00Z", "prerelease": False,
         "body": "### Highlights\n- New thing\n- Another\n"},
        {"tag": "v2.1-beta.1", "published_at": "2026-06-11T00:00:00Z", "prerelease": True,
         "body": "### Highlights\n- beta only\n"},
    ]}}
    rh = render._build_assessment_data({"assessment": {}, "version": "2.0"}, raw)["release_history"]
    assert len(rh) == 1                       # pre-release excluded
    assert rh[0]["version"] == "2.0"
    assert "New thing" in rh[0]["highlights"][0]


def test_build_data_strips_cost_from_public_payload(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    (tmp_path / "history.json").write_text(json.dumps(
        [{"version": "2026.6.1", "headline": "h", "reason": "r", "cost_usd": 0.02}]
    ))

    data = render._build_assessment_data(
        {"assessment": {}, "version": "2026.6.6",
         "usage": {"cost_usd": 0.03, "latency_ms": 185889, "api_calls": 2, "tokens_in": 9}},
        {"sources": {}},
    )
    # Run cost and latency are internal — they must not surface on the public frontend...
    assert "cost_usd" not in data["usage"]
    assert "latency_ms" not in data["usage"]
    assert all("cost_usd" not in h for h in data["version_history"])
    # ...but token/model-call counts (which evidence the real pipeline) are untouched.
    assert data["usage"]["api_calls"] == 2
    assert data["usage"]["tokens_in"] == 9
    assert data["version_history"][0]["headline"] == "h"


def test_build_data_normalizes_retired_wait_in_history_and_timeline(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    monkeypatch.setattr(config, "TIMELINE_FILE", tmp_path / "timeline.json")
    (tmp_path / "history.json").write_text(json.dumps(
        [{"version": "2026.6.6", "recommendation": "🔄", "headline": "h",
          "assessed_at": "2026-06-16T00:00:00+00:00"}]))
    (tmp_path / "timeline.json").write_text(json.dumps(
        [{"t": "2026-06-16T00:00:00+00:00", "recommendation": "🔄", "issues": 5},
         {"t": "2026-06-18T00:00:00+00:00", "recommendation": "⏸️", "issues": 7}]))
    data = render._build_assessment_data({"assessment": {}, "version": "2026.6.6"}, {"sources": {}})
    # Both the past-verdicts list and the Trends timeline drop the retired 🔄.
    assert [h["recommendation"] for h in data["version_history"]] == ["⏸️"]
    assert [t["recommendation"] for t in data["timeline"]] == ["⏸️", "⏸️"]


# ── flip conditions (what would change this verdict) ────────────────────────

def test_build_passes_flip_conditions_capped_and_truncated():
    a = {"assessment": {"flip_conditions": [
        "⏸️ eases to ⚠️ once a stable release ships the #123 fix",
        "  ",                     # blank → dropped
        123,                      # junk type → dropped
        "x" * 500,                # over-long → truncated
        "c3", "c4", "c5",         # beyond the cap → dropped
    ]}, "version": "2026.6.6"}
    fc = render._build_assessment_data(a, {"sources": {}})["flip_conditions"]
    assert fc[0] == "⏸️ eases to ⚠️ once a stable release ships the #123 fix"
    assert len(fc) == 4                      # capped
    assert len(fc[1]) <= 241 and fc[1].endswith("…")


def test_build_flip_conditions_absent_is_empty_list():
    data = render._build_assessment_data({"assessment": {}, "version": "2026.6.6"}, {"sources": {}})
    assert data["flip_conditions"] == []


def test_llms_full_includes_flip_conditions(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    out = tmp_path / "index.html"
    data = {"version": "2.0", "recommendation": "⏸️", "confidence": "high",
            "assessed_at": "2026-06-14T00:00:00+00:00", "headline": "h", "thesis": "t",
            "flip_conditions": ["⏸️ eases to ⚠️ once #123 ships in stable"]}
    render._write_llms(data, str(out))
    full = (tmp_path / "llms-full.txt").read_text()
    assert "## What would change this verdict" in full
    assert "eases to ⚠️ once #123 ships in stable" in full


def test_build_review_ships_detail_when_present():
    detail = {"critique": "sound", "missed_issues": ["#7"], "miscategorized_issues": []}
    rv = render._build_assessment_data(
        {"assessment": {}, "version": "1.0", "validator_model": "qwen/x",
         "validator_agrees": True, "validator_review": detail}, {"sources": {}})["review"]
    assert rv["detail"] == detail


def test_build_review_detail_none_on_old_or_junk_records():
    # Pre-field assessment.json (no key) and a junk-typed value both degrade to None.
    for extra in ({}, {"validator_review": "garbage"}):
        rv = render._build_assessment_data(
            {"assessment": {}, "version": "1.0", "validator_model": "qwen/x", **extra},
            {"sources": {}})["review"]
        assert rv["detail"] is None


# ── verdict track record (accountability view) ───────────────────────────────

def _tl(t, ver, rec, **kw):
    return {"t": t, "version": ver, "recommendation": rec, "issues": 5, **kw}


def test_track_record_directions_and_paths():
    rows = [
        _tl("2026-06-01T00:00:00Z", "1.0", "⚠️"),
        _tl("2026-06-02T00:00:00Z", "1.0", "⚠️"),      # held
        _tl("2026-06-03T00:00:00Z", "1.1", "⚠️"),
        _tl("2026-06-04T00:00:00Z", "1.1", "⏸️"),      # hardened
        _tl("2026-06-05T00:00:00Z", "1.2", "⏸️"),
        _tl("2026-06-06T00:00:00Z", "1.2", "⚠️"),      # softened
        _tl("2026-06-07T00:00:00Z", "1.3", "⚠️"),
        _tl("2026-06-08T00:00:00Z", "1.3", "⏸️"),
        _tl("2026-06-09T00:00:00Z", "1.3", "⚠️"),      # mixed (moved, returned)
        _tl("2026-06-10T00:00:00Z", "1.4", "✅"),      # single read
    ]
    tr = render._track_record(rows, "1.4")
    by = {e["version"]: e for e in tr["versions"]}
    assert by["1.0"]["direction"] == "held" and by["1.0"]["path"] == ["⚠️"]
    assert by["1.1"]["direction"] == "hardened" and by["1.1"]["path"] == ["⚠️", "⏸️"]
    assert by["1.2"]["direction"] == "softened"
    assert by["1.3"]["direction"] == "mixed" and by["1.3"]["path"] == ["⚠️", "⏸️", "⚠️"]
    assert by["1.4"]["direction"] == "single" and by["1.4"]["current"] is True
    assert by["1.0"]["current"] is False
    # newest version first
    assert tr["versions"][0]["version"] == "1.4"
    assert tr["summary"] == {"tracked": 5, "held": 1, "hardened": 1,
                             "softened": 1, "mixed": 1, "single": 1}
    # first/last carry date-only stamps for display
    assert by["1.1"]["first"] == {"t": "2026-06-03", "rec": "⚠️"}
    assert by["1.1"]["last"] == {"t": "2026-06-04", "rec": "⏸️"}


def test_track_record_skips_approx_junk_and_normalizes():
    rows = [
        {"t": "2026-06-01T00:00:00Z", "version": "1.0", "recommendation": "🔄"},  # retired → ⏸️
        {"t": "2026-06-02T00:00:00Z", "version": "1.0", "recommendation": "⏸️"},
        {"t": "2026-06-03T00:00:00Z", "version": "9.9", "recommendation": "⚠️", "approx": True},
        {"t": "2026-06-04T00:00:00Z", "version": "", "recommendation": "⚠️"},     # no version
        {"t": "2026-06-05T00:00:00Z", "version": "2.0", "recommendation": "??"},  # junk verdict
        "not-a-dict",
    ]
    tr = render._track_record(rows, "1.0")
    assert [e["version"] for e in tr["versions"]] == ["1.0"]
    assert tr["versions"][0]["direction"] == "held"          # 🔄 normalized to ⏸️ → same verdict
    assert tr["versions"][0]["runs"] == 2


def test_track_record_caps_versions_and_sorts_unordered_rows():
    rows = []
    for i in range(12):
        rows.append(_tl(f"2026-06-{i+1:02d}T00:00:00Z", f"1.{i}", "⚠️"))
    # a later row for 1.11 arriving out of order must still sort by t
    rows.insert(0, _tl("2026-06-30T00:00:00Z", "1.11", "⏸️"))
    tr = render._track_record(rows, "1.11")
    assert len(tr["versions"]) == 10                          # capped
    assert tr["versions"][0]["version"] == "1.11"             # newest first
    assert tr["versions"][0]["direction"] == "hardened"       # ⚠️ (Jun 12) → ⏸️ (Jun 30)


def test_build_data_ships_track_record(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    monkeypatch.setattr(config, "TIMELINE_FILE", tmp_path / "timeline.json")
    (tmp_path / "timeline.json").write_text(json.dumps([
        {"t": "2026-06-16T00:00:00+00:00", "version": "2026.6.6", "recommendation": "⚠️", "issues": 5},
        {"t": "2026-06-18T00:00:00+00:00", "version": "2026.6.6", "recommendation": "⏸️", "issues": 7},
    ]))
    data = render._build_assessment_data({"assessment": {}, "version": "2026.6.6"}, {"sources": {}})
    assert data["track_record"]["versions"][0]["direction"] == "hardened"
    assert data["track_record"]["versions"][0]["current"] is True


def test_build_data_track_record_empty_without_timeline(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "HISTORY_FILE", tmp_path / "history.json")
    monkeypatch.setattr(config, "TIMELINE_FILE", tmp_path / "timeline.json")
    data = render._build_assessment_data({"assessment": {}, "version": "1.0"}, {"sources": {}})
    assert data["track_record"] == {"versions": [], "summary": {
        "tracked": 0, "held": 0, "hardened": 0, "softened": 0, "mixed": 0, "single": 0}}


def test_llms_txt_offers_report_a_problem(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://example.test")
    out = tmp_path / "index.html"
    render._write_llms({"version": "2.0", "recommendation": "⏸️", "confidence": "high",
                        "assessed_at": "2026-06-14T00:00:00+00:00"}, str(out))
    txt = (tmp_path / "llms.txt").read_text()
    assert f"{config.APP_REPO_URL}/issues/new" in txt
    assert "Report a problem" in txt


def test_md_issue_line_shows_upstream_closure():
    line = render._md_issue_line({"number": 7, "severity": "high", "category": "post_release",
                                  "state": "closed", "title": "gateway crash"})
    assert "fix merged upstream" in line
    # fixed_in (a released/staged fix) outranks the generic closed status
    line = render._md_issue_line({"number": 7, "severity": "high", "category": "post_release",
                                  "state": "closed", "fixed_in": "v2", "title": "gateway crash"})
    assert "fixed in v2" in line


def test_calibration_threads_to_page_data_and_llms():
    raw = {"calibration": {"npm_weekly_downloads": 1956582,
                           "closures": {"tracked_total": 91, "closed_completed": 31,
                                        "closed_noise": 4}}}
    # threading: page/latest.json payload carries the three page-relevant numbers
    a = {"assessment": {"recommendation": "⚠️", "confidence": "high", "headline": "h",
                        "thesis": "t" * 120, "known_issues": [],
                        "evidence": {"for_updating": [], "against_updating": [], "neutral": []},
                        "sentiment_summary": "s"}}
    data = render._build_assessment_data(a, raw)
    assert data["calibration"] == {"npm_weekly_downloads": 1956582,
                                   "tracked_total": 91, "closed_completed": 31}
    # llms.txt renders the context line from the same payload
    txt = render._llms_txt(data)
    assert "- Context: ~1,956,582 npm downloads last week; 31 of 91 issues ever tracked " \
           "for this release already fixed upstream." in txt
    # degraded: no calibration in raw → nulls in payload, NO context line
    data2 = render._build_assessment_data(a, {})
    assert data2["calibration"] == {"npm_weekly_downloads": None,
                                    "tracked_total": None, "closed_completed": None}
    assert "- Context:" not in render._llms_txt(data2)


def test_build_data_carries_hotfix_chain_from_assessment():
    """The chain is stamped into the assessment beside `changes` (same collect, same
    fold) — the payload must carry it so the page can scope the counts, and default
    to [] on pre-fold assessments."""
    data = render._build_assessment_data(
        {"assessment": {"hotfix_chain": ["2026.7.1-1", "2026.7.1-2"]},
         "version": "2026.7.1-2"},
        {"sources": {}})
    assert data["hotfix_chain"] == ["2026.7.1-1", "2026.7.1-2"]
    assert render._build_assessment_data(
        {"assessment": {}, "version": "2026.6.6"}, {"sources": {}})["hotfix_chain"] == []


def test_llms_txt_review_line_distinguishes_failed_recheck():
    """The llms.txt Review line must not claim a completed re-check when the
    refinement pass died: agreed=False + refined=False is the failed-re-check
    state (the page's ⚖︎ chip draws the same distinction)."""
    base = {
        "version": "2.0", "recommendation": "⚠️", "confidence": "medium",
        "assessed_at": "2026-08-06T00:00:00+00:00",
        "headline": "h", "thesis": "t",
        "evidence": {}, "known_issues": [], "changes": {},
        "platform_impact": {}, "sentiment_summary": "",
    }

    def review_line(review):
        txt = render._llms_txt({**base, "review": review})
        return next((l for l in txt.splitlines() if l.startswith("- Review:")), "")

    held = review_line({"validated": True, "agreed": False, "refined": True})
    assert "held after re-check" in held

    failed = review_line({"validated": True, "agreed": False, "refined": False})
    assert "failed" in failed and "original read" in failed
    assert "held after re-check" not in failed

    agreed = review_line({"validated": True, "agreed": True, "refined": False})
    assert "concurred" in agreed

    revised = review_line({"validated": True, "agreed": False, "refined": True,
                           "primary_recommendation": "✅"})
    assert "revised from ✅ to ⚠️" in revised


# ── plain-language status, evidence gate, best version to run (verdict.py surfaces) ────

def _fresh_raw(published="2026-09-01T10:00:00Z", history=()):
    return {"sources": {
        "latest_release": {"tag": "v2026.8.2", "published_at": published,
                           "url": "https://github.com/openclaw/openclaw/releases/tag/v2026.8.2"},
        "release_history": list(history),
    }}


def _isolate_state(tmp_path, monkeypatch):
    for name in ("HISTORY_FILE", "TIMELINE_FILE", "ISSUE_LEDGER_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.json")


def test_build_status_is_wait_for_a_fresh_non_skip_release(tmp_path, monkeypatch):
    _isolate_state(tmp_path, monkeypatch)
    d = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-01T18:00:00+00:00",
         "assessment": {"recommendation": "⚠️", "known_issues": []}}, _fresh_raw())
    assert d["freshness"]["fresh"] is True
    assert d["status"] == {"key": "wait", "label": "Too new to call", "recommendation": "⚠️",
                           "early_read": "Update with care"}
    # …and a fresh ⏸️ stays a skip (its early evidence is already negative).
    d2 = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-01T18:00:00+00:00",
         "assessment": {"recommendation": "⏸️", "known_issues": []}}, _fresh_raw())
    assert d2["status"]["key"] == "skip"


def test_a_fresh_safe_verdict_never_prints_as_a_green_light(tmp_path, monkeypatch):
    # 2026-09-19, the first fresh ✅: the page said "Too new to call" while the badge, the
    # feed and the SSR verdict line said "safe to update". A fresh ✅ is the absence of bad
    # news so far — every surface prints the wait word; the recommendation itself is untouched.
    _isolate_state(tmp_path, monkeypatch)
    d = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-01T18:00:00+00:00",
         "assessment": {"recommendation": "✅", "headline": "Fine to update", "known_issues": []}},
        _fresh_raw())
    assert d["recommendation"] == "✅" and d["status"]["early_read"] == "Safe to update"
    out = tmp_path / "index.html"
    render._write_badge(d, str(out))
    svg = (tmp_path / "badge.svg").read_text()
    assert "too new to call" in svg and "safe to update" not in svg and "#385fbc" in svg
    d["version_history"] = [
        {"version": "2026.8.2", "recommendation": "✅", "assessed_at": "2026-09-01T18:00:00+00:00"},
        {"version": "2026.8.1", "recommendation": "✅", "assessed_at": "2026-08-31T18:00:00+00:00"}]
    render._write_feed(d, str(out))
    feed = (tmp_path / "feed.xml").read_text()
    assert "<title>OpenClaw v2026.8.2: too new to call</title>" in feed
    assert "<title>OpenClaw v2026.8.1: safe to update</title>" in feed   # a past release keeps its verdict
    body = render._seo_body(d)
    assert "<strong>Verdict:</strong> Too new to call — no credible blocker so far, not an all-clear yet" in body
    assert "Safe to update" not in body
    assert "- Status: Too new to call — early read: no credible blocker so far, not an all-clear yet." in render._llms_txt(d)
    assert "- Recommendation: ✅ Safe to update" in render._llms_txt(d)   # the machine verdict stays
    assert '"text": "Too new to call — no credible blocker so far, not an all-clear yet. Fine to update"' in render._json_ld(d)
    # A fresh ⚠️ is already a caution: it keeps its own word on these surfaces.
    w = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-01T18:00:00+00:00",
         "assessment": {"recommendation": "⚠️", "known_issues": []}}, _fresh_raw())
    render._write_badge(w, str(out))
    assert "update with care" in (tmp_path / "badge.svg").read_text()
    assert "<strong>Verdict:</strong> Update with care" in render._seo_body(w)


def test_build_status_after_the_fresh_window(tmp_path, monkeypatch):
    _isolate_state(tmp_path, monkeypatch)
    d = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-20T18:00:00+00:00",
         "assessment": {"recommendation": "✅", "known_issues": []}}, _fresh_raw())
    assert d["status"] == {"key": "update", "label": "Safe to update", "recommendation": "✅",
                           "early_read": None}


def test_build_ships_persisted_evidence_gate_compacted(tmp_path, monkeypatch):
    _isolate_state(tmp_path, monkeypatch)
    d = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-20T00:00:00+00:00",
         "assessment": {"recommendation": "⏸️", "known_issues": []},
         "evidence_gate": {"verdict": "⚠️", "blockers": [7, "8", "junk"], "widespread": [],
                           "serious": [], "blocker_count": 2, "reason": "2 credible blocking issues…",
                           "floor_applied": False,
                           "departure": {"departed": True, "reason": "upgrade-path cluster #7 #8"},
                           "internal": "dropped"}},
        _fresh_raw())
    eg = d["evidence_gate"]
    assert eg["verdict"] == "⚠️" and eg["blockers"] == [7, 8] and eg["blocker_count"] == 2
    assert eg["departure"] == {"departed": True, "reason": "upgrade-path cluster #7 #8"}
    assert "internal" not in eg


def test_build_recomputes_evidence_gate_for_old_assessments(tmp_path, monkeypatch):
    """Assessments predating the field still explain themselves: the gate is re-derived
    from the same known-issues rows the page renders."""
    _isolate_state(tmp_path, monkeypatch)
    raw = _fresh_raw()
    raw["sources"]["github_issues"] = [
        {"number": 41, "title": "crash", "severity": "critical", "affects_version": True,
         "state": "open", "priority_provenance": "bot", "impact": "low", "labels": ["P0"]},
        {"number": 42, "title": "meh", "severity": "high", "affects_version": True,
         "state": "open", "priority_provenance": "bot", "impact": "low", "labels": ["P1"]},
    ]
    d = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-20T00:00:00+00:00",
         "assessment": {"recommendation": "⚠️", "known_issues": [
             {"number": 41, "title": "crash", "severity": "critical", "category": "post_release",
              "platforms": ["macos"]},
             {"number": 42, "title": "meh", "severity": "high", "category": "post_release",
              "platforms": ["linux"]}]}},
        raw)
    eg = d["evidence_gate"]
    assert eg["verdict"] == "⚠️" and eg["blockers"] == [41]     # the bot-only HIGH is ambient
    assert eg["floor_applied"] is False and eg["departure"]["departed"] is False


def test_build_recommended_version_reads_history_release_dates_and_ledger(tmp_path, monkeypatch):
    _isolate_state(tmp_path, monkeypatch)
    import json as _json
    (tmp_path / "history_file.json").write_text(_json.dumps([
        {"version": "2026.7.1-2", "recommendation": "⚠️", "assessed_at": "2026-08-29T16:20:33+00:00"},
        {"version": "2026.8.1", "recommendation": "⏸️", "assessed_at": "2026-09-01T12:47:17+00:00"},
        {"version": "2026.8.2", "recommendation": "⚠️", "assessed_at": "2026-09-01T18:39:30+00:00"},
    ]))
    (tmp_path / "issue_ledger_file.json").write_text(_json.dumps({
        "2026.7.1-2": {"issues": {"119281": {
            "number": 119281, "title": "Update fails during doctor checks", "severity": "critical",
            "affects_version": True, "state": "open", "priority_provenance": "bot-corroborated",
            "impact": "low", "reactions": 0, "labels": ["P0"]}}},
        "2026.8.1": {"issues": {}},
        "2026.8.2": {"issues": {}},
    }))
    history = [
        {"tag": "v2026.8.2", "published_at": "2026-09-01T10:00:00Z", "prerelease": False, "body": ""},
        {"tag": "v2026.9.1-beta.1", "published_at": "2026-08-28T00:00:00Z", "prerelease": True, "body": ""},
        {"tag": "v2026.8.1", "published_at": "2026-08-31T10:00:00Z", "prerelease": False, "body": ""},
        {"tag": "v2026.7.1-2", "published_at": "2026-08-04T00:41:00Z", "prerelease": False, "body": ""},
    ]
    d = render._build_assessment_data(
        {"version": "2026.8.2", "assessed_at": "2026-09-02T00:00:00+00:00",
         "assessment": {"recommendation": "⚠️", "known_issues": []}},
        _fresh_raw(history=history))
    rv = d["recommended_version"]
    assert rv["version"] == "2026.7.1-2" and rv["kind"] == "settled"
    assert rv["age_days"] == 29 and rv["recommendation"] == "⚠️" and rv["gate"] == "⚠️"
    assert rv["blockers"][0]["number"] == 119281 and rv["blocker_count"] == 1
    assert rv["latest"] == {"version": "2026.8.2", "age_days": 1, "recommendation": "⚠️", "settled": False}
    # Machine surfaces say it in one line.
    line = render._recommended_line(d)
    assert line.startswith("v2026.7.1-2 — 29 days in the field, 1 credible known issue, none widespread")
    assert "last verdict Update with care" in line and "The latest, v2026.8.2, came out yesterday" in line
    llms = render._llms_txt(d)
    assert "- Best version to run today: v2026.7.1-2" in llms
    assert "- Status: Too new to call — early read: Update with care." in llms
    assert "- Evidence gate: ✅ — No credible blocking issue" in llms
    body = render._seo_body(d)
    assert "<strong>Best version to run today:</strong> v2026.7.1-2" in body
    assert "<h1>Should you update OpenClaw v2026.8.2? — Too new to call</h1>" in body
    assert render._seo_title(d).startswith("Should you update OpenClaw v2026.8.2? Too new to call")


def test_recommended_line_when_nothing_has_settled():
    d = {"version": "2.0", "recommended_version": {"version": None, "kind": "none", "min_days": 7,
                                                    "latest": {"version": "2.0"}}}
    line = render._recommended_line(d)
    assert line.startswith("No release has settled yet") and "stay put" in line


def test_recommended_line_when_the_latest_is_the_pick():
    d = {"version": "2.0", "recommended_version": {
        "version": "2.0", "kind": "latest", "age_days": 12, "recommendation": "✅",
        "blocker_count": 0, "min_days": 7, "latest": {"version": "2.0", "age_days": 12}}}
    assert render._recommended_line(d) == ("v2.0 — the latest release, 12 days in the field, no "
                                           "credible known issue; last verdict Safe to update.")


def test_llms_txt_names_a_departure_from_the_gate():
    d = {"version": "2.0", "recommendation": "⏸️", "confidence": "medium",
         "assessed_at": "2026-09-02T00:00:00+00:00", "known_issues": [],
         "status": {"key": "skip", "label": "Skip this one"},
         "evidence_gate": {"verdict": "⚠️", "reason": "2 credible blocking issues confirmed for this version, none widespread.",
                           "departure": {"departed": True, "reason": "upgrade-path cluster #1 #2"}},
         "recommended_version": {"version": None, "kind": "none", "min_days": 7, "latest": {"version": "2.0"}}}
    llms = render._llms_txt(d)
    assert ("- Evidence gate: ⚠️ — 2 credible blocking issues confirmed for this version, none "
            "widespread. The analyst chose to be more cautious than the gate: upgrade-path cluster #1 #2") in llms
    assert "- Status:" not in llms            # only the wait-state gets a status line


def test_care_label_is_one_name_on_every_surface():
    assert render._VERDICT_LABEL["⚠️"] == "Update with care"
    assert render._VERDICT_TEXT["⚠️"][0] == "update with care"
    assert "precautions" not in render._llms_txt({"version": "1", "recommendation": "⚠️",
                                                  "known_issues": []})
