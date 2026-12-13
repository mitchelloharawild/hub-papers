#!/usr/bin/env python3
"""Stage one paper: its pinned sources in _src/ become a folder of the hub.

    scripts/stage.py <slug> --pins pins.json [--which target|current] [--no-git]

For the paper's latest version, and for each version kept online, this:

1. copies the sources from the pin's path (``_src/<slug>/latest`` or
   ``_src/<slug>/v/<tag>``) to ``<slug>/`` (or ``<slug>/v/<tag>/``), leaving
   out ``.git``, ``_quarto.yml``, ``_freeze/``, the output folder and the
   documents the paper's own project wouldn't render;
2. writes ``_metadata.yml`` from the paper's ``_quarto.yml`` plus the hub
   fields (see _dev/interfaces.md, "Staged metadata");
3. copies the frozen results to ``_freeze/<slug>[/v/<tag>]/``;
4. makes the folder a git repository at the pin's commit (``link_git``), so
   that filters which read git (``git rev-parse HEAD``, tags, the document's
   path in its repository) see the paper's repository, not the hub's.

The empty marker file ``<slug>/.hub-staged`` says the folder was made here.
A folder ``<slug>/`` without it is never touched.

The paper's brand (``_brand.yml``) can't be given to a folder with
``_metadata.yml``: Quarto 1.10 reads ``brand`` only from the project
configuration and from a document's own front matter. Stage records it as
``hub.brand`` (a path from the hub's root), and build.py passes it to Quarto
as the project's ``brand`` through a generated profile (``--profile``, see
``brand_profile`` below).

Run from the hub's root. Python 3.12, standard library plus PyYAML.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

MARKER = ".hub-staged"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
DOC_SUFFIXES = {".qmd", ".md", ".ipynb", ".rmd", ".rmarkdown"}
BRAND_FILES = ["_brand.yml", "_brand.yaml", "_brand/_brand.yml", "_brand/_brand.yaml"]
BRAND_PROFILE = "hub-brand"  # build.py writes _quarto-hub-brand.yml


class StageError(Exception):
    """A problem with the paper (or its pins): fails that paper only."""


# ---------------------------------------------------------------------------
# YAML that keeps unknown tags (e.g. knitr's !expr) as they are


class _Tagged:
    def __init__(self, tag, value):
        self.tag, self.value = tag, value


class _Loader(yaml.SafeLoader):
    pass


class _Dumper(yaml.SafeDumper):
    pass


def _construct_tagged(loader, tag_suffix, node):
    tag = "!" + tag_suffix
    if isinstance(node, yaml.ScalarNode):
        return _Tagged(tag, loader.construct_scalar(node))
    if isinstance(node, yaml.SequenceNode):
        return _Tagged(tag, loader.construct_sequence(node, deep=True))
    return _Tagged(tag, loader.construct_mapping(node, deep=True))


def _represent_tagged(dumper, data):
    if isinstance(data.value, list):
        return dumper.represent_sequence(data.tag, data.value)
    if isinstance(data.value, dict):
        return dumper.represent_mapping(data.tag, data.value)
    return dumper.represent_scalar(data.tag, data.value)


_Loader.add_multi_constructor("!", _construct_tagged)
_Dumper.add_representer(_Tagged, _represent_tagged)


def load_yaml(text: str, what: str):
    try:
        return yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as e:
        raise StageError(f"can't read {what}: {e}") from None


def dump_yaml(data) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True,
                     default_flow_style=False, width=1000)


def read_yaml_file(path: Path, what: str | None = None):
    if not path.is_file():
        return None
    data = load_yaml(path.read_text(encoding="utf-8"), what or str(path))
    return data if data is not None else {}


def front_matter(path: Path) -> dict:
    """The YAML front matter of a .qmd/.md document ({} if none)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    text = text.lstrip("\ufeff")
    m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)", text, re.S)
    if not m:
        return {}
    try:
        data = load_yaml(m.group(1), f"front matter of {path.name}")
    except StageError:
        return {}
    return data if isinstance(data, dict) else {}


