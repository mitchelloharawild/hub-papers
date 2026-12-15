"""Tests for scripts/build.py.

The integration tests render fixture papers with Quarto (no network: they
use --no-remote and file:// repositories). R is never run: build.py blocks
it, and the fixtures carry their frozen results. They are skipped if Quarto
isn't installed.
"""

import datetime as dt
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import helpers  # noqa: E402

sys.path.insert(0, str(helpers.SCRIPTS))
import build  # noqa: E402

HAVE_QUARTO = shutil.which("quarto") is not None
BUILD = str(helpers.SCRIPTS / "build.py")


def run_build(hub: Path, *args, github_output: Path | None = None):
    env = dict(os.environ)
    env.pop("GITHUB_REPOSITORY", None)
    if github_output:
        env["GITHUB_OUTPUT"] = str(github_output)
    else:
        env.pop("GITHUB_OUTPUT", None)
    return subprocess.run([sys.executable, BUILD, "--pins", "pins.json", "--no-remote", *args],
                          cwd=hub, env=env, capture_output=True, text=True)


def gh_output(path: Path) -> dict:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line)


# ---------------------------------------------------------------------------
# unit tests


class TestLinkCheck(unittest.TestCase):
    def setUp(self):
        self.site = Path(tempfile.mkdtemp(prefix="test-links-"))
        (self.site / "p/v/v1").mkdir(parents=True)
        (self.site / "site_libs/quarto").mkdir(parents=True)
        (self.site / "site_libs/quarto/q.js").write_text("")
        (self.site / "p/fig.png").write_text("")

    def tearDown(self):
        shutil.rmtree(self.site)

    def test_links(self):
        (self.site / "p/index.html").write_text(
            '<a href="#x">a</a><a href="https://e.org/x.pdf">b</a><a href="mailto:a@b">c</a>'
            '<img src="data:image/png;base64,AA"><a href="../about.html">hub page</a>'
            '<a href="../other/index.html">other paper</a>'
            '<script src="../site_libs/quarto/q.js"></script>'
            '<script src="../site_libs/quarto/missing.js"></script>'
            '<img src="fig.png?v=1#frag"><a href="index.pdf">PDF</a><a href="v/v1/">v1</a>'
            '<a href="my%20file.txt">space</a>')
        broken = build.check_links(self.site, "p")
        self.assertEqual(sorted(broken), [
            "p/index.html -> ../site_libs/quarto/missing.js",
            "p/index.html -> index.pdf",
            "p/index.html -> my%20file.txt",
            "p/index.html -> v/v1/",
        ])
        (self.site / "p/index.pdf").write_text("")
        (self.site / "p/my file.txt").write_text("")
        (self.site / "p/v/v1/index.html").write_text('<a href="../../index.pdf">x</a>')
        (self.site / "site_libs/quarto/missing.js").write_text("")
        self.assertEqual(build.check_links(self.site, "p"), [])


