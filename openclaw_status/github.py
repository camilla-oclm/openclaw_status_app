"""GitHub API client + issue-scouting logic.

All GitHub data — issues and releases — is read through the GitHub API with a
token (`GITHUB_TOKEN`). A single GraphQL query returns issues together with
reaction counts, comments, body text and labels, so we can rank candidates by
community impact (👍) and flag version relevance in one round trip; releases come
from the REST API.
"""

import json
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import quote

from openclaw_status import config, release_changes
from openclaw_status.lib import _retry, sanitize, load_json, save_json, parallel_fetch


# ═══════════════════════════════════════════════════════════════════════════
#  API client
# ═══════════════════════════════════════════════════════════════════════════

# One Issue's fields — shared by the search sweep and the by-number ledger refresh so
# both paths feed normalize_node identically.
_ISSUE_FIELDS = """number title url state stateReason createdAt updatedAt
        author { login }
        comments { totalCount }
        reactions { totalCount }
        thumbsUp: reactions(content: THUMBS_UP) { totalCount }
        labels(first: 20) { nodes { name } }
        assignees(first: 1) { totalCount }
        milestone { title }
        timelineItems(itemTypes: [LABELED_EVENT], last: 50) {
          nodes { ... on LabeledEvent { actor { __typename login } label { name } } }
        }
        bodyText"""

_SEARCH_QUERY = """
query($q: String!, $n: Int!) {
  search(query: $q, type: ISSUE, first: $n) {
    issueCount
    nodes {
      ... on Issue {
        %s
      }
    }
  }
}""" % _ISSUE_FIELDS


