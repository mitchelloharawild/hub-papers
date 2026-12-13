"""Helpers that turn the fixture papers into local git repos and a test hub.

Fixture papers live in tests/fixtures/papers/<paper>/<tag>/, one source tree
per release, each with the `_freeze/` made by rendering it once with R
(see make_freeze.sh). Tests copy them into temporary
git repositories, commit and tag them, and point pins at `file://` URLs.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent
PAPERS = FIXTURES / "papers"
REPO_ROOT = FIXTURES.parent.parent
SCRIPTS = REPO_ROOT / "scripts"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.org",
    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.org",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(*args, cwd):
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def make_stale(tree: Path) -> None:
    """Change a code chunk after freezing: the frozen results are now stale."""
    doc = tree / "index.qmd"
    text = doc.read_text()
    assert "x <- c(" in text
    doc.write_text(text.replace("x <- c(", "x <- 10 * c(", 1))


def make_paper_repo(dest: Path, snapshots) -> dict[str, str]:
    """Create a git repo at dest with one commit and tag per snapshot.

    snapshots: [(tag, source dir, mutate or None), ...]; each commit replaces
    the whole tree with the source dir, then applies mutate(tree).
    Returns {tag: commit}.
    """
    dest.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=dest)
    shas = {}
    for tag, src, mutate in snapshots:
        for child in dest.iterdir():
            if child.name == ".git":
                continue
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        shutil.copytree(src, dest, dirs_exist_ok=True)
        if mutate:
            mutate(dest)
        git("add", "-A", "-f", ".", cwd=dest)
        git("commit", "-q", "--allow-empty", "-m", f"Release {tag}", cwd=dest)
        git("tag", tag, cwd=dest)
        shas[tag] = git("rev-parse", "HEAD", cwd=dest)
    return shas


def make_hub(dest: Path) -> Path:
    """A minimal hub project: the test website plus the real _canary/."""
    shutil.copytree(FIXTURES / "hub", dest)
    shutil.copytree(REPO_ROOT / "_canary", dest / "_canary")
    return dest


def pin(slug, role, tag, commit, url, released=None, repo=None):
    path = f"_src/{slug}/latest" if role == "latest" else f"_src/{slug}/v/{tag}"
    name = f"{slug}/latest" if role == "latest" else f"{slug}/v/{tag}"  # as sync.py names them
    return {"name": name, "path": path, "role": role, "tag": tag, "commit": commit,
            "url": url, "released": released,
            "release_url": f"https://github.com/{repo or 'owner/' + slug}/releases/tag/{tag}"}


def paper_pins(slug, url, current, target, *, versions=False, unreleased=False,
               repo=None, file=None, release_assets=False, metadata=None):
    repo = repo or f"owner/{slug}"
    return {
        "repo": repo, "url": url,
        "entry": {"repo": repo, "slug": slug, "file": file, "ref": None,
                  "versions": versions, "prereleases": False,
                  "release_assets": release_assets, "metadata": metadata},
        "unreleased": unreleased, "current": current, "target": target,
    }


def write_pins(path: Path, papers: dict, removed=()) -> dict:
    doc = {"base": "0" * 40, "changed": True, "papers": papers, "removed": list(removed)}
    path.write_text(json.dumps(doc, indent=2))
    return doc
