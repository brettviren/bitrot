"""bitrot.tree - file trees: catalogs, ncdu exports, a scanner, lazy listings, quick refresh.

A Tree is a Node hierarchy plus where its files can be read right now.  Trees
come from a catalog (an SQLite file; every directory size is the total of
everything under it), read in one directory at a time as they're looked at;
from an ncdu JSON export; from scanning a directory now; or lazily from the
live filesystem one directory at a time (no totals).

Refreshing a live tree is cheap: a directory whose mtime is unchanged still
holds the same names, so only directories need a stat and only the ones that
changed get listed again.  Directories still in the catalog are checked from
its directories-only skeleton without being read in, and a catalog is updated
in place with just what was read in.  Files edited in place (same name, new
size) in an unchanged directory are missed until a full rescan.
"""

import bisect
import collections
import fnmatch
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time


class Node:
    __slots__ = ("name", "size", "disk", "mtime", "kids", "parent", "flag",
                 "mode", "uid", "gid", "listed", "ref")

    def __init__(self, name, size, mtime, parent, kids, flag="", mode=0, uid=None,
                 gid=None, disk=0, listed=True, ref=None):
        self.name, self.size, self.mtime = name, size, mtime
        self.parent, self.kids, self.flag = parent, kids, flag
        self.mode, self.uid, self.gid, self.disk = mode, uid, gid, disk
        self.listed = listed            # False: a directory whose entries aren't read yet
        self.ref = ref                  # (Catalog, id): where its entries are, if not read

    @property
    def is_dir(self):
        return self.kids is not None

    def relpath(self):
        parts, n = [], self
        while n.parent is not None:
            parts.append(n.name)
            n = n.parent
        return "/".join(reversed(parts))

    def __repr__(self):
        return f"Node({self.relpath() or '/'!r}, {self.size})"


def ftype(node):
    """find(1)-style type letter."""
    if node.is_dir:
        return "d"
    m = node.mode
    if not m or stat.S_ISREG(m):
        return "f"
    return ("l" if stat.S_ISLNK(m) else "p" if stat.S_ISFIFO(m) else
            "s" if stat.S_ISSOCK(m) else "c" if stat.S_ISCHR(m) else
            "b" if stat.S_ISBLK(m) else "f")


def entries(node):
    """node's entries, read from its catalog (without keeping them) if not loaded."""
    if node.listed or node.ref is None:
        return node.kids
    cat, i = node.ref
    return cat.entries(i, node)


def load(node):
    """node's entries, read from its catalog into the tree if not loaded."""
    if not node.listed and node.ref is not None:
        cat, i = node.ref
        node.kids, node.listed = cat.entries(i, node), True
    return node.kids


def walk(node):
    """Every node under node (not node itself), depth first."""
    stack = [node]
    while stack:
        n = stack.pop()
        ks = entries(n)
        if ks:
            for k in reversed(ks):
                yield k
                if k.kids is not None:
                    stack.append(k)


def count(node):
    return 1 + sum(1 for _ in walk(node))


def find_node(root, relpath):
    n = root
    for part in relpath.split("/"):
        if not part:
            continue
        n = next((k for k in (load(n) or []) if k.name == part), None)
        if n is None:
            return None
    return n


def deepest(root, relpath):
    """(deepest existing directory along relpath, the relpath left over)."""
    n, parts = root, [p for p in relpath.split("/") if p]
    for i, part in enumerate(parts):
        nxt = next((k for k in (load(n) or []) if k.is_dir and k.name == part), None)
        if nxt is None:
            return n, "/".join(parts[i:])
        n = nxt
    return n, ""


def _own(node, kids=None):
    """A directory's own size (its total minus its children's)."""
    kids = node.kids if kids is None else kids
    return (node.size - sum(k.size for k in kids),
            node.disk - sum(k.disk for k in kids))


def propagate(node, dsize, ddisk):
    """Add a size change to every ancestor of node (node's own totals already updated)."""
    p = node.parent
    while p is not None:
        p.size += dsize
        p.disk += ddisk
        p = p.parent


# ---------------------------------------------------------------- ncdu JSON

