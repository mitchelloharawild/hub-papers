#!/usr/bin/env python3
"""Report a sync run: issues for held papers, and the run summary.

    scripts/report.py --outcome outcome.json --pins pins.json \
        --repo owner/name [--dry-run]

Reads `outcome.json` (from build.py) and `pins.json` (from sync.py resolve);
see _dev/interfaces.md ("outcome.json", "Issues") and _dev/updates.md
("Reporting: issues").

- Each `held` or `dropped` paper has one issue per target tag, found by the
  marker `<!-- hub-held: <slug> <target_tag> -->` at the end of its body.
  Open: its body is updated. Closed: left alone. None: one is opened, with
  the label `held` (created if missing).
- Open issues with a marker whose paper is now published at that tag or
  another, whose target changed, or that was removed from papers.yml are
  closed with a comment giving the reason and the run.
- `unreleased` papers get no issue, only a line in the summary.
- The toolchain and every paper's outcome go to $GITHUB_STEP_SUMMARY (or to
  stdout when it isn't set).

With --dry-run nothing is written to GitHub: the intended actions are
printed. Issues are still read; if they can't be, the dry run goes on
without them.

Exit status: 0 when the hub is fine, held papers included. 1 for a hub
problem: no readable outcome.json, `fatal` set, a previously published paper
dropped (deploy refused), or a GitHub API failure while writing issues.

Every GitHub call goes through gh().
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

LABEL = "held"
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "A paper release the hub couldn't publish"
MARKER_RE = re.compile(r"<!--\s*hub-held:\s*(\S+)\s+(\S+)\s*-->")
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
MAX_ERROR = 6000


class GhError(Exception):
    """A failed `gh` command."""

    def __init__(self, args, returncode, stderr):
        self.args_ = list(args)
        self.returncode = returncode
        self.stderr = stderr or ""
        super().__init__(f"gh {' '.join(args[:4])} failed ({returncode}): {self.stderr.strip()}")

    @property
    def not_found(self):
        return "HTTP 404" in self.stderr or "Not Found" in self.stderr


def gh(args, input=None):
    """Run `gh` with `args` and return its stdout. The only call to GitHub."""
    proc = subprocess.run(["gh", *args], input=input, capture_output=True, text=True)
    if proc.returncode != 0:
        raise GhError(args, proc.returncode, proc.stderr)
    return proc.stdout


def api(method, path, data=None, paginate=False):
    args = ["api", "-X", method, path]
    if paginate:
        args += ["--paginate", "--slurp"]
    if data is not None:
        args += ["--input", "-"]
    out = gh(args, input=json.dumps(data) if data is not None else None)
    return json.loads(out) if out.strip() else None


# --------------------------------------------------------------------------
# Inputs


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def marker(slug, tag):
    return f"<!-- hub-held: {slug} {tag} -->"


def latest_pin(pins, slug, which="target"):
    if not pins:
        return None
    paper = pins.get("papers", {}).get(slug) or {}
    for pin in paper.get(which) or []:
        if pin.get("role") == "latest":
            return pin
    return None


def toolchain_line(outcome):
    tc = outcome.get("toolchain") or {}
    parts = [f"{name} {tc[key]}" for key, name in
             (("quarto", "Quarto"), ("pandoc", "Pandoc"), ("tinytex", "TinyTeX"))
             if tc.get(key)]
    return ", ".join(parts) if parts else "toolchain versions unknown"


def run_link(outcome):
    """(text, url) of this run: from the Actions environment, else outcome.json."""
    env = os.environ
    url = None
    if env.get("GITHUB_RUN_ID") and env.get("GITHUB_REPOSITORY"):
        server = env.get("GITHUB_SERVER_URL", "https://github.com")
        url = f"{server}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    url = url or outcome.get("run_url")
    number = env.get("GITHUB_RUN_NUMBER")
    text = f"run #{number}" if number else "run"
    return text, url


def run_ref(outcome):
    text, url = run_link(outcome)
    return f"[{text}]({url})" if url else "a local run"


def fence(text):
    """`text` in a code fence that it can't close."""
    longest = max((len(m) for m in re.findall(r"~+", text)), default=0)
    f = "~" * max(3, longest + 1)
    return f"{f}\n{text}\n{f}"


