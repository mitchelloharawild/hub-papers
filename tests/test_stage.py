"""Tests for scripts/stage.py. Fast: no Quarto, no network. Only TestGit uses git."""

import json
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
import stage  # noqa: E402

SHA1 = "1" * 40
SHA2 = "2" * 40
SHA3 = "3" * 40


class StageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-stage-"))
        self.hub = helpers.make_hub(self.tmp / "hub")
        self.url = "file:///nowhere/repo.git"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def src(self, slug, role, tag, fixture=None):
        path = self.hub / (f"_src/{slug}/latest" if role == "latest" else f"_src/{slug}/v/{tag}")
        if fixture:
            shutil.copytree(fixture, path)
        else:
            path.mkdir(parents=True)
        return path

    def pins(self, slug, target, current=(), **kw):
        doc = {"base": None, "changed": True, "removed": [],
               "papers": {slug: helpers.paper_pins(slug, self.url, list(current), list(target),
                                                   **kw)}}
        return doc

    def stage(self, slug, doc, which="target"):
        return stage.stage(slug, doc, which, root=self.hub, log=lambda m: None, git=False)

    def meta(self, folder):
        return yaml.safe_load((self.hub / folder / "_metadata.yml").read_text())


class TestPaperA(StageTestCase):
    """The knitr fixture, two versions, versions kept."""

    def setUp(self):
        super().setUp()
        self.src("paper-a", "latest", "v1.1.0", helpers.PAPERS / "paper-a/v1.1.0")
        self.src("paper-a", "archived", "v1.0.0", helpers.PAPERS / "paper-a/v1.0.0")
        self.doc = self.pins("paper-a", [
            helpers.pin("paper-a", "latest", "v1.1.0", SHA2, self.url, "2026-02-01T00:00:00Z"),
            helpers.pin("paper-a", "archived", "v1.0.0", SHA1, self.url, "2026-01-01T00:00:00Z"),
        ], versions="all")

    def test_folders_marker_and_freeze(self):
        res = self.stage("paper-a", self.doc)
        self.assertEqual(res["main"], "index.qmd")
        self.assertEqual([f["folder"] for f in res["folders"]],
                         ["paper-a", "paper-a/v/v1.1.0", "paper-a/v/v1.0.0"])
        self.assertTrue((self.hub / "paper-a/.hub-staged").is_file())
        self.assertFalse((self.hub / "paper-a/v/v1.0.0/.hub-staged").exists())
        for f in ("paper-a", "paper-a/v/v1.1.0", "paper-a/v/v1.0.0"):
            self.assertTrue((self.hub / f / "index.qmd").is_file())
            self.assertFalse((self.hub / f / "_quarto.yml").exists())
            self.assertFalse((self.hub / f / "_freeze").exists())
            self.assertTrue((self.hub / "_freeze" / f / "index/execute-results/html.json").is_file())
        # the sources are untouched
        self.assertTrue((self.hub / "_src/paper-a/latest/_quarto.yml").is_file())

    def test_metadata_translation(self):
        self.stage("paper-a", self.doc)
        m = self.meta("paper-a")
        self.assertEqual(m["execute"], {"freeze": "auto", "echo": False})
        self.assertEqual(m["bibliography"], "references.bib")
        self.assertEqual(m["format"]["html"], {"toc": True, "embed-resources": False})
        self.assertEqual(m["format"]["typst"], {"papersize": "a4"})
        self.assertIn("docx", m["format"])
        self.assertNotIn("project", m)
        self.assertEqual(m["version"], "v1.1.0")
        self.assertEqual(m["released"], "2026-02-01T00:00:00Z")
        self.assertEqual(m["repo"], "owner/paper-a")
        self.assertTrue(m["release-url"].endswith("/releases/tag/v1.1.0"))
        # description and categories from abstract and keywords
        self.assertEqual(m["description"], "A small knitr paper used to test the papers hub.")
        self.assertEqual(m["categories"], ["testing", "knitr"])
        self.assertNotIn("search", m)

    def test_hub_fields(self):
        self.stage("paper-a", self.doc)
        versions = [{"version": "v1.1.0", "path": "paper-a/v/v1.1.0/"},
                    {"version": "v1.0.0", "path": "paper-a/v/v1.0.0/"}]
        latest = self.meta("paper-a")["hub"]
        self.assertEqual(latest["slug"], "paper-a")
        self.assertEqual(latest["version"], "v1.1.0")
        self.assertFalse(latest["archived"])
        self.assertFalse(latest["permanent"])
        self.assertEqual(latest["latest"], {"version": "v1.1.0", "path": "paper-a/"})
        self.assertEqual(latest["versions"], versions)
        self.assertEqual(latest["main"], "index.qmd")
        perm = self.meta("paper-a/v/v1.1.0")
        self.assertFalse(perm["hub"]["archived"])
        self.assertTrue(perm["hub"]["permanent"])
        self.assertIs(perm["search"], False)
        old = self.meta("paper-a/v/v1.0.0")
        self.assertTrue(old["hub"]["archived"])
        self.assertTrue(old["hub"]["permanent"])
        self.assertEqual(old["hub"]["commit"], SHA1)
        self.assertEqual(old["version"], "v1.0.0")
        self.assertIs(old["search"], False)
        self.assertEqual(old["format"]["html"]["include-in-header"],
                         [{"text": '<link rel="canonical" href="https://papers.example.org/paper-a/">'}])
        self.assertEqual(old["hub"]["versions"], versions)

    def test_restage_replaces(self):
        self.stage("paper-a", self.doc)
        (self.hub / "paper-a/leftover.txt").write_text("x")
        (self.hub / "_freeze/paper-a/leftover").mkdir()
        self.stage("paper-a", self.doc)
        self.assertFalse((self.hub / "paper-a/leftover.txt").exists())
        self.assertFalse((self.hub / "_freeze/paper-a/leftover").exists())

    def test_without_versions_only_latest(self):
        self.doc["papers"]["paper-a"]["entry"]["versions"] = False
        self.doc["papers"]["paper-a"]["target"] = self.doc["papers"]["paper-a"]["target"][:1]
        res = self.stage("paper-a", self.doc)
        self.assertEqual([f["folder"] for f in res["folders"]], ["paper-a"])
        self.assertEqual(self.meta("paper-a")["hub"]["versions"], [])
        self.assertFalse((self.hub / "paper-a/v").exists())

    def test_refuses_folder_without_marker(self):
        (self.hub / "paper-a").mkdir()
        (self.hub / "paper-a/precious.txt").write_text("keep me")
        with self.assertRaisesRegex(stage.StageError, "wasn't made by stage"):
            self.stage("paper-a", self.doc)
        self.assertTrue((self.hub / "paper-a/precious.txt").is_file())

    def test_no_pins_of_that_kind(self):
        with self.assertRaisesRegex(stage.StageError, "no current pins"):
            self.stage("paper-a", self.doc, which="current")

    def test_missing_sources(self):
        shutil.rmtree(self.hub / "_src/paper-a/v/v1.0.0")
        with self.assertRaisesRegex(stage.StageError, "sources missing"):
            self.stage("paper-a", self.doc)

    def test_entry_metadata_and_paper_metadata(self):
        (self.hub / "_src/paper-a/latest/_metadata.yml").write_text(
            "execute:\n  freeze: false\nlang: en-AU\n")
        self.doc["papers"]["paper-a"]["entry"]["metadata"] = {"subtitle": "From papers.yml"}
        self.stage("paper-a", self.doc)
        m = self.meta("paper-a")
        self.assertEqual(m["lang"], "en-AU")
        self.assertEqual(m["subtitle"], "From papers.yml")
        self.assertEqual(m["execute"]["freeze"], "auto")  # can't be turned off

    def test_frozen_libs_pruned(self):
        libs = self.hub / "_src/paper-a/latest/_freeze/index/libs"
        (libs / "htmlwidgets-1.6.4").mkdir(parents=True)
        (libs / "bootstrap").mkdir()
        html = self.hub / "_src/paper-a/latest/_freeze/index/execute-results/html.json"
        data = json.loads(html.read_text())
        data["result"]["includes"] = {"include-in-header": [
            '<script src="index_files/libs/htmlwidgets-1.6.4/htmlwidgets.js"></script>']}
        html.write_text(json.dumps(data))
        self.doc["papers"]["paper-a"]["entry"]["versions"] = False
        self.doc["papers"]["paper-a"]["target"] = self.doc["papers"]["paper-a"]["target"][:1]
        self.stage("paper-a", self.doc)
        staged = self.hub / "_freeze/paper-a/index/libs"
        self.assertTrue((staged / "htmlwidgets-1.6.4").is_dir())
        self.assertFalse((staged / "bootstrap").exists())