def merge(base, over):
    """Merge as Quarto does: maps recursively, lists concatenated, else `over` wins."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = merge(base[k], v) if k in base else copy.deepcopy(v)
        return out
    if isinstance(base, list) and isinstance(over, list):
        return list(base) + [v for v in over if v not in base]
    return copy.deepcopy(over)


# ---------------------------------------------------------------------------
# pins and folders


def hub_root() -> Path:
    return Path.cwd()


def load_pins(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StageError(f"can't read {path}: {e}") from None


def site_url(root: Path) -> str:
    cfg = read_yaml_file(root / "_quarto.yml") or {}
    url = ((cfg.get("website") or {}).get("site-url") or "") if isinstance(cfg, dict) else ""
    url = str(url)
    if url and not url.endswith("/"):
        url += "/"
    return url


def versions_kept(entry: dict) -> bool:
    v = (entry or {}).get("versions", False)
    return bool(v) and v is not False


def version_folders(slug: str, pins: list[dict], entry: dict) -> list[dict]:
    """The folders to stage, latest first.

    Each: {folder, pin, archived, permanent}. With versions kept, the latest
    release is staged twice: at <slug>/ and at its permanent <slug>/v/<tag>/.
    """
    latest = [p for p in pins if p.get("role") == "latest"]
    if len(latest) != 1:
        raise StageError(f"{slug}: pins must have exactly one latest pin")
    latest = latest[0]
    archived = [p for p in pins if p.get("role") == "archived"]
    out = [{"folder": slug, "pin": latest, "archived": False, "permanent": False}]
    if versions_kept(entry):
        out.append({"folder": f"{slug}/v/{latest['tag']}", "pin": latest,
                    "archived": False, "permanent": True})
    for p in archived:
        out.append({"folder": f"{slug}/v/{p['tag']}", "pin": p,
                    "archived": True, "permanent": True})
    seen = set()
    for f in out:
        if f["folder"] in seen:
            raise StageError(f"{slug}: two pins for the folder {f['folder']}/")
        seen.add(f["folder"])
    return out


def versions_list(slug: str, folders: list[dict], entry: dict) -> list[dict]:
    """hub.versions: newest first, empty when versions aren't kept."""
    if not versions_kept(entry):
        return []
    latest = folders[0]["pin"]
    archived = [f["pin"] for f in folders if f["archived"]]
    if archived and all(p.get("released") for p in archived):
        archived = sorted(archived, key=lambda p: p["released"], reverse=True)
    else:
        archived = list(reversed(archived))  # pins list them in release order
    return [{"version": p["tag"], "path": f"{slug}/v/{p['tag']}/"} for p in [latest] + archived]


# ---------------------------------------------------------------------------
# the paper's _quarto.yml


def check_project(slug: str, cfg: dict) -> dict:
    """Check the paper's project; return its `project` map."""
    project = cfg.get("project") or {}
    if not isinstance(project, dict):
        raise StageError(f"{slug}: `project` in _quarto.yml must be a map")
    ptype = project.get("type", "default")
    if ptype not in ("default", "manuscript"):
        raise StageError(
            f"{slug}: project type `{ptype}` isn't supported by the hub: use `mode: link`")
    for key in ("website", "book"):
        if key in cfg:
            raise StageError(f"{slug}: `{key}` in _quarto.yml isn't supported by the hub: "
                             "use `mode: link`")
    for key in ("pre-render", "post-render"):
        if project.get(key):
            raise StageError(f"{slug}: `project.{key}` isn't supported by the hub")
    return project


def _glob_regex(pattern: str) -> re.Pattern:
    p = pattern.strip()
    if p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    if p.endswith("/"):
        p += "**"
    i, out = 0, ""
    while i < len(p):
        c = p[i]
        if p.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif p.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    # a pattern naming a folder takes everything in it
    return re.compile(f"^{out}(?:/.*)?$")


