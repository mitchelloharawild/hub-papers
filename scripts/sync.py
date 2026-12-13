#!/usr/bin/env python3
"""Sync the hub's submodule pins with papers.yml and the papers' GitHub releases.

Commands (run from the repository root):

  resolve [--out pins.json]
      papers.yml + recorded pins + GitHub releases -> pins.json (target pins).
  pins-from-tree [--out pins.json] [--offline]
      pins.json with target = current, for local builds.
  apply --pins pins.json --outcome outcome.json [--no-push]
      Record the pins of papers that rendered: .gitmodules, gitlinks, commit, push.
  publish-outputs --pins pins.json --outcome outcome.json --outputs _outputs [--target SHA]
      Create a hub release <slug>/<tag> for each newly built set of outputs.

The contracts (file formats, outputs, exit codes) are fixed in the hub's
developer notes (interfaces). GitHub is only reached through the `gh` CLI, via
the function `gh` below.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

import yaml

PAPERS_FILE = "papers.yml"
SRC = "_src"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

RESERVED = {
    # names Quarto or GitHub Pages use at the site root
    "index", "about", "404", "search", "listings", "sitemap", "robots",
    "site_libs", "cname",
    # the version segment
    "v",
    # the hub's own top-level names
    "papers", "scripts", "templates", "tests", "requirements", "readme",
    "styles", "license",
}

FIELDS = {"repo", "slug", "file", "ref", "versions", "prereleases",
          "release-assets", "mode", "url", "metadata"}
RENDER_ONLY = {"file", "ref", "versions", "prereleases", "release-assets"}
LINK_ONLY = {"url"}

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


class HubError(Exception):
    """A hub problem: the command exits non-zero."""


class ConfigError(HubError):
    """papers.yml is invalid."""


class GhError(HubError):
    """A `gh` call failed (not a plain "not found")."""


class GhNotFound(GhError):
    """The GitHub API answered 404 (or 422 for an unknown commit ref)."""


# --------------------------------------------------------------------------
# Logging and outputs


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def warn(msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{msg}", file=sys.stderr)
    else:
        print(f"warning: {msg}", file=sys.stderr)


def set_outputs(**values) -> None:
    """Append key=value lines to $GITHUB_OUTPUT, if it is set."""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for key, value in values.items():
            if isinstance(value, bool):
                value = "true" if value else "false"
            f.write(f"{key}={'' if value is None else value}\n")


# --------------------------------------------------------------------------
# GitHub (the only way out to the network)


def gh(args: list[str], input: str | None = None) -> str:
    """Run `gh <args>` and return its stdout. Tests replace this function."""
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, input=input)
    except FileNotFoundError as e:
        raise GhError("the GitHub CLI `gh` is not installed") from e
    if p.returncode != 0:
        err = (p.stderr or p.stdout).strip()
        if "(HTTP 404)" in err or "release not found" in err.lower():
            raise GhNotFound(f"gh {' '.join(args[:2])}: {err}")
        raise GhError(f"gh {' '.join(args[:2])}: {err}")
    return p.stdout


def gh_api(path: str, *, paginate: bool = False, raw: bool = False):
    args = ["api", path]
    if paginate:
        args += ["--paginate", "--slurp"]
    if raw:
        args += ["-H", "Accept: application/vnd.github.sha"]
    out = gh(args)
    if raw:
        return out.strip()
    data = json.loads(out)
    if paginate:  # --slurp: a list of pages
        data = [item for page in data for item in page]
    return data


GITHUB_URL_BASE = "https://github.com"


def repo_url_base() -> str:
    """Where paper repos are cloned from: https://github.com.

    HUB_REPO_URL_BASE replaces it, for local rehearsals and tests only (e.g.
    file:///tmp/repos, holding <owner>/<name>.git). The workflows never set it.
    """
    return (os.environ.get("HUB_REPO_URL_BASE") or GITHUB_URL_BASE).rstrip("/")


def repo_url(repo: str) -> str:
    """Clone URL recorded for a paper repo."""
    return f"{repo_url_base()}/{repo}.git"


def repo_from_url(url: str | None) -> str | None:
    m = re.match(r"^" + re.escape(repo_url_base()) + r"/([\w.-]+/[\w.-]+?)(?:\.git)?/?$",
                 url or "")
    return m.group(1) if m else None


def q(tag: str) -> str:
    return urllib.parse.quote(tag, safe="")


class Releases:
    """Cached release data of one paper repo."""

    def __init__(self, repo: str):
        self.repo = repo
        data = gh_api(f"repos/{repo}/releases", paginate=True)
        self.all = [r for r in data if not r.get("draft")]
        self.by_tag = {r["tag_name"]: r for r in self.all}

    def eligible(self, prereleases: bool) -> list[dict]:
        return [r for r in self.all if prereleases or not r.get("prerelease")]

    def latest(self, prereleases: bool) -> dict | None:
        eligible = self.eligible(prereleases)
        if not eligible:
            return None
        if not prereleases:
            # Honour the release GitHub marks as "Latest" (the author can set it).
            try:
                tag = gh_api(f"repos/{self.repo}/releases/latest")["tag_name"]
                if tag in self.by_tag and not self.by_tag[tag].get("prerelease"):
                    return self.by_tag[tag]
            except GhNotFound:
                pass
        return max(eligible, key=release_order)


def release_order(r: dict):
    return (r.get("published_at") or r.get("created_at") or "", r.get("tag_name", ""))


_commit_cache: dict[tuple[str, str], str] = {}


def commit_for_tag(repo: str, tag: str) -> str:
    key = (repo, tag)
    if key not in _commit_cache:
        try:
            sha = gh_api(f"repos/{repo}/commits/{q('refs/tags/' + tag)}", raw=True)
        except GhError as e:
            if isinstance(e, GhNotFound) or "(HTTP 422)" in str(e):
                raise GhNotFound(f"tag {tag} of {repo} doesn't resolve to a commit") from e
            raise
        if not SHA_RE.match(sha):
            raise GhError(f"unexpected answer resolving {repo} {tag}: {sha[:100]!r}")
        _commit_cache[key] = sha
    return _commit_cache[key]


# --------------------------------------------------------------------------
# git


def git(*args: str, check: bool = True, input: str | None = None) -> subprocess.CompletedProcess:
    p = subprocess.run(["git", *args], capture_output=True, text=True, input=input)
    if check and p.returncode != 0:
        raise HubError(f"git {' '.join(args)} failed: {(p.stderr or p.stdout).strip()}")
    return p


def git_head() -> str | None:
    """SHA of HEAD, or None on an unborn branch (no commits yet)."""
    p = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def root_stems() -> set[str]:
    head = git_head()
    if head is None:
        return set()
    names = git("ls-tree", "--name-only", head).stdout.splitlines()
    return {n.split(".", 1)[0].lower() for n in names if n.split(".", 1)[0]}


def parse_gitmodules_list(text: str) -> dict[str, dict]:
    """`git config -z --list` output -> {name: {var: value}} in file order."""
    subs: dict[str, dict] = {}
    for item in text.split("\0"):
        if not item:
            continue
        key, _, value = item.partition("\n")
        if not key.startswith("submodule."):
            continue
        rest = key[len("submodule."):]
        name, dot, var = rest.rpartition(".")
        if not dot:
            continue
        subs.setdefault(name, {})[var] = value
    return subs


def read_gitmodules(rev: str | None = None) -> dict[str, dict]:
    """Submodules from the working tree's .gitmodules, or from <rev>'s."""
    if rev is None:
        if not Path(".gitmodules").exists():
            return {}
        p = git("config", "-f", ".gitmodules", "-z", "--list", check=False)
    else:
        if git("cat-file", "-e", f"{rev}:.gitmodules", check=False).returncode != 0:
            return {}
        p = git("config", "--blob", f"{rev}:.gitmodules", "-z", "--list", check=False)
    if p.returncode != 0:
        if p.stdout == "" and p.stderr.strip() == "":
            return {}
        raise HubError(f"can't read .gitmodules: {p.stderr.strip()}")
    return parse_gitmodules_list(p.stdout)


def read_gitlinks(rev: str | None = None) -> dict[str, str]:
    """{path: commit} of gitlinks under _src/, from the index or from <rev>."""
    links = {}
    if rev is None:
        out = git("ls-files", "-s", "-z", "--", SRC).stdout
        for item in out.split("\0"):
            if not item:
                continue
            meta, _, path = item.partition("\t")
            mode, sha, _stage = meta.split()
            if mode == "160000":
                links[path] = sha
    else:
        out = git("ls-tree", "-r", "-z", rev, "--", SRC).stdout
        for item in out.split("\0"):
            if not item:
                continue
            meta, _, path = item.partition("\t")
            mode, typ, sha = meta.split()
            if typ == "commit":
                links[path] = sha
    return links


def parse_src_path(path: str) -> tuple[str, str, str | None] | None:
    """_src/<slug>/latest -> (slug, 'latest', None); _src/<slug>/v/<tag> -> (slug, 'archived', tag)."""
    parts = path.split("/")
    if len(parts) < 3 or parts[0] != SRC:
        return None
    if len(parts) == 3 and parts[2] == "latest":
        return parts[1], "latest", None
    if len(parts) >= 4 and parts[2] == "v":
        return parts[1], "archived", "/".join(parts[3:])
    return None


def pin_name(slug: str, role: str, tag: str) -> str:
    # The submodule name mirrors its path under _src/. Naming latest `<slug>`
    # and archived ones `<slug>/<tag>` would nest their git dirs
    # (.git/modules/<slug>/<tag> inside .git/modules/<slug>), which git refuses.
    return f"{slug}/latest" if role == "latest" else f"{slug}/v/{tag}"


def pin_path(slug: str, role: str, tag: str) -> str:
    return f"{SRC}/{slug}/latest" if role == "latest" else f"{SRC}/{slug}/v/{tag}"


def make_pin(slug, role, tag, commit, url, released=None, release_url=None) -> dict:
    return {"name": pin_name(slug, role, tag), "path": pin_path(slug, role, tag),
            "role": role, "tag": tag, "commit": commit, "url": url,
            "released": released, "release_url": release_url}


def read_recorded(rev: str | None = None) -> dict[str, list[dict]]:
    """Pins recorded in the tree: {slug: [latest, archived...]}.

    Without `rev`: the working tree's .gitmodules and the index's gitlinks
    (works without checked-out submodules, and on an unborn branch). With
    `rev`: that commit's .gitmodules and tree.
    """
    subs = read_gitmodules(rev)
    links = read_gitlinks(rev)
    papers: dict[str, list[dict]] = {}
    seen_paths = set()
    for name, cfg in subs.items():
        path = cfg.get("path", "")
        parsed = parse_src_path(path)
        if parsed is None:
            if path.startswith(SRC + "/"):
                warn(f".gitmodules: submodule {name} has an unexpected path {path}; ignored")
            continue
        slug, role, ptag = parsed
        tag = cfg.get("tag") or ptag
        if path not in links:
            warn(f".gitmodules: submodule {name} has no recorded commit at {path}; ignored")
            continue
        if not tag:
            warn(f".gitmodules: submodule {name} has no tag; ignored")
            continue
        seen_paths.add(path)
        pin = make_pin(slug, role, tag, links[path], cfg.get("url"))
        papers.setdefault(slug, []).append(pin)
    for path in links:
        if path not in seen_paths:
            warn(f"gitlink {path} has no entry in .gitmodules; ignored")
    for slug, pins in papers.items():
        pins.sort(key=lambda p: p["role"] != "latest")  # stable: latest first
        if pins[0]["role"] != "latest":
            warn(f"{slug}: recorded archived versions but no latest; ignored")
            papers[slug] = []
    return {s: p for s, p in papers.items() if p}


# --------------------------------------------------------------------------
# papers.yml


def load_config(path: str = PAPERS_FILE) -> list[dict]:
    """Read and validate papers.yml. Returns normalised entries (render and link)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path} not found")
    except yaml.YAMLError as e:
        raise ConfigError(f"{path} isn't valid YAML: {e}")
    return validate_config(data, root_stems())