def _flag(info):
    if info.get("read_error"):
        return "!"
    if info.get("excluded"):
        return "<"
    if info.get("notreg"):
        return "@"
    if info.get("hlnkc"):
        return "H"
    return ""


def _build(item, parent):
    if isinstance(item, list):
        info = item[0]
        node = Node(info["name"], info.get("asize", 0), info.get("mtime", 0), parent, [],
                    _flag(info), info.get("mode", stat.S_IFDIR), info.get("uid"),
                    info.get("gid"), info.get("dsize", 0))
        kids = node.kids
        for c in item[1:]:
            k = _build(c, node)
            kids.append(k)
            node.size += k.size
            node.disk += k.disk
        return node
    return Node(item["name"], item.get("asize", 0), item.get("mtime", 0), parent, None,
                _flag(item), item.get("mode", 0), item.get("uid"), item.get("gid"),
                item.get("dsize", 0))


def load_bytes(data):
    """Root Node of an ncdu JSON export.  The root keeps ncdu's name (the scanned path)."""
    j = json.loads(data.decode("utf-8", "surrogateescape"))
    sys.setrecursionlimit(max(20000, sys.getrecursionlimit()))
    return _build(j[3], None)


def load_ncdu(path):
    path = str(path)
    if path.endswith(".zst"):
        data = subprocess.run(["zstd", "-q", "-d", "-c", path], check=True,
                              capture_output=True).stdout
    else:
        with open(path, "rb") as f:
            data = f.read()
    return load_bytes(data)


def ncdu_scan(path, sudo=False, xdev=True, exclude=()):
    cmd = (["sudo"] if sudo else []) + ["ncdu", "-1", "-e", "-o", "-"]
    cmd += ["-x"] if xdev else []
    for pat in exclude:
        cmd += ["--exclude", pat]
    r = subprocess.run(cmd + [str(path)], stdout=subprocess.PIPE)
    if r.returncode and not r.stdout:
        raise subprocess.CalledProcessError(r.returncode, cmd)
    return load_bytes(r.stdout)


def _info(n, name, kids=None):
    own_size, own_disk = _own(n, kids) if n.kids is not None else (n.size, n.disk)
    d = {"name": name, "asize": own_size, "dsize": own_disk}
    if n.uid is not None:
        d["uid"], d["gid"] = n.uid, n.gid
    if n.mode:
        d["mode"] = n.mode
    d["mtime"] = n.mtime
    if n.flag == "!":
        d["read_error"] = True
    elif n.flag == "<":
        d["excluded"] = "pattern"
    elif n.flag == "@" or (n.kids is None and n.mode and not stat.S_ISREG(n.mode)):
        d["notreg"] = True
    return d


def write_ncdu(root, out, root_name):
    """Write root as an ncdu export (v1.2) to the binary file out."""
    dumps = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode

    def enc(d):
        return dumps(d).encode("utf-8", "surrogateescape")

    out.write(enc([1, 2, {"progname": "bitrot", "progver": "1", "timestamp": int(time.time())}])[:-1])
    out.write(b",\n")
    stack = [(root, root_name, 0)]            # (node, name, state)
    first = True
    while stack:
        n, name, state = stack.pop()
        if state == 1:                        # close a directory
            out.write(b"]")
            continue
        if not first:
            out.write(b",\n")
        first = False
        if n.kids is None:
            out.write(enc(_info(n, name)))
            continue
        ks = entries(n)
        out.write(b"[" + enc(_info(n, name, ks)))
        stack.append((n, name, 1))
        for k in reversed(ks):
            stack.append((k, k.name, 0))
    out.write(b"]\n")


def write_files(root, out):
    """The flat file list `find` searches: type, size, mtime, path (relative to root).
    Returns how many lines it wrote."""
    cache = {}
    buf = []
    lines = 0
    stack = [(root, "")]
    while stack:
        n, prefix = stack.pop()
        for k in entries(n) or ():
            path = prefix + k.name
            m = k.mtime // 60
            ts = cache.get(m)
            if ts is None:
                ts = cache[m] = time.strftime("%Y-%m-%d %H:%M", time.localtime(k.mtime))
            buf.append(f"{ftype(k)}\t{k.size}\t{ts}\t{path}\n")
            if k.kids is not None:
                stack.append((k, path + "/"))
        if len(buf) > 4096:
            lines += len(buf)
            out.write("".join(buf).encode("utf-8", "surrogateescape"))
            buf.clear()
    out.write("".join(buf).encode("utf-8", "surrogateescape"))
    return lines + len(buf)


