#!/usr/bin/env python3
"""Build the hub site: stage and render each paper, then the hub's own pages.

    scripts/build.py [--pins pins.json] [--only <slug>] [--no-remote]

1. Block the R, Python and Julia engines for every Quarto subprocess, and
   prove it with the canaries in _canary/ (each must fail to render).
2. Remove staged folders left from an earlier build (those holding
   .hub-staged), with their _freeze/<slug>/, and start with an empty _site/.
3. For each paper in pins.json, one at a time: fetch its sources at the target
   pins, stage, render the HTML with --use-freezer, fill in the other formats
   (hub release, paper release, or build them), check the links. On failure,
   if newly added archived versions fail on their own, publish the target
   without them (they are listed as `skipped`); otherwise do the same at the
   current pins (held), or drop the paper.
4. Write _data/papers.yml and _data/links.yml, render index.qmd and
   about.qmd, and write outcome.json and _outputs/.

See _dev/rendering.md and _dev/interfaces.md. Run from the hub's root.
Python 3.12, standard library plus PyYAML; `gh` for GitHub downloads.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html.parser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stage as stagemod  # noqa: E402

MARKER = stagemod.MARKER
BRAND_PROFILE = stagemod.BRAND_PROFILE
ENGINE_SHIMS = ["R", "Rscript", "python", "python3", "julia"]
# Quarto's children get only these variables: never GITHUB_* (a filter could
# otherwise write to GITHUB_ENV/GITHUB_PATH and change later steps of the
# job), ACTIONS_*, RUNNER_*, tokens, QUARTO_PROFILE, BASH_ENV or NODE_OPTIONS.
ENGINE_ENV_KEEP = {"PATH", "HOME", "LANG", "TZ", "TMPDIR", "TERM", "USER", "DENO_DIR", "CI",
                   "TINYTEX_DIR"}
ENGINE_ENV_KEEP_PREFIX = ("LC_", "XDG_")
ENGINE_SIGNS = [
    "Unable to locate an installed version of R",
    "Unable to locate an installed version of Python",
    "Ensuring an updated julia server environment failed",
    "julia server",
    "No valid Julia installation",
]
ERROR_MAX = 4000
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROGRESS = re.compile(r"^\s*\[\s*\d+/\d+\]\s+(\S.*?)\s*$")


class PaperError(Exception):
    """Something wrong with one paper at one set of pins."""


class Fatal(Exception):
    """A hub problem: the build stops."""


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_text(s: str) -> str:
    return ANSI.sub("", s).replace("\r", "\n")


def truncate(msg: str, n: int = ERROR_MAX) -> str:
    msg = msg.strip()
    return msg if len(msg) <= n else msg[: n - 15].rstrip() + "\n… (truncated)"


def write_github_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for k, v in kv.items():
            if isinstance(v, bool):
                v = "true" if v else "false"
            f.write(f"{k}={v}\n")


# ---------------------------------------------------------------------------
# engine block and Quarto


class EngineBlock:
    """A directory of failing R/Rscript/python/python3/julia, and the
    environment every Quarto subprocess gets."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hub-build-"))
        self.dir = self.tmp / "no-engines"
        self.dir.mkdir()
        for name in ENGINE_SHIMS:
            p = self.dir / name
            p.write_text("#!/bin/sh\necho 'blocked by the papers hub' >&2\nexit 1\n")
            p.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k in ENGINE_ENV_KEEP or k.startswith(ENGINE_ENV_KEEP_PREFIX)}
        env["PATH"] = f"{self.dir}{os.pathsep}{env.get('PATH', '')}"
        env["QUARTO_R"] = str(self.dir)
        self.env = env

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Quarto:
    def __init__(self, root: Path, block: EngineBlock):
        self.root = root
        self.block = block
        self.profile: str | None = None

    def run(self, *args, cwd: Path | None = None, echo: bool = True,
            profile: bool = True) -> tuple[int, str]:
        cmd = ["quarto", *args]
        if profile and self.profile:
            cmd += ["--profile", self.profile]
        log("$ " + " ".join(cmd))
        try:
            proc = subprocess.Popen(cmd, cwd=cwd or self.root, env=self.block.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace")
        except OSError as e:
            return 127, f"can't run quarto: {e}"
        out = []
        for line in proc.stdout:
            out.append(line)
            if echo:
                sys.stderr.write(line)
        proc.stdout.close()
        proc.wait()
        return proc.returncode, "".join(out)

    def json(self, *args) -> dict:
        cmd = ["quarto", *args]
        if self.profile:
            cmd += ["--profile", self.profile]
        proc = subprocess.run(cmd, cwd=self.root, env=self.block.env, capture_output=True,
                              text=True, errors="replace")
        if proc.returncode != 0:
            raise PaperError(f"`{' '.join(cmd)}` failed:\n" +
                             tail(clean_text(proc.stderr + proc.stdout)))
        try:
            return json.loads(proc.stdout)
        except ValueError:
            raise PaperError(f"`{' '.join(cmd)}` didn't return JSON") from None


def tail(text: str, lines: int = 40) -> str:
    rows = [r for r in text.splitlines() if r.strip()]
    return "\n".join(rows[-lines:])


def guess_documents(root: Path, target: str) -> list[str]:
    """The documents of a rendered folder whose frozen results look stale or
    missing, for the error message only (Quarto names none when it renders a
    folder with a single document). Uses Quarto's freeze hash: the MD5 of the
    source with LF line endings."""
    folder = root / target
    if not folder.is_dir():
        return [target]
    docs = sorted(p for p in folder.rglob("*")
                  if p.suffix.lower() in (".qmd", ".rmd", ".ipynb")
                  and not any(part.startswith(("_", ".")) for part in
                              p.relative_to(root).parts))
    rel = [d.relative_to(root).as_posix() for d in docs]
    if len(rel) <= 1:
        return rel or [target]
    stale = []
    for d, r in zip(docs, rel):
        results = root / "_freeze" / Path(r).with_suffix("") / "execute-results"
        text = d.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()
        hashes = set()
        for j in results.glob("*.json"):
            try:
                hashes.add(json.loads(j.read_text()).get("hash"))
            except (OSError, ValueError):
                pass
        if hashes and digest not in hashes:
            stale.append(r)
    return stale or [target]


def diagnose(output: str, target: str, root: Path | None = None) -> str:
    """A short message for a failed `quarto render`."""
    text = clean_text(output)
    if any(sign in text for sign in ENGINE_SIGNS):
        doc = None
        for line in text.splitlines():
            if any(sign in line for sign in ENGINE_SIGNS):
                break
            m = PROGRESS.match(line)
            if m:
                doc = m.group(1)
        if doc is None:
            doc = ", ".join(guess_documents(root, target)) if root else target
        return f"frozen results missing or out of date for {doc}"
    return f"quarto render {target} failed:\n{tail(text)}"


def run_canaries(root: Path, quarto: Quarto) -> str | None:
    """Render each canary outside the project. Returns a fatal message or None."""
    canary_dir = root / "_canary"
    work = quarto.block.tmp / "canaries"
    work.mkdir()
    for name in ("r.qmd", "py.qmd", "jl.qmd"):
        src = canary_dir / name
        if not src.is_file():
            return f"canary document _canary/{name} is missing"
        shutil.copy2(src, work / name)
        code, out = quarto.run("render", str(work / name), "--to", "html", cwd=work,
                               echo=False, profile=False)
        if code == 0:
            return (f"a canary document ran code: _canary/{name} rendered with the "
                    "engines blocked, so frozen results can't be trusted")
        log(f"canary _canary/{name} failed to render, as it should")
    return None


def toolchain(quarto: Quarto) -> dict:
    out = {"quarto": None, "pandoc": None, "tinytex": None}
    try:
        p = subprocess.run(["quarto", "--version"], capture_output=True, text=True,
                           env=quarto.block.env)
        out["quarto"] = p.stdout.strip() or None
        p = subprocess.run(["quarto", "pandoc", "--version"], capture_output=True, text=True,
                           env=quarto.block.env)
        m = re.match(r"pandoc\S*\s+(\S+)", p.stdout)
        out["pandoc"] = m.group(1) if m else None
    except OSError:
        pass
    for base in [os.environ.get("TINYTEX_DIR"), str(Path.home() / ".TinyTeX")]:
        if base and (Path(base) / "version").is_file():
            out["tinytex"] = (Path(base) / "version").read_text().strip() or None
            break
    return out


def run_url() -> str | None:
    s, r, i = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY",
                                            "GITHUB_RUN_ID"))
    return f"{s}/{r}/actions/runs/{i}" if s and r and i else None