def check_slug(slug, reserved_extra=frozenset()) -> None:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise ConfigError(f"invalid slug {slug}: must match ^[a-z0-9][a-z0-9-]*$")
    if slug.lower() in RESERVED:
        raise ConfigError(f"invalid slug {slug}: reserved name")
    if slug.lower() in reserved_extra:
        raise ConfigError(f"invalid slug {slug}: reserved name (a file or folder at the hub's root)")


def validate_config(data, reserved_extra=frozenset()) -> list[dict]:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("papers.yml must be a mapping with a `papers` list")
    unknown = set(data) - {"papers"}
    if unknown:
        raise ConfigError(f"papers.yml: unknown top-level field(s): {', '.join(sorted(map(str, unknown)))}")
    papers = data.get("papers") or []
    if not isinstance(papers, list):
        raise ConfigError("papers.yml: `papers` must be a list")

    entries, slugs, repos = [], {}, {}
    for i, raw in enumerate(papers, 1):
        where = f"papers.yml entry {i}"
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}: must be a mapping")
        unknown = set(raw) - FIELDS
        if unknown:
            raise ConfigError(f"{where}: unknown field(s): {', '.join(sorted(map(str, unknown)))}")
        mode = raw.get("mode", "render")
        if mode not in ("render", "link"):
            raise ConfigError(f"{where}: mode must be render or link, not {mode!r}")
        repo = raw.get("repo")
        if repo is not None:
            if not isinstance(repo, str) or not REPO_RE.match(repo):
                raise ConfigError(f"{where}: repo must be owner/name, not {repo!r}")
            where = f"papers.yml entry {repo}"
        for key in ("file", "ref", "url"):
            if key in raw and not (isinstance(raw[key], str) and raw[key]):
                raise ConfigError(f"{where}: {key} must be a non-empty string")
        metadata = raw.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ConfigError(f"{where}: metadata must be a mapping")

        if mode == "link":
            bad = RENDER_ONLY & set(raw)
            if bad:
                raise ConfigError(f"{where}: field(s) {', '.join(sorted(bad))} not allowed with mode: link")
            if not raw.get("url"):
                raise ConfigError(f"{where}: a link entry needs url")
            if not metadata or not metadata.get("title"):
                raise ConfigError(f"{where}: a link entry needs metadata.title")
            slug = raw.get("slug")
            if slug is not None:
                check_slug(slug, reserved_extra)
            entry = {"mode": "link", "repo": repo, "slug": slug, "url": raw["url"],
                     "metadata": metadata}
        else:
            if repo is None:
                raise ConfigError(f"{where}: a render entry needs repo")
            bad = LINK_ONLY & set(raw)
            if bad:
                raise ConfigError(f"{where}: field(s) {', '.join(sorted(bad))} only allowed with mode: link")
            slug = raw.get("slug", repo.split("/", 1)[1])
            check_slug(slug, reserved_extra)
            versions = raw.get("versions", False)
            if versions is False or versions == "all":
                pass
            elif isinstance(versions, list) and all(isinstance(t, str) and t for t in versions):
                versions = list(dict.fromkeys(versions))
            else:
                raise ConfigError(f"{where}: versions must be false, all, or a list of tags")
            for key in ("prereleases", "release-assets"):
                if key in raw and not isinstance(raw[key], bool):
                    raise ConfigError(f"{where}: {key} must be true or false")
            entry = {"mode": "render", "repo": repo, "slug": slug,
                     "file": raw.get("file"), "ref": raw.get("ref"),
                     "versions": versions,
                     "prereleases": raw.get("prereleases", False),
                     "release_assets": raw.get("release-assets", False),
                     "metadata": metadata}

        if repo is not None:
            if repo.lower() in repos:
                raise ConfigError(f"papers.yml: repo {repo} appears twice")
            repos[repo.lower()] = True
        if entry["slug"] is not None:
            if entry["slug"] in slugs:
                raise ConfigError(f"papers.yml: slug {entry['slug']} appears twice")
            slugs[entry["slug"]] = True
        entries.append(entry)
    return entries


