"""bitrot index / bitrot find - storage indexes of live trees, and searching them.

    bitrot index [PATH]          index PATH (default .), or freshen the index holding it
    bitrot index --full [PATH]   rescan PATH completely (catches files edited in place)
    bitrot index --check [PATH]  just report how many directories changed
    bitrot index --list          every index, with its age
    bitrot index --rm PATH       forget the index rooted at PATH

    bitrot find PATTERN [PATH]   regex over the paths under PATH (default .)

An index is a catalog of a tree (an SQLite file with every entry and each
directory's total) plus a flat file list for `find`, kept in index.dir
(~/.cache/bitrot/index).  `bitrot index` inside an indexed tree updates that
tree's index (only the part under PATH) instead of making a new one; --new
forces a separate index rooted at PATH.

Freshening stats every indexed directory and lists again only those whose
mtime changed, so new, deleted and renamed entries are found quickly; only
the changed directories are read from the catalog and written back to it.
A file rewritten in place doesn't change its directory's mtime; `--full`
rescans to catch those.

`bitrot find` and `bitrot browse` also use the drive catalogs of `bitrot hdd`
for paths under hdd.mount_root (/mnt/hdd/D007/p2/...).  Those are ncdu
exports; the browser reads them through a catalog made from them once.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

from . import config as bconfig
from . import tree as T


def die(msg):
    print(f"bitrot: {msg}", file=sys.stderr)
    sys.exit(1)


def human(n):
    n = float(n)
    for unit in "BKMGTP":
        if abs(n) < 1024 or unit == "P":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def ago(t):
    s = time.time() - t
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s / n:.0f}{unit} ago"
    return "just now"


def settings():
    try:
        return bconfig.load()
    except bconfig.ConfigError as e:
        die(str(e))


def index_home(cfg=None):
    cfg = cfg or settings()
    return bconfig.expand(os.environ.get("BITROT_INDEX") or cfg["index"]["dir"])


def options(cfg=None):
    cfg = cfg or settings()
    return T.Options(xdev=cfg["index"]["xdev"], exclude=cfg["index"]["exclude"])


def disp(s):
    return s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


# ---------------------------------------------------------------- indexes

LIVE = "live"       # the source key of a live index's catalog: it is the index


class Index:
    """One storage index: a live tree's (kind "live") or a drive catalog's ("hdd")."""

    def __init__(self, kind, root, ncdu, files, meta=None, **kw):
        self.kind, self.root, self.ncdu, self.files = kind, Path(root), Path(ncdu), Path(files)
        self.meta = meta or {}
        self.dir = self.ncdu.parent
        self.label = kw.get("label")
        self.part = kw.get("part")
        self.picks = kw.get("picks")
        self.save_hint = kw.get("save_hint")

    @property
    def catalog(self):
        """The catalog: a live index itself, or the one made from an hdd ncdu export."""
        if self.kind == "hdd":
            return bconfig.cache_home() / "bitrot" / "browse" / self.label / f"{self.part}.db"
        return self.dir / "tree.db"

    @property
    def title(self):
        """How the browser names the tree ("" for a live one: it shows real paths)."""
        return f"{self.label} {self.part}" if self.kind == "hdd" else ""

    def describe(self):
        if self.kind == "hdd":
            return f"hdd catalog {self.label} {self.part}"
        m = self.meta
        return (f"index of {self.root} ({m.get('entries', '?')} entries, "
                f"{human(m.get('size', 0))}, checked {ago(m.get('checked_at', 0))})")

    def exists(self):
        return self.catalog.exists() if self.kind == "live" and not self.ncdu.exists() \
            else self.ncdu.exists()

    def load(self, opts=None):
        """The index as a Tree, read from the catalog a directory at a time as needed."""
        cat = T.open_catalog(self.catalog, LIVE) if self.kind == "live" else None
        if cat is not None:
            root = cat.root()
        else:       # an hdd catalog, or a live index from before catalogs: its ncdu export
            root = T.load_catalog(self.ncdu, self.catalog,
                                  say=lambda m: print(f"bitrot: {m}", file=sys.stderr))
        root.name = str(self.root)
        if self.kind == "hdd":
            from . import hdd
            files = hdd.files_root(self.label, self.part)
            return T.Tree(root, base=str(files) if files else None, sized=True, live=False,
                          opts=opts)
        base = str(self.root) if self.root.is_dir() else None
        return T.Tree(root, base=base, sized=True, live=bool(base), opts=opts,
                      since=self.meta.get("checked_at", 0))

    def save(self, tree, checked_at=None, full=False):
        """Write tree as this index, updating the metadata.  A tree read from this
        index's catalog is written back in place (only what was read in); any
        other is written as a new catalog."""
        self.dir.mkdir(parents=True, exist_ok=True)
        ref = tree.root.ref
        if ref is not None and ref[0].path == str(self.catalog) and self.catalog.exists():
            cat = ref[0]
            cat.update(tree.root)
            cat.set_key(LIVE)
        else:
            T.write_catalog(tree.root, self.catalog, LIVE)
            cat = T.Catalog(self.catalog)
        self.ncdu.unlink(missing_ok=True)     # from before catalogs: superseded now
        lines = cat.write_files(self.files)
        if cat.rows() > 2 * (lines + 1) + 100000:     # mostly old rows: write it afresh
            T.compact(self.catalog, LIVE)
        now = time.time()
        m = self.meta
        m.update(root=str(self.root), updated_at=now, entries=lines,
                 size=tree.root.size, version=2)
        if checked_at is not None:
            m["checked_at"] = checked_at
        if full:
            m["full_at"] = checked_at or now
        m.setdefault("created_at", now)
        tmp = self.dir / "meta.json.tmp"
        tmp.write_text(json.dumps(m, indent=1) + "\n")
        os.replace(tmp, self.dir / "meta.json")

    def remove(self):
        shutil.rmtree(self.dir)


def live_index(root, home=None):
    """The Index object for a live tree rooted at root (it may not exist yet)."""
    root = Path(root)
    d = (home or index_home()) / quote(str(root), safe="")
    meta = {}
    if (d / "meta.json").exists():
        meta = json.loads((d / "meta.json").read_text())
    return Index("live", root, d / "tree.ncdu.json.zst", d / "files.tsv.zst", meta)


def live_indexes(home=None):
    home = home or index_home()
    out = []
    if home.is_dir():
        for m in sorted(home.glob("*/meta.json")):
            try:
                root = json.loads(m.read_text())["root"]
            except (ValueError, KeyError, OSError):
                continue
            idx = live_index(root, home)
            if idx.exists():
                out.append(idx)
    return out


def hdd_index(label, part, root):
    from . import hdd
    d = hdd.CATALOG / label
    return Index("hdd", root, d / f"{part}.ncdu.json.zst", d / f"{part}.files.tsv.zst",
                 label=label, part=part, picks=d / f"{part}.picks",
                 save_hint=f"hdd save {label} {part} --picks")


def hdd_covering(path):
    """(Index, relpath) when path is inside an `hdd`-indexed volume, else None."""
    from . import hdd
    if not hdd.DB.exists():
        return None
    db = hdd.load_db()
    hit = hdd.catalog_for_path(db, path)
    if not hit:
        return None
    label, part, rel, root = hit
    if part is None:
        return None
    idx = hdd_index(label, part, root)
    return (idx, rel) if idx.ncdu.exists() else None


def covering(path, kinds=("live", "hdd")):
    """(Index, path relative to its root) for the most specific index holding
    path, or (None, None)."""
    p = Path(path).resolve()
    best = None
    if "live" in kinds:
        for idx in live_indexes():
            if p.is_relative_to(idx.root):
                if best is None or len(idx.root.parts) > len(best[0].root.parts):
                    best = (idx, "/".join(p.relative_to(idx.root).parts))
    if "hdd" in kinds:
        h = hdd_covering(p)
        if h and (best is None or len(h[0].root.parts) >= len(best[0].root.parts)):
            best = h
    return best or (None, None)


# ---------------------------------------------------------------- bitrot index

def scan_new(path, opts, quiet=False):
    """Full scan of path: ncdu when installed (fast), else Python."""
    if shutil.which("ncdu"):
        root = T.ncdu_scan(path, xdev=opts.xdev, exclude=opts.exclude)
        root.name = str(path)
        return root
    return T.scan(path, opts, name=str(path))


def cmd_index(a):
    cfg = settings()
    opts = options(cfg)
    home = index_home(cfg)
    if a.list:
        idxs = live_indexes(home)
        if not idxs:
            print(f"no indexes in {home}")
        for idx in idxs:
            m = idx.meta
            full = m.get("full_at")
            print(f"{human(m.get('size', 0)):>8} {m.get('entries', 0):>9} entries  "
                  f"checked {ago(m.get('checked_at', 0)):10}  "
                  f"full scan {ago(full) if full else 'never':10}  {idx.root}")
        return
    path = Path(a.path).resolve()
    if not path.is_dir():
        die(f"{a.path}: not a directory")
    if a.rm:
        idx = live_index(path, home)
        if not idx.exists():
            die(f"no index is rooted at {path}")
        idx.remove()
        print(f"removed the index of {path}")
        return
    h = hdd_covering(path)
    if h:
        die(f"{path} is in {h[0].describe()}; `bitrot hdd index` maintains those")
    idx, rel = (None, None) if a.new else covering(path, kinds=("live",))
    t0 = time.time()
    if idx is None:
        if a.check:
            die(f"no index holds {path}")
        idx = live_index(path, home)
        say = (lambda m: None) if a.quiet else print
        say(f"scanning {path} ...")
        root = scan_new(path, opts)
        tree = T.Tree(root, base=str(path), sized=True, live=True, opts=opts)
        idx.save(tree, checked_at=t0, full=True)
        gone = [o for o in live_indexes(home) if o.root != path and o.root.is_relative_to(path)]
        for o in gone:
            o.remove()
            say(f"  dropped the index of {o.root} (now part of this one)")
        say(f"{idx.describe()}; took {time.time() - t0:.1f}s")
        return
    tree = idx.load(opts)
    node, missing = T.deepest(tree.root, rel)
    npath = Path(tree.path(node))
    since = idx.meta.get("checked_at", 0)
    if a.check:
        stats = T.Stats()
        T.freshen(node, str(npath), since, opts, stats, check=True)
        n, changed = stats.dirs, stats.changed
        print(f"{idx.describe()}\n{changed} of {n} directories under {npath} changed "
              f"since {time.strftime('%Y-%m-%d %H:%M', time.localtime(since))}")
        return
    if a.full:
        new = scan_new(npath, opts)
        if node is tree.root:
            new.name = tree.root.name
            tree.root = new
        else:
            T.replace(node, new)
        msg = f"rescanned {npath}"
    else:
        stats = T.Stats()
        if not T.freshen(node, str(npath), since, opts, stats):
            die(f"{npath} is no longer a directory")
        msg = f"{npath}: {stats}"
    whole = node is tree.root
    idx.save(tree, checked_at=t0 if whole else None, full=a.full and whole)
    if not a.quiet:
        print(f"{msg}\n{idx.describe()}; took {time.time() - t0:.1f}s")


# ---------------------------------------------------------------- searching

PATH_START = r"(?:^[^\t]*\t[^\t]*\t[^\t]*\t)"   # start of the path field in a catalog line


def rg_prefilter(pattern, start=PATH_START):
    """A ripgrep regex matching every catalog line whose *path* field matches
    `pattern` (it may match more; callers re-check the path in Python).
    Each ^ or \\A anchor (outside character classes) is rewritten to `start`,
    the start of the path field.  Returns None if the pattern can't be scanned."""
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            if pattern[i + 1:i + 2] == "A":
                out.append(start)
            else:
                out.append(pattern[i:i + 2])
            i += 2
        elif c == "[":                       # copy a character class verbatim
            j = i + 1
            if pattern[j:j + 1] == "^":
                j += 1
            if pattern[j:j + 1] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 2 if pattern[j] == "\\" else 1
            if j >= n:
                return None
            out.append(pattern[i:j + 1])
            i = j + 1
        elif c == "^":
            out.append(start)
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def catalog_grep(files, pattern, ignore_case, start=PATH_START):
    """Yield (file, decoded line) for candidate lines; uses ripgrep when it can."""
    rg = None if os.environ.get("HDD_NO_RG") else shutil.which("rg")
    pre = rg_prefilter(pattern, start) if rg else None
    case = ["-i"] if ignore_case else []
    if pre is not None:   # rg exits 2 on a regex it can't parse (e.g. look-around)
        ok = subprocess.run([rg, "--no-config", *case, "-e", pre, os.devnull],
                            capture_output=True).returncode != 2
        if not ok:
            pre = None
    if pre is not None:
        bypath = {str(f): f for f in files}
        p = subprocess.Popen([rg, "--no-config", "-z", "-a", "--sort", "path", "--null",
                              "--with-filename", "--no-line-number", *case, "-e", pre,
                              *bypath], stdout=subprocess.PIPE)
        for raw in p.stdout:
            fname, _, line = raw.partition(b"\0")
            yield bypath[os.fsdecode(fname)], line.decode("utf-8", "surrogateescape")
        if p.wait() == 2:
            print("bitrot: ripgrep reported errors (see above)", file=sys.stderr)
        return
    for f in files:       # fallback: decompress and scan everything in Python
        p = subprocess.Popen(["zstd", "-q", "-d", "-c", str(f)], stdout=subprocess.PIPE,
                             text=True, errors="surrogateescape")
        for line in p.stdout:
            yield f, line
        p.wait()