# ---------------------------------------------------------------- catalogs

CATALOG_VERSION = "1"


def source_key(path):
    """What a catalog records of the ncdu export it was made from, to tell it's current."""
    st = os.stat(path)
    return f"{CATALOG_VERSION}:{st.st_size}:{st.st_mtime_ns}"


SCHEMA = """
    CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE e (id INTEGER PRIMARY KEY, name BLOB, size INT, disk INT,
                    mtime INT, mode INT, uid INT, gid INT, flag TEXT, dir INT);
    CREATE TABLE d (id INTEGER PRIMARY KEY, lo INT, n INT);
"""
INSERT_E = "INSERT OR REPLACE INTO e VALUES (?,?,?,?,?,?,?,?,?,?)"
INSERT_D = "INSERT OR REPLACE INTO d VALUES (?,?,?)"


def _row(n, i):
    return (i, n.name.encode("utf-8", "surrogateescape"), n.size, n.disk, n.mtime,
            n.mode, n.uid, n.gid, n.flag or None, n.kids is not None)


def write_catalog(root, path, key):
    """Write the tree under root as an SQLite catalog, read one directory at a
    time.  Table e holds every entry, directory sizes as totals; table d gives
    each directory's entries as an id range (lo, n).  Entries are numbered
    breadth first here; Catalog.update appends new ranges."""
    path = str(path)
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    con = sqlite3.connect(tmp)
    try:
        con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
        erows, drows = [_row(root, 1)], []
        nid = 1
        q = collections.deque([(root, 1)] if root.kids is not None else [])
        while q:
            n, i = q.popleft()
            ks = entries(n) or []
            drows.append((i, nid + 1, len(ks)))
            for k in ks:
                nid += 1
                erows.append(_row(k, nid))
                if k.kids is not None:
                    q.append((k, nid))
            if len(erows) > 50000:
                con.executemany(INSERT_E, erows)
                con.executemany(INSERT_D, drows)
                erows, drows = [], []
        con.executemany(INSERT_E, erows)
        con.executemany(INSERT_D, drows)
        con.executemany("INSERT INTO meta VALUES (?,?)", [("source", key)])
        con.commit()
    finally:
        con.close()
    os.replace(tmp, path)


# files.tsv lines (see write_files) for what is under directory :top, down to
# :depth levels, each path starting with :prefix; made by SQLite
FILES_SQL = r"""
WITH RECURSIVE w(id, path, dir, size, mtime, mode, lvl) AS (
    SELECT e.id, :prefix || e.name, e.dir, e.size, e.mtime, e.mode, 1
      FROM d JOIN e ON e.id >= d.lo AND e.id < d.lo + d.n WHERE d.id = :top
    UNION ALL
    SELECT e.id, w.path || x'2f' || e.name, e.dir, e.size, e.mtime, e.mode, w.lvl + 1
      FROM w JOIN d ON d.id = w.id JOIN e ON e.id >= d.lo AND e.id < d.lo + d.n
     WHERE w.dir AND w.lvl < :depth
     ORDER BY 7 DESC)
SELECT CASE WHEN dir THEN 'd' WHEN mode & 61440 = 40960 THEN 'l'
            WHEN mode & 61440 = 4096 THEN 'p' WHEN mode & 61440 = 49152 THEN 's'
            WHEN mode & 61440 = 8192 THEN 'c' WHEN mode & 61440 = 24576 THEN 'b' ELSE 'f' END
       || x'09' || size || x'09' || strftime('%Y-%m-%d %H:%M', mtime, 'unixepoch', 'localtime')
       || x'09' || path || x'0a'
  FROM w
"""