def gh_graphql(query: str, variables: dict = None, timeout: int = 30,
               tolerate: tuple = ()) -> dict | None:
    """Run a GraphQL query against the GitHub API. Returns the `data` object, or
    None if there's no token or the call fails. `tolerate` lists error types that
    may accompany partial data without failing the call (e.g. "NOT_FOUND" when a
    batched by-number lookup hits a deleted/transferred issue)."""
    if not config.GITHUB_TOKEN:
        return None
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()

    def _call():
        req = urllib.request.Request(
            config.GITHUB_GRAPHQL_URL,
            data=payload,
            headers={
                "Authorization": f"Bearer {config.GITHUB_TOKEN}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "openclaw-status",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        errors = data.get("errors") or []
        if errors and not all(e.get("type") in tolerate for e in errors):
            raise RuntimeError(str(errors)[:200])
        return data.get("data")

    try:
        result, _ = _retry(_call)
        return result
    except urllib.error.HTTPError as e:
        body = e.read().decode() if e.readable() else ""
        print(f"  ⚠ GitHub GraphQL HTTP {e.code}: {body[:200]}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"  ⚠ GitHub GraphQL failed: {e}", file=sys.stderr)
        return None


def search_issues(query_string: str, limit: int = 25, timeout: int = 30) -> list | None:
    """Search issues. Returns raw Issue nodes, or None if the API is unavailable."""
    data = gh_graphql(_SEARCH_QUERY, {"q": query_string, "n": min(limit, 100)}, timeout)
    if data is None:
        return None
    nodes = (data.get("search") or {}).get("nodes") or []
    return [n for n in nodes if n]  # drop nulls (non-Issue search hits)


def search_version_issues(version: str, release_date: str = "", limit: int = 50) -> list | None:
    """Issues naming exactly `version`, most-reacted first, open or closed, normalized.

    For a superseded release: closed ones count too, because a widespread breaker is often
    fixed (and closed) within a day, in the NEXT release. Same filters as scout_issues.
    None when the API is unavailable."""
    since = f" created:>={release_date[:10]}" if release_date else ""
    nodes = search_issues(f'repo:{config.REPO_OWNER}/{config.REPO_NAME} is:issue "{version}"{since} '
                          "-label:enhancement sort:reactions-+1-desc", limit)
    if nodes is None:
        return None
    out = []
    for node in nodes:
        labels = [l.get("name", "") for l in (node.get("labels") or {}).get("nodes", [])]
        if node.get("number") is None or "stale" in labels or is_feature(node.get("title", ""), labels):
            continue
        issue = normalize_node(node, release_date, version)
        if issue["version_match"] == "exact":   # the search also hits near-miss tokens
            out.append(issue)
    return out


def fetch_issues_by_number(numbers, timeout: int = 45) -> list | None:
    """Fetch specific issues by number in ONE batched GraphQL call (aliased
    issue(number:) fields — same Issue fields as the search sweep).

    This backs the ledger-refresh pass: the scout's searches are gated on
    `created:>=release_date`, so a stored issue created before the release (or one
    that slipped out of every search's top-N) would otherwise never be re-scouted —
    its labels, provenance, engagement and body would freeze at their stored state.
    Returns raw Issue nodes (missing/deleted numbers skipped), or None if the API is
    unavailable — callers treat that as "no refresh this run", never as data.
    """
    nums = sorted({int(n) for n in (numbers or [])})
    if not nums:
        return []
    aliases = "\n".join(
        f"i{idx}: issue(number: {n}) {{ {_ISSUE_FIELDS} }}" for idx, n in enumerate(nums))
    q = ('query { repository(owner: "%s", name: "%s") {\n%s\n} }'
         % (config.REPO_OWNER, config.REPO_NAME, aliases))
    data = gh_graphql(q, timeout=timeout, tolerate=("NOT_FOUND",))
    if data is None:
        return None
    repo = data.get("repository") or {}
    return [n for n in repo.values() if n]


def _load_etag_cache() -> dict:
    if config.ETAG_CACHE_FILE.exists():
        try:
            data = load_json(config.ETAG_CACHE_FILE)
            # Guard non-object JSON (null / [] / a bare scalar from a truncated or edited file):
            # gh_rest calls cache.get() OUTSIDE its try, so a non-dict would crash the whole
            # collect with an uncaught AttributeError instead of degrading gracefully.
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def _save_etag_cache(cache: dict) -> None:
    # Bound the cache so it can't grow unbounded across many release tags.
    if len(cache) > 200:
        cache = dict(list(cache.items())[-200:])
    try:
        save_json(config.ETAG_CACHE_FILE, cache)
    except Exception:
        pass


def gh_rest(path: str, timeout: int = 30):
    """GET a GitHub REST API path (e.g. '/repos/o/r/releases'). Returns parsed
    JSON, or None on error / when no token is set.

    Uses ETag conditional requests: the previous ETag is sent as If-None-Match, and
    a 304 (Not Modified) is served from the on-disk cache — no re-download, and the
    request doesn't count against the GitHub rate limit."""
    if not config.GITHUB_TOKEN:
        return None

    cache = _load_etag_cache()
    cached = cache.get(path)

    def _call():
        headers = {
            "Authorization": f"Bearer {config.GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "openclaw-status",
        }
        if cached and cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]
        req = urllib.request.Request(config.GITHUB_API_URL + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read())
                etag = resp.headers.get("ETag")
            if etag:
                cache[path] = {"etag": etag, "data": body}
                _save_etag_cache(cache)
            return body
        except urllib.error.HTTPError as e:
            if e.code == 304 and cached:
                return cached["data"]  # Not Modified — serve from cache
            raise

    try:
        result, _ = _retry(_call)
        return result
    except urllib.error.HTTPError as e:
        body = e.read().decode() if e.readable() else ""
        print(f"  ⚠ GitHub REST {path} HTTP {e.code}: {body[:150]}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"  ⚠ GitHub REST {path} failed: {e}", file=sys.stderr)
        return None


def fetch_raw(owner: str, repo: str, ref: str, path: str, timeout: int = 20) -> str:
    """Fetch a raw file from a GitHub repo (raw.githubusercontent.com). Sends the
    token if present (helps rate limits / private). Returns text, or '' on error."""
    url = (f"{config.GITHUB_RAW_URL}/{quote(owner, safe='')}/{quote(repo, safe='')}"
           f"/{quote(ref, safe='')}/{quote(path, safe='/')}")
    headers = {"User-Agent": "openclaw-status"}
    if config.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"  ⚠ raw {path} HTTP {e.code}", file=sys.stderr)
        return ""
    except Exception as e:
        print(f"  ⚠ raw {path} failed: {e}", file=sys.stderr)
        return ""


# ═══════════════════════════════════════════════════════════════════════════
#  Releases (REST)
# ═══════════════════════════════════════════════════════════════════════════

def _norm_release(d: dict | None, with_changes: bool = False) -> dict | None:
    if not d:
        return None
    tag = d.get("tag_name", "")
    out = {
        "tag": tag,
        # Clean version (no leading "v"), so consumers don't have to re-derive it
        # from the tag/url. Matches the `lstrip("v")` convention used elsewhere.
        "version": tag.lstrip("v"),
        "name": d.get("name", ""),
        "published_at": d.get("published_at", "") or "",
        # Store the curated sections (Highlights/Changes/Fixes/Breaking), not a flat head-slice:
        # the old 5000-char cut dropped the whole ### Fixes section on big releases, so "fixes
        # shipped" rendered as 0. Curate first (the raw body still has the ### headers), then
        # sanitize.
        "body": sanitize(release_changes.curated_changelog(d.get("body", "")), 20000),
        # Issue-closing "fixes/closes/resolves #N" refs live in the PR-log tail that
        # curated_changelog() drops, so they must be extracted from the RAW body HERE —
        # re-parsing the curated `body` downstream finds nothing (the latent bug that left
        # every issue's fixed_in inert). Strings, sorted for a stable/serializable value.
        "closing_refs": sorted(extract_closing_refs(d.get("body", ""))),
        "url": d.get("html_url", ""),
        "prerelease": d.get("prerelease", False),
        "draft": d.get("draft", False),
    }
    if with_changes:
        # The displayed fix/feature/breaking counts, parsed from the RAW body — like
        # closing_refs, this must happen HERE: the stored curated `body` is size-capped and
        # a big release (v2026.6.11: 68KB curated) overflows it, so a downstream re-parse
        # silently loses whole sections. Sanitized first so the parsed titles match the
        # same trust level as everything else that reaches the page. Opt-in because only
        # the assessed release needs it (not 24 history entries per collect).
        out["changes"] = release_changes.parse_changelog(sanitize(d.get("body", ""), 300000))
    return out


def latest_release() -> dict | None:
    """The latest published, non-prerelease release."""
    return _norm_release(gh_rest(f"/repos/{config.REPO_OWNER}/{config.REPO_NAME}/releases/latest"),
                         with_changes=True)


def list_releases(limit: int = 30) -> list[dict]:
    """Recent releases (newest first), including pre-releases and drafts."""
    data = gh_rest(f"/repos/{config.REPO_OWNER}/{config.REPO_NAME}/releases?per_page={limit}")
    if not isinstance(data, list):
        return []
    return [r for r in (_norm_release(d) for d in data) if r]


_HOTFIX_TAG_RE = re.compile(r"^(?P<base>.+)-(?P<n>\d+)$")


def hotfix_chain(release: dict | None, releases: list[dict]) -> list[dict]:
    """The same-base stacked-hotfix chain ending at `release`, oldest first.

    OpenClaw occasionally re-releases a stable as `<base>-1`, `<base>-2`, … (first seen
    2026-08-04: v2026.7.1-1 and -2, published one second apart). Each such tag carries
    only its own sliver of notes, so the chain — every stable `<base>-k` with k ≤ the
    target's — is what an updater from `<base>` actually receives. Only strictly numeric
    suffixes count: `-beta.7` is a prerelease, not a chain member; the base release
    itself is not a member either (its notes are the original release, not the patch).
    Returns [] when `release` isn't a stacked hotfix; otherwise the target is always
    the last member (the passed dict itself, even if absent from `releases`).
    """
    m = _HOTFIX_TAG_RE.match((release or {}).get("version") or "")
    if not m:
        return []
    base, n = m.group("base"), int(m.group("n"))
    chain = {}
    for r in releases or []:
        if r.get("prerelease") or r.get("draft"):
            continue
        rm = _HOTFIX_TAG_RE.match(r.get("version") or "")
        if rm and rm.group("base") == base and int(rm.group("n")) <= n:
            chain[int(rm.group("n"))] = r
    chain[n] = release
    return [chain[k] for k in sorted(chain)]


def _release_base_nums(tag: str) -> tuple:
    """The numeric (major, minor, patch, …) of a release tag, ignoring any
    ``-prerelease`` suffix: ``v2026.6.8-beta.2`` → ``(2026, 6, 8)``. Non-numeric
    parts collapse to 0 so the result is always tuple-comparable."""
    base = (tag or "").strip().lstrip("v").partition("-")[0]
    return tuple(int(p) if p.isdigit() else 0 for p in base.split(".") if p != "")


def latest_prerelease(releases: list[dict] = None, stable: dict | str | None = None) -> dict | None:
    """Most recent non-draft pre-release that is genuinely AHEAD of the stable.

    A pre-release whose base version is <= the current stable — e.g.
    ``v2026.6.8-beta.2`` once ``v2026.6.8`` has shipped — is the beta that
    *preceded* that stable, not a future fix-bearing release. Surfacing it would
    flag a "staged fix" for something already out, so such pre-releases are
    dropped. ``stable`` may be a release dict or a tag string; when omitted, no
    version filter is applied (legacy behaviour)."""
    releases = releases if releases is not None else list_releases()
    pres = [r for r in releases if r.get("prerelease") and not r.get("draft")]
    stable_tag = stable.get("tag", "") if isinstance(stable, dict) else (stable or "")
    if stable_tag:
        base = _release_base_nums(stable_tag)
        pres = [r for r in pres if _release_base_nums(r.get("tag", "")) > base]
    pres.sort(key=lambda r: r.get("published_at", ""), reverse=True)
    return pres[0] if pres else None


# ═══════════════════════════════════════════════════════════════════════════
#  Scouting logic (pure — unit tested)
# ═══════════════════════════════════════════════════════════════════════════

# Issue numbers a release/PR body claims to close, via GitHub closing keywords.
# (These reference ISSUES — unlike bare "#123" which is usually a PR number.)
_CLOSING_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)", re.I)

# OpenClaw severity model (learned from the real repo's labels):
#   • Maintainer priority labels P0..P4 are the primary severity signal.
#   • "impact:*" labels mark the kind of harm; the serious ones bump severity.
#   • "issue-rating: 🦞 diamond lobster" is a quality/notability RATING (also put on
#     feature requests) — it is NOT a severity, so it no longer forces "critical".
_SEV = ["low", "medium", "high", "critical"]
_PRIORITY = {"p0": 3, "p1": 2, "p2": 1, "p3": 0, "p4": 0}
# The repo's REAL serious-harm labels (verified against the live label list —
# there is no bare "impact:data"; the actual label is "impact:data-loss", and
# "impact:crash-loop" exists too). These names feed BOTH the severity floor
# (substring match, tolerant) and the guaranteed scout searches (GitHub label
# search is EXACT — a wrong name there is a dead search that returns nothing).
_SERIOUS_IMPACT = (
    "impact:security", "impact:data-loss", "impact:crash-loop",
    "impact:message-loss", "impact:session-state", "impact:auth-provider",
)
_BUG_KEYWORDS = ("regression", "crash", "data-loss", "data loss", "dataloss")

# Labels the severity model trusts as critical/high signals. Each gets its OWN guaranteed
# inclusion search in the scout so a severe-but-unpopular issue can't fall outside the broad
# recency cut (audit H2: P0 — the most-severe priority — and the serious-impact labels were
# missing as guaranteed searches while the LESS-severe P1 was guaranteed in).
# The first four assert a DEFECT (or a top priority) and therefore override a feature
# marker in `is_feature`. The serious impact labels do NOT: they name a harm AREA, and the
# triage bot puts them on feature requests that merely touch that area.
_DEFECT_LABELS = ("regression", "bug:crash", "P0", "P1")
_GUARANTEED_LABELS = _DEFECT_LABELS + _SERIOUS_IMPACT


def _label_q(name: str) -> str:
    """A GitHub search label qualifier, quoting names that contain a colon (bug:crash, impact:*)."""
    return f'label:"{name}"' if ":" in name else f"label:{name}"

# Feature/proposal markers — these are NOT issues impacting the version, so the
# scout drops them (a wished-for feature is no reason to skip an update).
_FEATURE_LABELS = ("enhancement", "feature", "feature request", "proposal")
_FEATURE_TITLE = ("[feature]", "feature request", "feat(", "[rfc]", "design proposal", "proposal:")

# ── Label-drift tripwire ──────────────────────────────────────────────────────
# The severity/category model interprets SPECIFIC label names, and the repo's
# taxonomy evolves under it (e.g. "impact:ux-release-blocker" appeared months after
# _SERIOUS_IMPACT was verified; the P labels quietly became bot-applied). The
# tripwire flags any label the model doesn't know that starts trending on scouted
# issues, so drift surfaces as a Discord ping instead of silently mis-scoring runs.
#
# "Known" comes in two shapes:
#   • member-exact families — we interpret specific members (a NEW impact:* or
#     bug:* name means new semantics we should look at), so only the members the
#     model actually handles are known;
#   • whole families — every member is handled uniformly or deliberately ignored
#     (any channel:/app: label routes through the platform taxonomy generically;
#     issue-rating:* is a quality rating, never severity; clawsweeper:* is the
#     triage bot's own bookkeeping).
_KNOWN_LABELS = frozenset(
    {l.lower() for l in _PRIORITY}
    | {l.lower() for l in _SERIOUS_IMPACT}
    | {l.lower() for l in _FEATURE_LABELS}
    | {"regression", "bug:crash", "bug", "stale",
       # GitHub housekeeping defaults — carry no severity meaning.
       "duplicate", "question", "documentation", "wontfix", "invalid",
       "help wanted", "good first issue", "needs-triage", "upstream", "dependencies",
       # Adjudicated benign after the 2026-07-18 drift ping: bot-applied breadth
       # label ("adds avoidable confusion ... without fully blocking progress" —
       # 428 open, on features and defects alike). Deliberately NO severity
       # meaning; NOT a _SERIOUS_IMPACT candidate by its own definition.
       "impact:ux-friction",
       # Adjudicated benign after the 2026-08-05 drift ping: the family's declared
       # catch-all ("meaningful maintainer-visible impact outside the owned
       # taxonomy" — bot-applied, 483 open, on features and defects alike). By its
       # own definition it names NO specific harm → no severity meaning.
       "impact:other"}
)
_KNOWN_LABEL_FAMILIES = ("clawsweeper:", "issue-rating:", "channel:", "app:", "platform:")


def label_drift(issues: list, min_share: float = None, min_count: int = None) -> dict:
    """Unknown labels trending on this run's scouted issues: {label: count} for every
    label the model doesn't recognize that appears on at least `min_share` of the
    issues (and at least `min_count` of them — small scouts shouldn't ping on noise).
    Pure and read-only; the collector decides whether/how to alert."""
    if not issues:
        return {}
    min_share = config.LABEL_DRIFT_MIN_SHARE if min_share is None else min_share
    min_count = config.LABEL_DRIFT_MIN_COUNT if min_count is None else min_count
    counts = {}
    for it in issues:
        for l in set(str(l).lower().strip() for l in (it.get("labels") or [])):
            if l in _KNOWN_LABELS or any(l.startswith(f) for f in _KNOWN_LABEL_FAMILIES):
                continue
            counts[l] = counts.get(l, 0) + 1
    floor = max(min_count, min_share * len(issues))
    return {l: c for l, c in sorted(counts.items(), key=lambda kv: -kv[1]) if c >= floor}


def extract_closing_refs(body: str) -> set:
    """Issue numbers a release/PR body says it fixes (fixes/closes/resolves #N)."""
    return set(_CLOSING_RE.findall(body or ""))


def is_feature(title: str, labels) -> bool:
    """True if the issue is a feature request / proposal rather than a defect."""
    low = [str(l).lower() for l in (labels or [])]
    # A defect signal (P0/P1/regression/bug:crash) means this is a real defect the scout MUST
    # NOT drop — even if it also carries a feature/proposal label or its title matches a
    # feature marker. This preserves the guaranteed-inclusion backstop (D07). An `impact:*`
    # label alone does not count: a "[Feature]:" request tagged impact:auth-provider by the
    # triage bot was floored to high and sat in the evidence gate as a credible blocker.
    if any(g.lower() in low for g in _DEFECT_LABELS):
        return False
    if any(f in low for f in _FEATURE_LABELS):
        return True
    # PREFIX-anchored: a feature marker only counts at the START of the title, so an ordinary
    # bug like "Crash when clicking the feature request button" is not misfiled as a feature.
    t = (title or "").lower().lstrip()
    return any(t.startswith(k) for k in _FEATURE_TITLE)


def priority_of(labels) -> str | None:
    """Maintainer priority label (P0..P4) mapped to severity, or None if absent."""
    ranks = [_PRIORITY[str(l).lower()] for l in (labels or []) if str(l).lower() in _PRIORITY]
    return _SEV[max(ranks)] if ranks else None


def is_diamond(labels) -> bool:
    return any("diamond lobster" in str(l).lower() for l in (labels or []))


# Pre-release suffix on a version mention ("2026.6.11-beta.2", "-rc1"). The trailing
# (?![a-z]) lets "beta.2"/"rc1"/"rc" through but keeps unrelated hyphenations exact
# ("2026.6.11-preinstalled" is a prose hyphen, not a build tag).
_PRERELEASE_SUFFIX = r"-(?:alpha|beta|rc|preview|pre|dev|nightly)(?![a-z])"


def _series_build_key(patch: str | None, suffix: str | None) -> tuple:
    """Order key for a same-series version token, from its captured patch segment
    (".2", ".1.1", …) and hyphen suffix: (patch numbers, build stage, re-release N).
    A pre-release build sorts BELOW its bare version and a strictly-numeric "-N"
    hotfix re-release ABOVE it (same convention as hotfix_chain); an unrecognized
    hyphenation ("-preinstalled") is prose, not a build tag → ranks as the bare
    version."""
    nums = tuple(int(p) for p in patch.strip(".").split(".")) if patch else ()
    if suffix and re.match(_PRERELEASE_SUFFIX, suffix):
        return (nums, 0, 0)
    if suffix and suffix[1:].isdigit():
        return (nums, 2, int(suffix[1:]))
    return (nums, 1, 0)


def version_match(text: str, version: str) -> str:
    """How specifically `text` pins the assessed version: "exact" (names this exact
    version), "prerelease" (names only a pre-release build of it, e.g.
    "2026.6.11-beta.2"), "series" (names only its minor series — bare, or via this
    or an OLDER same-series version), or "none".

    The distinction matters for weighting: on a mature series nearly EVERY open issue
    mentions the series somewhere, so a series match barely discriminates — while an
    issue that names this exact release is direct confirmation it applies. A
    pre-release build sits between the two: the repo runs a beta program whose issue
    template embeds the tester's build string, so every beta-cycle report mentions
    "X-beta.N" — evidence the bug existed during the beta, not proof it shipped in
    the stable (it may have been fixed before the cut).

    Direction matters for the series tier: a bug seen in an OLDER same-series version
    may well persist into this one, but a mention of a strictly NEWER version
    ("repro on 2026.7.2-beta.2" while assessing 2026.7.1) is about the NEXT release's
    line and is no evidence against the assessed one. Counting those made beta-only
    reports read as stable blockers — they polluted the analyst context AND pinned
    per-setup verdicts (the 2026-07-31 eval's finding 3, seen live 2026-08-17).
    """
    if not version:
        return "none"
    t = (text or "").lower()
    v = version.lower()
    # Exact: the full version as a number-token ("2026.6.11"/"v2026.6.11"), not a
    # prefix of a longer version ("2026.6.110") and not a pre-release build tag
    # ("2026.6.11-beta.1" is the beta cycle — its own tier below).
    if re.search(r"(?<!\d)" + re.escape(v) + r"(?!\.?\d)(?!" + _PRERELEASE_SUFFIX + r")", t) is not None:
        return "exact"
    if re.search(r"(?<!\d)" + re.escape(v) + _PRERELEASE_SUFFIX, t) is not None:
        return "prerelease"
    parts = v.split(".")
    if len(parts) >= 2:
        series = ".".join(parts[:2])
        if not series:
            return "none"
        # Match the minor series as a whole number-token so "2026.6" doesn't also
        # swallow "2026.60" / "2026.66" (different series) or digits inside a larger
        # number. A bare series mention ("the 2026.6 line") counts, and so does a
        # same-series version AT OR BELOW the assessed one — but a strictly newer
        # one pins nothing (see the docstring).
        assessed = re.fullmatch(r"((?:\.\d+)+)?(-[0-9a-z][0-9a-z.]*)?", v[len(series):])
        mention = re.compile(r"(?<!\d)" + re.escape(series) +
                             r"((?:\.\d+)+)?(?!\d)(-[0-9a-z][0-9a-z.]*)?")
        for m in mention.finditer(t):
            if not m.group(1):
                return "series"          # bare series mention
            if assessed is None or (_series_build_key(m.group(1), m.group(2))
                                    <= _series_build_key(assessed.group(1), assessed.group(2))):
                return "series"          # the assessed version's family, or older
    return "none"


# Any concrete calver token ("2026.7", "2026.7.1-2", "2026.8.1-beta.1"). The minor
# segment rejects a leading zero so a dotted DATE ("2026.08.17") is not read as the
# (nonexistent) 2026.8.17 build — upstream never zero-pads the month.
_VERSION_TOKEN = re.compile(
    r"(?<!\d)(20\d\d)\.([1-9]\d?)((?:\.\d+)+)?(-[0-9a-z][0-9a-z.]*)?(?!\d)")


def newer_mentions(text: str, version: str) -> list[str]:
    """Concrete version tokens in `text` that are STRICTLY NEWER than the assessed
    `version` — the same-series builds the series tier deliberately refuses to match
    (next patch, its betas, a later "-N" twin) plus anything from a later series
    ("2026.8.1-beta.1" while assessing 2026.7.x). First-seen order, deduped, capped.

    version_match() collapses direction into a single tier, so an issue matched via a
    genuine older mention still LOOKS fully version-relevant even when its body pins
    the actual repro on the next line's beta ("upgrading to 2026.7.2-beta.2 …"), and a
    token match can sit inside a negation ("not in stable 2026.7.1-2"). This inventory
    lets the analyst context caption those flags with the direction facts instead of
    leaving the model to re-derive them from a truncated body excerpt — the recurring
    validator-disagree → refine class of 2026-08."""
    va = _VERSION_TOKEN.fullmatch((version or "").lower())
    if va is None:
        return []
    a_key = ((int(va.group(1)), int(va.group(2))),
             _series_build_key(va.group(3), va.group(4)))
    out = []
    for m in _VERSION_TOKEN.finditer((text or "").lower()):
        key = ((int(m.group(1)), int(m.group(2))),
               _series_build_key(m.group(3), m.group(4)))
        if key > a_key and m.group(0) not in out:
            out.append(m.group(0))
    return out[:4]


def impact_level(thumbs_up: int, comments: int) -> str:
    """Community-impact bucket from 👍 reactions + comment volume."""
    thumbs_up, comments = int(thumbs_up or 0), int(comments or 0)
    score = thumbs_up * 2 + comments
    if thumbs_up >= 10 or score >= 25:
        return "high"
    if thumbs_up >= 3 or score >= 8:
        return "medium"
    return "low"


def priority_provenance(labels, node: dict) -> str | None:
    """Who stands behind the issue's effective (highest-ranked) P label.

    The repo's P0..P4 labels stopped being a scarce maintainer signal: the triage bot
    (clawsweeper) now auto-assigns them, and it hands out P0/P1 liberally (hundreds of
    open P1s). The severity model still keys off the P label, but needs to know whether
    a human is behind it:
      "human"            — a person applied (or last re-applied) the label
      "bot"              — a bot applied it and no human triage signal exists
      "bot-corroborated" — a bot applied it, but a human has engaged (assignee or
                           milestone — both human acts of taking the issue on)
      "unknown"          — the labeled event is outside the fetched timeline window
                           (or the actor is gone); treated as trusted, fail-closed
      None               — no P label at all
    """
    low = [str(l).lower() for l in (labels or [])]
    present = [l for l in low if l in _PRIORITY]
    if not present:
        return None
    effective = max(present, key=lambda l: _PRIORITY[l])
    actor_type = actor_login = None
    for ev in ((node.get("timelineItems") or {}).get("nodes")) or []:
        if not ev:
            continue
        if ((ev.get("label") or {}).get("name") or "").lower() == effective:
            actor = ev.get("actor") or {}
            # chronological order — keep overwriting so the LAST application wins
            # (a missing/deleted actor overwrites back to None → "unknown")
            actor_type = actor.get("__typename") or None
            actor_login = (actor.get("login") or "").lower()
    if not actor_type:
        return "unknown"
    if actor_type != "Bot" and not actor_login.endswith("[bot]"):
        return "human"
    human_touch = bool((node.get("assignees") or {}).get("totalCount")) or bool(node.get("milestone"))
    return "bot-corroborated" if human_touch else "bot"


def derive_severity(labels, thumbs_up: int = 0, comments: int = 0,
                    p_provenance: str | None = None) -> str:
    """Severity from the maintainer priority label (P0..P4) when present, else
    community impact, bumped one level for serious harm (security / data-loss /
    crash-loop / message-loss / session-state) or a regression/crash label.

    A P label the triage bot applied WITHOUT any human corroboration
    (`p_provenance == "bot"`, see priority_provenance) is worth one level less —
    the bot's priority calls are uncalibrated (it hands out P0/P1 by the hundreds).
    Community engagement independently corroborates, so the notched base never
    falls below what engagement alone would justify. Provenance "unknown" (or a
    record from before the field existed) trusts the label — fail-closed."""
    low = [str(l).lower() for l in (labels or [])]
    thumbs_up, comments = int(thumbs_up or 0), int(comments or 0)

    if thumbs_up >= 10 or comments >= 25:
        eng_base = 2
    elif thumbs_up >= 3 or comments >= 8:
        eng_base = 1
    else:
        eng_base = 0

    ranks = [_PRIORITY[l] for l in low if l in _PRIORITY]
    if ranks:
        base = max(ranks)
        if p_provenance == "bot":
            base = max(base - 1, eng_base, 0)
    else:
        base = eng_base

    # Breakage labels (regression/crash/data-loss) bump one level toward critical.
    # A serious harm area (security/data/message-loss/…) only floors at "high"
    # — it shouldn't, on its own, turn every high-priority bug into critical.
    # Under bot-only provenance an `impact:*` label loses its keyword bump
    # (impact:crash-loop / impact:data-loss ride "crash" / "data-loss"): the same triage
    # pass that applied the P label applied it too, so it corroborates nothing and would
    # hand back exactly the level the notch above just took away. It still floors below.
    bot_only = p_provenance == "bot"
    if any(k in l for l in low for k in _BUG_KEYWORDS
           if not (bot_only and l.startswith("impact:"))):
        base = min(base + 1, 3)
    elif any(any(s in l for s in _SERIOUS_IMPACT) for l in low):
        base = max(base, 2)
    return _SEV[base]


def categorize(created_at: str, labels, affects_version: bool, impact: str,
               release_date: str, title: str = "") -> str:
    """regression (a CONFIRMED regression — `regression` label or a "regression" title)
    > post_release (filed after the release & affects this version, but not confirmed as a
    regression) > diamond_lobster (top-rated tracked issue) > active.

    A bug merely filed after a release isn't necessarily a *regression* (worked before,
    now broken) — calling every post-release issue a "regression" overstates the breakage.
    So a regression must be explicitly flagged; the rest are honestly "post-release"."""
    low = [str(l).lower() for l in (labels or [])]
    after_release = bool(release_date) and (created_at or "")[:10] >= release_date[:10]
    if "regression" in low or "regression" in (title or "").lower():
        return "regression"
    if after_release and affects_version:
        return "post_release"
    if is_diamond(labels):
        return "diamond_lobster"
    return "active"


def normalize_node(node: dict, release_date: str = "", version: str = "") -> dict:
    """Turn a raw GraphQL Issue node into the collector's issue dict, computing
    reactions, version relevance, impact, severity and category."""
    labels = [l["name"] for l in (node.get("labels") or {}).get("nodes", []) if l.get("name")]
    thumbs = (node.get("thumbsUp") or {}).get("totalCount", 0)
    comments = (node.get("comments") or {}).get("totalCount", 0)
    title = node.get("title", "") or ""
    body = node.get("bodyText", "") or ""
    created = node.get("createdAt", "")
    vm = version_match(title + " " + body, version)
    affects = vm != "none"
    impact = impact_level(thumbs, comments)
    p_prov = priority_provenance(labels, node)
    # (Vestigial fields dropped 2026-07: snippet / comments_data / platform:"general" /
    # is_feature / total_reactions had no readers anywhere — features are filtered out
    # in scout_issues before storage, and the taxonomy uses per-issue platforms/components.)
    return {
        "number": node.get("number"),
        "title": sanitize(title),
        "url": node.get("url", ""),
        "body": sanitize(body, 2000),
        "comments": comments,
        "reactions": thumbs,
        "updated_at": node.get("updatedAt", ""),
        "created_at": created,
        "labels": labels,
        "author": (node.get("author") or {}).get("login", ""),
        "priority": priority_of(labels),
        "priority_provenance": p_prov,
        # Search-path nodes are always open (the queries say is:open); the ledger
        # refresh also returns closed ones, so downstream can tell relief from noise.
        "state": (node.get("state") or "OPEN").lower(),
        "state_reason": (node.get("stateReason") or "").lower() or None,
        "affects_version": affects,
        "version_match": vm,
        "impact": impact,
        "severity": derive_severity(labels, thumbs, comments, p_prov),
        "category": categorize(created, labels, affects, impact, release_date, title),
        "source": "github_api",
    }


_SEV_WEIGHT = {"critical": 3, "high": 2, "medium": 1, "low": 0}

# importance_weight point tables. Severity anchors the scale; version specificity is
# the next-strongest signal (an issue naming THIS exact release is direct confirmation;
# a pre-release-build mention is weaker — the beta-tester template embeds those strings
# and a beta bug may have been fixed before the stable cut — but still beats a bare
# series mention, which barely discriminates: on a mature series almost every open
# issue carries one); a CONFIRMED regression outweighs a plain post-release report; a
# shipped/staged fix is relief, not a current blocker. Community engagement is
# deliberately NOT part of the weight: it breaks ties WITHIN a weight (rank_key), so a
# viral thread can't cross a severity/version tier — preserving the documented
# invariants (a version-relevant high above an off-version critical however loud; a
# version-relevant low still below a genuine critical).
_W_SEV = {"critical": 40, "high": 26, "medium": 14, "low": 5}
_W_VER = {"exact": 26, "prerelease": 20, "series": 16, "none": 0}
_W_CAT = {"regression": 12, "post_release": 6, "diamond_lobster": 4, "active": 0}


def importance_weight(issue: dict) -> int:
    """Structural importance score (0–100, ~82 practical max) — the ranking signal.

    Built to DISCRIMINATE where the coarse fields saturate: on a busy release the
    ledger converges on "high severity / affects this version" for nearly everything,
    which reads as 60 equal issues. The blend separates them by version specificity,
    confirmed-regression status and triage signals; it's a pure function of stored
    fields so the ledger re-derives it every run (like severity/category).
    """
    pts = _W_SEV.get(str(issue.get("severity") or "").lower(), 5)
    vm = issue.get("version_match")
    if vm not in _W_VER:  # older records / fixtures: fall back to the boolean flag
        vm = "series" if issue.get("affects_version") else "none"
    pts += _W_VER[vm]
    pts += _W_CAT.get(str(issue.get("category") or "").lower(), 0)
    cs = issue.get("clawsweeper")
    if isinstance(cs, dict) and cs.get("decision") == "keep_open":
        pts += 4  # expert triage confirms it's real and unresolved
    # Relief (applied once, not stacked): a staged/shipped fix OR an upstream
    # closed-as-completed — either way the fix exists but is almost certainly NOT in
    # this release, so the issue stays visible (and still blocks per-setup) but must
    # not drive the verdict.
    if issue.get("fixed_in") or str(issue.get("state") or "").lower() == "closed":
        pts -= 25
    return max(0, min(100, pts))


def closed_as_noise(issue: dict) -> bool:
    """True when upstream closed the issue as NOT a real defect of this release
    (not-planned / duplicate) — an explicit maintainer verdict, not a search artifact,
    so the ledger's never-drop principle doesn't shield it (duplicates double-count).
    A closed-as-COMPLETED issue is NOT noise: the fix is merged but not in this
    release — it stays, discounted (see importance_weight)."""
    if str(issue.get("state") or "").lower() != "closed":
        return False
    return str(issue.get("state_reason") or "").lower() in ("not_planned", "duplicate")


def rank_key(issue: dict):
    """Sort key (ascending) — importance weight first, community impact (👍·2 +
    comments) breaking ties WITHIN a weight, then issue number for determinism.
    Engagement can order equally-important issues but never cross a tier."""
    impact = int(issue.get("reactions") or 0) * 2 + int(issue.get("comments") or 0)
    return (-importance_weight(issue), -impact, int(issue.get("number") or 0))


def scout_issues(release_date: str = "", version: str = "", limit: int = 25,
                 coverage: dict | None = None) -> list | None:
    """Scout the repo's issues via the direct API, ranked by impact.

    These searches decide only which issues are ELIGIBLE to rank — the severity-aware
    rank_key (below) does the final ordering. All exclude `enhancement` so feature
    requests don't drown out defects:
      1. opened since the release, newest first — the broad sweep; candidate regressions
         (NOT gated on label:bug, so freshly-filed un-triaged breakage is still caught)
      2. one guaranteed-inclusion search per severity-critical label (`_GUARANTEED_LABELS`:
         regression, bug:crash, P0, P1, and the serious `impact:*` labels), newest first —
         so a severe issue can't be dropped just for being unpopular or past the broad cut
      3. most-reacted open issues overall (ongoing majors of any age)

    The post-release window (1–2) is sorted by RECENCY, not reactions: on a fresh release
    every new issue still sits at ~0 👍, so a reaction sort there degenerates into an
    arbitrary cut that drops severe regressions purely because nobody has thumbed them yet
    (the `limit` cap then makes it worse). Recency is the real signal for "what just broke";
    the per-label searches (2) backstop it so a severe-but-unpopular issue can't fall outside
    the cut. For the aged most-reacted search (3), reactions ARE meaningful — issues have had
    time to accumulate them. When no release date is known, the priority labels (P0 then P1)
    are searched by reactions instead.

    Feature requests / proposals are dropped (a wished-for feature is no reason to
    skip an update). Only `stale` issues are skipped — NOT `clawsweeper:no-new-fix-pr`,
    which marks issues that have no fix yet (exactly the ones we care about).

    Returns ranked, de-duplicated issue dicts, or None if the API is unavailable.

    `coverage` (optional, mutated in place) reports search completeness so the caller can
    fail closed on a partial scout: `queries_total`, `queries_ok`, and `broad_ok` (whether
    the broad post-release recency sweep — query #1, the only one that catches freshly-filed,
    un-triaged, 0-reaction breakage — succeeded; None when no release date is known). A
    GitHub search secondary-rate-limit returns an `errors` payload with HTTP 200, so a single
    dropped query would otherwise look identical to a genuinely clean release.
    """
    repo = f"repo:{config.REPO_OWNER}/{config.REPO_NAME}"
    no_feat = "-label:enhancement"
    queries = []
    if release_date:
        since = f"created:>={release_date[:10]}"
        # Query #0: the broad, no-label recency sweep — the only search that surfaces
        # freshly-filed, un-triaged, 0-reaction breakage. (Tracked apart for coverage below.)
        queries.append(f"{repo} is:issue is:open {since} {no_feat} sort:created-desc")
        # Guaranteed-inclusion: one recency search per severity-critical label, so a severe
        # issue can't be dropped just because it's unpopular or sits past the broad cut. Repo
        # priority labels are reaction-flat on a fresh release, so sort these by recency too;
        # aged ones that still matter resurface via the most-reacted search below.
        for lbl in _GUARANTEED_LABELS:
            queries.append(f"{repo} is:issue is:open {since} {_label_q(lbl)} {no_feat} sort:created-desc")
    else:
        # No release date known: rank the top priority labels by reactions (aged issues have
        # had time to accumulate them). P0 first so the most-severe is guaranteed in.
        queries.append(f"{repo} is:issue is:open {_label_q('P0')} {no_feat} sort:reactions-+1-desc")
        queries.append(f"{repo} is:issue is:open {_label_q('P1')} {no_feat} sort:reactions-+1-desc")
    queries.append(f"{repo} is:issue is:open {no_feat} sort:reactions-+1-desc")

    # Run the searches concurrently — the queries are independent, and up to 11 sequential
    # GraphQL round-trips dominated collect wall-time (the reason COLLECT_TIMEOUT_S sits at
    # 480s). parallel_fetch returns results POSITION-ALIGNED with `queries`, so aggregation
    # walks the ORIGINAL query order and coverage counts one outcome per query occurrence —
    # dedup winners, coverage counts, and the final ranking are identical to the serial path
    # (and correct even if two queries were ever identical). max_workers stays low for
    # GitHub's search secondary rate limit; per-call retries live inside search_issues,
    # and a query that fails (None, or an unexpected raise → None) counts as dropped.
    results = parallel_fetch(lambda q: search_issues(q, limit), queries, max_workers=3)

    seen, issues, any_ok = set(), [], False
    ok_count, broad_ok = 0, None
    for idx, q in enumerate(queries):
        nodes = results[idx]
        # Query #1 in the post-release window is the broad, no-label recency sweep — the only
        # search that surfaces un-triaged, un-thumbed, freshly-filed breakage. Track it apart.
        if release_date and idx == 0:
            broad_ok = nodes is not None
        if nodes is None:
            continue
        any_ok = True
        ok_count += 1
        for node in nodes:
            num = node.get("number")
            if num is None or num in seen:
                continue
            labels = [l.get("name", "") for l in (node.get("labels") or {}).get("nodes", [])]
            if "stale" in labels:
                continue
            if is_feature(node.get("title", ""), labels):
                continue
            seen.add(num)
            issues.append(normalize_node(node, release_date, version))

    if coverage is not None:
        coverage["queries_total"] = len(queries)
        coverage["queries_ok"] = ok_count
        coverage["broad_ok"] = broad_ok

    if not any_ok:
        return None  # API totally unavailable
    issues.sort(key=rank_key)
    return issues