def pins_entry(entry: dict) -> dict:
    """The normalised entry as written to pins.json."""
    return {k: copy.deepcopy(entry[k]) for k in
            ("repo", "slug", "file", "ref", "versions", "prereleases",
             "release_assets", "metadata")}


# --------------------------------------------------------------------------
# resolve / pins-from-tree


def pin_key(p: dict) -> tuple[str, str]:
    return (p["path"], p["commit"])


def pins_differ(a: list[dict], b: list[dict]) -> bool:
    return {pin_key(p) for p in a} != {pin_key(p) for p in b}


def enrich(pins: list[dict], releases: Releases | None) -> None:
    for p in pins:
        r = releases.by_tag.get(p["tag"]) if releases else None
        p["released"] = r.get("published_at") if r else None
        p["release_url"] = r.get("html_url") if r else None


def resolve_paper(entry: dict, current: list[dict]) -> tuple[list[dict], bool]:
    """Target pins of one render entry, and whether it is unreleased."""
    slug, repo = entry["slug"], entry["repo"]
    url = repo_url(repo)
    rels = Releases(repo)
    enrich(current, rels)
    pre = entry["prereleases"]

    if entry["ref"]:
        latest = rels.by_tag.get(entry["ref"])
        if latest is None:
            raise ConfigError(f"{slug}: ref {entry['ref']} isn't a published release of {repo}")
    else:
        latest = rels.latest(pre)
        if latest is None:
            if current:
                warn(f"{slug}: {repo} has no published release; keeping its current pins")
            else:
                warn(f"{slug}: {repo} has no published release yet; not published")
            return copy.deepcopy(current), True

    versions = entry["versions"]
    if versions is False:
        archived = []
    elif versions == "all":
        archived = rels.eligible(pre)
        if entry["ref"]:  # held: newer releases aren't archived versions of it
            archived = [r for r in archived if release_order(r) <= release_order(latest)]
    else:
        archived = []
        for tag in versions:
            if tag not in rels.by_tag:
                raise ConfigError(f"{slug}: version {tag} isn't a published release of {repo}")
            archived.append(rels.by_tag[tag])
    archived = sorted({r["tag_name"]: r for r in archived
                       if r["tag_name"] != latest["tag_name"]}.values(), key=release_order)

    cur_latest = next((p for p in current if p["role"] == "latest"), None)
    cur_archived = {p["tag"]: p for p in current if p["role"] == "archived"}

    def pin_for(role: str, r: dict) -> dict:
        tag = r["tag_name"]
        api_commit = commit_for_tag(repo, tag)
        commit = api_commit
        if role == "archived":
            # archived versions never move; a new one starts where latest was
            prev = cur_archived.get(tag)
            if prev is None and cur_latest and cur_latest["tag"] == tag:
                prev = cur_latest
            if prev is not None and prev.get("url") == url:
                commit = prev["commit"]
                if commit != api_commit:
                    warn(f"{slug}: tag {tag} now points at {api_commit[:12]}; keeping {commit[:12]}")
        elif cur_latest and cur_latest["tag"] == tag and cur_latest["commit"] != api_commit:
            warn(f"{slug}: tag {tag} moved from {cur_latest['commit'][:12]} to {api_commit[:12]}")
        return make_pin(slug, role, tag, commit, url, r.get("published_at"), r.get("html_url"))

    target = [pin_for("latest", latest)] + [pin_for("archived", r) for r in archived]
    return target, False