def _files_chunk(con, jobs, out):
    """Write the file list lines of jobs [(top, prefix, depth)] (see Catalog._chunks)
    zstd-compressed to the file out, using the connection con.  Returns how many."""
    lines = 0
    with open(out, "wb") as f:
        z = subprocess.Popen(["zstd", "-q", "-T0", "-c"], stdin=subprocess.PIPE, stdout=f)
        try:
            for top, prefix, depth in jobs:
                cur = con.execute(FILES_SQL, {"top": top, "prefix": prefix, "depth": depth})
                while rows := cur.fetchmany(20000):
                    lines += len(rows)
                    z.stdin.write(b"".join(r[0] for r in rows))
        finally:
            z.stdin.close()
            if z.wait():
                raise OSError(f"zstd failed writing {out}")
    return lines


def _files_connect(path):
    con = sqlite3.connect(path)
    con.text_factory = bytes
    return con


def _files_worker():
    """A process making chunks of a file list: reads {"db": catalog, "chunks":
    [[output file, [[top, prefix hex, depth], ...]], ...]} as JSON on stdin and
    prints each chunk's line count."""
    job = json.load(sys.stdin)
    con = _files_connect(job["db"])
    print(json.dumps([_files_chunk(con, [(t, bytes.fromhex(p), d) for t, p, d in jobs], out)
                      for out, jobs in job["chunks"]]))


