"""Tests for scripts/sync.py. No network: GitHub is a fake behind sync.gh."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import sync  # noqa: E402


def sha(n) -> str:
    return f"{n:040x}"


def run(*args, cwd=None):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if p.returncode:
        raise AssertionError(f"{args} failed: {p.stderr}")
    return p.stdout


GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


class FakeGitHub:
    """Answers the `gh` calls sync.py makes, from in-memory release data."""

    def __init__(self):
        self.repos = {}      # repo -> list of release dicts (oldest first)
        self.latest = {}     # repo -> tag GitHub marks as latest (optional)
        self.hub_releases = set()
        self.created = []
        self.calls = []

    def release(self, repo, tag, commit, *, prerelease=False, draft=False, day=1):
        self.repos.setdefault(repo, []).append({
            "tag_name": tag, "commit": commit, "prerelease": prerelease, "draft": draft,
            "published_at": None if draft else f"2026-01-{day:02d}T00:00:00Z",
            "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
        })

    def _nf(self):
        raise sync.GhNotFound("gh: Not Found (HTTP 404)")

    def __call__(self, args, input=None):
        self.calls.append(args)
        if args[0] == "release":
            tag = args[2]
            if args[1] == "view":
                return "{}" if tag in self.hub_releases else self._nf()
            if args[1] == "create":
                self.hub_releases.add(tag)
                self.created.append(args)
                return ""
        assert args[0] == "api", args
        path = args[1]
        parts = path.split("/")
        repo = "/".join(parts[1:3])
        rels = self.repos.get(repo)
        if rels is None:
            return self._nf()
        rest = parts[3:]
        if rest == ["releases"]:
            page = [{k: v for k, v in r.items() if k != "commit"} for r in reversed(rels)]
            return json.dumps([page])
        public = [r for r in rels if not r["draft"]]
        if rest == ["releases", "latest"]:
            cands = [r for r in public if not r["prerelease"]]
            if repo in self.latest:
                cands = [r for r in cands if r["tag_name"] == self.latest[repo]]
            if not cands:
                return self._nf()
            return json.dumps(max(cands, key=lambda r: r["published_at"]))
        if rest[:2] == ["releases", "tags"]:
            tag = sync.urllib.parse.unquote(rest[2])
            for r in public:
                if r["tag_name"] == tag:
                    return json.dumps(r)
            return self._nf()
        if rest[0] == "commits":
            ref = sync.urllib.parse.unquote(rest[1])
            assert ref.startswith("refs/tags/")
            for r in rels:
                if r["tag_name"] == ref[len("refs/tags/"):]:
                    return r["commit"] + "\n"
            raise sync.GhError("gh: No commit found (HTTP 422)")
        raise AssertionError(f"unexpected gh call {args}")


class HubRepo(unittest.TestCase):
    """A temporary hub repository as cwd, with a fake GitHub."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "hub"
        self.root.mkdir()
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GITHUB_OUTPUT", None)
        os.environ.pop("GITHUB_ACTIONS", None)
        os.environ.pop("GITHUB_REPOSITORY", None)
        run("git", "init", "-q", "-b", "main", cwd=self.root)
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        self.gh = FakeGitHub()
        p = mock.patch.object(sync, "gh", self.gh)
        p.start()
        self.addCleanup(p.stop)
        sync._commit_cache.clear()
        self.stderr = io.StringIO()
        r = contextlib.redirect_stderr(self.stderr)
        r.__enter__()
        self.addCleanup(r.__exit__, None, None, None)

    # helpers -------------------------------------------------------------

    def papers(self, text):
        (self.root / "papers.yml").write_text(text)

    def commit_papers(self, message):
        # not `commit -a`: it would also stage the gitlinks as deleted, since
        # the submodules aren't checked out
        run("git", "add", "papers.yml")
        run("git", "commit", "-q", "-m", message)

    def record(self, final, message="record"):
        """Commit pins {slug: [pin, ...]} as the hub's recorded state."""
        sync.write_tree(final)
        run("git", "add", "papers.yml", cwd=self.root)
        run("git", "commit", "-q", "--allow-empty", "-m", message, cwd=self.root)

    def resolve(self):
        return sync.build_pins(sync.load_config(), offline=False, from_tree=False)

    def outputs(self):
        path = Path(self.tmp.name) / "github_output"
        os.environ["GITHUB_OUTPUT"] = str(path)
        self.addCleanup(os.environ.pop, "GITHUB_OUTPUT", None)
        return path

    @staticmethod
    def read_outputs(path):
        return dict(line.split("=", 1) for line in path.read_text().splitlines())

    def pin(self, slug, role, tag, commit, repo):
        return sync.make_pin(slug, role, tag, commit, sync.repo_url(repo))


# ---------------------------------------------------------------------------