def truncate(text, limit=MAX_ERROR):
    text = (text or "").strip() or "(no error message)"
    return text if len(text) <= limit else text[:limit] + "\n… (truncated)"


# --------------------------------------------------------------------------
# Issue text


def issue_title(slug, paper):
    tag = paper["target_tag"]
    if paper["status"] == "held":
        return f"{slug} {tag} is held back"
    return f"{slug} {tag} isn't published"


def issue_body(slug, paper, pins, outcome):
    tag = paper["target_tag"]
    current = paper.get("current_tag")
    pin = latest_pin(pins, slug, "target") or {}
    entry = ((pins or {}).get("papers", {}).get(slug) or {})
    repo = entry.get("repo")
    commit = (pin.get("commit") or "")[:7]
    target = f"[{tag}]({pin['release_url']})" if pin.get("release_url") else tag
    if commit:
        target += f" (commit `{commit}`)"

    if paper["status"] == "held":
        lead = (f"**{slug}** stays at {current} on the site: its target "
                f"release {tag} didn't render.")
    elif paper.get("previously_published"):
        lead = (f"**{slug}** failed at its target release {tag} and also at "
                f"its published release {current}, so the deploy was refused "
                f"and the live site still shows {current}. A paper that "
                f"rendered before failing now usually means the hub's "
                f"environment changed (Quarto, a filter, the decoration).")
    else:
        lead = (f"**{slug}** {tag} isn't on the site: it didn't render, and "
                f"there is no earlier release to fall back to.")

    lines = [lead, ""]
    if repo:
        lines.append(f"- Repository: {repo}")
    lines.append(f"- Published: {current or 'nothing'}")
    lines.append(f"- Target: {target}")
    lines += ["", "Error:", "", fence(truncate(paper.get("error"))), "",
              f"{toolchain_line(outcome)}, {run_ref(outcome)}.", "",
              "This issue is updated by each run while the release is held, "
              "and closed once the paper is published at this release or "
              "another, or removed. Closing it by hand stops the updates for "
              "this release.", "",
              marker(slug, tag)]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Issues