def render_filter(render_list):
    """A predicate on paths relative to the paper's root, or None (render all)."""
    if not render_list:
        return None
    if isinstance(render_list, str):
        render_list = [render_list]
    pos = [_glob_regex(str(p)) for p in render_list if not str(p).startswith("!")]
    neg = [_glob_regex(str(p)[1:]) for p in render_list if str(p).startswith("!")]

    def keep(rel: str) -> bool:
        if pos and not any(r.match(rel) for r in pos):
            return False
        return not any(r.match(rel) for r in neg)

    return keep


def is_quarto_document(rel: str) -> bool:
    """A file Quarto would render as a page (ignoring _ and . names)."""
    parts = rel.split("/")
    if any(p.startswith(("_", ".")) for p in parts):
        return False
    return Path(rel).suffix.lower() in DOC_SUFFIXES


def normalise_formats(fmt) -> dict:
    if fmt is None:
        return {}
    if isinstance(fmt, str):
        return {fmt: {}}
    if isinstance(fmt, list):
        return {str(f): {} for f in fmt}
    if isinstance(fmt, dict):
        return {k: (v if isinstance(v, dict) else {}) for k, v in fmt.items()}
    raise StageError("`format` in _quarto.yml must be a name, a list or a map")


def is_html_format(name: str) -> bool:
    base = name.split("+")[0]
    return base == "html" or base.endswith("-html")


def as_list(v):
    if v is None:
        return []
    return list(v) if isinstance(v, list) else [v]


# ---------------------------------------------------------------------------
# copying


def copy_sources(src: Path, dest: Path, exclude_root: set[str], keep_doc) -> None:
    """Copy src to dest, leaving out the paths in exclude_root (relative to
    src) and documents for which keep_doc(rel) is False."""
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        d = Path(dirpath)
        rel_dir = d.relative_to(src).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        prefix = f"{rel_dir}/" if rel_dir else ""
        dirnames[:] = [n for n in dirnames if prefix + n not in exclude_root]
        dirnames[:] = [n for n in dirnames if n != ".git"]
        (dest / rel_dir).mkdir(parents=True, exist_ok=True)
        for name in filenames:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if rel in exclude_root:
                continue
            if name == ".git":
                continue
            if keep_doc is not None and is_quarto_document(rel) and not keep_doc(rel):
                continue
            s = d / name
            if s.is_symlink() and not s.exists():
                continue
            shutil.copy2(s, dest / rel)


def copy_freeze(src_freeze: Path, dest_freeze: Path) -> None:
    """Copy a paper's _freeze/, keeping only the libraries its frozen HTML uses."""
    if not src_freeze.is_dir():
        return  # a paper with no executable code has no _freeze/
    if dest_freeze.exists():
        shutil.rmtree(dest_freeze)
    shutil.copytree(src_freeze, dest_freeze, symlinks=False)
    for results in dest_freeze.rglob("execute-results"):
        doc_dir = results.parent
        libs = doc_dir / "libs"
        html = results / "html.json"
        if not libs.is_dir() or not html.is_file():
            continue
        text = "".join(p.read_text(encoding="utf-8", errors="replace")
                       for p in results.glob("*.json"))
        used = set(re.findall(r"_files/libs/([^/\"'\\]+)/", text))
        for lib in libs.iterdir():
            if lib.is_dir() and lib.name not in used:
                shutil.rmtree(lib)


# ---------------------------------------------------------------------------
# staging


def main_document(slug: str, latest_dir: Path, entry: dict, project: dict, cfg: dict) -> str:
    if entry.get("file"):
        f = str(entry["file"]).removeprefix("./")
        if not (latest_dir / f).is_file():
            raise StageError(f"{slug}: main document `{f}` (file: in papers.yml) not found")
        return f
    if project.get("type") == "manuscript":
        art = (cfg.get("manuscript") or {}).get("article") or "index.qmd"
        if (latest_dir / art).is_file():
            return str(art)
        raise StageError(f"{slug}: manuscript article `{art}` not found")
    if (latest_dir / "index.qmd").is_file():
        return "index.qmd"
    qmds = sorted(p.name for p in latest_dir.glob("*.qmd")
                  if not p.name.startswith(("_", ".")))
    if len(qmds) == 1:
        return qmds[0]
    if not qmds:
        raise StageError(f"{slug}: no main document found (no .qmd file at the paper's root)")
    raise StageError(f"{slug}: several .qmd files at the paper's root ({', '.join(qmds)}): "
                     "set `file:` in papers.yml")


