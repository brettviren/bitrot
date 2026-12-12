"""bitrot.tree - file trees: ncdu exports, a scanner, lazy listings and quick refresh.

A Tree is a Node hierarchy plus where its files can be read right now.  Trees
come from an ncdu JSON export (an index: every directory size is the total of
everything under it), from scanning a directory now, or lazily from the live
filesystem one directory at a time (no totals).

Refreshing a live tree is cheap: a directory whose mtime is unchanged still
holds the same names, so only directories need a stat and only the ones that
changed get listed again.  Files edited in place (same name, new size) in an
unchanged directory are missed until a full rescan.
"""

import fnmatch
import json
import os
import stat
import subprocess
import sys
import time


class Node:
    __slots__ = ("name", "size", "disk", "mtime", "kids", "parent", "flag",
                 "mode", "uid", "gid", "listed")

    def __init__(self, name, size, mtime, parent, kids, flag="", mode=0, uid=None,
                 gid=None, disk=0, listed=True):
        self.name, self.size, self.mtime = name, size, mtime
        self.parent, self.kids, self.flag = parent, kids, flag
        self.mode, self.uid, self.gid, self.disk = mode, uid, gid, disk
        self.listed = listed            # False: a directory whose entries aren't read yet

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


def walk(node):
    """Every node under node (not node itself), depth first."""
    stack = [node]
    while stack:
        n = stack.pop()
        if n.kids:
            for k in reversed(n.kids):
                yield k
                if k.kids:
                    stack.append(k)


def count(node):
    return 1 + sum(1 for _ in walk(node))


def find_node(root, relpath):
    n = root
    for part in relpath.split("/"):
        if not part:
            continue
        n = next((k for k in (n.kids or []) if k.name == part), None)
        if n is None:
            return None
    return n


def deepest(root, relpath):
    """(deepest existing directory along relpath, the relpath left over)."""
    n, parts = root, [p for p in relpath.split("/") if p]
    for i, part in enumerate(parts):
        nxt = next((k for k in (n.kids or []) if k.is_dir and k.name == part), None)
        if nxt is None:
            return n, "/".join(parts[i:])
        n = nxt
    return n, ""


def _own(node):
    """A directory's own size (its total minus its children's)."""
    return (node.size - sum(k.size for k in node.kids),
            node.disk - sum(k.disk for k in node.kids))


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


def _info(n, name):
    own_size, own_disk = _own(n) if n.kids is not None else (n.size, n.disk)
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
        out.write(b"[" + enc(_info(n, name)))
        stack.append((n, name, 1))
        for k in reversed(n.kids):
            stack.append((k, k.name, 0))
    out.write(b"]\n")


def write_files(root, out):
    """The flat file list `find` searches: type, size, mtime, path (relative to root)."""
    cache = {}
    buf = []
    stack = [(root, "")]
    while stack:
        n, prefix = stack.pop()
        for k in n.kids or ():
            path = prefix + k.name
            m = k.mtime // 60
            ts = cache.get(m)
            if ts is None:
                ts = cache[m] = time.strftime("%Y-%m-%d %H:%M", time.localtime(k.mtime))
            buf.append(f"{ftype(k)}\t{k.size}\t{ts}\t{path}\n")
            if k.kids:
                stack.append((k, path + "/"))
        if len(buf) > 4096:
            out.write("".join(buf).encode("utf-8", "surrogateescape"))
            buf.clear()
    out.write("".join(buf).encode("utf-8", "surrogateescape"))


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


def freshen(node, path, since, opts, stats=None, recurse=True, dev=None):
    """Bring directory node in line with path, listing only directories whose
    mtime changed (or that changed too close to `since`, the time of the last
    check, to tell).  Ancestors' totals are adjusted.  Returns False if path is
    gone or no longer a directory (node is then left alone)."""
    stats = stats or Stats()
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if dev is None:
        dev = st.st_dev
    old_size, old_disk = node.size, node.disk
    _freshen(node, path, st, since, opts, stats, recurse, dev)
    propagate(node, node.size - old_size, node.disk - old_disk)
    return True


def _freshen(node, path, st, since, opts, stats, recurse, dev):
    stats.dirs += 1
    if not node.listed:                       # lazy directory nobody looked into yet
        node.mtime = int(st.st_mtime)
        return
    own_size, own_disk = _own(node)
    mt = int(st.st_mtime)
    if mt != node.mtime or mt >= since - 1 or node.flag == "!":
        stats.changed += 1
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
        node.mtime, node.mode = mt, st.st_mode
        own_size, own_disk = st.st_size, st.st_blocks * 512
    if recurse:
        for k in node.kids:
            if k.kids is not None and k.listed and k.flag not in ("<", "!"):
                kp = os.path.join(path, k.name)
                try:
                    kst = os.lstat(kp)
                except OSError:
                    continue
                if stat.S_ISDIR(kst.st_mode):
                    _freshen(k, kp, kst, since, opts, stats, recurse, dev)
    node.size = own_size + sum(k.size for k in node.kids)
    node.disk = own_disk + sum(k.disk for k in node.kids)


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
        p = None if node.listed else self.path(node)
        if p is not None:
            fill(node, p, os.lstat(p).st_dev if self.opts.xdev else None,
                 Options(self.opts.xdev, self.opts.exclude, lazy=True))
            self.checked[id(node)] = time.time()
            self.gen += 1
        return node.kids

    def refresh(self, node, since=None, recurse=False):
        """Re-read node (a directory) if it changed on disk.  Returns Stats or None."""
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