class TestHelpers(unittest.TestCase):
    def test_diagnose_engine(self):
        out = ("\x1b[1m[1/3] p/v/v1/index.qmd\x1b[22m\n[2/3] p/index.qmd\n\n"
               "Unable to locate an installed version of R.\nInstall R from …\n")
        self.assertEqual(build.diagnose(out, "p"),
                         "frozen results missing or out of date for p/index.qmd")
        self.assertEqual(build.diagnose("Unable to locate an installed version of Python 3.",
                                        "p/x.qmd"),
                         "frozen results missing or out of date for p/x.qmd")

    def test_guess_documents(self):
        import hashlib
        root = Path(tempfile.mkdtemp(prefix="test-guess-"))
        try:
            (root / "p/sub").mkdir(parents=True)
            (root / "p/index.qmd").write_text("fresh\n")
            (root / "p/sub/other.qmd").write_text("changed\n")
            (root / "p/_inc.qmd").write_text("x")
            for doc, text in (("p/index", "fresh\n"), ("p/sub/other", "original\n")):
                d = root / "_freeze" / doc / "execute-results"
                d.mkdir(parents=True)
                (d / "html.json").write_text(json.dumps(
                    {"hash": hashlib.md5(text.encode()).hexdigest()}))
            self.assertEqual(build.guess_documents(root, "p"), ["p/sub/other.qmd"])
            self.assertEqual(build.diagnose("Unable to locate an installed version of R", "p",
                                            root),
                             "frozen results missing or out of date for p/sub/other.qmd")
            (root / "p/sub/other.qmd").unlink()
            self.assertEqual(build.guess_documents(root, "p"), ["p/index.qmd"])
        finally:
            shutil.rmtree(root)

    def test_diagnose_other(self):
        msg = build.diagnose("ERROR: something else\n", "p")
        self.assertTrue(msg.startswith("quarto render p failed:"))
        self.assertIn("something else", msg)

    def test_truncate(self):
        self.assertLessEqual(len(build.truncate("x" * 10000)), build.ERROR_MAX)

    def test_asset_name(self):
        self.assertEqual(build.asset_name("chapters/paper.docx"), "chapters__paper.docx")

    def test_link_entries(self):
        root = Path(tempfile.mkdtemp(prefix="test-links-yml-"))
        try:
            (root / "papers.yml").write_text(
                "papers:\n  - repo: a/b\n  - repo: me/thesis\n    mode: link\n"
                "    url: https://example.org/thesis/\n    metadata:\n"
                "      title: A thesis\n      author: [Me]\n      date: 2021-06-01\n")
            self.assertEqual(build.link_entries(root), [
                {"title": "A thesis", "author": ["Me"], "date": "2021-06-01",
                 "path": "https://example.org/thesis/", "released": "2021-06-01"}])
        finally:
            shutil.rmtree(root)

    def test_iso(self):
        self.assertEqual(build.iso(dt.date(2021, 6, 1)), "2021-06-01")
        self.assertEqual(build.iso("2026-11-02T10:15:00Z"), "2026-11-02T10:15:00Z")


class TestHubConfig(unittest.TestCase):
    """The real _quarto.yml, as build.py relies on it."""

    def setUp(self):
        self.cfg = yaml.safe_load((helpers.REPO_ROOT / "_quarto.yml").read_text())

    def test_theme_is_not_a_light_dark_map(self):
        # Quarto 1.10 merges a project theme map with a paper's theme list
        # (theme: [brand]) into an invalid value, failing the paper.
        theme = self.cfg["format"]["html"].get("theme")
        self.assertNotIsInstance(theme, dict)

    def test_cname_from_root_only(self):
        self.assertIn("/CNAME", self.cfg["project"]["resources"])

    def test_render_list_and_no_profiles(self):
        render = self.cfg["project"]["render"]
        for item in ("index.qmd", "about.qmd", "*/**", "!scripts/**", "!templates/**",
                     "!tests/**"):
            self.assertIn(item, render)
        # build.py passes --profile hub-brand; a profile setting here would
        # change which profiles apply
        self.assertNotIn("profile", self.cfg)
        self.assertTrue(self.cfg["website"]["site-url"].endswith("/"))