def walk_lines(path, xdev=True):
    """Catalog-format lines for a live walk of path (when no index holds it)."""
    dev = os.lstat(path).st_dev
    for dirpath, dirs, files in os.walk(path):
        rel = os.path.relpath(dirpath, path)
        rel = "" if rel == "." else rel + "/"
        keep = []
        for name in dirs + files:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            n = T.stat_node(name, st, None)
            yield (f"{T.ftype(n)}\t{st.st_size}\t"
                   f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(st.st_mtime))}\t"
                   f"{rel}{name}\n")
            if name in dirs and n.is_dir and (not xdev or st.st_dev == dev):
                keep.append(name)
        dirs[:] = keep


def cmd_find(a):
    try:
        rx = re.compile(a.pattern, re.I if a.ignore_case else 0)
    except re.error as e:
        die(f"bad regex {a.pattern!r}: {e}")
    path = Path(a.path).resolve()
    if not path.is_dir():
        die(f"{a.path}: not a directory")
    idx, rel = (None, None) if a.no_index else covering(path)
    prefix = rel + "/" if rel else ""
    if idx is None:
        if not a.no_index:
            print(f"bitrot find: no index holds {path}; walking it "
                  f"(`bitrot index` makes one)", file=sys.stderr)
        lines = ((None, line) for line in walk_lines(path, settings()["index"]["xdev"]))
    else:
        lines = catalog_grep([idx.files], a.pattern, a.ignore_case,
                             start=PATH_START + re.escape(prefix))
    shown = a.path if a.path != "." or a.absolute else ""
    base = str(path) if a.absolute else shown
    check = idx is not None and idx.kind == "live" and not a.stale
    end = "\0" if a.null else "\n"
    w = sys.stdout.buffer.write
    try:
        for _, line in lines:
            fields = line.rstrip("\n").split("\t", 3)
            if len(fields) != 4:
                continue
            t, size, mtime, p = fields
            if prefix and not p.startswith(prefix):
                continue
            sub = p[len(prefix):]
            if not sub or (a.type and t != a.type) or not rx.search(sub):
                continue
            out = os.path.join(base, sub) if base else sub
            if check and not os.path.lexists(path / sub):
                continue
            if a.long:
                w(os.fsencode(f"{t} {human(size):>7} {mtime}  {out}{end}"))
            else:
                w(os.fsencode(out + end))
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    finally:
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            pass


