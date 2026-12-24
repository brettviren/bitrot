"""bitrot browse - a file tree browser with storage sizes and file previews.

    bitrot browse [PATH]        browse from PATH (default .)
    bitrot browse --scan PATH   measure sizes now (ncdu) without saving an index
    bitrot browse --ncdu PATH   plain ncdu on PATH's index

If an index holds PATH (`bitrot index`, or an `hdd` drive catalog) the browser
shows sizes from it: each directory's total and a bar.  A directory is
re-read as you enter it if its mtime changed, so listings are current; totals
of directories you haven't entered are as of the index (`bitrot index`
freshens it).  R rescans the directory under the cursor and saves the index.
Without an index the browser lists the live filesystem like ls.

Two modes: metadata (the listing, like ls -l) and preview (p), where a side
pane shows the highlighted file the way `bitrot view` would.  v views the
file full screen, o / O open it with a terminal / GUI program (mailcap, see
`bitrot open -h`).  ? lists every key.
"""

import argparse
import curses
import grp
import os
import pwd
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config as bconfig
from . import tree as T
from . import viewer as V
from .index import ago

HELP = """\
 bitrot browse keys

   j k  Down Up          move                 PgUp PgDn  g G  page / top / bottom
   l  Right  Enter       enter directory, or view the file full screen
   h  Left  Backspace    parent directory     /               jump to a name (again: next)
   v                     view full screen (then ] [ step through the directory's files)
   o / O                 open with a terminal / GUI program (mailcap)
   p                     metadata or preview mode
   s  t  n               sort by size / time / name     r  reverse the order
   .                     show or hide dot files
   R                     rescan the highlighted directory (and save the index)
   space                 mark or unmark (a directory takes everything under it)
   w                     write marks to the picks file
   S                     run `sudo -v` (for files only root can read)
   q  Q                  quit (Q: even with unsaved marks)

 flags after names:  ! read error   < excluded/other filesystem   @ special file   H hard link
"""

SORTS = {
    "size": lambda n: (-n.size, n.name),
    "time": lambda n: (-n.mtime, n.name),
    "name": lambda n: (not n.is_dir, n.name.lower(), n.name),
}
SORT_DESC = {("size", False): "size ↓", ("size", True): "size ↑", ("time", False): "newest",
             ("time", True): "oldest", ("name", False): "name a-z", ("name", True): "name z-a"}

_users, _groups = {}, {}


def user(uid):
    if uid is None:
        return ""
    if uid not in _users:
        try:
            _users[uid] = pwd.getpwuid(uid).pw_name
        except KeyError:
            _users[uid] = str(uid)
    return _users[uid]


def group(gid):
    if gid is None:
        return ""
    if gid not in _groups:
        try:
            _groups[gid] = grp.getgrgid(gid).gr_name
        except KeyError:
            _groups[gid] = str(gid)
    return _groups[gid]


def date(t):
    if not t:
        return "?"
    if abs(time.time() - t) < 180 * 86400:
        return time.strftime("%b %d %H:%M", time.localtime(t))
    return time.strftime("%b %d  %Y", time.localtime(t))


human, disp = V.human, V.disp