class TestEngineBlock(unittest.TestCase):
    def test_environment(self):
        old = dict(os.environ)
        dropped = dict(QUARTO_PYTHON="/usr/bin/python3", GH_TOKEN="secret",
                       RETICULATE_PYTHON="x", GITHUB_TOKEN="secret", QUARTO_PROFILE="p",
                       QUARTO_JULIA="j", GITHUB_ENV="/tmp/env", GITHUB_PATH="/tmp/path",
                       GITHUB_OUTPUT="/tmp/out", GITHUB_STEP_SUMMARY="/tmp/sum",
                       ACTIONS_RUNTIME_TOKEN="t", ACTIONS_ID_TOKEN_REQUEST_URL="u",
                       RUNNER_TEMP="/tmp/r", BASH_ENV="/tmp/b", NODE_OPTIONS="--x",
                       QUARTO_R="/usr/bin", R_HOME="/r")
        kept = dict(HOME="/home/x", LANG="C.UTF-8", LC_ALL="C.UTF-8", TZ="UTC",
                    TMPDIR="/tmp", TERM="xterm", USER="x", DENO_DIR="/d",
                    XDG_CACHE_HOME="/c", CI="true", TINYTEX_DIR="/t")
        os.environ.update(dropped)
        os.environ.update(kept)
        try:
            block = build.EngineBlock()
            try:
                env = block.env
                for k in dropped:
                    if k != "QUARTO_R":
                        self.assertNotIn(k, env)
                for k, v in kept.items():
                    self.assertEqual(env[k], v)
                extra = {k for k in set(env) - set(kept) - {"PATH", "QUARTO_R"}
                         if not k.startswith(("LC_", "XDG_"))}
                self.assertEqual(extra, set())
                self.assertEqual(env["QUARTO_R"], str(block.dir))
                self.assertTrue(env["PATH"].startswith(str(block.dir) + os.pathsep))
                for name in build.ENGINE_SHIMS:
                    r = subprocess.run([str(block.dir / name)], capture_output=True)
                    self.assertEqual(r.returncode, 1)
            finally:
                block.cleanup()
        finally:
            os.environ.clear()
            os.environ.update(old)