# ---------------------------------------------------------------- main

def parser_index():
    ap = argparse.ArgumentParser(prog="bitrot index", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", nargs="?", default=".")
    ap.add_argument("--new", action="store_true",
                    help="make a separate index rooted at PATH even inside an indexed tree")
    ap.add_argument("-f", "--full", action="store_true",
                    help="rescan PATH completely instead of only changed directories")
    ap.add_argument("-c", "--check", action="store_true",
                    help="only count the directories that changed")
    ap.add_argument("-l", "--list", action="store_true", help="list the indexes")
    ap.add_argument("--rm", action="store_true", help="remove the index rooted at PATH")
    ap.add_argument("-q", "--quiet", action="store_true")
    return ap


def main_index(argv=None):
    a = parser_index().parse_args(argv)
    try:
        cmd_index(a)
    except KeyboardInterrupt:
        die("interrupted")


def parser_find():
    ap = argparse.ArgumentParser(
        prog="bitrot find", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Regex search over the paths under PATH (default .), using the index "
                    "that holds PATH (`bitrot index`, or an `hdd` catalog), else walking it. "
                    "The regex is matched against paths relative to PATH (^ = PATH/).")
    ap.add_argument("pattern")
    ap.add_argument("path", nargs="?", default=".")
    ap.add_argument("-i", "--ignore-case", action="store_true")
    ap.add_argument("-t", "--type", choices=["f", "d", "l"], help="only this file type")
    ap.add_argument("-a", "--absolute", action="store_true", help="print absolute paths")
    ap.add_argument("-l", "--long", action="store_true", help="show type, size and mtime")
    ap.add_argument("-0", "--null", action="store_true", help="end paths with NUL")
    ap.add_argument("--stale", action="store_true",
                    help="also print indexed paths that no longer exist")
    ap.add_argument("--no-index", action="store_true", help="walk PATH even if indexed")
    return ap


def main_find(argv=None):
    a = parser_find().parse_args(argv)
    cmd_find(a)