# ---------------------------------------------------------------------------
# git


def git(*args, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "protocol.file.allow=always",
                           "-c", "advice.detachedHead=false", *args],
                          cwd=cwd, capture_output=True, text=True)


def ensure_checkout(root: Path, pin: dict) -> None:
    """Make pin['path'] a checkout of pin['commit'], fetching it (depth 1)
    from pin['url'] if needed. Works for submodules, clones and empty dirs."""
    path = root / pin["path"]
    commit = pin["commit"]
    if (path / ".git").exists():
        head = git("rev-parse", "HEAD", cwd=path)
        if head.returncode == 0 and head.stdout.strip() == commit:
            return
    else:
        if path.exists() and any(path.iterdir()):
            raise PaperError(f"{pin['path']} exists but isn't a git checkout")
        path.mkdir(parents=True, exist_ok=True)
        r = git("init", "-q", cwd=path)
        if r.returncode != 0:
            raise PaperError(f"git init {pin['path']} failed: {r.stderr.strip()}")
    log(f"fetching {pin['url']} at {commit[:12]} into {pin['path']}")
    r = git("fetch", "-q", "--depth", "1", pin["url"], commit, cwd=path)
    if r.returncode != 0:
        raise PaperError(f"can't fetch {commit} from {pin['url']}: {tail(r.stderr, 5)}")
    r = git("checkout", "-q", "--force", "--detach", commit, cwd=path)
    if r.returncode != 0:
        raise PaperError(f"can't check out {commit} in {pin['path']}: {tail(r.stderr, 5)}")
    git("clean", "-q", "-ffdx", cwd=path)