def paper_brand(src: Path, cfg: dict, folder: str):
    """The paper's brand as a project-level value with paths from the hub's root."""
    def rel(p):
        p = str(p)
        return f"{folder}/{p.lstrip('/')}"

    if "brand" in cfg:
        b = cfg["brand"]
        if b is False or b is None:
            return False
        if b is True:
            b = None  # fall through to the default files
        elif isinstance(b, str):
            return rel(b)
        elif isinstance(b, dict) and ("light" in b or "dark" in b) and all(
                isinstance(v, str) for v in b.values()):
            return {k: rel(v) for k, v in b.items()}
        elif isinstance(b, dict):
            raise StageError("an inline `brand` map in _quarto.yml isn't supported by the hub: "
                             "put it in _brand.yml")
    for name in BRAND_FILES:
        if (src / name).is_file():
            return rel(name)
    return None


def stage_folder(root: Path, slug: str, spec: dict, entry: dict, versions: list[dict],
                 url: str) -> dict:
    pin = spec["pin"]
    folder = spec["folder"]
    src = root / pin["path"]
    dest = root / folder
    if not src.is_dir() or not any(src.iterdir()):
        raise StageError(f"{slug}: sources missing at {pin['path']} (submodule not checked out)")
    cfg = read_yaml_file(src / "_quarto.yml", f"{pin['path']}/_quarto.yml")
    if cfg is None:
        raise StageError(f"{slug} {pin['tag']}: not a Quarto project (no _quarto.yml)")
    if not isinstance(cfg, dict):
        raise StageError(f"{slug} {pin['tag']}: _quarto.yml must be a map")
    project = check_project(slug, cfg)
    if (src / "v").is_dir():
        raise StageError(f"{slug}: the paper has a top-level folder `v/`, which the hub "
                         "uses for versions")

    # 1. copy the sources
    exclude = {".git", ".quarto", "_freeze", "_quarto.yml", "_metadata.yml", MARKER}
    exclude |= {p.name for p in src.glob("_quarto-*.yml")}
    exclude |= {p.name for p in src.glob("_quarto-*.yaml")}
    out_dir = project.get("output-dir")
    if out_dir:
        out_rel = Path(str(out_dir)).as_posix().strip("/").removeprefix("./")
        if out_rel and out_rel != ".":
            exclude.add(out_rel)
    render_list = project.get("render")
    if not render_list and project.get("type") == "manuscript":
        render_list = [(cfg.get("manuscript") or {}).get("article") or "index.qmd"]
    copy_sources(src, dest, exclude, render_filter(render_list))

    # 2. _metadata.yml
    meta = {k: copy.deepcopy(v) for k, v in cfg.items()
            if k not in ("project", "manuscript", "brand")}
    own = read_yaml_file(src / "_metadata.yml", f"{pin['path']}/_metadata.yml")
    if isinstance(own, dict):
        meta = merge(meta, {k: v for k, v in own.items() if k != "brand"})
    if isinstance(entry.get("metadata"), dict):
        meta = merge(meta, entry["metadata"])
    execute = meta.get("execute")
    meta["execute"] = dict(execute) if isinstance(execute, dict) else {}
    meta["execute"]["freeze"] = "auto"
    formats = normalise_formats(meta.get("format"))
    html_keys = [k for k in formats if is_html_format(k)]
    if not html_keys:
        formats = {"html": {}, **formats}
        html_keys = ["html"]
    for k in html_keys:
        formats[k].pop("self-contained", None)
        formats[k]["embed-resources"] = False
    meta["format"] = formats

    tag = pin["tag"]
    meta["version"] = tag
    meta["released"] = pin.get("released")
    repo = pin.get("repo") or entry.get("repo")
    meta["repo"] = repo
    meta["release-url"] = pin.get("release_url")
    return {"dest": dest, "meta": meta, "cfg": cfg, "project": project, "src": src}