class Browser:
    def __init__(self, scr, tree, title, renderer, opts):
        self.scr, self.tree, self.cwd = scr, tree, tree.root
        self.title = title
        self.r = renderer
        self.images = renderer.graphics
        self.kitty = V.Kitty(sys.stdout.fileno()) if self.images else None
        self.painter = V.Painter()
        self.preview = opts.get("preview", False)
        self.hidden = opts.get("hidden", False)
        self.index = opts.get("index")
        self.picks_file = opts.get("picks_file")
        self.save_hint = opts.get("save_hint")
        self.sort = "size" if tree.sized else "name"
        self.reverse = False
        self.sel, self.top, self._sorted = {}, {}, {}
        self.marks = {}            # relpath -> size
        self.dirty = False
        self.msg = ""
        self.last_search = ""
        self.pending = False
        self.load_picks()

    # ---- the tree
    def kids(self, d):
        key = (id(d), self.sort, self.reverse, self.hidden, self.tree.gen)
        if key not in self._sorted:
            if len(self._sorted) > 2000:
                self._sorted.clear()
            ks = [k for k in self.tree.kids(d) if self.hidden or not k.name.startswith(".")]
            self._sorted[key] = sorted(ks, key=SORTS[self.sort], reverse=self.reverse)
        return self._sorted[key]

    def enter(self, d, select=None):
        """Make d the current directory, re-reading it first if it changed on disk."""
        self.cwd = d
        try:
            self.tree.refresh(d)
        except OSError as e:
            self.msg = f" {e}"
        if select is not None:
            self.select(select)

    def current(self):
        kids = self.kids(self.cwd)
        if not kids:
            return None
        i = min(self.sel.get(id(self.cwd), 0), len(kids) - 1)
        self.sel[id(self.cwd)] = i
        return kids[i]

    def select(self, node):
        kids = self.kids(self.cwd)
        if node in kids:
            self.sel[id(self.cwd)] = kids.index(node)

    def select_name(self, name):
        for i, k in enumerate(self.kids(self.cwd)):
            if k.name == name:
                self.sel[id(self.cwd)] = i
                return

    def move(self, delta, absolute=None):
        n = len(self.kids(self.cwd))
        if not n:
            return
        i = absolute if absolute is not None else self.sel.get(id(self.cwd), 0) + delta
        self.sel[id(self.cwd)] = max(0, min(n - 1, i))

    def path(self, n):
        return self.tree.path(n)

    # ---- marks
    def is_marked(self, n):
        while n is not None and n.parent is not None:
            if n.relpath() in self.marks:
                return True
            n = n.parent
        return False

    def can_save(self):
        return bool(self.picks_file) or hasattr(self.tree, "save_marks")

    def load_picks(self):
        if hasattr(self.tree, "load_marks"):
            self.marks = self.tree.load_marks()
            return
        if not (self.picks_file and os.path.exists(self.picks_file)):
            return
        with open(self.picks_file, errors="surrogateescape") as f:
            for line in f:
                p = line.strip().strip("/")
                if p and not line.startswith("#"):
                    node = T.find_node(self.tree.root, p)
                    self.marks[p] = node.size if node else 0

    def toggle_mark(self, n):
        p = n.relpath()
        why = getattr(self.tree, "unmarkable", lambda n: None)(n)
        if why:
            self.msg = f" {why}"
            return
        if p in self.marks:
            del self.marks[p]
        elif self.is_marked(n):
            self.msg = " a parent directory is already marked"
            return
        else:
            for k in [k for k in self.marks if k.startswith(p + "/")]:
                del self.marks[k]
            self.marks[p] = n.size
        self.dirty = True

    def write_picks(self):
        if hasattr(self.tree, "save_marks"):
            self.msg = " " + self.tree.save_marks(self.marks)
            self.dirty = False
            return
        if not self.picks_file:
            self.msg = " no picks file (start with --picks FILE)"
            return
        with open(self.picks_file, "w", errors="surrogateescape") as f:
            f.write(f"# written by bitrot browse {time.strftime('%Y-%m-%d %H:%M')}\n")
            for p in sorted(self.marks):
                f.write(p + "\n")
        self.dirty = False
        hint = f"; save with: {self.save_hint}" if self.save_hint else ""
        self.msg = f" wrote {len(self.marks)} paths to {self.picks_file}{hint}"

    # ---- drawing
    def put(self, y, x, s, n, attr=0):
        if n <= 0:
            return
        try:
            self.scr.addnstr(y, x, s, n, attr)
        except curses.error:
            pass

    def kclear(self):
        if self.kitty:
            self.kitty.clear()

    def kreset(self):
        if self.kitty:
            self.kitty.reset()

    def size_col(self, n):
        if n.kids is not None and not self.tree.is_sized(n):
            return "-"
        return human(n.size)

    def row(self, n, width, biggest):
        mark = "*" if self.is_marked(n) else " "
        name = disp(n.name) + ("/" if n.is_dir else "") + (f" {n.flag}" if n.flag else "")
        size = f"{self.size_col(n):>7}"
        bar = (f" [{'#' * round(10 * n.size / biggest):<10}]" if self.tree.is_sized(n)
               else " " * 13 if self.tree.sized else "")
        if self.preview:
            return f"{mark}{size}{bar if width > 50 else ''} {name}"
        mode = stat.filemode(n.mode) if n.mode else "?" * 10
        owner = f"{user(n.uid):8.8} {group(n.gid):8.8} " if width >= 100 else ""
        if width < 70:
            return f"{mark}{size} {date(n.mtime)} {name}"
        return f"{mark}{mode} {owner}{size}{bar} {date(n.mtime):>12}  {name}"

    def box(self, w, h):
        cw, ch = V.cell_size()
        return (w, h, int(w * cw), int(h * ch))

    def draw(self):
        H, W = self.scr.getmaxyx()
        self.scr.erase()
        kids = self.kids(self.cwd)
        rows = max(1, H - 2)
        listw = min(W, max(30, W * 2 // 5)) if self.preview else W
        i = self.sel.get(id(self.cwd), 0)
        top = self.top.get(id(self.cwd), 0)
        top = min(max(top, i - rows + 1), i)
        self.top[id(self.cwd)] = max(0, top)

        rel = self.cwd.relpath()
        if self.title:                       # a drive catalog: LABEL PART /path
            where = f"{self.title}  /{rel}"
        else:
            where = os.path.join(self.tree.base or "/", rel)
        mode = "preview" if self.preview else "metadata"
        head = f" {disp(where)}   [{SORT_DESC[(self.sort, self.reverse)]}] [{mode}]"
        if self.index is not None and self.index.kind == "live":
            head += f" [index {ago(self.index.meta.get('checked_at', 0))}]"
        self.put(0, 0, head.ljust(W), W, curses.A_REVERSE)

        biggest = max((k.size for k in kids), default=1) or 1
        for r in range(rows):
            j = top + r
            if j >= len(kids):
                break
            n = kids[j]
            attr = (curses.A_REVERSE if j == i else 0) | (curses.A_BOLD if n.is_dir else 0)
            self.put(1 + r, 0, self.row(n, listw, biggest).ljust(listw), listw, attr)

        n = kids[i] if kids else None
        msize = sum(self.marks.values())
        if self.msg:
            status, self.msg = self.msg, ""
        elif n:
            p = self.path(n)
            extra = f"  -> {disp(os.readlink(p))}" if p and n.mode and stat.S_ISLNK(n.mode) \
                and os.path.islink(p) else ""
            marks = f"  |  marked {len(self.marks)} ({human(msize)})" if self.marks else ""
            status = (f" {i + 1}/{len(kids)}  {disp(n.name)}{extra}  {human(n.size)}  "
                      f"{date(n.mtime)}{marks}  |  ? help")
        else:
            status = " (empty directory)  |  ? help"
        self.put(H - 1, 0, status.ljust(W), W, curses.A_REVERSE)

        image = None
        self.pending = False
        if self.preview and W - listw > 4 and n is not None:
            px, pw = listw + 1, W - listw - 1
            try:
                self.scr.vline(1, listw, curses.ACS_VLINE, rows)
            except curses.error:
                pass
            image = self.draw_pane(n, px, pw, rows)
        self.scr.refresh()
        if image:
            key, t, row, col = image
            self.kitty.show(key, t["z"], t["w"], t["h"], row, col)
        else:
            self.kclear()

    def draw_pane(self, n, px, pw, rows):
        self.put(1, px, disp(n.name) + ("/" if n.is_dir else ""), pw, curses.A_BOLD)
        if n.is_dir:
            self.put(2, px, f"{self.size_col(n)}  {date(n.mtime)}", pw)
            sub = self.kids(n)
            self.put(3, px, f"{len(sub)} entries", pw)
            for r, k in enumerate(sub[:rows - 4]):
                self.put(5 + r, px, f"{self.size_col(k):>7} {disp(k.name)}"
                         f"{'/' if k.is_dir else ''}", pw, curses.A_BOLD if k.is_dir else 0)
            return None
        p = self.path(n)
        if p is None:
            self.put(2, px, f"{human(n.size)}  {date(n.mtime)}", pw)
            self.put(4, px, "(files not readable here: is the drive mounted?)", pw)
            return None
        box = self.box(pw, rows - 2)
        res = self.r.request(p, box, 1, preview=True)
        if res is None:
            self.put(2, px, "...", pw)
            self.pending = True
            return None
        self.put(2, px, f"{human(n.size)}  {date(n.mtime)}  {res.info}  [{res.how}]", pw,
                 curses.A_DIM)
        if res.kind == "image" and self.kitty:
            return ((p, box), res.image, 3, px)
        for y, line in enumerate(res.lines[:rows - 2]):
            self.painter.line(self.scr, 3 + y, px, line, pw)
        return None

    # ---- actions
    def help(self):
        self.kreset()
        self.scr.erase()
        H, W = self.scr.getmaxyx()
        for r, line in enumerate(HELP.splitlines()[:H]):
            self.put(r, 0, line, W)
        self.scr.refresh()
        self.scr.getch()

    def view(self, n):
        files = [k for k in self.kids(self.cwd) if not k.is_dir]
        if n not in files or self.path(n) is None:
            self.msg = " files aren't readable here (is the drive mounted?)" \
                if n in files else ""
            return
        self.kreset()
        marker = (lambda i: self.is_marked(files[i]), lambda i: self.toggle_mark(files[i]))
        pg = V.Pager(self.scr, self.r, [self.path(k) for k in files], files.index(n),
                     names=[k.relpath() for k in files], kitty=self.kitty,
                     painter=self.painter, marker=marker, opener=self.open)
        pg.run()
        self.select(files[pg.i])
        self.kreset()

    def open(self, path, prefer):
        from . import opener
        self.kreset()

        def page(text):
            V.Pager(self.scr, self.r, [None], names=[os.path.basename(path)],
                    kitty=self.kitty, painter=self.painter,
                    given=V.Rendered("text", V.parse_ansi(text), raw=text, how="mailcap")).run()
        msg = opener.open_path(path, prefer, suspend=V.suspend(self.scr, self.kitty),
                               page=page)
        self.r.clear()
        return msg

    def search(self):
        H, W = self.scr.getmaxyx()
        self.kreset()
        self.put(H - 1, 0, "/".ljust(W), W, curses.A_REVERSE)
        curses.echo()
        curses.curs_set(1)
        try:
            s = self.scr.getstr(H - 1, 1, max(1, W - 2)).decode("utf-8", "replace")
        except curses.error:
            s = ""
        finally:
            curses.noecho()
            curses.curs_set(0)
        s = s or self.last_search
        if not s:
            return
        self.last_search = s
        kids = self.kids(self.cwd)
        i = self.sel.get(id(self.cwd), 0)
        low = s.lower()
        for k in range(1, len(kids) + 1):
            j = (i + k) % len(kids)
            if low in kids[j].name.lower():
                self.sel[id(self.cwd)] = j
                return
        self.msg = f" no name contains {s!r}"

    def rescan(self, n):
        if not (self.tree.live and self.tree.base):
            self.msg = " this tree can't be rescanned (not a live directory)"
            return
        d = n if n is not None and n.is_dir else self.cwd
        self.put(self.scr.getmaxyx()[0] - 1, 0, f" rescanning {disp(d.relpath() or '/')} ...",
                 self.scr.getmaxyx()[1], curses.A_REVERSE)
        self.scr.refresh()
        t0 = time.time()
        if self.tree.sized:
            new = self.tree.rescan(d)
            if d is self.cwd:
                self.cwd = new
            if self.index is not None and self.index.kind == "live":
                self.index.save(self.tree, checked_at=t0 if d is self.tree.root else None,
                                full=d is self.tree.root)
                self.msg = f" rescanned and saved the index ({time.time() - t0:.1f}s)"
            else:
                self.msg = f" rescanned ({time.time() - t0:.1f}s)"
        else:
            self.tree.refresh(d, since=time.time())
            self.msg = " re-read"
        self.r.clear()

    def sudo(self):
        self.kreset()
        curses.endwin()
        subprocess.run(["sudo", "-v"])
        self.r.clear()
        self.scr.refresh()

    # ---- main loop
    def run(self):
        curses.curs_set(0)
        self.scr.keypad(True)
        try:
            while True:
                self.draw()
                self.scr.timeout(80 if self.pending else -1)
                k = self.scr.getch()
                if k == -1:
                    continue
                if not self.handle(k):
                    break
        finally:
            self.kreset()

    def handle(self, k):
        rows = max(1, self.scr.getmaxyx()[0] - 2)
        n = self.current()
        if k in (curses.KEY_DOWN, ord("j")):
            self.move(1)
        elif k in (curses.KEY_UP, ord("k")):
            self.move(-1)
        elif k == curses.KEY_NPAGE:
            self.move(rows)
        elif k == curses.KEY_PPAGE:
            self.move(-rows)
        elif k in (curses.KEY_HOME, ord("g")):
            self.move(0, 0)
        elif k in (curses.KEY_END, ord("G")):
            self.move(0, len(self.kids(self.cwd)) - 1)
        elif k in (curses.KEY_RIGHT, ord("l"), 10, 13, curses.KEY_ENTER):
            if n and n.is_dir:
                if n.flag in ("<", "!") and n.listed and not n.kids:
                    self.msg = " not indexed (other filesystem, excluded or unreadable)"
                else:
                    self.enter(n)
            elif n:
                self.view(n)
        elif k in (curses.KEY_LEFT, ord("h"), curses.KEY_BACKSPACE, 127):
            if self.cwd.parent is not None:
                self.enter(self.cwd.parent, select=self.cwd)
        elif k == ord("v"):
            if n and n.is_dir:
                self.enter(n)
            elif n:
                self.view(n)
        elif k in (ord("o"), ord("O")):
            if n and self.path(n):
                self.msg = " " + (self.open(self.path(n), "gui" if k == ord("O") else "terminal")
                                  or "")
        elif k == ord("p"):
            self.preview = not self.preview
            self.kreset()
        elif k in (ord("s"), ord("t"), ord("n"), ord("M")):
            new = {ord("s"): "size", ord("t"): "time", ord("n"): "name", ord("M"): "time"}[k]
            if new != self.sort:
                self.sort, self.reverse = new, False
            if n:
                self.select(n)
        elif k == ord("r"):
            self.reverse = not self.reverse
            if n:
                self.select(n)
        elif k == ord("."):
            self.hidden = not self.hidden
            if n:
                self.select(n)
            self.msg = " showing dot files" if self.hidden else " hiding dot files"
        elif k == ord("/"):
            self.search()
        elif k == ord("R"):
            self.rescan(n)
        elif k == ord(" "):
            if n:
                self.toggle_mark(n)
                self.move(1)
        elif k == ord("w"):
            self.write_picks()
        elif k == ord("S"):
            self.sudo()
        elif k == ord("?"):
            self.help()
        elif k == curses.KEY_RESIZE:
            self.kreset()
            self.r.clear()
        elif k == ord("q"):
            if self.dirty and self.can_save():
                self.msg = " unsaved marks: w to write them, Q to quit anyway"
            else:
                return False
        elif k == ord("Q"):
            return False
        return True


def browse(tree, title, start="", picks_file=None, save_hint=None, images=None,
           preview=None, hidden=None, index=None, select=None, cfg=None):
    """Run the browser on tree, opened at the relative directory start."""
    cfg = cfg or bconfig.load()
    if images is None:
        images = V.kitty_capable()
    if images and V.Image is None:
        print("bitrot: Pillow not installed (apt install python3-pil); no image previews",
              file=sys.stderr)
        images = False
    renderer = V.Renderer(cfg, graphics=images)
    opts = {"preview": cfg["browse"]["preview"] if preview is None else preview,
            "hidden": cfg["browse"]["hidden"] if hidden is None else hidden,
            "index": index, "picks_file": str(picks_file) if picks_file else None,
            "save_hint": save_hint}
    os.environ.setdefault("ESCDELAY", "25")
    out = {}

    def run(scr):
        b = Browser(scr, tree, title, renderer, opts)
        d = tree.root
        for name in filter(None, start.split("/")):
            nxt = next((k for k in tree.kids(d) if k.is_dir and k.name == name), None)
            if nxt is None:
                break
            d = nxt
        b.enter(d)                            # each directory is freshened as it's entered
        if select:
            if select.startswith(".") and not b.hidden:
                b.hidden = True
            b.select_name(select)
        b.run()
        out["marks"] = b.marks
    curses.wrapper(run)
    return out.get("marks", {})


def find_dir(root, relpath):
    """The deepest directory node along relpath ("a/b/c") that exists in the tree."""
    return T.deepest(root, relpath)[0]


def parser():
    ap = argparse.ArgumentParser(prog="bitrot browse", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", nargs="?", default=".")
    ap.add_argument("--scan", action="store_true",
                    help="measure sizes now (ncdu) instead of using an index")
    ap.add_argument("--sudo", action="store_true", help="with --scan: scan as root")
    ap.add_argument("--no-index", action="store_true", help="ignore any index (plain listing)")
    ap.add_argument("--ncdu", action="store_true", help="run plain ncdu on the index")
    ap.add_argument("-p", "--preview", action="store_true", help="start in preview mode")
    ap.add_argument("-a", "--all", action="store_true", help="show dot files")
    ap.add_argument("--no-images", action="store_true")
    ap.add_argument("--picks", help="file to load/save marked paths (w writes it)")
    ap.add_argument("--print", action="store_true",
                    help="print the marked paths when quitting (a file chooser)")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    from . import index as I
    try:
        cfg = bconfig.load()
    except bconfig.ConfigError as e:
        I.die(str(e))
    path = Path(a.path).absolute()
    select = None
    if path.exists() and not path.is_dir():
        path, select = path.parent, path.name
    elif not path.is_dir():
        I.die(f"{a.path}: no such directory")
    path = path.resolve()
    idx, rel = (None, None) if (a.no_index or a.scan) else I.covering(path)
    if a.ncdu:
        if idx is None:
            os.execvp("ncdu", ["ncdu", "-x", str(path)])
        with tempfile.NamedTemporaryFile(suffix=".json") as tmp:
            if idx.ncdu.exists():
                subprocess.run(["zstd", "-q", "-d", "-f", "-c", str(idx.ncdu)], stdout=tmp,
                               check=True)
            else:                             # a live index: export its catalog
                print(f"exporting the index of {idx.root} for ncdu ...", file=sys.stderr)
                T.write_ncdu(idx.load().root, tmp, str(idx.root))
            tmp.flush()
            subprocess.run(["ncdu", "-e", "-f", tmp.name])
        return 0
    picks, save_hint = a.picks, None
    if idx is not None:
        tree = idx.load(I.options(cfg))
        if idx.kind == "hdd":
            picks = picks or idx.picks
            save_hint = idx.save_hint
            if tree.base is None:
                print(f"note: {idx.title} is not mounted, so files can't be shown",
                      file=sys.stderr)
        title, start = idx.title, rel
    elif a.scan:
        print(f"scanning {path} ...", file=sys.stderr)
        root = T.ncdu_scan(path, sudo=a.sudo)
        root.name = str(path)
        tree = T.Tree(root, base=str(path), sized=True, live=not a.sudo)
        title, start = str(path), ""
    else:
        tree = T.lazy_tree("/")
        title, start = "", str(path).lstrip("/")
    marks = browse(tree, title, start, picks_file=picks, save_hint=save_hint,
                   images=False if a.no_images else None, preview=a.preview or None,
                   hidden=a.all or None, index=idx, select=select, cfg=cfg)
    if a.print:
        for p in sorted(marks):
            print(os.path.join(tree.base or "", p))
    return 0