# ---------------------------------------------------------------------------
# GitHub (gh)


def gh(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True)


def hub_repo() -> str | None:
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    r = gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner")
    return r.stdout.strip() or None if r.returncode == 0 else None


def release_assets(repo: str, tag: str) -> list[str] | None:
    """Asset names of a release, or None if the release doesn't exist."""
    r = gh("release", "view", tag, "-R", repo, "--json", "assets")
    if r.returncode != 0:
        if "not found" in (r.stderr + r.stdout).lower():
            return None
        raise PaperError(f"can't read release {tag} of {repo}: {tail(r.stderr, 5)}")
    return [a["name"] for a in json.loads(r.stdout).get("assets", [])]


def download_assets(repo: str, tag: str, names: list[str], dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    args = ["release", "download", tag, "-R", repo, "-D", str(dest), "--clobber"]
    for n in names:
        args += ["-p", n]
    r = gh(*args)
    if r.returncode != 0:
        raise PaperError(f"can't download {', '.join(names)} from release {tag} of {repo}: "
                         f"{tail(r.stderr, 5)}")


# ---------------------------------------------------------------------------
# link check


class _Links(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k in ("href", "src") and v:
                self.links.append(v.strip())


SKIP_SCHEMES = ("http:", "https:", "mailto:", "data:", "javascript:", "tel:", "ftp:")


def check_links(site: Path, slug: str) -> list[str]:
    """Broken local links from the pages under _site/<slug>/ that point into
    _site/<slug>/ or _site/site_libs/."""
    site = site.resolve()
    scope = [site / slug, site / "site_libs"]
    broken = []
    for page in sorted((site / slug).rglob("*.html")):
        p = _Links()
        try:
            p.feed(page.read_text(encoding="utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 - a page we can't parse isn't a broken link
            continue
        for link in p.links:
            low = link.lower()
            if not link or link.startswith(("#", "//", "?")) or low.startswith(SKIP_SCHEMES):
                continue
            if re.match(r"^[a-z][a-z0-9+.-]*:", low):
                continue
            path = urllib.parse.unquote(link.split("#", 1)[0].split("?", 1)[0])
            if not path:
                continue
            target = (site / path.lstrip("/")) if path.startswith("/") else (page.parent / path)
            target = Path(os.path.normpath(target))
            if not any(target == s or s in target.parents for s in scope):
                continue
            if target.is_dir():
                target = target / "index.html"
            if not target.exists():
                broken.append(f"{page.relative_to(site).as_posix()} -> {link}")
    return broken


def prune_site_index(root: Path) -> None:
    """Drop search.json and sitemap entries of pages that no longer exist
    (pages of papers that failed after an earlier render)."""
    site = root / "_site"
    sj = site / "search.json"
    if sj.is_file():
        try:
            items = json.loads(sj.read_text(encoding="utf-8"))
            keep = [i for i in items
                    if (site / urllib.parse.unquote(i.get("href", "").split("#")[0])).exists()]
            if len(keep) != len(items):
                sj.write_text(json.dumps(keep), encoding="utf-8")
        except (ValueError, AttributeError):
            pass
    sm = site / "sitemap.xml"
    if sm.is_file():
        text = sm.read_text(encoding="utf-8")
        url = stagemod.site_url(root)

        def keep_url(m):
            loc = m.group(2)
            rel = loc[len(url):] if url and loc.startswith(url) else None
            if rel is None or (site / urllib.parse.unquote(rel)).exists():
                return m.group(0)
            return ""
        new = re.sub(r"(<url>\s*<loc>([^<]*)</loc>.*?</url>\s*)", keep_url, text, flags=re.S)
        if new != text:
            sm.write_text(new, encoding="utf-8")


# ---------------------------------------------------------------------------
# the build


def asset_name(path: str) -> str:
    return path.replace("/", "__")


class Builder:
    def __init__(self, root: Path, pins_doc: dict, quarto: Quarto, no_remote: bool,
                 tools: dict):
        self.root = root
        self.pins_doc = pins_doc
        self.q = quarto
        self.no_remote = no_remote
        self.tools = tools
        self.site = root / "_site"
        self._hub_repo = None
        self._inspect = None
        self._built: dict[tuple[str, str, str], dict] = {}  # outputs built in this run

    # -- helpers --------------------------------------------------------------

    def hub_repo(self) -> str:
        if self._hub_repo is None:
            self._hub_repo = hub_repo() or ""
        if not self._hub_repo:
            raise PaperError("can't tell the hub's repository (set GITHUB_REPOSITORY)")
        return self._hub_repo

    def remove_paper(self, slug: str) -> None:
        for p in (self.site / slug, self.root / "_freeze" / slug):
            shutil.rmtree(p, ignore_errors=True)
        staged = self.root / slug
        if staged.is_dir() and (staged / MARKER).is_file():
            shutil.rmtree(staged)
        (self.root / f"_quarto-{BRAND_PROFILE}.yml").unlink(missing_ok=True)

    def set_brand(self, brand) -> None:
        """Make `brand` the project's brand for the next Quarto commands."""
        prof = self.root / f"_quarto-{BRAND_PROFILE}.yml"
        if brand is None:
            prof.unlink(missing_ok=True)
            self.q.profile = None
        else:
            prof.write_text(stagemod.brand_profile(brand), encoding="utf-8")
            self.q.profile = BRAND_PROFILE

    def render(self, target: str, *extra) -> None:
        code, out = self.q.run("render", target, *extra, "--use-freezer")
        if code != 0:
            raise PaperError(diagnose(out, target, self.root))

    def documents(self) -> list[str]:
        data = self.q.json("inspect")
        root = self.root.resolve()
        docs = []
        for f in (data.get("files") or {}).get("input") or []:
            p = Path(f)
            p = p.resolve() if p.is_absolute() else (root / p).resolve()
            try:
                docs.append(p.relative_to(root).as_posix())
            except ValueError:
                continue
        return docs

    def expected_files(self, slug: str, folder: str, docs: list[str]) -> dict:
        """{path in version folder: (doc, format)} for every non-HTML format."""
        prefix = folder + "/"
        mine = [d for d in docs if d.startswith(prefix)
                and not (folder == slug and d.startswith(f"{slug}/v/"))]
        expected: dict[str, tuple[str, str]] = {}
        for doc in sorted(mine):
            data = self.q.json("inspect", doc)
            doc_dir = Path(doc).parent
            for fmt, spec in (data.get("formats") or {}).items():
                out = ((spec or {}).get("pandoc") or {}).get("output-file")
                if not out or str(out).endswith(".html"):
                    continue
                full = Path(os.path.normpath(doc_dir / str(out))).as_posix()
                rel = full[len(prefix):] if full.startswith(prefix) else None
                if rel is None:
                    raise PaperError(f"format {fmt} of {doc} writes {out}, outside {folder}/")
                if rel in expected:
                    other = expected[rel][1]
                    raise PaperError(f"formats {other} and {fmt} of {doc} write the same "
                                     f"file {rel}")
                expected[rel] = (doc, fmt)
        return expected

    # -- stored outputs ------------------------------------------------------

    def fill_version(self, slug: str, paper: dict, spec: dict, expected: dict) -> dict | None:
        """Put the expected files of one version into _site/<folder>/.

        Returns a record of newly obtained outputs, or None."""
        folder, tag, commit = spec["folder"], spec["tag"], spec["commit"]
        dest = self.site / folder
        names = {asset_name(p): p for p in expected}
        if not names:
            return None
        cached = self._built.get((slug, tag, commit))
        if cached and cached["rec"]["files"] == names:
            # built earlier in this run (a version tried on its own first)
            for asset, path in names.items():
                (dest / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cached["dir"] / asset, dest / path)
            log(f"{slug} {tag}: other formats built earlier in this run")
            return {**cached["rec"], "folder": folder}

        if not self.no_remote:
            repo = self.hub_repo()
            rel_tag = f"{slug}/{tag}"
            assets = release_assets(repo, rel_tag)
            if assets is not None:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp = Path(tmp)
                    if "hub-manifest.json" not in assets:
                        raise PaperError(f"stored outputs incomplete for {slug} {tag}: "
                                         "hub-manifest.json (delete the hub release "
                                         f"{rel_tag} to rebuild it)")
                    download_assets(repo, rel_tag, ["hub-manifest.json"], tmp)
                    manifest = json.loads((tmp / "hub-manifest.json").read_text())
                    if manifest.get("commit") and manifest["commit"] != commit:
                        raise PaperError(
                            f"stored outputs built from a different commit for {slug} {tag}: "
                            f"the hub release {rel_tag} was built from {manifest['commit']}, "
                            f"but {tag} is now {commit}. Delete the hub release {rel_tag} "
                            "so it can be rebuilt")
                    files = manifest.get("files") or {}
                    missing = sorted(n for n in names if n not in files or n not in assets)
                    if missing:
                        raise PaperError(f"stored outputs incomplete for {slug} {tag}: "
                                         f"{', '.join(missing)} (delete the hub release "
                                         f"{rel_tag} to rebuild it)")
                    download_assets(repo, rel_tag, sorted(files), tmp)
                    for asset, path in files.items():
                        (dest / path).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(tmp / asset, dest / path)
                log(f"{slug} {tag}: other formats from the hub release {rel_tag}")
                return None

        sources = {}
        entry = paper.get("entry") or {}
        if entry.get("release_assets") and not self.no_remote:
            repo = paper.get("repo") or entry.get("repo")
            assets = release_assets(repo, tag) or []
            wanted = sorted(n for n in names if n in assets)
            if wanted:
                with tempfile.TemporaryDirectory() as tmp:
                    download_assets(repo, tag, wanted, Path(tmp))
                    for n in wanted:
                        (dest / names[n]).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(Path(tmp) / n, dest / names[n])
                        sources[n] = "paper-release"
                log(f"{slug} {tag}: {', '.join(wanted)} from the paper's release")

        todo: dict[tuple[str, str], list[str]] = {}
        for path, (doc, fmt) in expected.items():
            if asset_name(path) not in sources:
                todo.setdefault((doc, fmt), []).append(path)
        for (doc, fmt), paths in todo.items():
            self.render(doc, "--to", fmt)
            for path in paths:
                if not (dest / path).is_file():
                    raise PaperError(f"quarto render {doc} --to {fmt} didn't write "
                                     f"{folder}/{path}")
                sources[asset_name(path)] = "built"
        rec = {"slug": slug, "tag": tag, "commit": commit, "folder": folder,
               "files": names,
               "source": "paper-release" if all(v == "paper-release"
                                                for v in sources.values()) else "built"}
        keep = self.q.block.tmp / "built" / slug / tag
        shutil.rmtree(keep, ignore_errors=True)
        keep.mkdir(parents=True)
        for asset, path in names.items():
            shutil.copy2(dest / path, keep / asset)
        self._built[(slug, tag, commit)] = {"rec": dict(rec), "dir": keep}
        return rec

    # -- one paper ------------------------------------------------------------

    def stage(self, slug: str, which: str, pins: list[dict] | None = None) -> dict:
        """Fetch and stage a paper at its `which` pins, or at `pins` instead."""
        paper = self.pins_doc["papers"][slug]
        doc = self.pins_doc
        if pins is None:
            pins = paper.get(which) or []
        else:
            doc = {**doc, "papers": {**doc["papers"], slug: {**paper, which: pins}}}
        for p in pins:
            ensure_checkout(self.root, p)
        try:
            return stagemod.stage(slug, doc, which, self.root, log=log)
        except stagemod.StageError as e:
            raise PaperError(str(e)) from None

    def attempt(self, slug: str, which: str, pins: list[dict] | None = None) -> dict:
        paper = self.pins_doc["papers"][slug]
        info = self.stage(slug, which, pins)
        folders = info["folders"]
        latest_brand = folders[0]["brand"]
        try:
            self.set_brand(latest_brand)
            self.render(slug, "--to", "html")
            for spec in folders[1:]:
                if spec["brand"] != latest_brand:
                    self.set_brand(spec["brand"])
                    self.render(spec["folder"], "--to", "html")
            docs = self.documents()
            new = []
            for spec in folders:
                self.set_brand(spec["brand"])
                expected = self.expected_files(slug, spec["folder"], docs)
                if spec["permanent"] and not spec["archived"]:
                    # the latest's permanent copy uses the latest's files
                    for path in expected:
                        src = self.site / slug / path
                        if src.is_file():
                            (self.site / spec["folder"] / path).parent.mkdir(
                                parents=True, exist_ok=True)
                            shutil.copy2(src, self.site / spec["folder"] / path)
                    continue
                rec = self.fill_version(slug, paper, spec, expected)
                if rec:
                    new.append(rec)
        finally:
            self.set_brand(None)
        broken = check_links(self.site, slug)
        if broken:
            raise PaperError("broken links:\n" + "\n".join(broken[:50]))
        return {"main": info["main"], "new": new}

    def store_outputs(self, rec: dict, paper: dict) -> dict:
        out = self.root / "_outputs" / rec["slug"] / rec["tag"]
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)
        for asset, path in rec["files"].items():
            shutil.copy2(self.site / rec["folder"] / path, out / asset)
        manifest = {"slug": rec["slug"], "repo": paper.get("repo"), "tag": rec["tag"],
                    "commit": rec["commit"], "source": rec["source"], "files": rec["files"],
                    "quarto": self.tools.get("quarto"), "tinytex": self.tools.get("tinytex"),
                    "run_url": run_url()}
        (out / "hub-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        return {"slug": rec["slug"], "tag": rec["tag"], "commit": rec["commit"],
                "source": rec["source"], "dir": out.relative_to(self.root).as_posix(),
                "files": rec["files"]}

    def failing_new_versions(self, slug: str, current: list[dict],
                             target: list[dict]) -> list[tuple[dict, str]]:
        """Target archived versions not yet published (tag and commit not in
        `current`, in any role) that fail on their own: [(pin, error)].

        Each is staged with the target latest only, and its folder rendered,
        filled in and link-checked by itself."""
        published = {(p["tag"], p["commit"]) for p in current}
        new = [p for p in target if p.get("role") == "archived"
               and (p["tag"], p["commit"]) not in published]
        latest = next((p for p in target if p.get("role") == "latest"), None)
        if not new or latest is None:
            return []
        paper = self.pins_doc["papers"][slug]
        failing = []
        for pin in new:
            folder = f"{slug}/v/{pin['tag']}"
            log(f"== {slug}: trying {pin['tag']} on its own")
            try:
                info = self.stage(slug, "target", [latest, pin])
                spec = next(f for f in info["folders"] if f["folder"] == folder)
                self.set_brand(spec["brand"])
                self.render(folder, "--to", "html")
                expected = self.expected_files(slug, folder, self.documents())
                self.fill_version(slug, paper, spec, expected)
                broken = check_links(self.site, folder)
                if broken:
                    raise PaperError("broken links:\n" + "\n".join(broken[:50]))
            except PaperError as e:
                log(f"{slug}: {pin['tag']} fails: {e}")
                failing.append((pin, str(e)))
            finally:
                self.set_brand(None)
                self.remove_paper(slug)
        return failing

    def build_paper(self, slug: str) -> tuple[dict, list[dict]]:
        paper = self.pins_doc["papers"][slug]
        current = paper.get("current") or []
        target = paper.get("target") or []
        tag = lambda pins: next((p["tag"] for p in pins if p.get("role") == "latest"), None)  # noqa: E731
        result = {"status": None, "published": "none", "previously_published": bool(current),
                  "current_tag": tag(current), "target_tag": tag(target), "error": None,
                  "skipped": []}
        if paper.get("unreleased") and not current:
            log(f"{slug}: no release yet, skipped")
            return ({"status": "unreleased", "published": "none",
                     "previously_published": False, "current_tag": None,
                     "target_tag": None, "error": None, "skipped": []}, [])

        def same(a, b):
            return sorted((p["path"], p["commit"]) for p in a) == \
                sorted((p["path"], p["commit"]) for p in b)

        log(f"== {slug}: target {result['target_tag']}")
        try:
            done = self.attempt(slug, "target")
            result.update(status="unchanged" if same(target, current) else "updated",
                          published="target")
            return result, [self.store_outputs(r, paper) for r in done["new"]]
        except PaperError as e:
            err = str(e)
            log(f"{slug}: target pins failed: {err}")
        self.remove_paper(slug)

        # Newly added archived versions that fail on their own are skipped,
        # if the rest of the target then renders.
        failing = self.failing_new_versions(slug, current, target)
        if failing:
            bad = {(p["path"], p["commit"]) for p, _ in failing}
            rest = [p for p in target if (p["path"], p["commit"]) not in bad]
            log(f"== {slug}: target without {', '.join(p['tag'] for p, _ in failing)}")
            try:
                done = self.attempt(slug, "target", rest)
                result.update(status="unchanged" if same(rest, current) else "updated",
                              published="target",
                              skipped=[{"tag": p["tag"], "commit": p["commit"],
                                        "error": truncate(msg)} for p, msg in failing])
                return result, [self.store_outputs(r, paper) for r in done["new"]]
            except PaperError as e:
                log(f"{slug}: target pins failed without those versions too: {e}")
                self.remove_paper(slug)

        if current and not same(target, current):
            log(f"== {slug}: falling back to current {result['current_tag']}")
            try:
                done = self.attempt(slug, "current")
                result.update(status="held", published="current", error=truncate(err))
                return result, [self.store_outputs(r, paper) for r in done["new"]]
            except PaperError as e2:
                log(f"{slug}: current pins failed too: {e2}")
                err = f"{err}\n\nAt the current pins ({result['current_tag']}): {e2}"
                self.remove_paper(slug)
        result.update(status="dropped", published="none", error=truncate(err))
        return result, []


# ---------------------------------------------------------------------------
# listing and hub pages


def staged_papers(root: Path, order: list[str]) -> list[dict]:
    found = {}
    for d in root.iterdir():
        if d.is_dir() and (d / MARKER).is_file():
            meta = stagemod.read_yaml_file(d / "_metadata.yml") or {}
            hub = meta.get("hub") or {}
            if hub.get("main"):
                doc = d / hub["main"]
                fm = stagemod.front_matter(doc) if doc.is_file() else {}
                found[d.name] = {"slug": d.name, "main": hub["main"],
                                 "version": meta.get("version"),
                                 "released": meta.get("released"),
                                 **listing_fields(stagemod.merge(meta, fm))}
    ranked = [s for s in order if s in found] + sorted(s for s in found if s not in order)
    return [found[s] for s in ranked]


def listing_fields(meta: dict) -> dict:
    """Listing fields from a paper's standard scholarly metadata.

    The listing shows Quarto's `description` and `categories`; papers usually
    give `abstract` and `keywords` instead. They're mapped here, onto the
    listing item, so the paper's own metadata (and so its pages) stays as the
    author wrote it.
    """
    out = {}
    desc = meta.get("description") or meta.get("abstract")
    if isinstance(desc, str) and desc.strip():
        out["description"] = desc.strip()
    cats = meta.get("categories") or meta.get("keywords")
    if isinstance(cats, str):
        cats = [k.strip() for k in cats.split(",") if k.strip()]
    if isinstance(cats, list) and cats:
        out["categories"] = cats
    return out


def iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)


def link_entries(root: Path) -> list[dict]:
    cfg = stagemod.read_yaml_file(root / "papers.yml") or {}
    items = []
    for e in (cfg.get("papers") or []) if isinstance(cfg, dict) else []:
        if not isinstance(e, dict) or e.get("mode") != "link":
            continue
        item = dict(e.get("metadata") or {})
        item["path"] = e.get("url")
        if "date" in item and "released" not in item:
            item["released"] = iso(item["date"])
        if isinstance(item.get("date"), (dt.date, dt.datetime)):
            item["date"] = iso(item["date"])
        items.append(item)
    return items


def write_listing(root: Path, papers: list[dict]) -> None:
    data = root / "_data"
    data.mkdir(exist_ok=True)
    items = []
    for p in papers:
        item = {"path": f"../{p['slug']}/{p['main']}"}
        if p.get("version"):
            item["version"] = p["version"]
        if p.get("released"):
            item["released"] = iso(p["released"])
        for k in ("description", "categories"):
            if p.get(k):
                item[k] = p[k]
        items.append(item)
    (data / "papers.yml").write_text(stagemod.dump_yaml(items) if items else "[]\n",
                                     encoding="utf-8")
    links = link_entries(root)
    lf = data / "links.yml"
    if links:
        lf.write_text(stagemod.dump_yaml(links), encoding="utf-8")
    else:
        lf.unlink(missing_ok=True)
    # an older contract used _listing.yml; never leave a stale one behind
    (root / "_listing.yml").unlink(missing_ok=True)


def render_hub_pages(root: Path, quarto: Quarto) -> str | None:
    for page in ("index.qmd", "about.qmd"):
        if not (root / page).is_file():
            continue
        code, out = quarto.run("render", page, "--to", "html", "--use-freezer")
        if code != 0:
            return f"the hub page {page} failed to render:\n{tail(clean_text(out), 20)}"
    return None


# ---------------------------------------------------------------------------


def clean_previous(root: Path, only: str | None) -> None:
    for d in list(root.iterdir()):
        if d.is_dir() and (d / MARKER).is_file() and (only is None or d.name == only):
            shutil.rmtree(d)
            shutil.rmtree(root / "_freeze" / d.name, ignore_errors=True)
    (root / f"_quarto-{BRAND_PROFILE}.yml").unlink(missing_ok=True)
    if only is None:
        shutil.rmtree(root / "_site", ignore_errors=True)
        shutil.rmtree(root / "_outputs", ignore_errors=True)
    else:
        shutil.rmtree(root / "_site" / only, ignore_errors=True)
        shutil.rmtree(root / "_outputs" / only, ignore_errors=True)


def load_pins(root: Path, path: str | None) -> dict:
    if path is None:
        sync = Path(__file__).resolve().parent / "sync.py"
        out = root / "pins.json"
        log("no --pins: running sync.py pins-from-tree --offline")
        r = subprocess.run([sys.executable, str(sync), "pins-from-tree", "--offline",
                            "--out", str(out)], cwd=root)
        if r.returncode != 0:
            raise Fatal("sync.py pins-from-tree failed")
        path = str(out)
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Fatal(f"can't read {path}: {e}") from None


def write_outcome(root: Path, outcome: dict) -> None:
    (root / "outcome.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pins")
    ap.add_argument("--only")
    ap.add_argument("--no-remote", action="store_true")
    args = ap.parse_args(argv)
    root = Path.cwd()

    block = EngineBlock()
    quarto = Quarto(root, block)
    tools = toolchain(quarto)
    outcome = {"toolchain": tools, "run_url": run_url(), "fatal": None, "papers": {},
               "outputs": [], "built_at": now_iso()}

    def fatal(msg: str) -> int:
        log(f"FATAL: {msg}")
        outcome["fatal"] = msg
        write_outcome(root, outcome)
        write_github_output(deploy_ok=False, fatal=True)
        return 1

    try:
        try:
            pins_doc = load_pins(root, args.pins)
        except Fatal as e:
            return fatal(str(e))
        papers = pins_doc.get("papers") or {}
        if args.only and args.only not in papers:
            return fatal(f"--only {args.only}: not in pins.json")

        msg = run_canaries(root, quarto)
        if msg:
            return fatal(msg)

        clean_previous(root, args.only)
        builder = Builder(root, pins_doc, quarto, args.no_remote, tools)
        removed = set(pins_doc.get("removed") or [])
        for slug, paper in papers.items():
            if args.only and slug != args.only:
                continue
            if slug in removed or paper.get("entry") is None:
                log(f"{slug}: removed from papers.yml, skipped")
                continue
            res, outs = builder.build_paper(slug)
            outcome["papers"][slug] = res
            outcome["outputs"] += outs
            log(f"{slug}: {res['status']}")

        prune_site_index(root)
        write_listing(root, staged_papers(root, list(papers)))
        msg = render_hub_pages(root, quarto)
        if msg:
            return fatal(msg)
        prune_site_index(root)

        deploy_ok = not any(p["status"] == "dropped" and p["previously_published"]
                            for p in outcome["papers"].values())
        write_outcome(root, outcome)
        write_github_output(deploy_ok=deploy_ok, fatal=False)
        for slug, p in outcome["papers"].items():
            line = f"{slug}: {p['status']}"
            if p["status"] == "unreleased":
                line = f"{slug}: no release yet"
            log(line + (f" ({p['error'].splitlines()[0]})" if p.get("error") else ""))
        return 0
    finally:
        block.cleanup()


if __name__ == "__main__":
    sys.exit(main())