def build_pins(entries: list[dict], offline: bool, from_tree: bool) -> dict:
    recorded = read_recorded()
    render = [e for e in entries if e["mode"] == "render"]
    papers, changed = {}, False
    for e in render:
        slug = e["slug"]
        current = copy.deepcopy(recorded.get(slug, []))
        if from_tree:
            if current and not offline:
                enrich(current, Releases(e["repo"]))
            else:
                enrich(current, None)
            target, unreleased = copy.deepcopy(current), not current
        else:
            target, unreleased = resolve_paper(e, current)
        if not unreleased and pins_differ(current, target):
            changed = True
        papers[slug] = {"repo": e["repo"], "url": repo_url(e["repo"]),
                        "entry": pins_entry(e), "unreleased": unreleased,
                        "current": current, "target": target}
        if not from_tree:
            log(f"{slug}: {describe(current)} -> {describe(target)}"
                + (" (unreleased)" if unreleased else ""))

    removed = [s for s in recorded if s not in papers]
    for slug in removed:
        current = copy.deepcopy(recorded[slug])
        enrich(current, None)
        url = current[0]["url"]
        papers[slug] = {"repo": repo_from_url(url), "url": url, "entry": None,
                        "unreleased": False, "current": current, "target": []}
        log(f"{slug}: removed from papers.yml")
    if removed:
        changed = True
    return {"base": git_head(), "changed": changed, "papers": papers, "removed": removed}


