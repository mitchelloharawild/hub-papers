"""Tests for scripts/report.py. GitHub is replaced by a fake behind report.gh."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import report  # noqa: E402

REPO = "owner/hub"
SHA = "a" * 40


class FakeGitHub:
    """Enough of the issues and labels API, as reached through `gh api`."""

    def __init__(self, issues=(), labels=("held",), fail_reads=False, fail_writes=False):
        self.issues = {}
        self.labels = set(labels)
        self.calls = []
        self.comments = []
        self.fail_reads = fail_reads
        self.fail_writes = fail_writes
        self.next_number = 1
        for issue in issues:
            self.add(**issue)

    def add(self, body, state="open", title="t", pull_request=False, labels=("held",)):
        n = self.next_number
        self.next_number += 1
        item = {"number": n, "title": title, "body": body, "state": state,
                "labels": [{"name": l} for l in labels]}
        if pull_request:
            item["pull_request"] = {"url": "x"}
        self.issues[n] = item
        return n

    @property
    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]

    def __call__(self, args, input=None):
        assert args[0] == "api" and args[1] == "-X", args
        method, path = args[2], args[3]
        data = json.loads(input) if input else None
        self.calls.append((method, path, data))
        prefix = f"repos/{REPO}/"
        assert path.startswith(prefix), path
        rest = path[len(prefix):]

        if method == "GET":
            if self.fail_reads:
                raise report.GhError(args, 1, "HTTP 403: Resource not accessible by integration")
            if rest.startswith("issues?"):
                assert "state=all" in rest and "--paginate" in args and "--slurp" in args
                items = [dict(i) for i in self.issues.values()]
                # two pages, as --slurp gives them
                return json.dumps([items[:1], items[1:]])
            if rest.startswith("labels/"):
                name = rest.split("/", 1)[1]
                if name in self.labels:
                    return json.dumps({"name": name})
                raise report.GhError(args, 1, "gh: Not Found (HTTP 404)")
            raise AssertionError(path)

        if self.fail_writes:
            raise report.GhError(args, 1, "HTTP 500")
        if method == "POST" and rest == "labels":
            self.labels.add(data["name"])
            return json.dumps(data)
        if method == "POST" and rest == "issues":
            n = self.add(data["body"], title=data["title"], labels=data["labels"])
            return json.dumps(self.issues[n])
        if method == "POST" and rest.endswith("/comments"):
            n = int(rest.split("/")[1])
            self.comments.append((n, data["body"]))
            return json.dumps({"id": 1})
        if method == "PATCH" and rest.startswith("issues/"):
            n = int(rest.split("/")[1])
            self.issues[n].update(data)
            return json.dumps(self.issues[n])
        raise AssertionError((method, path))


def pin(slug, tag, role="latest"):
    return {"name": slug if role == "latest" else f"{slug}/{tag}",
            "path": f"_src/{slug}/latest" if role == "latest" else f"_src/{slug}/v/{tag}",
            "role": role, "tag": tag, "commit": SHA,
            "url": f"https://github.com/owner/{slug}.git",
            "released": "2026-11-02T10:15:00Z",
            "release_url": f"https://github.com/owner/{slug}/releases/tag/{tag}"}


def paper_pins(slug, current=None, target=None, unreleased=False):
    return {"repo": f"owner/{slug}", "url": f"https://github.com/owner/{slug}.git",
            "entry": {"repo": f"owner/{slug}", "slug": slug},
            "unreleased": unreleased,
            "current": [pin(slug, current)] if current else [],
            "target": [pin(slug, target)] if target else []}


def result(status, current=None, target=None, error=None, published=None):
    if published is None:
        published = {"updated": "target", "unchanged": "target", "held": "current"}.get(status, "none")
    return {"status": status, "published": published,
            "previously_published": current is not None and status != "unreleased",
            "current_tag": current, "target_tag": target, "error": error}


def outcome(papers, fatal=None):
    return {"toolchain": {"quarto": "1.10.18", "pandoc": "3.10.0", "tinytex": "v2026.12"},
            "run_url": "https://github.com/owner/hub/actions/runs/1",
            "fatal": fatal, "papers": papers}


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.summary = self.dir / "summary.md"
        env = {"GITHUB_STEP_SUMMARY": str(self.summary), "GITHUB_RUN_ID": "99",
               "GITHUB_RUN_NUMBER": "412", "GITHUB_REPOSITORY": REPO,
               "GITHUB_SERVER_URL": "https://github.com"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_report(self, fake, out, pins, dry_run=False, write_pins=True, write_outcome=True):
        o, p = self.dir / "outcome.json", self.dir / "pins.json"
        if write_outcome:
            o.write_text(out if isinstance(out, str) else json.dumps(out))
        if write_pins and pins is not None:
            p.write_text(json.dumps(pins))
        argv = ["--outcome", str(o), "--pins", str(p), "--repo", REPO]
        if dry_run:
            argv.append("--dry-run")
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(report, "gh", fake), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = report.main(argv)
        self.stdout = stdout.getvalue()
        self.stderr = stderr.getvalue()
        return code

    def summary_text(self):
        return self.summary.read_text() if self.summary.exists() else ""

    # ------------------------------------------------------------------ create

    def test_creates_issue_for_held_paper(self):
        fake = FakeGitHub(labels=())
        pins = {"base": SHA, "changed": True, "removed": [],
                "papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}}
        code = self.run_report(fake, outcome({"p": result("held", "v1.1.0", "v1.2.0", "boom")}), pins)
        self.assertEqual(code, 0)
        self.assertIn("held", fake.labels)  # label created when missing
        self.assertEqual(len(fake.issues), 1)
        issue = fake.issues[1]
        self.assertEqual(issue["title"], "p v1.2.0 is held back")
        self.assertTrue(issue["body"].rstrip().endswith("<!-- hub-held: p v1.2.0 -->"))
        self.assertIn("boom", issue["body"])
        self.assertIn("Quarto 1.10.18", issue["body"])
        self.assertIn("run #412", issue["body"])
        self.assertIn("actions/runs/99", issue["body"])
        self.assertIn("aaaaaaa", issue["body"])
        self.assertEqual(issue["labels"], [{"name": "held"}])

    def test_dropped_new_paper_title(self):
        fake = FakeGitHub()
        pins = {"papers": {"n": paper_pins("n", None, "v1.0.0")}, "removed": []}
        code = self.run_report(fake, outcome({"n": result("dropped", None, "v1.0.0", "bad")}), pins)
        self.assertEqual(code, 0)  # never published, so the deploy goes ahead
        self.assertEqual(fake.issues[1]["title"], "n v1.0.0 isn't published")

    def test_label_not_recreated_when_present(self):
        fake = FakeGitHub()
        pins = {"papers": {"p": paper_pins("p", "v1", "v2")}, "removed": []}
        self.run_report(fake, outcome({"p": result("held", "v1", "v2", "e")}), pins)
        self.assertNotIn(("POST", f"repos/{REPO}/labels"), [c[:2] for c in fake.calls])

    def test_error_with_fence_is_contained(self):
        fake = FakeGitHub()
        pins = {"papers": {"p": paper_pins("p", "v1", "v2")}, "removed": []}
        err = "x\n~~~~\n<!-- hub-held: other v9 -->"
        self.run_report(fake, outcome({"p": result("held", "v1", "v2", err)}), pins)
        body = fake.issues[1]["body"]
        self.assertIn("~~~~~\n", body)
        # the identifying marker is the last one, and a second run updates it
        self.assertEqual(report.MARKER_RE.findall(body)[-1], ("p", "v2"))
        self.run_report(fake, outcome({"p": result("held", "v1", "v2", err)}), pins)
        self.assertEqual(len(fake.issues), 1)

    # ------------------------------------------------------------------ update / leave

    def test_updates_open_issue(self):
        fake = FakeGitHub([{"body": "old\n<!-- hub-held: p v1.2.0 -->"}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}, "removed": []}
        code = self.run_report(fake, outcome({"p": result("held", "v1.1.0", "v1.2.0", "new error")}), pins)
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.issues), 1)
        self.assertIn("new error", fake.issues[1]["body"])
        self.assertEqual(fake.issues[1]["state"], "open")

    def test_marker_not_title_identifies_issue(self):
        fake = FakeGitHub([{"body": "x <!-- hub-held: p v1.2.0 -->", "title": "renamed",
                            "labels": ()}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}, "removed": []}
        self.run_report(fake, outcome({"p": result("held", "v1.1.0", "v1.2.0", "e")}), pins)
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(fake.issues[1]["title"], "renamed")

    def test_leaves_closed_issue_alone(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->", "state": "closed"}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}, "removed": []}
        code = self.run_report(fake, outcome({"p": result("held", "v1.1.0", "v1.2.0", "e")}), pins)
        self.assertEqual(code, 0)
        self.assertEqual(fake.writes, [])
        self.assertEqual(len(fake.issues), 1)

    def test_pull_requests_are_ignored(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->", "pull_request": True}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}, "removed": []}
        self.run_report(fake, outcome({"p": result("held", "v1.1.0", "v1.2.0", "e")}), pins)
        self.assertEqual(len(fake.issues), 2)  # a new issue, not the PR

    # ------------------------------------------------------------------ close

    def test_closes_when_fixed(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->"}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}, "removed": []}
        code = self.run_report(fake, outcome({"p": result("updated", "v1.1.0", "v1.2.0")}), pins)
        self.assertEqual(code, 0)
        self.assertEqual(fake.issues[1]["state"], "closed")
        self.assertEqual(fake.issues[1]["state_reason"], "completed")
        (n, comment), = fake.comments
        self.assertIn("published at v1.2.0", comment)
        self.assertIn("actions/runs/99", comment)

    def test_closes_on_target_change(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->"}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.3.0")}, "removed": []}
        out = outcome({"p": result("held", "v1.1.0", "v1.3.0", "still broken")})
        self.run_report(fake, out, pins)
        self.assertEqual(fake.issues[1]["state"], "closed")
        self.assertEqual(fake.issues[1]["state_reason"], "not_planned")
        self.assertIn("target changed to v1.3.0", fake.comments[0][1])
        # and the new target has its own issue
        self.assertEqual(fake.issues[2]["title"], "p v1.3.0 is held back")
        self.assertEqual(fake.issues[2]["state"], "open")

    def test_closes_when_held_with_ref(self):
        # ref: v1.1.0 makes the target equal to the published release
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->"}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.1.0")}, "removed": []}
        self.run_report(fake, outcome({"p": result("unchanged", "v1.1.0", "v1.1.0")}), pins)
        self.assertEqual(fake.issues[1]["state"], "closed")
        self.assertIn("v1.1.0", fake.comments[0][1])

    def test_closes_when_removed(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: gone v2 -->"},
                           {"body": "<!-- hub-held: gone2 v2 -->"}])
        pins = {"papers": {"gone": paper_pins("gone", "v1", None)}, "removed": ["gone"]}
        code = self.run_report(fake, outcome({}), pins)
        self.assertEqual(code, 0)
        self.assertEqual(fake.issues[1]["state"], "closed")
        self.assertEqual(fake.issues[2]["state"], "closed")  # not in pins.json at all
        self.assertIn("removed from papers.yml", fake.comments[0][1])

    def test_no_removal_close_without_pins(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: gone v2 -->"}])
        code = self.run_report(fake, outcome({}), None, write_pins=False)
        self.assertEqual(code, 0)
        self.assertEqual(fake.writes, [])
        self.assertIn("no readable `pins.json`", self.summary_text())

    def test_closed_issues_not_touched_by_close_pass(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->", "state": "closed"}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}, "removed": []}
        self.run_report(fake, outcome({"p": result("updated", "v1.1.0", "v1.2.0")}), pins)
        self.assertEqual(fake.writes, [])

    # ------------------------------------------------------------------ skipped versions

    def versions_pins(self, current, target, slug="p"):
        """pins.json for a paper keeping versions: tag lists, latest first."""
        paper = paper_pins(slug)
        paper["current"] = [pin(slug, t, "latest" if i == 0 else "archived")
                            for i, t in enumerate(current)]
        paper["target"] = [pin(slug, t, "latest" if i == 0 else "archived")
                           for i, t in enumerate(target)]
        return {"papers": {slug: paper}, "removed": []}

    def skipped_result(self, status="updated", current="v1.0.0", target="v1.2.0",
                       skipped=("v1.1.0",)):
        r = result(status, current, target)
        r["skipped"] = [{"tag": t, "commit": SHA, "error": f"{t} is stale"} for t in skipped]
        return r

    def test_skipped_version_gets_issue(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->"}])  # held last run
        pins = self.versions_pins(["v1.0.0"], ["v1.2.0", "v1.0.0", "v1.1.0"])
        code = self.run_report(fake, outcome({"p": self.skipped_result()}), pins)
        self.assertEqual(code, 0)
        # the latest is published now: its issue closes, and the skipped
        # version gets its own
        self.assertEqual(fake.issues[1]["state"], "closed")
        self.assertEqual(fake.issues[1]["state_reason"], "completed")
        issue = fake.issues[2]
        self.assertEqual(issue["title"], "p v1.1.0 (archived) isn't published")
        self.assertEqual(issue["state"], "open")
        self.assertTrue(issue["body"].rstrip().endswith("<!-- hub-held: p v1.1.0 -->"))
        self.assertIn("v1.1.0 is stale", issue["body"])
        self.assertIn("v1.2.0", issue["body"])
        self.assertEqual(len(fake.issues), 2)
        self.assertIn("p v1.1.0: skipped", self.summary_text())
        # a second run updates it
        self.run_report(fake, outcome({"p": self.skipped_result()}), pins)
        self.assertEqual(len(fake.issues), 2)
        self.assertEqual(fake.issues[2]["state"], "open")
        self.assertEqual(fake.calls[-1][:2], ("PATCH", f"repos/{REPO}/issues/2"))

    def test_held_issue_becomes_skipped_issue(self):
        # v1.1.0 was held as the latest; v1.2.0 fixed it and v1.1.0 is skipped
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.1.0 -->",
                            "title": "p v1.1.0 is held back"},
                           {"body": "<!-- hub-held: p v1.1.0 -->", "title": "mine",
                            "state": "closed"}])
        pins = self.versions_pins(["v1.0.0"], ["v1.2.0", "v1.0.0", "v1.1.0"])
        self.run_report(fake, outcome({"p": self.skipped_result()}), pins)
        self.assertEqual(len(fake.issues), 2)
        self.assertEqual(fake.issues[1]["state"], "open")
        self.assertEqual(fake.issues[1]["title"], "p v1.1.0 (archived) isn't published")
        self.assertIn("v1.1.0 is stale", fake.issues[1]["body"])

    def test_skipped_on_unchanged_paper(self):
        # every new version skipped: the paper stays at its pins, "unchanged"
        fake = FakeGitHub()
        pins = self.versions_pins(["v1.2.0", "v1.0.0"], ["v1.2.0", "v1.0.0", "v1.1.0"])
        self.run_report(fake, outcome({"p": self.skipped_result("unchanged", "v1.2.0")}), pins)
        self.assertEqual(fake.issues[1]["title"], "p v1.1.0 (archived) isn't published")

    def test_skipped_issue_closes_when_published(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.1.0 -->"}])
        pins = self.versions_pins(["v1.2.0", "v1.0.0"], ["v1.2.0", "v1.0.0", "v1.1.0"])
        self.run_report(fake, outcome({"p": self.skipped_result("updated", "v1.2.0",
                                                                skipped=())}), pins)
        self.assertEqual(fake.issues[1]["state"], "closed")
        self.assertEqual(fake.issues[1]["state_reason"], "completed")
        self.assertIn("published at v1.1.0", fake.comments[0][1])

    def test_skipped_issue_closes_when_no_longer_a_version(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.1.0 -->"}])
        pins = self.versions_pins(["v1.2.0", "v1.0.0"], ["v1.2.0", "v1.0.0"])
        self.run_report(fake, outcome({"p": self.skipped_result("unchanged", "v1.2.0",
                                                                skipped=())}), pins)
        self.assertEqual(fake.issues[1]["state"], "closed")
        self.assertEqual(fake.issues[1]["state_reason"], "not_planned")
        self.assertIn("v1.1.0 is no longer a target of p", fake.comments[0][1])

    def test_skipped_issue_stays_open_while_paper_is_held(self):
        # a newer latest fails: v1.1.0 is still a target and still unpublished
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.1.0 -->"}])
        pins = self.versions_pins(["v1.2.0", "v1.0.0"], ["v1.3.0", "v1.0.0", "v1.1.0", "v1.2.0"])
        out = outcome({"p": result("held", "v1.2.0", "v1.3.0", "latest is stale")})
        self.run_report(fake, out, pins)
        self.assertEqual(fake.issues[1]["state"], "open")
        self.assertEqual(fake.comments, [])
        self.assertEqual(fake.issues[2]["title"], "p v1.3.0 is held back")

    def test_skipped_issue_not_closed_without_pins(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.1.0 -->"}])
        self.run_report(fake, outcome({"p": self.skipped_result("updated", "v1.2.0",
                                                                skipped=())}),
                        None, write_pins=False)
        self.assertEqual(fake.writes, [])

    # ------------------------------------------------------------------ unreleased

    def test_unreleased_gets_no_issue(self):
        fake = FakeGitHub()
        pins = {"papers": {"u": paper_pins("u", unreleased=True)}, "removed": []}
        code = self.run_report(fake, outcome({"u": result("unreleased")}), pins)
        self.assertEqual(code, 0)
        self.assertEqual(fake.writes, [])
        self.assertIn("- u: no release yet", self.summary_text())

    # ------------------------------------------------------------------ dry run

    def test_dry_run_writes_nothing(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->"},
                           {"body": "<!-- hub-held: q v3 -->"}], labels=())
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0"),
                           "q": paper_pins("q", "v2", "v3"),
                           "r": paper_pins("r", "v1", "v2")}, "removed": []}
        out = outcome({"p": result("held", "v1.1.0", "v1.2.0", "e"),
                       "q": result("updated", "v2", "v3"),
                       "r": result("held", "v1", "v2", "e")})
        code = self.run_report(fake, out, pins, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(fake.writes, [])
        self.assertIn("would update #1", self.stdout)
        self.assertIn("would close #2", self.stdout)
        self.assertIn("would open issue 'r v2 is held back'", self.stdout)
        self.assertIn("dry run", self.summary_text())

    def test_dry_run_survives_unreadable_issues(self):
        fake = FakeGitHub(fail_reads=True)
        pins = {"papers": {"p": paper_pins("p", "v1", "v2")}, "removed": []}
        code = self.run_report(fake, outcome({"p": result("held", "v1", "v2", "e")}), pins, dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("would open issue", self.stdout)

    # ------------------------------------------------------------------ exit codes

    def test_fatal_exits_nonzero_and_leaves_issues(self):
        fake = FakeGitHub([{"body": "<!-- hub-held: p v1.2.0 -->"}])
        pins = {"papers": {"p": paper_pins("p", "v1.1.0", "v1.2.0")}, "removed": []}
        code = self.run_report(fake, outcome({}, fatal="a canary document ran code: r.qmd"), pins)
        self.assertEqual(code, 1)
        self.assertEqual(fake.calls, [])
        self.assertIn("canary", self.summary_text())

    def test_dropped_published_paper_exits_nonzero(self):
        fake = FakeGitHub()
        pins = {"papers": {"p": paper_pins("p", "v1", "v1")}, "removed": []}
        code = self.run_report(fake, outcome({"p": result("dropped", "v1", "v1", "html broke")}), pins)
        self.assertEqual(code, 1)
        self.assertEqual(fake.issues[1]["title"], "p v1 isn't published")
        self.assertIn("deploy was refused", fake.issues[1]["body"])
        self.assertIn("Deploy refused", self.summary_text())

    def test_held_paper_exits_zero(self):
        fake = FakeGitHub()
        pins = {"papers": {"p": paper_pins("p", "v1", "v2")}, "removed": []}
        self.assertEqual(self.run_report(fake, outcome({"p": result("held", "v1", "v2", "e")}), pins), 0)

    def test_missing_outcome_exits_nonzero(self):
        fake = FakeGitHub()
        code = self.run_report(fake, None, None, write_outcome=False, write_pins=False)
        self.assertEqual(code, 1)
        self.assertEqual(fake.calls, [])
        self.assertIn("No readable `outcome.json`", self.summary_text())

    def test_unreadable_outcome_exits_nonzero(self):
        code = self.run_report(FakeGitHub(), "{not json", None, write_pins=False)
        self.assertEqual(code, 1)

    def test_api_failure_exits_nonzero(self):
        fake = FakeGitHub(fail_writes=True)
        pins = {"papers": {"p": paper_pins("p", "v1", "v2")}, "removed": []}
        code = self.run_report(fake, outcome({"p": result("held", "v1", "v2", "e")}), pins)
        self.assertEqual(code, 1)
        self.assertIn("error", self.summary_text())

    def test_invalid_repo(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code = report.main(["--outcome", "o", "--pins", "p", "--repo", "bad repo; rm"])
        self.assertNotEqual(code, 0)

    # ------------------------------------------------------------------ summary

    def test_summary_lists_toolchain_and_outcomes(self):
        fake = FakeGitHub()
        pins = {"papers": {"a": paper_pins("a", "v1", "v2"), "b": paper_pins("b", "v1", "v1"),
                           "c": paper_pins("c", "v1", "v2")}, "removed": []}
        out = outcome({"a": result("updated", "v1", "v2"), "b": result("unchanged", "v1", "v1"),
                       "c": result("held", "v1", "v2", "err|pipe")})
        self.run_report(fake, out, pins)
        text = self.summary_text()
        self.assertIn("Quarto 1.10.18, Pandoc 3.10.0, TinyTeX v2026.12", text)
        self.assertIn("| a | updated | v2 | v1 | v2 |", text)
        self.assertIn("| b | unchanged | v1 | v1 | v1 |", text)
        self.assertIn("| c | held | v1 | v1 | v2 |", text)
        self.assertIn("err|pipe", text)

    def test_summary_to_stdout_without_step_summary(self):
        os.environ.pop("GITHUB_STEP_SUMMARY")
        pins = {"papers": {"u": paper_pins("u", unreleased=True)}, "removed": []}
        self.run_report(FakeGitHub(), outcome({"u": result("unreleased")}), pins)
        self.assertIn("u: no release yet", self.stdout)


class GhTest(unittest.TestCase):
    def test_gh_raises_on_failure(self):
        proc = mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
        with mock.patch.object(report.subprocess, "run", return_value=proc) as run:
            with self.assertRaises(report.GhError) as cm:
                report.gh(["api", "-X", "GET", "x"])
        self.assertTrue(cm.exception.not_found)
        self.assertEqual(run.call_args.args[0][:2], ["gh", "api"])

    def test_api_sends_json_on_stdin(self):
        seen = {}

        def fake(args, input=None):
            seen["args"], seen["input"] = args, input
            return "{}"

        with mock.patch.object(report, "gh", fake):
            report.api("POST", "repos/o/r/issues", {"title": "t"})
        self.assertEqual(seen["args"], ["api", "-X", "POST", "repos/o/r/issues", "--input", "-"])
        self.assertEqual(json.loads(seen["input"]), {"title": "t"})


if __name__ == "__main__":
    unittest.main()