class TestValidation(unittest.TestCase):
    def check(self, papers, extra=frozenset()):
        return sync.validate_config({"papers": papers}, extra)

    def assertInvalid(self, papers, pattern, extra=frozenset()):
        with self.assertRaisesRegex(sync.ConfigError, pattern):
            self.check(papers, extra)

    def test_defaults_are_filled_in(self):
        (e,) = self.check([{"repo": "o/my-paper"}])
        self.assertEqual(e["slug"], "my-paper")
        self.assertEqual(sync.pins_entry(e), {
            "repo": "o/my-paper", "slug": "my-paper", "file": None, "ref": None,
            "versions": False, "prereleases": False, "release_assets": False,
            "metadata": None})

    def test_full_entry(self):
        (e,) = self.check([{"repo": "o/P_x", "slug": "px", "file": "paper.qmd",
                            "versions": ["v1", "v2"], "prereleases": True,
                            "release-assets": True, "metadata": {"a": 1}}])
        self.assertEqual(e["versions"], ["v1", "v2"])
        self.assertTrue(e["release_assets"])

    def test_unknown_field(self):
        self.assertInvalid([{"repo": "o/p", "version": "all"}], "unknown field.*version")

    def test_unknown_top_level(self):
        with self.assertRaisesRegex(sync.ConfigError, "unknown top-level"):
            sync.validate_config({"papers": [], "paper": []})

    def test_duplicate_slug(self):
        self.assertInvalid([{"repo": "o/a", "slug": "x"}, {"repo": "o/b", "slug": "x"}],
                           "slug x appears twice")

    def test_duplicate_slug_with_link(self):
        self.assertInvalid([{"repo": "o/x"},
                            {"mode": "link", "slug": "x", "url": "https://e.org",
                             "metadata": {"title": "T"}}], "slug x appears twice")

    def test_duplicate_repo(self):
        self.assertInvalid([{"repo": "o/a"}, {"repo": "O/A", "slug": "b"}], "repo O/A appears twice")

    def test_bad_slug(self):
        self.assertInvalid([{"repo": "o/a", "slug": "Bad"}], "invalid slug Bad")
        self.assertInvalid([{"repo": "o/a", "slug": "_x"}], "invalid slug _x")
        self.assertInvalid([{"repo": "o/a", "slug": "a.b"}], "invalid slug a.b")

    def test_bad_default_slug_from_repo_name(self):
        self.assertInvalid([{"repo": "o/My_Paper"}], "invalid slug My_Paper")
        self.check([{"repo": "o/My_Paper", "slug": "my-paper"}])

    def test_reserved_slug(self):
        for slug in ("index", "about", "404", "search", "site_libs", "v",
                     "papers", "scripts", "tests", "readme", "license"):
            if sync.SLUG_RE.match(slug):
                self.assertInvalid([{"repo": "o/a", "slug": slug}], f"invalid slug {slug}: reserved")

    def test_reserved_root_stems(self):
        self.assertInvalid([{"repo": "o/a", "slug": "notes"}], "reserved", {"notes"})

    def test_reserved_from_tracked_root_names(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, GIT_ENV):
            old = os.getcwd()
            try:
                os.chdir(d)
                run("git", "init", "-q", "-b", "main")
                Path("changelog.md").write_text("x")
                Path("papers.yml").write_text("papers:\n  - repo: o/changelog\n")
                # unborn: nothing tracked yet, so the name is free
                self.assertEqual(len(sync.load_config()), 1)
                run("git", "add", "changelog.md")
                run("git", "commit", "-q", "-m", "x")
                with self.assertRaisesRegex(sync.ConfigError, "invalid slug changelog: reserved"):
                    sync.load_config()
            finally:
                os.chdir(old)

    def test_bad_values(self):
        self.assertInvalid([{"repo": "o/a", "versions": True}], "versions")
        self.assertInvalid([{"repo": "o/a", "versions": [1]}], "versions")
        self.assertInvalid([{"repo": "o/a", "prereleases": "yes"}], "prereleases")
        self.assertInvalid([{"repo": "o/a", "release-assets": 1}], "release-assets")
        self.assertInvalid([{"repo": "o/a", "mode": "embed"}], "mode")
        self.assertInvalid([{"repo": "not a repo"}], "owner/name")
        self.assertInvalid([{"slug": "x"}], "needs repo")
        self.assertInvalid([{"repo": "o/a", "url": "https://e.org"}], "only allowed with mode: link")

    def test_link_entries(self):
        entries = self.check([
            {"repo": "o/thesis", "mode": "link", "url": "https://e.org/",
             "metadata": {"title": "T", "author": ["A"]}},
            {"mode": "link", "url": "https://e.org/2", "metadata": {"title": "U"}},
        ])
        self.assertEqual([e["mode"] for e in entries], ["link", "link"])
        self.assertIsNone(entries[0]["slug"])  # link entries get no slug by default
        self.assertInvalid([{"mode": "link", "metadata": {"title": "T"}}], "needs url")
        self.assertInvalid([{"mode": "link", "url": "u"}], "metadata.title")
        self.assertInvalid([{"mode": "link", "url": "u", "metadata": {"author": "x"}}], "metadata.title")
        self.assertInvalid([{"mode": "link", "url": "u", "metadata": {"title": "T"},
                             "versions": "all"}], "not allowed with mode: link")
        self.assertInvalid([{"mode": "link", "url": "u", "slug": "index",
                             "metadata": {"title": "T"}}], "reserved")

    def test_empty_file(self):
        self.assertEqual(sync.validate_config(None), [])

    def test_shipped_papers_yml_is_valid(self):
        path = Path(__file__).resolve().parent.parent / "papers.yml"
        import yaml
        entries = sync.validate_config(yaml.safe_load(path.read_text()))
        self.assertTrue(all(sync.SLUG_RE.match(e["slug"]) for e in entries if e["slug"]))


# ---------------------------------------------------------------------------