def describe(pins: list[dict]) -> str:
    if not pins:
        return "(none)"
    s = pins[0]["tag"]
    if len(pins) > 1:
        s += " + " + ", ".join(p["tag"] for p in pins[1:])
    return s


def write_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def cmd_resolve(args) -> int:
    entries = load_config()
    pins = build_pins(entries, offline=False, from_tree=False)
    write_json(args.out, pins)
    log(f"wrote {args.out}: changed={'true' if pins['changed'] else 'false'}")
    set_outputs(changed=pins["changed"])
    return 0


def cmd_pins_from_tree(args) -> int:
    entries = load_config()
    pins = build_pins(entries, offline=args.offline, from_tree=True)
    write_json(args.out, pins)
    return 0


# --------------------------------------------------------------------------
# apply


def load_outcome(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("papers", {}), dict):
            raise ValueError("not an outcome object")
        return data
    except (OSError, ValueError) as e:
        warn(f"can't read {path} ({e}); keeping every paper at its current pins")
        return None


def without_skipped(slug: str, target, skipped):
    """`target` minus the archived versions build.py skipped (by path and
    commit). They aren't recorded, so the next resolve targets them again."""
    if not isinstance(target, list) or not isinstance(skipped, list) or not skipped:
        return target
    drop = {(pin_path(slug, "archived", s["tag"]), s["commit"]) for s in skipped
            if isinstance(s, dict) and isinstance(s.get("tag"), str)
            and isinstance(s.get("commit"), str)}
    kept = [p for p in target
            if not (isinstance(p, dict) and (p.get("path"), p.get("commit")) in drop)]
    for p in target:
        if p not in kept:
            log(f"{slug}: {p.get('tag')} was skipped by the build; not recorded")
    return kept