# Variables that would point git at another repository than the one it finds.
GIT_ENV_DROP = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CEILING_DIRECTORIES"}


def git_out(*args: str, cwd: Path, check: bool = True) -> str | None:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    p = subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=cwd, env=env,
                       capture_output=True, text=True)
    if p.returncode != 0:
        if check:
            raise StageError(f"git {' '.join(args)} in {cwd} failed: "
                             f"{(p.stderr or p.stdout).strip()}")
        return None
    return p.stdout.strip()


def link_git(src: Path, dest: Path, commit: str | None, tag: str, label: str) -> None:
    """Make the staged folder ``dest`` a git repository at the pin's commit.

    The staged copy lives inside the hub's working tree, so git run from it
    would otherwise find the hub's repository. The new repository borrows the
    objects of the pin's checkout ``src`` (``objects/info/alternates``, as
    ``git clone --shared`` does, read only), so nothing is fetched or copied.
    It gets the checkout's shallow boundary (``git log`` works in a depth-1
    pin), a tag ref for the pin's tag, and an index read from ``HEAD``, so
    ``git status`` shows only what stage changed.
    """
    if not commit:
        raise StageError(f"{label}: the pin has no commit")
    top = git_out("rev-parse", "--show-toplevel", cwd=src, check=False)
    if top is None or Path(top).resolve() != src.resolve():
        raise StageError(f"{label}: {src} isn't a git checkout of its own")
    head = git_out("rev-parse", "--verify", "-q", "HEAD", cwd=src, check=False)
    if head != commit:
        raise StageError(f"{label}: the checkout is at {head or 'no commit'}, "
                         f"not the pinned {commit}")
    objects = git_out("rev-parse", "--path-format=absolute", "--git-path", "objects", cwd=src)
    shallow = git_out("rev-parse", "--path-format=absolute", "--git-path", "shallow", cwd=src)
    if (dest / ".git").exists():
        raise StageError(f"{label}: {dest}/.git exists already")
    git_out("init", "-q", str(dest), cwd=dest)
    (dest / ".git/objects/info/alternates").write_text(objects + "\n", encoding="utf-8")
    if Path(shallow).is_file():
        shutil.copy2(shallow, dest / ".git/shallow")
    git_out("update-ref", "--no-deref", "HEAD", commit, cwd=dest)
    if git_out("check-ref-format", f"refs/tags/{tag}", cwd=dest, check=False) is not None:
        git_out("update-ref", f"refs/tags/{tag}", commit, cwd=dest)
    git_out("read-tree", "HEAD", cwd=dest)
    # The result must be the paper's commit, its project, and readable history.
    if git_out("rev-parse", "--verify", "-q", "HEAD", cwd=dest, check=False) != commit:
        raise StageError(f"{label}: the staged repository's HEAD isn't {commit}")
    if git_out("cat-file", "-e", "HEAD:_quarto.yml", cwd=dest, check=False) is None:
        raise StageError(f"{label}: _quarto.yml isn't at the root of {commit}")
    git_out("log", "-1", "--format=%H", cwd=dest)