class TestPaperB(StageTestCase):
    """No code (no _freeze/), render list, output-dir, brand, extension."""

    def setUp(self):
        super().setUp()
        self.src("paper-b", "latest", "v1.0.0", helpers.PAPERS / "paper-b/v1.0.0")
        # leftovers a local render could leave in a checkout
        (self.hub / "_src/paper-b/latest/_site").mkdir()
        (self.hub / "_src/paper-b/latest/_site/paper.html").write_text("old")
        (self.hub / "_src/paper-b/latest/.git").write_text("gitdir: elsewhere\n")
        self.doc = self.pins("paper-b", [
            helpers.pin("paper-b", "latest", "v1.0.0", SHA1, self.url, "2026-03-01T00:00:00Z")])

    def test_copy_rules(self):
        res = self.stage("paper-b", self.doc)
        d = self.hub / "paper-b"
        self.assertEqual(res["main"], "paper.qmd")
        self.assertTrue((d / "paper.qmd").is_file())
        self.assertTrue((d / "figures/dot.svg").is_file())
        self.assertTrue((d / "_extensions/fixture/token/token.lua").is_file())
        self.assertTrue((d / "_brand.yml").is_file())
        self.assertFalse((d / "README.md").exists())  # not in the render list
        self.assertFalse((d / "CODE_OF_CONDUCT.md").exists())  # not in the render list
        self.assertFalse((d / "_site").exists())  # output-dir
        self.assertFalse((d / ".git").exists())
        self.assertFalse((self.hub / "_freeze/paper-b").exists())  # no _freeze/ is fine

    def test_brand_recorded(self):
        res = self.stage("paper-b", self.doc)
        self.assertEqual(res["folders"][0]["brand"], "paper-b/_brand.yml")
        m = self.meta("paper-b")
        self.assertEqual(m["hub"]["brand"], "paper-b/_brand.yml")
        self.assertNotIn("brand", m)
        self.assertEqual(m["filters"], ["token"])
        self.assertEqual(m["format"], {"html": {"embed-resources": False}})
        # the paper's own description wins: none is added
        self.assertNotIn("description", m)
        self.assertEqual(yaml.safe_load(stage.brand_profile("paper-b/_brand.yml")),
                         {"brand": "paper-b/_brand.yml"})

    def test_cli_writes_brand_profile(self):
        (self.hub / "pins.json").write_text(json.dumps(self.doc))
        r = subprocess.run([sys.executable, str(helpers.SCRIPTS / "stage.py"), "paper-b",
                            "--pins", "pins.json", "--no-git"],
                           cwd=self.hub, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--profile hub-brand", r.stdout)
        self.assertEqual(yaml.safe_load((self.hub / "_quarto-hub-brand.yml").read_text()),
                         {"brand": "paper-b/_brand.yml"})

    def test_cli_error(self):
        (self.hub / "pins.json").write_text(json.dumps(self.doc))
        r = subprocess.run([sys.executable, str(helpers.SCRIPTS / "stage.py"), "nope",
                            "--pins", "pins.json"], cwd=self.hub, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not in pins.json", r.stderr)


class TestRules(StageTestCase):
    """Small hand-made papers for the edge cases."""

    def paper(self, files: dict, slug="p", entry=None):
        src = self.src(slug, "latest", "v1.0.0")
        for name, text in files.items():
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(text)
        doc = self.pins(slug, [helpers.pin(slug, "latest", "v1.0.0", SHA1, self.url)])
        doc["papers"][slug]["entry"].update(entry or {})
        return doc

    def test_main_document_only_qmd(self):
        doc = self.paper({"_quarto.yml": "project:\n  type: default\n", "paper.qmd": "# x\n"})
        self.assertEqual(self.stage("p", doc)["main"], "paper.qmd")

    def test_main_document_ambiguous(self):
        doc = self.paper({"_quarto.yml": "project: {type: default}\n",
                          "a.qmd": "x", "b.qmd": "y"})
        with self.assertRaisesRegex(stage.StageError, "set `file:`"):
            self.stage("p", doc)

    def test_main_document_from_entry(self):
        doc = self.paper({"_quarto.yml": "project: {type: default}\n",
                          "a.qmd": "x", "b.qmd": "y"}, entry={"file": "b.qmd"})
        self.assertEqual(self.stage("p", doc)["main"], "b.qmd")

    def test_main_document_from_manuscript(self):
        doc = self.paper({"_quarto.yml": "project: {type: manuscript}\nmanuscript:\n"
                                         "  article: article.qmd\n",
                          "article.qmd": "x", "notebook.qmd": "y"})
        res = self.stage("p", doc)
        self.assertEqual(res["main"], "article.qmd")
        self.assertNotIn("manuscript", self.meta("p"))
        self.assertFalse((self.hub / "p/notebook.qmd").exists())

    def test_unsupported_project(self):
        doc = self.paper({"_quarto.yml": "project: {type: book}\n", "index.qmd": "x"})
        with self.assertRaisesRegex(stage.StageError, "mode: link"):
            self.stage("p", doc)
        doc = self.paper({"_quarto.yml": "project:\n  pre-render: x.py\n", "index.qmd": "x"},
                         slug="q")
        with self.assertRaisesRegex(stage.StageError, "pre-render"):
            self.stage("q", doc)

    def test_no_quarto_yml(self):
        doc = self.paper({"index.qmd": "x"})
        with self.assertRaisesRegex(stage.StageError, "no _quarto.yml"):
            self.stage("p", doc)

    def test_top_level_v_folder(self):
        doc = self.paper({"_quarto.yml": "project: {type: default}\n", "index.qmd": "x",
                          "v/notes.md": "x"})
        with self.assertRaisesRegex(stage.StageError, "`v/`"):
            self.stage("p", doc)

    def test_formats_and_self_contained(self):
        doc = self.paper({"_quarto.yml": "format:\n  html:\n    self-contained: true\n"
                                         "  pdf: default\n", "index.qmd": "x"})
        self.stage("p", doc)
        self.assertEqual(self.meta("p")["format"],
                         {"html": {"embed-resources": False}, "pdf": {}})
        doc = self.paper({"_quarto.yml": "format: pdf\n", "index.qmd": "x"}, slug="q")
        self.stage("q", doc)
        self.assertEqual(self.meta("q")["format"], {"html": {"embed-resources": False}, "pdf": {}})

    def test_render_list_globs(self):
        doc = self.paper({"_quarto.yml": "project:\n  render:\n    - '*.qmd'\n"
                                         "    - '!draft.qmd'\n    - chapters/\n",
                          "index.qmd": "x", "draft.qmd": "x", "notes.md": "x",
                          "chapters/one.qmd": "x", "other/two.qmd": "x",
                          "_include.qmd": "x", "data.csv": "1"})
        self.stage("p", doc)
        d = self.hub / "p"
        for kept in ("index.qmd", "chapters/one.qmd", "_include.qmd", "data.csv"):
            self.assertTrue((d / kept).is_file(), kept)
        for gone in ("draft.qmd", "notes.md", "other/two.qmd"):
            self.assertFalse((d / gone).exists(), gone)

    def test_unknown_yaml_tags_survive(self):
        doc = self.paper({"_quarto.yml": "knitr:\n  opts_chunk:\n    fig.width: !expr 7*2\n",
                          "index.qmd": "x"})
        self.stage("p", doc)
        self.assertIn("!expr", (self.hub / "p/_metadata.yml").read_text())

    def test_brand_key_paths(self):
        doc = self.paper({"_quarto.yml": "brand:\n  light: brand/light.yml\n"
                                         "  dark: brand/dark.yml\n", "index.qmd": "x"})
        res = self.stage("p", doc)
        self.assertEqual(res["folders"][0]["brand"],
                         {"light": "p/brand/light.yml", "dark": "p/brand/dark.yml"})
        doc = self.paper({"_quarto.yml": "project: {type: default}\n", "index.qmd": "x"},
                         slug="q")
        self.assertIsNone(self.stage("q", doc)["folders"][0]["brand"])

    def test_render_filter(self):
        keep = stage.render_filter(["index.qmd", "**/*.md", "!drafts/**"])
        self.assertTrue(keep("index.qmd"))
        self.assertTrue(keep("a/b/c.md"))
        self.assertTrue(keep("c.md"))
        self.assertFalse(keep("drafts/x.md"))
        self.assertFalse(keep("other.qmd"))
        self.assertIsNone(stage.render_filter(None))


if __name__ == "__main__":
    unittest.main()


class TestGit(StageTestCase):
    """Each version folder becomes a git repository at its pin's commit."""

    def setUp(self):
        super().setUp()
        self.origin = self.tmp / "origin"
        self.commits = {}
        for tag in ("v1.0.0", "v1.1.0"):
            if self.origin.exists():
                for p in self.origin.iterdir():
                    if p.name != ".git":
                        shutil.rmtree(p) if p.is_dir() else p.unlink()
            shutil.copytree(helpers.PAPERS / "paper-a" / tag, self.origin, dirs_exist_ok=True)
            if not (self.origin / ".git").exists():
                helpers.git("init", "-q", cwd=self.origin)
            helpers.git("add", "-A", cwd=self.origin)
            helpers.git("commit", "-q", "-m", tag, cwd=self.origin)
            helpers.git("tag", tag, cwd=self.origin)
            self.commits[tag] = helpers.git("rev-parse", "HEAD", cwd=self.origin)
        url = self.origin.as_uri()
        self.checkout("latest", "v1.1.0", url)
        self.checkout("archived", "v1.0.0", url)
        self.doc = self.pins("paper-a", [
            helpers.pin("paper-a", "latest", "v1.1.0", self.commits["v1.1.0"], url),
            helpers.pin("paper-a", "archived", "v1.0.0", self.commits["v1.0.0"], url),
        ], versions="all")

    def checkout(self, role, tag, url):
        """A depth-1 checkout of the tag's commit, as build.ensure_checkout makes."""
        path = self.src("paper-a", role, tag)
        helpers.git("init", "-q", cwd=path)
        helpers.git("-c", "protocol.file.allow=always", "fetch", "-q", "--depth", "1", url,
                    self.commits[tag], cwd=path)
        helpers.git("checkout", "-q", "--detach", self.commits[tag], cwd=path)
        return path

    def stage(self, slug, doc, which="target"):
        return stage.stage(slug, doc, which, root=self.hub, log=lambda m: None)

    def test_folders_are_repositories_at_their_pins(self):
        self.stage("paper-a", self.doc)
        for folder, tag in [("paper-a", "v1.1.0"), ("paper-a/v/v1.1.0", "v1.1.0"),
                            ("paper-a/v/v1.0.0", "v1.0.0")]:
            d = self.hub / folder
            c = self.commits[tag]
            self.assertEqual(helpers.git("rev-parse", "--show-toplevel", cwd=d),
                             str(d.resolve()), folder)
            self.assertEqual(helpers.git("rev-parse", "HEAD", cwd=d), c, folder)
            self.assertEqual(helpers.git("rev-parse", f"refs/tags/{tag}^{{commit}}", cwd=d), c)
            # history is readable in a depth-1 pin
            self.assertEqual(helpers.git("log", "--format=%H", cwd=d), c)
            # the main document is in HEAD at its path in the paper's repository
            self.assertEqual(helpers.git("ls-tree", "--name-only", "HEAD", "--", "index.qmd",
                                         cwd=d), "index.qmd")
            # the index is HEAD's, so status shows only what stage changed
            status = helpers.git("status", "--porcelain", "--untracked-files=no", cwd=d)
            self.assertIn(" D _quarto.yml", status.splitlines())

    def test_pin_checkout_untouched(self):
        pin = self.hub / "_src/paper-a/latest"
        before = sorted(p.relative_to(pin) for p in (pin / ".git").rglob("*"))
        self.stage("paper-a", self.doc)
        self.assertEqual(helpers.git("status", "--porcelain", cwd=pin), "")
        after = sorted(p.relative_to(pin) for p in (pin / ".git").rglob("*"))
        self.assertEqual(before, after)

    def test_restage(self):
        self.stage("paper-a", self.doc)
        self.stage("paper-a", self.doc)
        self.assertEqual(helpers.git("rev-parse", "HEAD", cwd=self.hub / "paper-a"),
                         self.commits["v1.1.0"])

    def test_checkout_not_at_pin(self):
        pins = self.doc["papers"]["paper-a"]["target"]
        pins[0]["commit"] = self.commits["v1.0.0"]
        with self.assertRaisesRegex(stage.StageError, "not the pinned"):
            self.stage("paper-a", self.doc)

    def test_sources_not_a_checkout(self):
        shutil.rmtree(self.hub / "_src/paper-a/v/v1.0.0/.git")
        with self.assertRaisesRegex(stage.StageError, "isn't a git checkout of its own"):
            self.stage("paper-a", self.doc)