def check_target(slug: str, entry: dict, target, current: list[dict]) -> list[dict] | None:
    """Validated copy of a paper's target pins, or None if any check fails."""
    def fail(msg):
        warn(f"{slug}: target pins rejected, keeping current pins: {msg}")
        return None

    if not isinstance(target, list) or not target:
        return fail("no target pins")
    repo = entry["repo"]
    url = repo_url(repo)
    # Recorded on main = checked when it was recorded. By tag and commit, not
    # path: when the latest becomes an archived version its path changes, and
    # if its tag has moved since, resolve keeps the recorded commit
    # (archived versions never move), which a new check would reject.
    on_main = {(p["commit"], p["tag"]) for p in current if p.get("url") == url}
    pins, tags = [], set()
    for i, p in enumerate(target):
        if not isinstance(p, dict):
            return fail("malformed pin")
        role, tag, commit = p.get("role"), p.get("tag"), p.get("commit")
        if role != ("latest" if i == 0 else "archived"):
            return fail("the first pin must be the only latest one")
        if not isinstance(tag, str) or not tag or tag in tags or ".." in tag or tag.startswith("/"):
            return fail(f"bad or repeated tag {tag!r}")
        tags.add(tag)
        if not isinstance(commit, str) or not SHA_RE.match(commit):
            return fail(f"bad commit {commit!r}")
        if p.get("path") != pin_path(slug, role, tag) or p.get("name") != pin_name(slug, role, tag):
            return fail(f"path or name of {tag} doesn't match {slug}")
        if p.get("url") != url:
            return fail(f"URL {p.get('url')} isn't {url} (papers.yml repo {repo})")
        pins.append(make_pin(slug, role, tag, commit, url, p.get("released"), p.get("release_url")))

    for p in pins:
        if (p["commit"], p["tag"]) in on_main:
            continue
        tag = p["tag"]
        try:
            rel = gh_api(f"repos/{repo}/releases/tags/{q(tag)}")
        except GhNotFound:
            return fail(f"{tag} isn't a release of {repo}")
        if rel.get("draft"):
            return fail(f"{tag} is a draft release")
        if rel.get("prerelease") and not (entry["prereleases"] or tag == entry["ref"]
                                          or (isinstance(entry["versions"], list)
                                              and tag in entry["versions"])):
            return fail(f"{tag} is a prerelease and prereleases are off")
        try:
            sha = commit_for_tag(repo, tag)
        except GhNotFound:
            return fail(f"tag {tag} of {repo} doesn't resolve to a commit")
        if sha != p["commit"]:
            return fail(f"{tag} resolves to {sha}, not {p['commit']}")
    return pins


def write_tree(final: dict[str, list[dict]]) -> None:
    """Make .gitmodules and the index's gitlinks under _src/ match `final`."""
    subs = read_gitmodules()
    links = read_gitlinks()
    wanted = {p["name"]: p for pins in final.values() for p in pins}
    wanted_paths = {p["path"] for p in wanted.values()}

    for name, cfg in subs.items():
        if cfg.get("path", "").startswith(SRC + "/") and (
                name not in wanted or wanted[name]["path"] != cfg.get("path")):
            git("config", "-f", ".gitmodules", "--remove-section", f"submodule.{name}")
    for name, p in wanted.items():
        have = subs.get(name, {}) if subs.get(name, {}).get("path") == p["path"] else {}
        for var, value in (("path", p["path"]), ("url", p["url"]),
                           ("shallow", "true"), ("tag", p["tag"])):
            if have.get(var) != value:
                git("config", "-f", ".gitmodules", f"submodule.{name}.{var}", value)

    for path in links:
        if path not in wanted_paths:
            git("update-index", "--force-remove", "--", path)
    for p in wanted.values():
        if links.get(p["path"]) != p["commit"]:
            git("update-index", "--add", "--cacheinfo", f"160000,{p['commit']},{p['path']}")

    gm = Path(".gitmodules")
    if gm.exists() and not gm.read_text(encoding="utf-8").strip():
        gm.unlink()
        git("rm", "--cached", "--quiet", "--ignore-unmatch", ".gitmodules")
    elif gm.exists():
        git("add", ".gitmodules")