# ---------------------------------------------------------------------------
# integration


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestBuild(unittest.TestCase):
    """One build of a hub with every kind of paper, then --only."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="test-build-"))
        t = cls.tmp
        a = helpers.make_paper_repo(t / "repos/paper-a", [
            ("v1.0.0", helpers.PAPERS / "paper-a/v1.0.0", None),
            ("v1.1.0", helpers.PAPERS / "paper-a/v1.1.0", None),
            ("v1.2.0", helpers.PAPERS / "paper-a/v1.1.0", helpers.make_stale),
        ])
        b = helpers.make_paper_repo(t / "repos/paper-b", [
            ("v1.0.0", helpers.PAPERS / "paper-b/v1.0.0", None)])
        cls.shas = a
        hub = cls.hub = helpers.make_hub(t / "hub")
        ua, ub = (t / "repos/paper-a").as_uri(), (t / "repos/paper-b").as_uri()
        p = helpers.pin
        papers = {
            # updated, versions kept: v1.1.0 latest (+ permanent copy), v1.0.0 archived
            "paper-a": helpers.paper_pins(
                "paper-a", ua,
                [p("paper-a", "latest", "v1.0.0", a["v1.0.0"], ua, "2026-01-01T00:00:00Z")],
                [p("paper-a", "latest", "v1.1.0", a["v1.1.0"], ua, "2026-02-01T00:00:00Z"),
                 p("paper-a", "archived", "v1.0.0", a["v1.0.0"], ua, "2026-01-01T00:00:00Z")],
                versions="all"),
            # held: v1.2.0 has stale frozen results, v1.1.0 renders
            "paper-c": helpers.paper_pins(
                "paper-c", ua,
                [p("paper-c", "latest", "v1.1.0", a["v1.1.0"], ua, "2026-02-01T00:00:00Z")],
                [p("paper-c", "latest", "v1.2.0", a["v1.2.0"], ua, "2026-04-01T00:00:00Z")]),
            # unchanged; no _freeze/, brand, render list, output-dir, own PDF link
            "paper-b": helpers.paper_pins(
                "paper-b", ub,
                [p("paper-b", "latest", "v1.0.0", b["v1.0.0"], ub, "2026-03-01T00:00:00Z")],
                [p("paper-b", "latest", "v1.0.0", b["v1.0.0"], ub, "2026-03-01T00:00:00Z")]),
            "paper-u": helpers.paper_pins("paper-u", ua, [], [], unreleased=True),
            "old": {**helpers.paper_pins(
                "old", ua, [p("old", "latest", "v1.0.0", a["v1.0.0"], ua)], []), "entry": None},
        }
        helpers.write_pins(hub / "pins.json", papers, removed=["old"])
        (hub / "papers.yml").write_text(
            "papers:\n  - repo: owner/paper-a\n  - repo: me/thesis\n    mode: link\n"
            "    url: https://example.org/thesis/\n    metadata:\n      title: A thesis\n"
            "      date: 2021-06-01\n")
        # leftovers of an earlier build, and a folder stage didn't make
        (hub / "gone").mkdir()
        (hub / "gone/.hub-staged").write_text("")
        (hub / "_freeze/gone").mkdir(parents=True)
        (hub / "keep").mkdir()
        (hub / "keep/notes.txt").write_text("not staged")
        # paper-b's source already checked out, at another commit
        helpers.git("clone", "-q", ub, str(hub / "_src/paper-b/latest"), cwd=t)
        cls.gh_out = t / "github_output"
        cls.result = run_build(hub, github_output=cls.gh_out)
        cls.outcome = json.loads((hub / "outcome.json").read_text())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr[-5000:])

    def test_outcome(self):
        o = self.outcome
        self.assertIsNone(o["fatal"])
        self.assertEqual(o["toolchain"]["quarto"], subprocess.run(
            ["quarto", "--version"], capture_output=True, text=True).stdout.strip())
        self.assertEqual(set(o["papers"]), {"paper-a", "paper-b", "paper-c", "paper-u"})
        self.assertEqual(o["papers"]["paper-a"], {
            "status": "updated", "published": "target", "previously_published": True,
            "current_tag": "v1.0.0", "target_tag": "v1.1.0", "error": None, "skipped": []})
        self.assertEqual(o["papers"]["paper-b"]["status"], "unchanged")
        self.assertEqual(o["papers"]["paper-u"], {
            "status": "unreleased", "published": "none", "previously_published": False,
            "current_tag": None, "target_tag": None, "error": None, "skipped": []})
        c = o["papers"]["paper-c"]
        self.assertEqual((c["status"], c["published"], c["current_tag"], c["target_tag"]),
                         ("held", "current", "v1.1.0", "v1.2.0"))
        self.assertEqual(c["error"], "frozen results missing or out of date for paper-c/index.qmd")
        self.assertEqual(gh_output(self.gh_out), {"deploy_ok": "true", "fatal": "false"})

    def test_staged_folders(self):
        hub = self.hub
        self.assertFalse((hub / "gone").exists())
        self.assertFalse((hub / "_freeze/gone").exists())
        self.assertTrue((hub / "keep/notes.txt").is_file())
        for slug in ("paper-a", "paper-b", "paper-c"):
            self.assertTrue((hub / slug / ".hub-staged").is_file())
        self.assertFalse((hub / "old").exists())
        self.assertFalse((hub / "paper-u").exists())
        self.assertFalse((hub / "_quarto-hub-brand.yml").exists())
        # paper-c was re-staged at its current pins
        self.assertEqual(yaml.safe_load((hub / "paper-c/_metadata.yml").read_text())["version"],
                         "v1.1.0")

    def test_pages(self):
        site = self.hub / "_site"
        for page in ("index.html", "about.html", "CNAME", "paper-a/index.html",
                     "paper-a/v/v1.0.0/index.html", "paper-a/v/v1.1.0/index.html",
                     "paper-b/paper.html", "paper-b/figures/dot.svg", "paper-c/index.html"):
            self.assertTrue((site / page).is_file(), page)
        self.assertFalse((site / "paper-b/CODE_OF_CONDUCT.html").exists())
        a = (site / "paper-a/index.html").read_text()
        self.assertIn("mean of the data is 4.6666667", a)  # frozen inline value (v1.1.0)
        self.assertIn("Hyndman", a)  # citation
        self.assertIn("fig-data-1.png", a)  # frozen figure
        self.assertIn('href="index.pdf"', a)
        self.assertIn('href="index.docx"', a)
        self.assertIn("../site_libs/", a)  # shared libraries, not embedded
        old = (site / "paper-a/v/v1.0.0/index.html").read_text()
        self.assertIn("mean of the data is 3.875", old)
        self.assertIn('<link rel="canonical" href="https://papers.example.org/paper-a/">', old)
        self.assertIn("mean of the data is 4.6666667",
                      (site / "paper-c/index.html").read_text())
        b = (site / "paper-b/paper.html").read_text()
        self.assertIn("filtered-by-paper-extension", b)  # the paper's own extension

    def test_other_formats(self):
        site = self.hub / "_site"
        for f in ("paper-a/index.pdf", "paper-a/index.docx", "paper-a/v/v1.0.0/index.pdf",
                  "paper-a/v/v1.0.0/index.docx", "paper-a/v/v1.1.0/index.pdf",
                  "paper-a/v/v1.1.0/index.docx", "paper-b/paper.pdf", "paper-c/index.pdf"):
            self.assertTrue((site / f).is_file(), f)
            self.assertGreater((site / f).stat().st_size, 1000, f)
        self.assertEqual((site / "paper-a/index.pdf").read_bytes(),
                         (site / "paper-a/v/v1.1.0/index.pdf").read_bytes())
        if shutil.which("pdftotext"):
            text = subprocess.run(["pdftotext", str(site / "paper-a/index.pdf"), "-"],
                                  capture_output=True, text=True).stdout
            self.assertIn("4.6666667", text)

    def test_brand(self):
        site = self.hub / "_site"
        b = (site / "paper-b/paper.html").read_text()
        css = re.findall(r'href="\.\./(site_libs/bootstrap/bootstrap-[0-9a-f]+\.min\.css)"', b)
        self.assertTrue(css)
        self.assertIn("0b6e4f", (site / css[0]).read_text().lower())
        if shutil.which("pdffonts"):
            fonts = subprocess.run(["pdffonts", str(site / "paper-b/paper.pdf")],
                                   capture_output=True, text=True).stdout
            self.assertIn("DejaVuSerif", fonts)
        # the brand doesn't leak into other papers
        a = (site / "paper-a/index.html").read_text()
        css_a = re.findall(r'(site_libs/bootstrap/bootstrap-[0-9a-f]+\.min\.css)', a)
        self.assertNotIn("0b6e4f", (site / css_a[0]).read_text().lower())

    def test_outputs(self):
        outs = {(o["slug"], o["tag"]): o for o in self.outcome["outputs"]}
        # paper-a both versions, paper-c at the current pins it was published at,
        # paper-b (no hub release, since --no-remote)
        self.assertEqual(set(outs), {("paper-a", "v1.1.0"), ("paper-a", "v1.0.0"),
                                     ("paper-c", "v1.1.0"), ("paper-b", "v1.0.0")})
        d = self.hub / "_outputs/paper-a/v1.0.0"
        manifest = json.loads((d / "hub-manifest.json").read_text())
        self.assertEqual(manifest["slug"], "paper-a")
        self.assertEqual(manifest["repo"], "owner/paper-a")
        self.assertEqual(manifest["tag"], "v1.0.0")
        self.assertEqual(manifest["commit"], self.shas["v1.0.0"])
        self.assertEqual(manifest["source"], "built")
        self.assertEqual(manifest["files"], {"index.pdf": "index.pdf", "index.docx": "index.docx"})
        for asset in manifest["files"]:
            self.assertTrue((d / asset).is_file())
        self.assertEqual(json.loads((self.hub / "_outputs/paper-b/v1.0.0/hub-manifest.json")
                                    .read_text())["files"], {"paper.pdf": "paper.pdf"})
        self.assertFalse((self.hub / "_outputs/paper-c/v1.2.0").exists())

    def test_listing(self):
        hub = self.hub
        items = yaml.safe_load((hub / "_data/papers.yml").read_text())
        # description and categories come from abstract and keywords when a
        # paper gives those instead
        a = {"description": "A small knitr paper used to test the papers hub.",
             "categories": ["testing", "knitr"]}
        self.assertEqual(items, [
            {"path": "../paper-a/index.qmd", "version": "v1.1.0",
             "released": "2026-02-01T00:00:00Z", **a},
            {"path": "../paper-c/index.qmd", "version": "v1.1.0",
             "released": "2026-02-01T00:00:00Z", **a},
            {"path": "../paper-b/paper.qmd", "version": "v1.0.0",
             "released": "2026-03-01T00:00:00Z",
             "description": "A paper with no code, a brand, and its own PDF link.",
             "categories": ["brand"]},
        ])
        links = yaml.safe_load((hub / "_data/links.yml").read_text())
        self.assertEqual(links, [{"title": "A thesis", "date": "2021-06-01",
                                  "path": "https://example.org/thesis/",
                                  "released": "2021-06-01"}])
        self.assertFalse((hub / "_listing.yml").exists())
        index = (hub / "_site/index.html").read_text()
        for title in ("Fixture paper A", "Fixture paper B", "A thesis"):
            self.assertIn(title, index)

    def test_search(self):
        hrefs = {i["href"].split("#")[0] for i in
                 json.loads((self.hub / "_site/search.json").read_text())}
        self.assertIn("paper-a/index.html", hrefs)
        self.assertIn("paper-b/paper.html", hrefs)
        self.assertFalse([h for h in hrefs if "/v/" in h])

    def test_z_only(self):
        """--only re-stages one paper and leaves the rest of _site/ alone."""
        r = run_build(self.hub, "--only", "paper-b")
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        o = json.loads((self.hub / "outcome.json").read_text())
        self.assertEqual(list(o["papers"]), ["paper-b"])
        self.assertTrue((self.hub / "_site/paper-a/index.html").is_file())
        self.assertTrue((self.hub / "_site/paper-b/paper.pdf").is_file())
        self.assertTrue((self.hub / "paper-a/.hub-staged").is_file())
        paths = [i["path"] for i in yaml.safe_load((self.hub / "_data/papers.yml").read_text())]
        self.assertEqual(sorted(paths), ["../paper-a/index.qmd", "../paper-b/paper.qmd",
                                         "../paper-c/index.qmd"])


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestDropped(unittest.TestCase):
    """Papers that can't be published at all."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = t = Path(tempfile.mkdtemp(prefix="test-dropped-"))
        a = helpers.make_paper_repo(t / "repos/paper-a", [
            ("v1.1.0", helpers.PAPERS / "paper-a/v1.1.0", None),
            ("v1.2.0", helpers.PAPERS / "paper-a/v1.1.0", helpers.make_stale)])
        dup_src = t / "dup-src"
        dup_src.mkdir()
        (dup_src / "_quarto.yml").write_text("format:\n  html: default\n  typst: default\n"
                                             "  pdf: default\n")
        (dup_src / "index.qmd").write_text("---\ntitle: Dup\n---\n\nNo code.\n")
        d = helpers.make_paper_repo(t / "repos/dup", [("v1.0.0", dup_src, None)])
        hub = cls.hub = helpers.make_hub(t / "hub")
        ua, ud = (t / "repos/paper-a").as_uri(), (t / "repos/dup").as_uri()
        p = helpers.pin
        stale = [p("stale", "latest", "v1.2.0", a["v1.2.0"], ua)]
        helpers.write_pins(hub / "pins.json", {
            # new paper, its first release is broken: dropped, never published
            "fresh": helpers.paper_pins(
                "fresh", ua, [], [p("fresh", "latest", "v1.2.0", a["v1.2.0"], ua)]),
            # published before, and the same pins now fail: dropped, deploy blocked
            "stale": helpers.paper_pins("stale", ua, stale, stale),
            # two formats write index.pdf
            "dup": helpers.paper_pins("dup", ud, [], [p("dup", "latest", "v1.0.0",
                                                         d["v1.0.0"], ud)]),
            # its repository can't be fetched
            "lost": helpers.paper_pins("lost", (t / "nowhere").as_uri(), [],
                                       [p("lost", "latest", "v1.0.0", "f" * 40,
                                          (t / "nowhere").as_uri())]),
        })
        cls.gh_out = t / "github_output"
        cls.result = run_build(hub, github_output=cls.gh_out)
        cls.outcome = json.loads((hub / "outcome.json").read_text())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_dropped(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr[-3000:])
        p = self.outcome["papers"]
        self.assertEqual(p["fresh"]["status"], "dropped")
        self.assertFalse(p["fresh"]["previously_published"])
        self.assertEqual(p["fresh"]["error"],
                         "frozen results missing or out of date for fresh/index.qmd")
        self.assertEqual(p["stale"]["status"], "dropped")
        self.assertTrue(p["stale"]["previously_published"])
        self.assertEqual(p["dup"]["status"], "dropped")
        self.assertIn("write the same file index.pdf", p["dup"]["error"])
        self.assertIn("formats ", p["dup"]["error"])
        self.assertEqual(p["lost"]["status"], "dropped")
        self.assertIn("can't fetch", p["lost"]["error"])
        for slug in ("fresh", "stale", "dup", "lost"):
            self.assertFalse((self.hub / slug).exists(), slug)
            self.assertFalse((self.hub / "_site" / slug).exists(), slug)
            self.assertFalse((self.hub / "_freeze" / slug).exists(), slug)
        self.assertEqual(self.outcome["outputs"], [])
        self.assertEqual(yaml.safe_load((self.hub / "_data/papers.yml").read_text()), [])
        self.assertTrue((self.hub / "_site/index.html").is_file())
        self.assertEqual(gh_output(self.gh_out), {"deploy_ok": "false", "fatal": "false"})


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestSkippedVersions(unittest.TestCase):
    """Papers that keep versions, where a newly added archived version fails."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = t = Path(tempfile.mkdtemp(prefix="test-skipped-"))
        a = cls.shas = helpers.make_paper_repo(t / "repos/paper-a", [
            ("v1.0.0", helpers.PAPERS / "paper-a/v1.0.0", None),
            ("v1.1.0", helpers.PAPERS / "paper-a/v1.1.0", helpers.make_stale),  # broken
            ("v1.2.0", helpers.PAPERS / "paper-a/v1.1.0", None),               # the fix
            ("v1.3.0", helpers.PAPERS / "paper-a/v1.1.0", helpers.make_stale)])
        hub = cls.hub = helpers.make_hub(t / "hub")
        ua = (t / "repos/paper-a").as_uri()

        def pins(slug, latest, *archived):
            return ([helpers.pin(slug, "latest", latest, a[latest], ua)] +
                    [helpers.pin(slug, "archived", v, a[v], ua) for v in archived])
        helpers.write_pins(hub / "pins.json", {
            # v1.1.0 failed when it was new; v1.2.0 fixes it: v1.1.0 is skipped
            "skip": helpers.paper_pins("skip", ua, pins("skip", "v1.0.0"),
                                       pins("skip", "v1.2.0", "v1.0.0", "v1.1.0"),
                                       versions="all"),
            # the latest fails too: held at the current pins, as before
            "held": helpers.paper_pins("held", ua, pins("held", "v1.0.0"),
                                       pins("held", "v1.3.0", "v1.0.0", "v1.1.0"),
                                       versions="all"),
            # a new paper: v1.0.0 passes on its own (its outputs are kept for
            # the final render), v1.1.0 is skipped
            "new": helpers.paper_pins("new", ua, [], pins("new", "v1.2.0", "v1.0.0", "v1.1.0"),
                                      versions="all"),
            # a failing version that was already published isn't skipped
            "pub": helpers.paper_pins("pub", ua, pins("pub", "v1.0.0", "v1.1.0"),
                                      pins("pub", "v1.2.0", "v1.0.0", "v1.1.0"),
                                      versions="all"),
        })
        cls.result = run_build(hub)
        cls.outcome = json.loads((hub / "outcome.json").read_text())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr[-5000:])

    def test_skipped(self):
        p = self.outcome["papers"]["skip"]
        self.assertEqual((p["status"], p["published"], p["target_tag"], p["error"]),
                         ("updated", "target", "v1.2.0", None))
        self.assertEqual(p["skipped"], [{
            "tag": "v1.1.0", "commit": self.shas["v1.1.0"],
            "error": "frozen results missing or out of date for skip/v/v1.1.0/index.qmd"}])
        site = self.hub / "_site/skip"
        for page in ("index.html", "index.pdf", "v/v1.2.0/index.html", "v/v1.0.0/index.html",
                     "v/v1.0.0/index.pdf"):
            self.assertTrue((site / page).is_file(), page)
        self.assertFalse((site / "v/v1.1.0").exists())
        self.assertFalse((self.hub / "skip/v/v1.1.0").exists())
        for page in site.rglob("*.html"):
            self.assertNotIn("v1.1.0/", page.read_text(), page)
        for folder in ("skip", "skip/v/v1.2.0", "skip/v/v1.0.0"):
            meta = yaml.safe_load((self.hub / folder / "_metadata.yml").read_text())
            self.assertEqual([v["version"] for v in meta["hub"]["versions"]],
                             ["v1.2.0", "v1.0.0"], folder)
        outs = {(o["slug"], o["tag"]) for o in self.outcome["outputs"]}
        self.assertIn(("skip", "v1.2.0"), outs)
        self.assertIn(("skip", "v1.0.0"), outs)
        self.assertNotIn(("skip", "v1.1.0"), outs)
        self.assertFalse((self.hub / "_outputs/skip/v1.1.0").exists())

    def test_new_paper_with_skipped_version(self):
        p = self.outcome["papers"]["new"]
        self.assertEqual((p["status"], p["previously_published"]), ("updated", False))
        self.assertEqual([s["tag"] for s in p["skipped"]], ["v1.1.0"])
        self.assertTrue((self.hub / "_site/new/v/v1.0.0/index.pdf").is_file())
        self.assertFalse((self.hub / "_site/new/v/v1.1.0").exists())
        self.assertIn("new v1.0.0: other formats built earlier in this run", self.result.stderr)
        outs = {(o["slug"], o["tag"]) for o in self.outcome["outputs"]}
        self.assertEqual({t for s, t in outs if s == "new"}, {"v1.2.0", "v1.0.0"})
        self.assertTrue((self.hub / "_outputs/new/v1.0.0/index.pdf").is_file())

    def test_latest_failing_holds_paper(self):
        p = self.outcome["papers"]["held"]
        self.assertEqual((p["status"], p["published"], p["skipped"]), ("held", "current", []))
        self.assertIn("frozen results missing or out of date", p["error"])
        meta = yaml.safe_load((self.hub / "held/_metadata.yml").read_text())
        self.assertEqual(meta["version"], "v1.0.0")
        self.assertEqual(sorted(d.name for d in (self.hub / "_site/held/v").iterdir()),
                         ["v1.0.0"])  # the current latest's permanent copy only

    def test_published_version_failing_isnt_skipped(self):
        p = self.outcome["papers"]["pub"]
        # the current pins fail too (they include the stale v1.1.0): dropped
        self.assertEqual((p["status"], p["skipped"]), ("dropped", []))
        self.assertFalse((self.hub / "_site/pub").exists())


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestFatal(unittest.TestCase):
    def test_canary_that_renders_is_fatal(self):
        t = Path(tempfile.mkdtemp(prefix="test-fatal-"))
        try:
            hub = helpers.make_hub(t / "hub")
            (hub / "_canary/r.qmd").write_text("---\ntitle: not a canary\n---\n\nNo code.\n")
            helpers.write_pins(hub / "pins.json", {})
            (hub / "keep").mkdir()
            (hub / "keep/.hub-staged").write_text("")
            out = t / "github_output"
            r = run_build(hub, github_output=out)
            self.assertNotEqual(r.returncode, 0)
            o = json.loads((hub / "outcome.json").read_text())
            self.assertIn("canary", o["fatal"])
            self.assertEqual(o["papers"], {})
            self.assertEqual(gh_output(out), {"deploy_ok": "false", "fatal": "true"})
            self.assertTrue((hub / "keep").exists())  # nothing was touched
        finally:
            shutil.rmtree(t, ignore_errors=True)

    def test_real_canaries_fail(self):
        """Each shipped canary fails under the block (R installed or not)."""
        block = build.EngineBlock()
        try:
            q = build.Quarto(helpers.REPO_ROOT, block)
            self.assertIsNone(build.run_canaries(helpers.REPO_ROOT, q))
        finally:
            block.cleanup()


if __name__ == "__main__":
    unittest.main()