class TestResolve(HubRepo):
    def test_unborn_hub(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        pins = self.resolve()
        self.assertIsNone(pins["base"])
        self.assertTrue(pins["changed"])
        self.assertEqual(pins["papers"]["a"]["current"], [])

    def test_latest_only(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1), day=1)
        self.gh.release("o/a", "v2", sha(2), day=2)
        self.gh.release("o/a", "v3-rc", sha(3), day=3, prerelease=True)
        self.gh.release("o/a", "v4", sha(4), day=4, draft=True)
        run("git", "commit", "-q", "--allow-empty", "-m", "init")
        pins = self.resolve()
        p = pins["papers"]["a"]
        self.assertEqual(pins["base"], sync.git_head())
        self.assertFalse(p["unreleased"])
        self.assertEqual(p["target"], [{
            "name": "a/latest", "path": "_src/a/latest", "role": "latest", "tag": "v2",
            "commit": sha(2), "url": "https://github.com/o/a.git",
            "released": "2026-01-02T00:00:00Z",
            "release_url": "https://github.com/o/a/releases/tag/v2"}])
        self.assertTrue(pins["changed"])
        self.assertEqual(pins["removed"], [])

    def test_github_latest_marker_wins(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v2.0", sha(2), day=1)
        self.gh.release("o/a", "v1.1", sha(1), day=2)  # a backport, not marked latest
        self.gh.latest["o/a"] = "v2.0"
        self.assertEqual(self.resolve()["papers"]["a"]["target"][0]["tag"], "v2.0")

    def test_prereleases(self):
        self.papers("papers:\n  - repo: o/a\n    prereleases: true\n    versions: all\n")
        self.gh.release("o/a", "v1", sha(1), day=1)
        self.gh.release("o/a", "v2-rc", sha(2), day=2, prerelease=True)
        self.gh.release("o/a", "v3-draft", sha(3), day=3, draft=True)
        t = self.resolve()["papers"]["a"]["target"]
        self.assertEqual([(p["role"], p["tag"]) for p in t], [("latest", "v2-rc"), ("archived", "v1")])

    def test_only_prereleases_is_unreleased_without_flag(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1-rc", sha(1), prerelease=True)
        p = self.resolve()["papers"]["a"]
        self.assertTrue(p["unreleased"])
        self.assertEqual(p["target"], [])

    def test_versions_all(self):
        self.papers("papers:\n  - repo: o/a\n    versions: all\n")
        self.gh.release("o/a", "v1", sha(1), day=1)
        self.gh.release("o/a", "v2-rc", sha(2), day=2, prerelease=True)
        self.gh.release("o/a", "v3", sha(3), day=3)
        self.gh.release("o/a", "v4", sha(4), day=4)
        t = self.resolve()["papers"]["a"]["target"]
        self.assertEqual([(p["name"], p["path"], p["commit"]) for p in t], [
            ("a/latest", "_src/a/latest", sha(4)),
            ("a/v/v1", "_src/a/v/v1", sha(1)),
            ("a/v/v3", "_src/a/v/v3", sha(3))])

    def test_versions_list(self):
        self.papers("papers:\n  - repo: o/a\n    versions: [v3, v1]\n")
        for i in range(1, 5):
            self.gh.release("o/a", f"v{i}", sha(i), day=i)
        t = self.resolve()["papers"]["a"]["target"]
        self.assertEqual([p["tag"] for p in t], ["v4", "v1", "v3"])  # release order

    def test_versions_list_unknown_tag(self):
        self.papers("papers:\n  - repo: o/a\n    versions: [v9]\n")
        self.gh.release("o/a", "v1", sha(1))
        with self.assertRaisesRegex(sync.ConfigError, "v9 isn't a published release"):
            self.resolve()

    def test_ref(self):
        self.papers("papers:\n  - repo: o/a\n    ref: v2\n    versions: all\n")
        for i in range(1, 5):
            self.gh.release("o/a", f"v{i}", sha(i), day=i)
        t = self.resolve()["papers"]["a"]["target"]
        self.assertEqual([p["tag"] for p in t], ["v2", "v1"])

    def test_ref_unknown(self):
        self.papers("papers:\n  - repo: o/a\n    ref: v9\n")
        self.gh.release("o/a", "v1", sha(1))
        with self.assertRaisesRegex(sync.ConfigError, "ref v9"):
            self.resolve()

    def test_unreleased_never_published(self):
        self.papers("papers:\n  - repo: o/a\n  - repo: o/b\n")
        self.gh.repos["o/a"] = []
        self.gh.release("o/b", "v1", sha(1))
        self.record({"b": [self.pin("b", "latest", "v1", sha(1), "o/b")]})
        pins = self.resolve()
        a = pins["papers"]["a"]
        self.assertTrue(a["unreleased"])
        self.assertEqual((a["current"], a["target"]), ([], []))
        self.assertFalse(pins["changed"])
        self.assertIn("no published release", self.stderr.getvalue())

    def test_unreleased_previously_published(self):
        self.papers("papers:\n  - repo: o/a\n    versions: all\n")
        cur = [self.pin("a", "latest", "v2", sha(2), "o/a"),
               self.pin("a", "archived", "v1", sha(1), "o/a")]
        self.record({"a": cur})
        self.gh.repos["o/a"] = []  # releases deleted
        pins = self.resolve()
        a = pins["papers"]["a"]
        self.assertTrue(a["unreleased"])
        self.assertEqual(a["target"], a["current"])
        self.assertEqual({p["tag"] for p in a["target"]}, {"v1", "v2"})
        self.assertFalse(pins["changed"])

    def test_api_error_is_not_unreleased(self):
        self.papers("papers:\n  - repo: o/a\n")
        with mock.patch.object(sync, "gh", side_effect=sync.GhError("HTTP 500")):
            with self.assertRaises(sync.GhError):
                self.resolve()
        # a missing repo (404) is an error too, not "no release"
        with self.assertRaises(sync.GhNotFound):
            self.resolve()

    def test_unchanged(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")]})
        pins = self.resolve()
        self.assertFalse(pins["changed"])
        cur = pins["papers"]["a"]["current"][0]
        self.assertEqual(cur["released"], "2026-01-01T00:00:00Z")
        self.assertEqual(cur["url"], "https://github.com/o/a.git")

    def test_new_release_archives_old_latest(self):
        self.papers("papers:\n  - repo: o/a\n    versions: all\n")
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")]})
        # v1's tag has since been moved: the archive starts where latest was
        self.gh.release("o/a", "v1", sha(11), day=1)
        self.gh.release("o/a", "v2", sha(2), day=2)
        pins = self.resolve()
        t = pins["papers"]["a"]["target"]
        self.assertEqual([(p["path"], p["commit"]) for p in t],
                         [("_src/a/latest", sha(2)), ("_src/a/v/v1", sha(1))])
        self.assertTrue(pins["changed"])
        self.assertIn("keeping", self.stderr.getvalue())

    def test_new_release_without_versions(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")]})
        self.gh.release("o/a", "v1", sha(1), day=1)
        self.gh.release("o/a", "v2", sha(2), day=2)
        t = self.resolve()["papers"]["a"]["target"]
        self.assertEqual([p["tag"] for p in t], ["v2"])

    def test_archived_versions_never_move(self):
        self.papers("papers:\n  - repo: o/a\n    versions: all\n")
        self.record({"a": [self.pin("a", "latest", "v2", sha(2), "o/a"),
                           self.pin("a", "archived", "v1", sha(1), "o/a")]})
        self.gh.release("o/a", "v1", sha(99), day=1)
        self.gh.release("o/a", "v2", sha(2), day=2)
        pins = self.resolve()
        self.assertFalse(pins["changed"])
        self.assertIn("now points at", self.stderr.getvalue())

    def test_version_removed(self):
        self.papers("papers:\n  - repo: o/a\n    versions: [v2]\n")
        self.record({"a": [self.pin("a", "latest", "v3", sha(3), "o/a"),
                           self.pin("a", "archived", "v1", sha(1), "o/a"),
                           self.pin("a", "archived", "v2", sha(2), "o/a")]})
        for i in (1, 2, 3):
            self.gh.release("o/a", f"v{i}", sha(i), day=i)
        pins = self.resolve()
        self.assertEqual([p["tag"] for p in pins["papers"]["a"]["target"]], ["v3", "v2"])
        self.assertTrue(pins["changed"])

    def test_removal(self):
        self.papers("papers:\n  - repo: o/a\n  - repo: o/b\n")
        self.gh.release("o/a", "v1", sha(1))
        self.gh.release("o/b", "v1", sha(2))
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")],
                     "b": [self.pin("b", "latest", "v1", sha(2), "o/b")]})
        self.papers("papers:\n  - repo: o/a\n")
        pins = self.resolve()
        self.assertEqual(pins["removed"], ["b"])
        b = pins["papers"]["b"]
        self.assertEqual((b["target"], b["entry"], b["repo"]), ([], None, "o/b"))
        self.assertEqual(len(b["current"]), 1)
        self.assertTrue(pins["changed"])

    def test_link_entries_not_in_pins(self):
        self.papers("papers:\n  - repo: o/thesis\n    mode: link\n    url: https://e.org\n"
                    "    metadata: {title: T}\n")
        pins = self.resolve()
        self.assertEqual(pins["papers"], {})
        self.assertFalse(pins["changed"])

    def test_cli_resolve_and_output(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        out = self.outputs()
        self.assertEqual(sync.main(["resolve", "--out", "p.json"]), 0)
        self.assertEqual(self.read_outputs(out), {"changed": "true"})
        self.assertEqual(json.loads(Path("p.json").read_text())["papers"]["a"]["target"][0]["tag"], "v1")

    def test_cli_invalid_papers_yml_fails(self):
        self.papers("papers:\n  - repo: o/a\n    slug: index\n")
        self.assertEqual(sync.main(["resolve", "--out", "p.json"]), 1)
        self.assertIn("invalid slug index: reserved", self.stderr.getvalue())
        self.assertFalse(Path("p.json").exists())

    def test_reads_gitlinks_without_checkout(self):
        # recorded pins come from .gitmodules + gitlinks; _src/ isn't checked out
        self.papers("papers:\n  - repo: o/a\n")
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")]})
        self.assertFalse((self.root / "_src/a/latest/.git").exists())
        self.assertEqual(sync.read_recorded()["a"][0]["commit"], sha(1))


class TestPinsFromTree(HubRepo):
    def test_offline(self):
        self.papers("papers:\n  - repo: o/a\n  - repo: o/new\n")
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")],
                     "gone": [self.pin("gone", "latest", "v1", sha(5), "o/gone")]})
        self.assertEqual(sync.main(["pins-from-tree", "--offline", "--out", "p.json"]), 0)
        self.assertEqual(self.gh.calls, [])
        pins = json.loads(Path("p.json").read_text())
        a, new = pins["papers"]["a"], pins["papers"]["new"]
        self.assertEqual(a["target"], a["current"])
        self.assertIsNone(a["target"][0]["released"])
        self.assertFalse(a["unreleased"])
        self.assertTrue(new["unreleased"])
        self.assertEqual(pins["removed"], ["gone"])
        self.assertEqual(pins["papers"]["gone"]["target"], [])

    def test_online_fills_release_dates(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        self.gh.release("o/a", "v2", sha(2), day=2)
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")]})
        pins = sync.build_pins(sync.load_config(), offline=False, from_tree=True)
        t = pins["papers"]["a"]["target"]
        self.assertEqual((t[0]["tag"], t[0]["released"]), ("v1", "2026-01-01T00:00:00Z"))
        self.assertFalse(pins["changed"])


# ---------------------------------------------------------------------------


class TestApply(HubRepo):
    def setUp(self):
        super().setUp()
        self.papers("papers:\n  - repo: o/a\n    versions: all\n  - repo: o/b\n")
        self.gh.release("o/a", "v1", sha(1), day=1)
        self.gh.release("o/b", "v1", sha(21), day=1)
        self.record({"a": [self.pin("a", "latest", "v1", sha(1), "o/a")],
                     "b": [self.pin("b", "latest", "v1", sha(21), "o/b")]})
        self.gh.release("o/a", "v2", sha(2), day=2)
        self.gh.release("o/b", "v2", sha(22), day=2)
        self.pins = self.resolve()
        self.base = sync.git_head()

    def apply(self, statuses=None, pins=None, outcome=True):
        Path("pins.json").write_text(json.dumps(pins or self.pins))
        if outcome is True:
            Path("outcome.json").write_text(json.dumps(
                {"fatal": None, "papers": {s: {"status": v} for s, v in (statuses or {}).items()}}))
        elif isinstance(outcome, str):
            Path("outcome.json").write_text(outcome)
        out = self.outputs()
        rc = sync.main(["apply", "--pins", "pins.json", "--outcome", "outcome.json", "--no-push"])
        return rc, self.read_outputs(out)

    def recorded(self):
        return {s: [(p["path"], p["commit"], p["tag"]) for p in ps]
                for s, ps in sync.read_recorded("HEAD").items()}

    def test_updated_and_held(self):
        rc, out = self.apply({"a": "updated", "b": "held"})
        self.assertEqual(rc, 0)
        head = sync.git_head()
        self.assertNotEqual(head, self.base)
        self.assertEqual(out, {"superseded": "false", "committed": "true", "head": head})
        self.assertEqual(self.recorded(), {
            "a": [("_src/a/latest", sha(2), "v2"), ("_src/a/v/v1", sha(1), "v1")],
            "b": [("_src/b/latest", sha(21), "v1")]})
        msg = run("git", "log", "-1", "--format=%B")
        self.assertTrue(msg.startswith("Update a to v2\n"), msg)

    def test_several_updated(self):
        self.apply({"a": "updated", "b": "updated"})
        self.assertEqual(run("git", "log", "-1", "--format=%s").strip(), "Sync papers")
        self.assertEqual(self.recorded()["b"], [("_src/b/latest", sha(22), "v2")])

    def test_dropped_and_unchanged_keep_current(self):
        rc, out = self.apply({"a": "dropped", "b": "unchanged"})
        self.assertEqual(out, {"superseded": "false", "committed": "false", "head": self.base})
        self.assertEqual(sync.git_head(), self.base)

    def test_missing_outcome(self):
        self.papers("papers:\n  - repo: o/a\n    versions: all\n")  # b removed too
        self.commit_papers("remove b")
        self.pins = self.resolve()
        head = sync.git_head()
        rc, out = self.apply(outcome=False)
        self.assertEqual((rc, out["committed"]), (0, "false"))
        self.assertEqual(sync.git_head(), head)
        rc, out = self.apply(outcome="{not json")
        self.assertEqual((rc, out["committed"]), (0, "false"))

    def test_removal(self):
        self.papers("papers:\n  - repo: o/a\n    versions: all\n")
        self.commit_papers("remove b")
        self.pins = self.resolve()
        rc, out = self.apply({"a": "held"})
        self.assertEqual(out["committed"], "true")
        self.assertEqual(set(self.recorded()), {"a"})
        self.assertNotIn('submodule "b', run("git", "show", "HEAD:.gitmodules"))
        self.assertEqual(run("git", "log", "-1", "--format=%s").strip(), "Sync papers")

    def test_superseded(self):
        run("git", "commit", "-q", "--allow-empty", "-m", "someone else")
        rc, out = self.apply({"a": "updated"})
        self.assertEqual(rc, 0)
        self.assertEqual(out, {"superseded": "true", "committed": "false", "head": sync.git_head()})

    def forge(self, **changes):
        pins = json.loads(json.dumps(self.pins))
        pins["papers"]["a"]["target"][0].update(changes)
        return pins

    def test_forged_commit_rejected(self):
        rc, out = self.apply({"a": "updated", "b": "updated"}, pins=self.forge(commit=sha(666)))
        self.assertEqual(rc, 0)
        rec = self.recorded()
        self.assertEqual(rec["a"], [("_src/a/latest", sha(1), "v1")])     # held back
        self.assertEqual(rec["b"], [("_src/b/latest", sha(22), "v2")])    # others go on
        self.assertIn("rejected", self.stderr.getvalue())

    def test_forged_url_rejected(self):
        self.apply({"a": "updated"}, pins=self.forge(url="https://github.com/evil/a.git"))
        self.assertEqual(self.recorded()["a"], [("_src/a/latest", sha(1), "v1")])

    def test_forged_tag_rejected(self):
        pins = self.forge(tag="v9")
        self.apply({"a": "updated"}, pins=pins)
        self.assertEqual(self.recorded()["a"], [("_src/a/latest", sha(1), "v1")])

    def test_forged_path_rejected(self):
        self.apply({"a": "updated"}, pins=self.forge(path="_src/b/latest"))
        self.assertEqual(self.recorded()["a"], [("_src/a/latest", sha(1), "v1")])

    def test_forged_current_ignored(self):
        # "current" in pins.json isn't trusted: current pins come from the tree
        pins = json.loads(json.dumps(self.pins))
        pins["papers"]["b"]["current"][0]["commit"] = sha(666)
        self.apply({"b": "held"}, pins=pins)
        self.assertEqual(sync.git_head(), self.base)

    def test_draft_or_prerelease_rejected(self):
        self.gh.repos["o/b"][-1]["prerelease"] = True
        self.apply({"b": "updated"})
        self.assertEqual(self.recorded()["b"], [("_src/b/latest", sha(21), "v1")])

    def test_only_new_pins_are_checked(self):
        self.gh.calls.clear()
        self.apply({"a": "updated"})
        paths = [c[1] for c in self.gh.calls if c[0] == "api"]
        self.assertTrue(all("o/a" in p for p in paths), paths)
        self.assertTrue(any("releases/tags/v2" in p for p in paths))
        # v1 (archived from latest) isn't: its tag and commit are on main
        self.assertFalse(any("releases/tags/v1" in p for p in paths))

    def test_old_latest_archived_after_its_tag_moved(self):
        # resolve keeps an archived version at its recorded commit when the
        # tag moved; apply must accept that pin rather than hold the paper
        self.gh.repos["o/a"][0]["commit"] = sha(99)
        sync._commit_cache.clear()
        pins = self.resolve()
        self.assertEqual([(p["tag"], p["commit"]) for p in pins["papers"]["a"]["target"]],
                         [("v2", sha(2)), ("v1", sha(1))])
        rc, _ = self.apply({"a": "updated"}, pins=pins)
        self.assertEqual(rc, 0)
        self.assertEqual(self.recorded()["a"], [("_src/a/latest", sha(2), "v2"),
                                                ("_src/a/v/v1", sha(1), "v1")])

    def skipped_outcome(self, *skipped):
        return json.dumps({"fatal": None, "papers": {"a": {
            "status": "updated", "skipped": [{"tag": t, "commit": c, "error": "stale"}
                                             for t, c in skipped]}}})

    def test_skipped_versions_not_recorded(self):
        # v2 failed when it was new; v3 fixed it and v2 became an archived
        # version that build.py skipped
        self.gh.release("o/a", "v3", sha(3), day=3)
        pins = self.resolve()
        self.assertEqual([p["tag"] for p in pins["papers"]["a"]["target"]], ["v3", "v1", "v2"])
        self.gh.calls.clear()
        rc, out = self.apply(pins=pins, outcome=self.skipped_outcome(("v2", sha(2))))
        self.assertEqual((rc, out["committed"]), (0, "true"))
        self.assertEqual(self.recorded()["a"], [("_src/a/latest", sha(3), "v3"),
                                                ("_src/a/v/v1", sha(1), "v1")])
        self.assertIn("v2 was skipped", self.stderr.getvalue())
        paths = [c[1] for c in self.gh.calls if c[0] == "api"]
        self.assertTrue(any("releases/tags/v3" in p for p in paths))   # still checked
        self.assertFalse(any("releases/tags/v2" in p for p in paths))  # not recorded
        # the next resolve targets v2 again, so it is retried every run
        again = self.resolve()
        self.assertTrue(again["changed"])
        self.assertEqual([p["tag"] for p in again["papers"]["a"]["target"]], ["v3", "v1", "v2"])

    def test_skipped_matches_path_and_commit(self):
        self.gh.release("o/a", "v3", sha(3), day=3)
        pins = self.resolve()
        # a wrong commit, or the latest's tag, removes nothing
        self.apply(pins=pins, outcome=self.skipped_outcome(("v2", sha(9)), ("v3", sha(3))))
        self.assertEqual([t for _, _, t in self.recorded()["a"]], ["v3", "v1", "v2"])

    def test_others_still_checked_with_skipped(self):
        self.gh.release("o/a", "v3", sha(3), day=3)
        pins = self.resolve()
        pins["papers"]["a"]["target"][0]["commit"] = sha(666)  # forged latest
        self.apply(pins=pins, outcome=self.skipped_outcome(("v2", sha(2))))
        self.assertEqual(self.recorded()["a"], [("_src/a/latest", sha(1), "v1")])

    def test_api_failure_is_an_error(self):
        Path("pins.json").write_text(json.dumps(self.pins))
        Path("outcome.json").write_text(json.dumps({"papers": {"a": {"status": "updated"}}}))
        with mock.patch.object(sync, "gh", side_effect=sync.GhError("HTTP 502")):
            self.assertEqual(sync.main(["apply", "--pins", "pins.json",
                                        "--outcome", "outcome.json", "--no-push"]), 1)

    def test_outputs_written_on_failure(self):
        out = self.outputs()
        self.assertEqual(sync.main(["apply", "--pins", "missing.json",
                                    "--outcome", "outcome.json", "--no-push"]), 1)
        self.assertEqual(self.read_outputs(out),
                         {"superseded": "false", "committed": "false", "head": self.base})

    def test_fatal_outcome_keeps_everything(self):
        self.apply(outcome=json.dumps({"fatal": "engine block failed", "papers": {}}))
        self.assertEqual(sync.git_head(), self.base)


class TestApplyUnborn(HubRepo):
    def test_first_paper_on_unborn_branch(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        pins = self.resolve()
        self.assertIsNone(pins["base"])
        Path("pins.json").write_text(json.dumps(pins))
        Path("outcome.json").write_text(json.dumps({"papers": {"a": {"status": "updated"}}}))
        out = self.outputs()
        self.assertEqual(sync.main(["apply", "--pins", "pins.json", "--outcome",
                                    "outcome.json", "--no-push"]), 0)
        o = self.read_outputs(out)
        self.assertEqual(o["committed"], "true")
        self.assertEqual(run("git", "ls-tree", "HEAD", "_src/a/latest").split()[:3],
                         ["160000", "commit", sha(1)])

    def test_other_staged_changes_refused(self):
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        pins = self.resolve()
        run("git", "add", "papers.yml")
        Path("pins.json").write_text(json.dumps(pins))
        Path("outcome.json").write_text(json.dumps({"papers": {"a": {"status": "updated"}}}))
        self.assertEqual(sync.main(["apply", "--pins", "pins.json", "--outcome",
                                    "outcome.json", "--no-push"]), 1)
        self.assertIn("staged changes", self.stderr.getvalue())


class TestRealSubmodules(HubRepo):
    """.gitmodules and gitlinks written by apply work with real git submodules."""

    def make_paper(self, name, tags):
        path = Path(self.tmp.name) / name
        path.mkdir()
        run("git", "init", "-q", "-b", "main", cwd=path)
        commits = {}
        for tag in tags:
            (path / "index.qmd").write_text(f"# {tag}\n")
            run("git", "add", ".", cwd=path)
            run("git", "commit", "-q", "-m", tag, cwd=path)
            run("git", "tag", tag, cwd=path)
            commits[tag] = run("git", "rev-parse", "HEAD", cwd=path).strip()
        return path, commits

    def test_gitmodules_and_gitlinks(self):
        paper, commits = self.make_paper("paper", ["v1.0.0", "v1.1.0", "v1.2.0"])
        urls = {"o/other-paper": paper.as_uri()}
        p = mock.patch.object(sync, "repo_url", lambda repo: urls[repo])
        p.start()
        self.addCleanup(p.stop)
        for day, tag in enumerate(commits, 1):
            self.gh.release("o/other-paper", tag, commits[tag], day=day)
        self.papers("papers:\n  - repo: o/other-paper\n    slug: other\n    versions: all\n")
        run("git", "add", "papers.yml")
        run("git", "commit", "-q", "-m", "add paper")

        pins = self.resolve()
        Path("pins.json").write_text(json.dumps(pins))
        Path("outcome.json").write_text(json.dumps({"papers": {"other": {"status": "updated"}}}))
        self.assertEqual(sync.main(["apply", "--pins", "pins.json", "--outcome",
                                    "outcome.json", "--no-push"]), 0)

        def cfg(key):
            return run("git", "config", "-f", ".gitmodules", key).strip()
        self.assertEqual(cfg("submodule.other/latest.path"), "_src/other/latest")
        self.assertEqual(cfg("submodule.other/latest.url"), paper.as_uri())
        self.assertEqual(cfg("submodule.other/latest.shallow"), "true")
        self.assertEqual(cfg("submodule.other/latest.tag"), "v1.2.0")
        self.assertEqual(cfg("submodule.other/v/v1.0.0.path"), "_src/other/v/v1.0.0")
        self.assertEqual(cfg("submodule.other/v/v1.1.0.tag"), "v1.1.0")
        tree = run("git", "ls-tree", "-r", "HEAD", "_src")
        self.assertIn(f"160000 commit {commits['v1.2.0']}\t_src/other/latest", tree)
        self.assertIn(f"160000 commit {commits['v1.0.0']}\t_src/other/v/v1.0.0", tree)
        self.assertEqual(run("git", "diff", "--cached", "--name-only"), "")

        # a clone can check out the submodules at exactly those commits
        clone = Path(self.tmp.name) / "clone"
        run("git", "clone", "-q", str(self.root), str(clone))
        run("git", "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q",
            cwd=clone)
        self.assertEqual((clone / "_src/other/latest/index.qmd").read_text(), "# v1.2.0\n")
        self.assertEqual((clone / "_src/other/v/v1.1.0/index.qmd").read_text(), "# v1.1.0\n")
        self.assertFalse((clone / "_src/other/v/v1.2.0").exists())

        # nothing new: resolve says unchanged, apply commits nothing
        head = sync.git_head()
        pins = self.resolve()
        self.assertFalse(pins["changed"])
        Path("pins.json").write_text(json.dumps(pins))
        Path("outcome.json").write_text(json.dumps({"papers": {"other": {"status": "unchanged"}}}))
        self.assertEqual(sync.main(["apply", "--pins", "pins.json", "--outcome",
                                    "outcome.json", "--no-push"]), 0)
        self.assertEqual(sync.git_head(), head)

        # removal deletes .gitmodules sections and gitlinks; the file goes when empty
        self.papers("papers: []\n")
        self.commit_papers("remove")
        pins = self.resolve()
        Path("pins.json").write_text(json.dumps(pins))
        Path("outcome.json").write_text(json.dumps({"papers": {}}))
        self.assertEqual(sync.main(["apply", "--pins", "pins.json", "--outcome",
                                    "outcome.json", "--no-push"]), 0)
        self.assertEqual(run("git", "ls-tree", "-r", "HEAD", "_src"), "")
        self.assertNotIn(".gitmodules", run("git", "ls-tree", "--name-only", "HEAD"))

    def test_push(self):
        remote = Path(self.tmp.name) / "remote.git"
        run("git", "init", "-q", "--bare", "-b", "main", str(remote))
        run("git", "remote", "add", "origin", str(remote))
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        run("git", "add", "papers.yml")
        run("git", "commit", "-q", "-m", "init")
        run("git", "push", "-q", "origin", "main")
        pins = self.resolve()
        Path("pins.json").write_text(json.dumps(pins))
        Path("outcome.json").write_text(json.dumps({"papers": {"a": {"status": "updated"}}}))
        out = self.outputs()
        self.assertEqual(sync.main(["apply", "--pins", "pins.json", "--outcome", "outcome.json"]), 0)
        self.assertEqual(self.read_outputs(out)["committed"], "true")
        self.assertEqual(run("git", "rev-parse", "main", cwd=remote).strip(), sync.git_head())

    def test_push_race_is_superseded(self):
        remote = Path(self.tmp.name) / "remote.git"
        run("git", "init", "-q", "--bare", "-b", "main", str(remote))
        run("git", "remote", "add", "origin", str(remote))
        self.papers("papers:\n  - repo: o/a\n")
        self.gh.release("o/a", "v1", sha(1))
        run("git", "add", "papers.yml")
        run("git", "commit", "-q", "-m", "init")
        run("git", "push", "-q", "origin", "main")
        other = Path(self.tmp.name) / "other"
        run("git", "clone", "-q", str(remote), str(other))
        run("git", "commit", "-q", "--allow-empty", "-m", "race", cwd=other)
        run("git", "push", "-q", "origin", "main", cwd=other)
        pins = self.resolve()
        Path("pins.json").write_text(json.dumps(pins))
        Path("outcome.json").write_text(json.dumps({"papers": {"a": {"status": "updated"}}}))
        out = self.outputs()
        self.assertEqual(sync.main(["apply", "--pins", "pins.json", "--outcome", "outcome.json"]), 0)
        o = self.read_outputs(out)
        self.assertEqual((o["superseded"], o["committed"]), ("true", "false"))


# ---------------------------------------------------------------------------


class TestPublishOutputs(HubRepo):
    def setUp(self):
        super().setUp()
        self.papers("papers:\n  - repo: o/a\n    versions: all\n")
        self.record({"a": [self.pin("a", "latest", "v2", sha(2), "o/a"),
                           self.pin("a", "archived", "v1", sha(1), "o/a")]})

    def output(self, slug, tag, commit):
        d = Path("_outputs") / slug / tag
        d.mkdir(parents=True)
        (d / "index.pdf").write_text("pdf")
        (d / "chapters__paper.docx").write_text("docx")
        (d / "hub-manifest.json").write_text(json.dumps({
            "slug": slug, "repo": "o/a", "tag": tag, "commit": commit, "source": "built",
            "files": {"index.pdf": "index.pdf", "chapters__paper.docx": "chapters/paper.docx"},
            "quarto": "1.10.18", "tinytex": "v2026.12", "run_url": "https://run/1"}))

    def publish(self, *extra):
        Path("pins.json").write_text("{}")
        Path("outcome.json").write_text(json.dumps({"toolchain": {}, "papers": {}}))
        return sync.main(["publish-outputs", "--pins", "pins.json", "--outcome", "outcome.json",
                          "--outputs", "_outputs", *extra])

    def test_creates_matching_releases_only(self):
        self.output("a", "v2", sha(2))     # published: release
        self.output("a", "v1", sha(1))     # exists already: skipped
        self.output("a", "v3", sha(3))     # not recorded (held): no release
        self.gh.hub_releases.add("a/v1")
        self.assertEqual(self.publish(), 0)
        self.assertEqual(len(self.gh.created), 1)
        args = self.gh.created[0]
        self.assertEqual(args[:3], ["release", "create", "a/v2"])
        self.assertEqual(args[args.index("--target") + 1], sync.git_head())
        self.assertEqual(args[args.index("--title") + 1], "a v2")
        files = {Path(a).name for a in args if a.startswith("_outputs")}
        self.assertEqual(files, {"index.pdf", "chapters__paper.docx", "hub-manifest.json"})
        notes = args[args.index("--notes") + 1]
        self.assertIn(sha(2), notes)
        self.assertIn("1.10.18", notes)
        self.assertIn("https://run/1", notes)

    def test_commit_mismatch_skipped(self):
        self.output("a", "v2", sha(9))
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.gh.created, [])

    def test_explicit_target(self):
        self.output("a", "v2", sha(2))
        head = sync.git_head()
        run("git", "commit", "-q", "--allow-empty", "-m", "later")
        self.assertEqual(self.publish("--target", head), 0)
        args = self.gh.created[0]
        self.assertEqual(args[args.index("--target") + 1], head)

    def test_empty_outputs_folder(self):
        Path("_outputs").mkdir()
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.gh.calls, [])

    def test_missing_outcome_does_nothing(self):
        self.output("a", "v2", sha(2))
        Path("pins.json").write_text("{}")
        self.assertEqual(sync.main(["publish-outputs", "--pins", "pins.json", "--outcome",
                                    "outcome.json", "--outputs", "_outputs"]), 0)
        self.assertEqual(self.gh.calls, [])

    def test_no_outputs_folder(self):
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.gh.calls, [])


class TestRepoUrlBase(unittest.TestCase):
    def test_default_is_github(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HUB_REPO_URL_BASE", None)
            self.assertEqual(sync.repo_url("o/p"), "https://github.com/o/p.git")
            self.assertEqual(sync.repo_from_url("https://github.com/o/p.git"), "o/p")

    def test_override_for_rehearsals(self):
        with mock.patch.dict(os.environ, {"HUB_REPO_URL_BASE": "file:///tmp/repos/"}):
            self.assertEqual(sync.repo_url("o/p"), "file:///tmp/repos/o/p.git")
            self.assertEqual(sync.repo_from_url("file:///tmp/repos/o/p.git"), "o/p")
            self.assertIsNone(sync.repo_from_url("https://github.com/o/p.git"))


if __name__ == "__main__":
    unittest.main()