class Reporter:
    def __init__(self, repo, outcome, pins, dry_run=False, log=print):
        self.repo = repo
        self.outcome = outcome
        self.pins = pins
        self.dry_run = dry_run
        self.log = log
        self.actions = []   # (kind, text) for the summary
        self.errors = []    # GitHub failures while writing
        self._label_checked = False

    def note(self, kind, text):
        self.actions.append((kind, text))
        self.log(("would " if self.dry_run else "") + text)

    # -- reads

    def list_issues(self):
        """Every issue carrying a marker: dicts with number, state, slug, tag."""
        pages = api("GET", f"repos/{self.repo}/issues?state=all&per_page=100",
                    paginate=True) or []
        # --slurp gives a list of pages; tolerate a flat list as well.
        items = []
        for page in pages:
            items.extend(page if isinstance(page, list) else [page])
        found = []
        for item in items:
            if "pull_request" in item:
                continue
            # The body ends with the marker; an error quoted above it can't
            # stand in for it.
            marks = MARKER_RE.findall(item.get("body") or "")
            if marks:
                slug, tag = marks[-1]
                found.append({"number": item["number"], "state": item["state"],
                              "slug": slug, "tag": tag})
        found.sort(key=lambda i: i["number"])
        return found

    # -- writes

    def ensure_label(self):
        if self._label_checked or self.dry_run:
            return
        try:
            api("GET", f"repos/{self.repo}/labels/{LABEL}")
        except GhError as e:
            if not e.not_found:
                raise
            try:
                api("POST", f"repos/{self.repo}/labels",
                    {"name": LABEL, "color": LABEL_COLOR,
                     "description": LABEL_DESCRIPTION})
                self.log(f"created label {LABEL}")
            except GhError as e2:
                if "already_exists" not in e2.stderr and "HTTP 422" not in e2.stderr:
                    raise
        self._label_checked = True

    def create(self, slug, paper):
        title = issue_title(slug, paper)
        self.note("create", f"open issue '{title}'")
        if self.dry_run:
            return
        self.ensure_label()
        created = api("POST", f"repos/{self.repo}/issues",
                      {"title": title, "body": issue_body(slug, paper, self.pins, self.outcome),
                       "labels": [LABEL]})
        if created and created.get("number"):
            self.actions[-1] = ("create", f"opened #{created['number']} '{title}'")

    def update(self, number, slug, paper):
        self.note("update", f"update #{number} ({slug} {paper['target_tag']})")
        if self.dry_run:
            return
        api("PATCH", f"repos/{self.repo}/issues/{number}",
            {"body": issue_body(slug, paper, self.pins, self.outcome)})

    def close(self, number, slug, tag, reason, completed):
        self.note("close", f"close #{number} ({slug} {tag}): {reason}")
        if self.dry_run:
            return
        api("POST", f"repos/{self.repo}/issues/{number}/comments",
            {"body": f"Closing: {reason}. See {run_ref(self.outcome)}."})
        api("PATCH", f"repos/{self.repo}/issues/{number}",
            {"state": "closed",
             "state_reason": "completed" if completed else "not_planned"})

    # -- logic

    def close_reason(self, slug, tag):
        """(reason, completed) to close an open issue for slug/tag, or None."""
        papers = self.outcome.get("papers") or {}
        if self.pins is not None:
            pin_papers = self.pins.get("papers") or {}
            if slug in (self.pins.get("removed") or []) or slug not in pin_papers:
                return f"{slug} was removed from papers.yml", False
        paper = papers.get(slug)
        if paper is None:
            return None
        status, target = paper.get("status"), paper.get("target_tag")
        if status in ("updated", "unchanged"):
            if target == tag:
                return f"{slug} is now published at {tag}", True
            return (f"{slug}'s target is now {target or 'its published release'}, "
                    f"which is published"), False
        if status in ("held", "dropped"):
            if target and target != tag:
                return f"{slug}'s target changed to {target}", False
            return None
        if status == "unreleased":
            return f"{slug} has no release to publish any more", False
        return None

    def sync_issues(self):
        papers = self.outcome.get("papers") or {}
        active = {}
        for slug, paper in papers.items():
            if paper.get("status") in ("held", "dropped"):
                if not paper.get("target_tag"):
                    self.log(f"warning: {slug} is {paper['status']} with no target tag; no issue")
                    continue
                active[(slug, paper["target_tag"])] = (slug, paper)

        try:
            issues = self.list_issues()
        except GhError as e:
            if not self.dry_run:
                raise
            self.log(f"warning: can't read issues ({e}); assuming there are none")
            self.actions.append(("note", "issues couldn't be read: actions assume none exist"))
            issues = []

        for key, (slug, paper) in active.items():
            mine = [i for i in issues if (i["slug"], i["tag"]) == key]
            open_ = [i for i in mine if i["state"] == "open"]
            if open_:
                self.update(open_[0]["number"], slug, paper)
            elif mine:
                self.log(f"#{mine[0]['number']} ({slug} {key[1]}) was closed by hand; left alone")
                self.actions.append(("leave", f"left #{mine[0]['number']} closed ({slug} {key[1]})"))
            else:
                self.create(slug, paper)

        for issue in issues:
            key = (issue["slug"], issue["tag"])
            if issue["state"] != "open" or key in active:
                continue
            why = self.close_reason(*key)
            if why:
                self.close(issue["number"], issue["slug"], issue["tag"], *why)

    def run(self):
        """Do the issue work, collecting GitHub failures."""
        try:
            self.sync_issues()
        except GhError as e:
            self.errors.append(str(e))
            self.log(f"error: {e}")


# --------------------------------------------------------------------------
# Summary


def deploy_refusals(outcome):
    return sorted(slug for slug, p in (outcome.get("papers") or {}).items()
                  if p.get("status") == "dropped" and p.get("previously_published"))


def cell(value):
    return str(value).replace("|", "\\|") if value else "–"