def stage(slug: str, pins_doc: dict, which: str = "target", root: Path | None = None,
          log=None, git: bool = True) -> dict:
    """Stage one paper. Returns {"main": <doc>, "folders": [...]}.

    With ``git`` (the default), each version folder is made a git repository
    at its pin (``link_git``); the pins' paths must be checkouts of their
    commits. Raises StageError for anything wrong with the paper or its pins.
    """
    root = Path(root or hub_root())
    log = log or (lambda msg: print(msg, file=sys.stderr))
    if not SLUG_RE.match(slug):
        raise StageError(f"invalid slug {slug}")
    paper = (pins_doc.get("papers") or {}).get(slug)
    if paper is None:
        raise StageError(f"{slug}: not in pins.json")
    pins = paper.get(which) or []
    if not pins:
        raise StageError(f"{slug}: no {which} pins (the paper has no published release)")
    entry = dict(paper.get("entry") or {})
    entry.setdefault("repo", paper.get("repo"))
    for p in pins:
        p.setdefault("repo", paper.get("repo"))

    dest_root = root / slug
    if dest_root.exists() and not (dest_root / MARKER).is_file():
        raise StageError(f"{slug}/ exists and wasn't made by stage (no {MARKER}): "
                         "refusing to replace it")
    if dest_root.exists():
        shutil.rmtree(dest_root)
    freeze_root = root / "_freeze" / slug
    if freeze_root.exists():
        shutil.rmtree(freeze_root)
    dest_root.mkdir(parents=True)
    (dest_root / MARKER).write_text("")

    folders = version_folders(slug, pins, entry)
    versions = versions_list(slug, folders, entry)
    url = site_url(root)
    latest_pin = folders[0]["pin"]

    staged = []
    main = None
    for spec in folders:
        info = stage_folder(root, slug, spec, entry, versions, url)
        if main is None:
            main = main_document(slug, info["dest"], entry, info["project"], info["cfg"])
        meta = info["meta"]
        # description / categories from the main document, if it has none
        doc = info["dest"] / main
        fm = front_matter(doc) if doc.is_file() else {}
        combined = merge(meta, fm)
        if not combined.get("description") and isinstance(combined.get("abstract"), str):
            meta["description"] = combined["abstract"].strip()
        if not combined.get("categories") and combined.get("keywords"):
            kw = combined["keywords"]
            meta["categories"] = [k.strip() for k in kw.split(",")] if isinstance(kw, str) else kw
        brand = paper_brand(info["src"], info["cfg"], spec["folder"])
        meta["hub"] = {
            "slug": slug,
            "version": spec["pin"]["tag"],
            "archived": spec["archived"],
            "permanent": spec["permanent"],
            "latest": {"version": latest_pin["tag"], "path": f"{slug}/"},
            "versions": versions,
            "commit": spec["pin"].get("commit"),
            "main": main,
            "brand": brand,
        }
        if spec["permanent"]:
            meta["search"] = False
            html = meta["format"].setdefault("html", {"embed-resources": False})
            html["include-in-header"] = as_list(html.get("include-in-header")) + [
                {"text": f'<link rel="canonical" href="{url}{slug}/">'}]
        (info["dest"] / "_metadata.yml").write_text(dump_yaml(meta), encoding="utf-8")

        # 3. frozen results
        copy_freeze(info["src"] / "_freeze", root / "_freeze" / spec["folder"])

        # 4. the folder as a git repository at its pin
        if git:
            link_git(info["src"], info["dest"], spec["pin"].get("commit"), spec["pin"]["tag"],
                     f"{slug} {spec['pin']['tag']}")
        staged.append({"folder": spec["folder"], "tag": spec["pin"]["tag"],
                       "commit": spec["pin"].get("commit"), "archived": spec["archived"],
                       "permanent": spec["permanent"], "brand": brand})
        log(f"staged {spec['pin']['path']} -> {spec['folder']}/")
    return {"slug": slug, "main": main, "folders": staged}


def brand_profile(brand) -> str:
    """The text of _quarto-hub-brand.yml for a staged brand value."""
    return dump_yaml({"brand": brand})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("slug")
    ap.add_argument("--pins", default="pins.json")
    ap.add_argument("--which", choices=["target", "current"], default="target")
    ap.add_argument("--no-git", action="store_true",
                    help="don't make the version folders git repositories (sources that "
                         "aren't checkouts of their pins)")
    args = ap.parse_args(argv)
    try:
        result = stage(args.slug, load_pins(Path(args.pins)), args.which, git=not args.no_git)
    except StageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    brand = result["folders"][0]["brand"]
    hint = f"quarto render {args.slug} --to html --use-freezer"
    if brand is not None:
        root = hub_root()
        (root / f"_quarto-{BRAND_PROFILE}.yml").write_text(brand_profile(brand), encoding="utf-8")
        hint += f" --profile {BRAND_PROFILE}"
    print(f"Staged {args.slug} (main document {result['main']}). Render it with:\n  {hint}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