def staged_paths() -> list[str]:
    return [x for x in git("diff", "--cached", "--name-only", "-z").stdout.split("\0") if x]


def commit_message(changes: list[tuple[str, list[dict], list[dict]]]) -> str:
    lines = []
    for slug, old, new in changes:
        lines.append(f"{slug}: {describe(old)} -> {describe(new)}")
    if len(changes) == 1 and changes[0][2]:
        subject = f"Update {changes[0][0]} to {changes[0][2][0]['tag']}"
    else:
        subject = "Sync papers"
    return subject + "\n\n" + "\n".join(lines) + "\n"


def git_identity_args() -> list[str]:
    args = []
    if git("config", "user.name", check=False).returncode != 0:
        args += ["-c", f"user.name={BOT_NAME}"]
    if git("config", "user.email", check=False).returncode != 0:
        args += ["-c", f"user.email={BOT_EMAIL}"]
    return args


def cmd_apply(args) -> int:
    try:
        return _apply(args)
    except HubError:
        # the workflow reads these outputs whatever happens
        head = git_head()
        set_outputs(superseded=False, committed=False, head=head or "")
        raise


def _apply(args) -> int:
    entries = load_config()
    render = {e["slug"]: e for e in entries if e["mode"] == "render"}
    try:
        with open(args.pins, encoding="utf-8") as f:
            pins = json.load(f)
    except (OSError, ValueError) as e:
        raise HubError(f"can't read {args.pins}: {e}")

    head = git_head()
    if head != pins.get("base"):
        log(f"main moved since {pins.get('base')} (now {head}): superseded, nothing applied")
        set_outputs(superseded=True, committed=False, head=head or "")
        return 0

    outcome = load_outcome(args.outcome)
    usable = outcome is not None and not outcome.get("fatal")
    statuses = (outcome or {}).get("papers") or {}
    recorded = read_recorded()
    pins_papers = pins.get("papers") or {}

    final: dict[str, list[dict]] = {}
    for slug in list(render) + [s for s in recorded if s not in render]:
        current = recorded.get(slug, [])
        if slug not in render:
            final[slug] = [] if usable else current  # removed from papers.yml
            continue
        result = (statuses.get(slug) or {}) if usable else {}
        if result.get("status") == "updated":
            target = without_skipped(slug, (pins_papers.get(slug) or {}).get("target"),
                                     result.get("skipped"))
            checked = check_target(slug, render[slug], target, current)
            final[slug] = checked if checked is not None else current
        else:
            final[slug] = current

    changes = []
    for slug, new in final.items():
        old = recorded.get(slug, [])
        sig = lambda ps: {(p["path"], p["commit"], p["tag"], p["url"]) for p in ps}
        if sig(old) != sig(new):
            changes.append((slug, old, new))

    other = [p for p in staged_paths() if p != ".gitmodules" and not p.startswith(SRC + "/")]
    if other:
        raise HubError(f"the index already has staged changes: {', '.join(other[:5])}")

    write_tree(final)
    if not staged_paths():
        log("nothing to commit: every paper stays at its recorded pins")
        set_outputs(superseded=False, committed=False, head=head or "")
        return 0

    msg = commit_message(changes) if changes else "Sync papers\n"
    git(*git_identity_args(), "commit", "--quiet", "-F", "-", input=msg)
    new_head = git_head()
    log(msg.splitlines()[0] + f" ({new_head})")

    if not args.no_push:
        branch = git("symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
        if not branch:
            raise HubError("can't push: HEAD is detached")
        p = git("push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", check=False)
        if p.returncode != 0:
            f = git("fetch", "--quiet", "origin", branch, check=False)
            remote = git("rev-parse", "--verify", "--quiet", "FETCH_HEAD", check=False).stdout.strip()
            if f.returncode == 0 and remote and remote != head:
                log(f"push rejected: {branch} moved to {remote}; superseded")
                set_outputs(superseded=True, committed=False, head=new_head)
                return 0
            raise HubError(f"git push failed: {p.stderr.strip()}")
    set_outputs(superseded=False, committed=True, head=new_head)
    return 0


# --------------------------------------------------------------------------
# publish-outputs


def release_exists(tag: str, repo_args: list[str]) -> bool:
    try:
        gh(["release", "view", tag, "--json", "tagName", *repo_args])
        return True
    except GhNotFound:
        return False


def release_notes(m: dict, outcome: dict | None, target: str) -> str:
    repo = m.get("repo") or "?"
    src = ("taken from the paper's own release" if m.get("source") == "paper-release"
           else "built by the hub")
    tool = (outcome or {}).get("toolchain") or {}
    quarto = m.get("quarto") or tool.get("quarto")
    tinytex = m.get("tinytex") or tool.get("tinytex")
    run_url = m.get("run_url") or (outcome or {}).get("run_url")
    lines = [
        f"Stored outputs (PDF, Word, …) of {repo} {m['tag']}, as published on the papers hub.",
        "",
        f"- Paper: [{repo}](https://github.com/{repo}) at "
        f"[{m['tag']}](https://github.com/{repo}/releases/tag/{urllib.parse.quote(m['tag'])}), "
        f"commit `{m['commit']}`",
        f"- Files: {src}",
        f"- Toolchain: Quarto {quarto or 'unknown'}, TinyTeX {tinytex or 'unknown'}",
        f"- Hub commit: `{target}`",
    ]
    if run_url:
        lines.append(f"- Run: {run_url}")
    lines += ["", "Delete this release to have the next run build these files again."]
    return "\n".join(lines) + "\n"


def cmd_publish_outputs(args) -> int:
    load_config()
    if not args.outcome or not Path(args.outcome).is_file():
        log("no outcome.json: nothing was built, so nothing to publish")
        return 0
    outcome = load_outcome(args.outcome)
    target = args.target or git_head()
    if not target:
        raise HubError("no commit to create releases at")
    recorded = read_recorded(target)
    repo_args = ["--repo", os.environ["GITHUB_REPOSITORY"]] if os.environ.get("GITHUB_REPOSITORY") else []
    root = Path(args.outputs)
    if not root.is_dir():
        log(f"{root}: no outputs to publish")
        return 0

    for manifest in sorted(root.rglob("hub-manifest.json")):
        folder = manifest.parent
        m = json.loads(manifest.read_text(encoding="utf-8"))
        slug, tag, commit = m.get("slug"), m.get("tag"), m.get("commit")
        if folder != root / str(slug) / str(tag):
            warn(f"{manifest}: slug/tag don't match its folder; skipped")
            continue
        if not any(p["tag"] == tag and p["commit"] == commit for p in recorded.get(slug, [])):
            log(f"{slug} {tag}: not published at {commit} on {target[:12]}; no release")
            continue
        rel_tag = f"{slug}/{tag}"
        if release_exists(rel_tag, repo_args):
            log(f"{rel_tag}: release exists; left as is")
            continue
        files = sorted(str(p) for p in folder.iterdir() if p.is_file())
        try:
            gh(["release", "create", rel_tag, *files, "--target", target,
                "--title", f"{slug} {tag}", "--notes", release_notes(m, outcome, target),
                "--latest=false", *repo_args])
        except GhError:
            if release_exists(rel_tag, repo_args):  # a parallel run got there first
                log(f"{rel_tag}: created by another run; left as is")
                continue
            raise
        log(f"{rel_tag}: release created with {len(files)} files")
    return 0


# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sync.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("resolve", help="papers.yml + releases -> pins.json")
    p.add_argument("--out", default="pins.json")
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("pins-from-tree", help="pins.json with target = current")
    p.add_argument("--out", default="pins.json")
    p.add_argument("--offline", action="store_true", help="don't call GitHub")
    p.set_defaults(func=cmd_pins_from_tree)

    p = sub.add_parser("apply", help="record the published pins and commit")
    p.add_argument("--pins", required=True)
    p.add_argument("--outcome", required=True)
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("publish-outputs", help="create hub releases from _outputs/")
    p.add_argument("--pins", required=True)
    p.add_argument("--outcome")
    p.add_argument("--outputs", default="_outputs")
    p.add_argument("--target")
    p.set_defaults(func=cmd_publish_outputs)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except HubError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