def summary(outcome, pins, reporter, dry_run):
    out = ["## Papers hub", ""]
    if outcome is None:
        out += ["**No readable `outcome.json`:** the build didn't finish. "
                "Nothing was reported on issues.", ""]
        return "\n".join(out)

    text, url = run_link(outcome)
    out.append(f"Toolchain: {toolchain_line(outcome)}.")
    out.append("")

    if outcome.get("fatal"):
        out += ["**The build stopped before rendering anything:**", "",
                fence(truncate(outcome["fatal"])), "",
                "Nothing was committed or deployed, and issues were left as they were.", ""]
        return "\n".join(out)

    refused = deploy_refusals(outcome)
    if refused:
        out += [f"**Deploy refused:** previously published "
                f"{'paper' if len(refused) == 1 else 'papers'} dropped: "
                f"{', '.join(refused)}. The live site was left as it was. See "
                f"Toolchain problems in _dev/operations.md.", ""]

    papers = outcome.get("papers") or {}
    rendered = {s: p for s, p in papers.items() if p.get("status") != "unreleased"}
    unreleased = sorted(s for s, p in papers.items() if p.get("status") == "unreleased")

    if rendered:
        out += ["| Paper | Status | Published | Current | Target |",
                "|---|---|---|---|---|"]
        for slug in sorted(rendered):
            p = rendered[slug]
            published = {"target": p.get("target_tag"), "current": p.get("current_tag")}.get(
                p.get("published"), None)
            out.append(f"| {slug} | {p.get('status')} | {cell(published)} | "
                       f"{cell(p.get('current_tag'))} | {cell(p.get('target_tag'))} |")
        out.append("")
    if unreleased:
        out += [f"- {slug}: no release yet" for slug in unreleased] + [""]
    if not papers:
        out += ["No papers.", ""]

    for slug in sorted(rendered):
        p = rendered[slug]
        if p.get("status") in ("held", "dropped"):
            out += [f"<details><summary>{slug} {p.get('target_tag') or ''}: "
                    f"{p.get('status')}</summary>", "",
                    fence(truncate(p.get("error"), 2000)), "", "</details>", ""]

    if pins is None:
        out += ["Warning: no readable `pins.json`; issues of removed papers weren't closed.", ""]

    if reporter is not None:
        heading = "### Issues" + (" (dry run: nothing changed)" if dry_run else "")
        out += [heading, ""]
        if reporter.actions:
            out += [f"- {('would ' if dry_run and k in ('create', 'update', 'close') else '')}{t}"
                    for k, t in reporter.actions]
        else:
            out.append("- nothing to do")
        out += [f"- **error:** {e}" for e in reporter.errors]
        out.append("")
    return "\n".join(out)


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n")
    else:
        print(text)


# --------------------------------------------------------------------------


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--outcome", required=True, type=Path)
    ap.add_argument("--pins", required=True, type=Path)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if not REPO_RE.match(args.repo):
        print(f"error: invalid --repo {args.repo!r} (expected owner/name)", file=sys.stderr)
        return 2

    outcome = load_json(args.outcome)
    if not isinstance(outcome, dict):
        print(f"error: no readable outcome at {args.outcome}", file=sys.stderr)
        write_summary(summary(None, None, None, args.dry_run))
        return 1
    pins = load_json(args.pins)
    if not isinstance(pins, dict):
        print(f"warning: no readable pins at {args.pins}", file=sys.stderr)
        pins = None

    reporter = None
    if not outcome.get("fatal"):
        reporter = Reporter(args.repo, outcome, pins, dry_run=args.dry_run)
        reporter.run()

    write_summary(summary(outcome, pins, reporter, args.dry_run))

    status = 0
    if outcome.get("fatal"):
        print(f"error: build was fatal: {outcome['fatal']}", file=sys.stderr)
        status = 1
    refused = deploy_refusals(outcome)
    if refused:
        print(f"error: deploy refused, previously published papers dropped: "
              f"{', '.join(refused)}", file=sys.stderr)
        status = 1
    if reporter is not None and reporter.errors:
        status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