class Catalog:
    """An SQLite catalog (write_catalog) read one directory at a time."""

    def __init__(self, path):
        self.path = str(path)
        self.con = sqlite3.connect(self.path)
        self.con.execute("SELECT 1 FROM e, d LIMIT 1").fetchall()
        self._dirs = None

    def key(self):
        r = self.con.execute("SELECT v FROM meta WHERE k = 'source'").fetchone()
        return r[0] if r else None

    def _node(self, r, parent):
        i, name, size, disk, mtime, mode, uid, gid, flag, isdir = r
        return Node(name.decode("utf-8", "surrogateescape"), size, mtime, parent,
                    [] if isdir else None, flag or "", mode, uid, gid, disk,
                    listed=not isdir, ref=(self, i) if isdir else None)

    def root(self):
        return self._node(self.con.execute("SELECT * FROM e WHERE id = 1").fetchone(), None)

    def entries(self, i, parent):
        """Nodes for the entries of directory i (their parent set to parent)."""
        r = self.con.execute("SELECT lo, n FROM d WHERE id = ?", (i,)).fetchone()
        if not r or not r[1]:
            return []
        lo, n = r
        rows = self.con.execute("SELECT * FROM e WHERE id >= ? AND id < ? ORDER BY id",
                                (lo, lo + n))
        return [self._node(row, parent) for row in rows]

    def subdirs(self, i):
        """(id, name, mtime, flag) of directory i's subdirectories, from the
        directories-only skeleton (read once, in one query)."""
        if self._dirs is None:
            rows = self.con.execute("SELECT e.id, e.name, e.mtime, e.flag, d.lo, d.n "
                                    "FROM e JOIN d ON d.id = e.id ORDER BY e.id").fetchall()
            self._dirs = ([r[0] for r in rows], rows)
        ids, rows = self._dirs
        j = bisect.bisect_left(ids, i)
        if j == len(ids) or ids[j] != i:
            return
        _, _, _, _, lo, n = rows[j]
        for k in range(bisect.bisect_left(ids, lo), bisect.bisect_left(ids, lo + n)):
            cid, name, mtime, flag = rows[k][:4]
            yield cid, name.decode("utf-8", "surrogateescape"), mtime, flag or ""

    def update(self, root):
        """Write what of root's tree is in memory (every directory read in, from
        root down) into the catalog in place: each such directory's entries go
        in as a new id range; directories not read in keep theirs.  The old
        ranges are left behind as garbage (rows() - entries; see compact)."""
        if root.kids is None or not root.listed:
            return
        con = self.con
        nid = con.execute("SELECT max(id) FROM e").fetchone()[0]
        erows, drows, copies = [_row(root, 1)], [], []
        stack = [(root, 1)]
        while stack:
            n, i = stack.pop()
            drows.append((i, nid + 1, len(n.kids)))
            for k in n.kids:
                nid += 1
                erows.append(_row(k, nid))
                if k.kids is None:
                    continue
                if k.listed:
                    stack.append((k, nid))
                elif k.ref is not None and k.ref[0] is self:
                    copies.append((nid, k.ref[1]))       # same entries, under the new id
                else:
                    drows.append((nid, nid, 0))
        with con:
            con.executemany("INSERT OR REPLACE INTO d (id, lo, n) "
                            "SELECT ?, lo, n FROM d WHERE id = ?", copies)
            con.executemany(INSERT_E, erows)
            con.executemany(INSERT_D, drows)
        self._dirs = None

    def rows(self):
        return self.con.execute("SELECT max(id) FROM e").fetchone()[0]

    def set_key(self, key):
        with self.con:
            self.con.execute("INSERT OR REPLACE INTO meta VALUES ('source', ?)", (key,))

    def write_files(self, dest, workers=None, small=200000):
        """Write the flat file list (see write_files), zstd-compressed, to dest
        (atomically).  A big tree's list is made in chunks by several processes
        at once (a zstd stream may be several compressed frames end to end).
        Returns how many lines it wrote."""
        dest = str(dest)
        tmp = dest + ".tmp"
        workers = workers or os.cpu_count() or 1
        chunks = self._chunks(workers, small)
        if len(chunks) <= 1 or workers == 1:
            lines = _files_chunk(_files_connect(self.path), [j for c in chunks for j in c[1]],
                                 tmp)
            os.replace(tmp, dest)
            return lines
        parts = [f"{tmp}.{i}" for i in range(len(chunks))]
        share, load = [[] for _ in range(workers)], [0] * workers
        for i in sorted(range(len(chunks)), key=lambda i: -chunks[i][0]):   # biggest first
            w = load.index(min(load))
            share[w].append(i)
            load[w] += chunks[i][0]
        src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            filter(None, [src, os.environ.get("PYTHONPATH")])))
        procs = []
        try:
            for mine in filter(None, share):
                p = subprocess.Popen([sys.executable, "-c",
                                      "from bitrot.tree import _files_worker; _files_worker()"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
                p.stdin.write(json.dumps({"db": self.path, "chunks": [
                    [parts[i], [(t, prefix.hex(), d) for t, prefix, d in chunks[i][1]]]
                    for i in mine]}).encode())
                p.stdin.close()
                procs.append(p)
            lines = 0
            for p in procs:
                out = p.stdout.read()
                if p.wait():
                    raise OSError(f"making {dest} failed")
                lines += sum(json.loads(out))
            with open(tmp, "wb") as f:
                for part in parts:
                    with open(part, "rb") as g:
                        shutil.copyfileobj(g, f)
            os.replace(tmp, dest)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()
            for part in parts:
                if os.path.exists(part):
                    os.unlink(part)
        return lines

    def _chunks(self, workers, small=200000):
        """The file list in about 4 chunks per worker, in order: [(lines, jobs)].
        A job (top, prefix, depth) is a directory's whole subtree, or just its
        own entries (depth 1) when its subtree is too big for a chunk, its
        subdirectories then being jobs of their own."""
        deep = 1 << 30
        dirs = self.con.execute("SELECT id, lo, n FROM d ORDER BY id").fetchall()
        ids = [r[0] for r in dirs]
        root = bisect.bisect_left(ids, 1)
        if root == len(ids) or ids[root] != 1:
            return []
        kids, under, order, stack = {}, {}, [], [root]     # entries under each directory
        while stack:
            j = stack.pop()
            order.append(j)
            _, lo, n = dirs[j]
            kids[j] = range(bisect.bisect_left(ids, lo), bisect.bisect_left(ids, lo + n))
            stack.extend(kids[j])
        for j in reversed(order):
            under[j] = dirs[j][2] + sum(under[k] for k in kids[j])
        total = under[root]
        if total <= small:
            return [(total, [(1, b"", deep)])]
        target = max(1, total // (4 * workers))
        chunks, cur, size = [], [], 0

        def add(job, n):
            nonlocal cur, size
            cur.append(job)
            size += n
            if size >= target:
                chunks.append((size, cur))
                cur, size = [], 0

        def split(j, prefix):
            if under[j] <= target:
                add((ids[j], prefix, deep), under[j])
                return
            add((ids[j], prefix, 1), dirs[j][2])
            _, lo, n = dirs[j]
            names = dict(self.con.execute("SELECT id, name FROM e WHERE id >= ? AND id < ? "
                                          "AND dir", (lo, lo + n)))
            for k in kids[j]:
                split(k, prefix + names[ids[k]] + b"/")
        split(root, b"")
        if cur:
            chunks.append((size, cur))
        return chunks


def compact(path, key):
    """Rewrite the catalog at path without the garbage Catalog.update leaves."""
    write_catalog(Catalog(path).root(), path, key)


def open_catalog(path, key):
    """The Catalog at path if it was made from the export `key` describes, else None."""
    if not os.path.exists(path):
        return None
    try:
        cat = Catalog(path)
        return cat if cat.key() == key else None
    except sqlite3.Error:
        return None


def load_catalog(ncdu, cache, say=None):
    """Root Node of the ncdu export ncdu, read lazily from the catalog cache (made
    first if missing or out of date).  Falls back to loading the whole export when
    the catalog can't be written."""
    key = source_key(ncdu)
    cat = open_catalog(cache, key)
    if cat is None:
        if say:
            say(f"making the browse catalog {cache} (once per index update) ...")
        root = load_ncdu(ncdu)
        try:
            os.makedirs(os.path.dirname(str(cache)), exist_ok=True)
            write_catalog(root, cache, key)
        except (OSError, sqlite3.Error) as e:
            if say:
                say(f"can't write {cache} ({e}); reading the whole index")
            return root
        del root
        cat = open_catalog(cache, key)
    return cat.root()


# ---------------------------------------------------------------- scanning

class Options:
    def __init__(self, xdev=True, exclude=(), lazy=False):
        self.xdev, self.exclude, self.lazy = xdev, list(exclude), lazy

    def excluded(self, name):
        return any(fnmatch.fnmatchcase(name, p) for p in self.exclude)


def stat_node(name, st, parent, opts=None):
    isdir = stat.S_ISDIR(st.st_mode)
    flag = "" if isdir or stat.S_ISREG(st.st_mode) else "@"
    return Node(name, st.st_size, int(st.st_mtime), parent, [] if isdir else None, flag,
                st.st_mode, st.st_uid, st.st_gid, st.st_blocks * 512,
                listed=not (isdir and opts is not None and opts.lazy))


def _entry(e, parent, dev, opts):
    """Node for a DirEntry (directories filled unless opts.lazy)."""
    if opts.excluded(e.name):
        return Node(e.name, 0, 0, parent, None, "<")
    try:
        st = e.stat(follow_symlinks=False)
    except OSError:
        return Node(e.name, 0, 0, parent, None, "!")
    k = stat_node(e.name, st, parent, opts)
    if k.kids is not None:
        if opts.xdev and st.st_dev != dev:
            k.flag, k.listed = "<", True       # another filesystem: not descended
        elif not opts.lazy:
            fill(k, e.path, dev, opts)
    return k


def fill(node, path, dev, opts):
    """List path into node (recursively unless opts.lazy) and add up the sizes."""
    try:
        it = os.scandir(path)
    except OSError:
        node.flag, node.listed = "!", True
        return
    kids = []
    with it:
        for e in it:
            try:
                kids.append(_entry(e, node, dev, opts))
            except OSError:
                kids.append(Node(e.name, 0, 0, node, None, "!"))
    node.kids = kids
    node.listed = True
    node.size += sum(k.size for k in kids)
    node.disk += sum(k.disk for k in kids)


def scan(path, opts=None, name=None, parent=None):
    """Node for path and (unless opts.lazy) everything under it."""
    opts = opts or Options()
    sys.setrecursionlimit(max(20000, sys.getrecursionlimit()))
    st = os.lstat(path)
    n = stat_node(name if name is not None else str(path), st, parent, opts)
    if n.kids is not None and not opts.lazy:
        fill(n, path, st.st_dev, opts)
    return n


class Stats:
    def __init__(self):
        self.dirs = self.changed = self.added = self.removed = self.updated = 0

    def __str__(self):
        return (f"{self.dirs} directories checked, {self.changed} changed: "
                f"{self.added} entries added, {self.removed} removed, {self.updated} updated")


def _same_kind(node, st):
    return node.is_dir == stat.S_ISDIR(st.st_mode)


def freshen(node, path, since, opts, stats=None, recurse=True, dev=None, check=False):
    """Bring directory node in line with path, listing only directories whose
    mtime changed (or that changed too close to `since`, the time of the last
    check, to tell).  Ancestors' totals are adjusted.  Directories still in a
    catalog are checked without reading them in; only changed ones (and the
    directories above them) are.  check: only count (stats), change nothing.
    Returns False if path is gone or no longer a directory (node is then left
    alone)."""
    stats = stats or Stats()
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if dev is None:
        dev = st.st_dev
    if not node.listed and node.ref is None:  # lazy directory nobody looked into yet
        stats.dirs += 1
        if not check:
            node.mtime = int(st.st_mtime)
        return True
    # (Node, or (catalog, id) of a directory not read in; its mtime, flag, path below node)
    stack = [(node, None, node.mtime, node.flag, "")]
    while stack:
        n, ref, mtime, flag, rel = stack.pop()
        p = os.path.join(path, rel) if rel else path
        if rel:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
        stats.dirs += 1
        mt = int(st.st_mtime)
        kids = None
        if mt != mtime or mt >= since - 1 or flag == "!":
            stats.changed += 1
            if not check:
                if n is None:
                    n = find_node(node, rel)
                load(n)
                before = {id(k) for k in n.kids}
                old_size, old_disk = n.size, n.disk
                _relist(n, p, st, opts, stats, dev)
                propagate(n, n.size - old_size, n.disk - old_disk)
                kids = [k for k in n.kids if id(k) in before]   # new ones were just scanned
        if not recurse:
            break
        if kids is None and n is not None and n.listed:
            kids = n.kids
        if kids is not None:
            for k in kids:
                if k.kids is not None and k.flag not in ("<", "!") and (k.listed or k.ref):
                    stack.append((k, None, k.mtime, k.flag, os.path.join(rel, k.name)))
        else:
            cat, i = ref or n.ref
            for cid, name, cmt, cflag in cat.subdirs(i):
                if cflag not in ("<", "!"):
                    stack.append((None, (cat, cid), cmt, cflag, os.path.join(rel, name)))
    return True


def _relist(node, path, st, opts, stats, dev):
    """List directory node (its entries in memory) again from path; totals updated."""
    old = {k.name: k for k in node.kids}
    kids = []
    try:
        with os.scandir(path) as it:
            for e in it:
                o = old.pop(e.name, None)
                try:
                    est = e.stat(follow_symlinks=False)
                except OSError:
                    est = None
                if (o is not None and est is not None and _same_kind(o, est)
                        and o.flag not in ("<", "!") and not opts.excluded(e.name)):
                    if o.kids is None:
                        if (o.size, o.mtime, o.mode) != (est.st_size, int(est.st_mtime),
                                                          est.st_mode):
                            stats.updated += 1
                        o.size, o.mtime, o.mode = est.st_size, int(est.st_mtime), est.st_mode
                        o.uid, o.gid, o.disk = est.st_uid, est.st_gid, est.st_blocks * 512
                    kids.append(o)
                else:
                    if o is not None:
                        stats.removed += count(o)
                    k = _entry(e, node, dev, opts)
                    stats.added += count(k)
                    kids.append(k)
        node.flag = ""
    except OSError:
        node.flag = "!"
        kids = []
    for o in old.values():
        stats.removed += count(o)
    node.kids = kids
    node.mtime, node.mode = int(st.st_mtime), st.st_mode
    own_size, own_disk = st.st_size, st.st_blocks * 512
    node.size = own_size + sum(k.size for k in kids)
    node.disk = own_disk + sum(k.disk for k in kids)


def replace(old, new):
    """Put new in old's place in the tree (sizes of ancestors adjusted)."""
    p = old.parent
    new.parent = p
    if p is not None:
        p.kids[p.kids.index(old)] = new
        new.name = old.name
        propagate(new, new.size - old.size, new.disk - old.disk)
    return new


# ---------------------------------------------------------------- trees

class Tree:
    """A Node hierarchy plus where its files are now.

    base   filesystem path of the root's files, or None if not readable here
    sized  directory sizes are totals of everything under them
    live   the tree mirrors base and may be refreshed from it
    """

    def __init__(self, root, base=None, sized=True, live=False, opts=None, since=None):
        self.root, self.base, self.sized, self.live = root, base, sized, live
        self.opts = opts or Options()
        self.gen = 0                         # bumped whenever the tree changes
        self.checked = {}                    # id(dir) -> when it was last checked
        self.since = time.time() if since is None else since   # when the tree was read

    def path(self, node):
        if self.base is None:
            return None
        rel = node.relpath()
        return os.path.join(self.base, rel) if rel else str(self.base)

    def is_sized(self, node):
        """Whether node's size is the total of everything under it."""
        return self.sized

    def kids(self, node):
        if node.kids is None:
            return []
        if not node.listed and node.ref is not None:
            return load(node)
        p = None if node.listed else self.path(node)
        if p is not None:
            fill(node, p, os.lstat(p).st_dev if self.opts.xdev else None,
                 Options(self.opts.xdev, self.opts.exclude, lazy=True))
            self.checked[id(node)] = time.time()
            self.gen += 1
        return node.kids

    def refresh(self, node, since=None, recurse=False):
        """Re-read node (a directory) if it changed on disk.  Returns Stats or None."""
        load(node)
        if not (self.live and node.kids is not None and node.listed and self.base):
            return None
        since = since if since is not None else self.checked.get(id(node), self.since)
        stats = Stats()
        now = time.time()
        opts = Options(self.opts.xdev, self.opts.exclude, lazy=not self.sized)
        if not freshen(node, self.path(node), since, opts, stats, recurse=recurse,
                       dev=self.dev()):
            return None
        self.checked[id(node)] = now
        if stats.changed:
            self.gen += 1
        return stats

    def rescan(self, node):
        """Scan node's directory again from scratch (sizes included)."""
        new = scan(self.path(node), Options(self.opts.xdev, self.opts.exclude),
                   name=node.name, parent=node.parent)
        if node is self.root:
            new.name, self.root = node.name, new
        else:
            replace(node, new)
        self.gen += 1
        return new

    def dev(self):
        try:
            return os.lstat(self.base).st_dev if self.opts.xdev else None
        except OSError:
            return None


class Volume:
    """One tree inside a MultiTree: its top node and where its files are."""

    def __init__(self, node, base=None, sized=True, **info):
        self.node, self.base, self.sized = node, base, sized
        self.__dict__.update(info)


class MultiTree(Tree):
    """Several trees (volumes) under synthetic directories, e.g. drives and their
    partitions.  Each volume has its own base, and may be sized or listed lazily."""

    def __init__(self, root, volumes):
        super().__init__(root, base=None, sized=True, live=False,
                         opts=Options(xdev=False, lazy=True))
        self.volumes = {id(v.node): v for v in volumes}

    def volume(self, node):
        """(Volume holding node, node's path inside it), or (None, None) above them."""
        rel, n = [], node
        while n is not None:
            v = self.volumes.get(id(n))
            if v is not None:
                return v, "/".join(reversed(rel))
            rel.append(n.name)
            n = n.parent
        return None, None

    def path(self, node):
        v, rel = self.volume(node)
        if v is None or v.base is None:
            return None
        return os.path.join(v.base, rel) if rel else str(v.base)

    def is_sized(self, node):
        v, _ = self.volume(node)
        if v is not None:
            return v.sized
        return all(u.sized for u in self.volumes.values() if self._under(u.node, node))

    @staticmethod
    def _under(n, top):
        while n is not None:
            if n is top:
                return True
            n = n.parent
        return False


def lazy_tree(path="/"):
    """A tree over the live filesystem, listed one directory at a time as it's visited."""
    root = scan(path, Options(xdev=False, lazy=True), name=str(path))
    return Tree(root, base=str(path), sized=False, live=True,
                opts=Options(xdev=False, lazy=True))
