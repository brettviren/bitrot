"""hddview - ncdu-like browser over an ncdu JSON export, with image previews
drawn with the kitty terminal graphics protocol (kitty, ghostty, WezTerm).

    python3 -m bitrot.hddview INDEX.ncdu.json[.zst] [--root DIR] [--picks FILE]
    python3 -m bitrot.hddview --scan DIR [--sudo] [--picks FILE]

--root is where the indexed files can be read now (e.g. the mounted drive);
without it, images can't be shown but the tree is still browsable.
"""

import argparse
import base64
import curses
import fcntl
import io
import json
import os
import struct
import subprocess
import sys
import termios
import threading
import time
import zlib
from collections import OrderedDict

try:
    from PIL import Image, ImageOps
except ImportError:          # previews disabled
    Image = None

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}

HELP = """\
 hddview keys

   j k  Up Down          move              PgUp PgDn  g G    page / top / bottom
   l  Right  Enter       open directory, or view image full screen
   h  Left  Backspace    go to parent directory
   v                     view all images in this directory full screen
   p                     toggle the image preview pane
   s  n  M               sort by size / name / modification time
   space                 mark or unmark for saving (a directory takes everything under it)
   w                     write marks to the picks file
   S                     run `sudo -v` (for files only root can read)
   q                     quit

 full screen viewer

   Right l n j space     next image        Left h p k Backspace   previous
   g G                   first / last      m                      mark / unmark
   q Esc Enter           back to the list

 flags after names:  ! read error   < excluded   @ not a regular file   H hard link
"""


def human(n):
    n = float(n)
    for unit in "BKMGTP":
        if abs(n) < 1024 or unit == "P":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def date(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "?"


def disp(s):
    """Make a (possibly undecodable) file name safe for curses."""
    s = s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return "".join(c if c.isprintable() else "?" for c in s)


# ---------------------------------------------------------------- tree

class Node:
    __slots__ = ("name", "size", "mtime", "kids", "parent", "flag")

    def __init__(self, name, size, mtime, parent, kids, flag=""):
        self.name, self.size, self.mtime = name, size, mtime
        self.parent, self.kids, self.flag = parent, kids, flag

    @property
    def is_dir(self):
        return self.kids is not None

    @property
    def is_image(self):
        return self.kids is None and os.path.splitext(self.name)[1].lower() in IMAGE_EXT

    def relpath(self):
        parts, n = [], self
        while n.parent is not None:
            parts.append(n.name)
            n = n.parent
        return "/".join(reversed(parts))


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
        node = Node(info["name"], info.get("asize", 0), info.get("mtime", 0),
                    parent, [], _flag(info))
        for c in item[1:]:
            k = _build(c, node)
            node.kids.append(k)
            node.size += k.size
        return node
    return Node(item["name"], item.get("asize", 0), item.get("mtime", 0),
                parent, None, _flag(item))


def load_bytes(data):
    j = json.loads(data.decode("utf-8", "surrogateescape"))
    sys.setrecursionlimit(max(20000, sys.getrecursionlimit()))
    return _build(j[3], None)


def load_index(path):
    path = str(path)
    if path.endswith(".zst"):
        data = subprocess.run(["zstd", "-q", "-d", "-c", path], check=True,
                              capture_output=True).stdout
    else:
        with open(path, "rb") as f:
            data = f.read()
    return load_bytes(data)


def scan_dir(d, sudo=False):
    cmd = (["sudo"] if sudo else []) + ["ncdu", "-1", "-e", "-x", "-o", "-", str(d)]
    return load_bytes(subprocess.run(cmd, check=True, stdout=subprocess.PIPE).stdout)


def find_node(root, relpath):
    n = root
    for part in relpath.split("/"):
        if not part:
            continue
        n = next((k for k in (n.kids or []) if k.name == part), None)
        if n is None:
            return None
    return n


# ---------------------------------------------------------------- images

def kitty_capable():
    term = os.environ.get("TERM", "")
    return ("kitty" in term or "ghostty" in term or "KITTY_WINDOW_ID" in os.environ
            or os.environ.get("TERM_PROGRAM") in ("WezTerm", "ghostty"))


def cell_size(fd):
    try:
        rows, cols, xp, yp = struct.unpack(
            "HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
        if rows and cols and xp and yp:
            return xp / cols, yp / rows
    except OSError:
        pass
    return 10.0, 20.0


class Kitty:
    """Minimal kitty graphics protocol writer (one image on screen at a time)."""

    def __init__(self, fd):
        self.fd = fd
        self.shown = None

    def _write(self, b):
        mv = memoryview(b)
        while mv:
            mv = mv[os.write(self.fd, mv):]

    def clear(self):
        if self.shown is not None:
            self._write(b"\x1b_Ga=d,d=A,q=2\x1b\\")
            self.shown = None

    def show(self, key, zdata, w, h, row, col):
        if self.shown == key:
            return
        self.clear()
        payload = base64.standard_b64encode(zdata)
        out = [b"\x1b7", f"\x1b[{row + 1};{col + 1}H".encode()]
        step = 4096
        for i in range(0, len(payload), step):
            more = int(i + step < len(payload))
            ctrl = (f"a=T,f=24,o=z,s={w},v={h},C=1,q=2,m={more}" if i == 0
                    else f"m={more}")
            out += [b"\x1b_G", ctrl.encode(), b";", payload[i:i + step], b"\x1b\\"]
        out.append(b"\x1b8")
        self._write(b"".join(out))
        self.shown = key


class Reader:
    def __init__(self, root):
        self.root = root

    def read(self, node):
        if not self.root:
            raise FileNotFoundError("files not available here (is the drive mounted?)")
        p = os.path.join(self.root, node.relpath())
        try:
            with open(p, "rb") as f:
                return f.read()
        except PermissionError:
            r = subprocess.run(["sudo", "-n", "cat", "--", p], capture_output=True)
            if r.returncode:
                raise PermissionError("permission denied; press S to authenticate sudo")
            return r.stdout


class Thumbs:
    """Thread-safe LRU of decoded, scaled, zlib-compressed RGB thumbnails."""

    def __init__(self, reader, size=64):
        self.reader, self.size = reader, size
        self.cache = OrderedDict()
        self.lock = threading.Lock()

    def clear(self):
        with self.lock:
            self.cache.clear()

    def get(self, node, maxw, maxh):
        key = (id(node), maxw, maxh)
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
        val = self._make(node, maxw, maxh)
        with self.lock:
            self.cache[key] = val
            while len(self.cache) > self.size:
                self.cache.popitem(last=False)
        return val

    def prefetch(self, node, maxw, maxh):
        threading.Thread(target=self.get, args=(node, maxw, maxh), daemon=True).start()

    def _make(self, node, maxw, maxh):
        if Image is None:
            return {"err": "python3-pil (Pillow) is not installed"}
        try:
            im = Image.open(io.BytesIO(self.reader.read(node)))
            orig = im.size
            im.draft("RGB", (maxw, maxh))           # fast JPEG downscale on decode
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((max(1, maxw), max(1, maxh)))
            return {"z": zlib.compress(im.tobytes(), 1), "w": im.width, "h": im.height,
                    "orig": orig}
        except Exception as e:
            return {"err": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- browser

SORTS = {
    "size": lambda n: (-n.size, n.name),
    "name": lambda n: (not n.is_dir, n.name.lower()),
    "mtime": lambda n: (-n.mtime, n.name),
}


class Browser:
    def __init__(self, scr, root, reader, title, picks_file, save_hint, images):
        self.scr, self.root, self.cwd = scr, root, root
        self.title, self.picks_file, self.save_hint = title, picks_file, save_hint
        self.images = images
        self.preview = images
        self.kitty = Kitty(sys.stdout.fileno()) if images else None
        self.thumbs = Thumbs(reader)
        self.sort = "size"
        self.sel = {}
        self.top = {}
        self._sorted = {}
        self.marks = {}            # relpath -> size
        self.dirty = False
        self.msg = ""
        self.load_picks()

    # ---- helpers
    def kids(self, d):
        key = (id(d), self.sort)
        if key not in self._sorted:
            self._sorted[key] = sorted(d.kids, key=SORTS[self.sort])
        return self._sorted[key]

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

    def move(self, delta, absolute=None):
        n = len(self.kids(self.cwd))
        if not n:
            return
        i = absolute if absolute is not None else self.sel.get(id(self.cwd), 0) + delta
        self.sel[id(self.cwd)] = max(0, min(n - 1, i))

    def is_marked(self, n):
        while n is not None and n.parent is not None:
            if n.relpath() in self.marks:
                return True
            n = n.parent
        return False

    def put(self, y, x, s, n, attr=0):
        try:
            self.scr.addnstr(y, x, s, n, attr)
        except curses.error:
            pass

    def kclear(self):
        if self.kitty:
            self.kitty.clear()

    def kreset(self):
        if self.kitty:
            self.kitty.clear()
            self.kitty.shown = None

    # ---- marks
    def load_picks(self):
        if not (self.picks_file and os.path.exists(self.picks_file)):
            return
        with open(self.picks_file, errors="surrogateescape") as f:
            for line in f:
                p = line.strip().strip("/")
                if p and not line.startswith("#"):
                    node = find_node(self.root, p)
                    self.marks[p] = node.size if node else 0

    def toggle_mark(self, n):
        p = n.relpath()
        if p in self.marks:
            del self.marks[p]
        elif self.is_marked(n):
            self.msg = "a parent directory is already marked"
            return
        else:
            for k in [k for k in self.marks if k.startswith(p + "/")]:
                del self.marks[k]
            self.marks[p] = n.size
        self.dirty = True

    def write_picks(self):
        if not self.picks_file:
            self.msg = "no picks file (start with --picks FILE)"
            return
        with open(self.picks_file, "w", errors="surrogateescape") as f:
            f.write(f"# written by hddview {time.strftime('%Y-%m-%d %H:%M')}\n")
            for p in sorted(self.marks):
                f.write(p + "\n")
        self.dirty = False
        hint = f"; save with: {self.save_hint}" if self.save_hint else ""
        self.msg = f"wrote {len(self.marks)} paths to {self.picks_file}{hint}"

    # ---- drawing
    def draw(self):
        H, W = self.scr.getmaxyx()
        self.scr.erase()
        kids = self.kids(self.cwd)
        rows = max(1, H - 2)
        listw = max(30, W * 11 // 20) if self.preview else W
        listw = min(listw, W)
        i = self.sel.get(id(self.cwd), 0)
        top = self.top.get(id(self.cwd), 0)
        top = min(max(top, i - rows + 1), i)
        self.top[id(self.cwd)] = top

        head = f" {self.title}  /{disp(self.cwd.relpath())}   [sort: {self.sort}]"
        self.put(0, 0, head.ljust(W), W, curses.A_REVERSE)

        biggest = max((k.size for k in kids), default=1) or 1
        for r in range(rows):
            j = top + r
            if j >= len(kids):
                break
            n = kids[j]
            bar = "#" * round(10 * n.size / biggest)
            line = (f"{'*' if self.is_marked(n) else ' '}{human(n.size):>8} [{bar:<10}] "
                    f"{disp(n.name)}{'/' if n.is_dir else ''} {n.flag}")
            attr = (curses.A_REVERSE if j == i else 0) | (curses.A_BOLD if n.is_dir else 0)
            self.put(1 + r, 0, line.ljust(listw), listw, attr)

        n = kids[i] if kids else None
        msize = sum(self.marks.values())
        if self.msg:
            status, self.msg = self.msg, ""
        elif n:
            status = (f" {human(n.size)}  {date(n.mtime)}  |  {len(kids)} items  |  "
                      f"marked {len(self.marks)} ({human(msize)})  |  ? help")
        else:
            status = " (empty directory)  |  ? help"
        self.put(H - 1, 0, status.ljust(W), W, curses.A_REVERSE)

        image = None
        if self.preview and W - listw > 4:
            px, pw = listw + 1, W - listw - 1
            try:
                self.scr.vline(1, listw, curses.ACS_VLINE, rows)
            except curses.error:
                pass
            if n is not None and n.is_image:
                cw, ch = cell_size(sys.stdout.fileno())
                box = (int(pw * cw), int((rows - 2) * ch))
                t = self.thumbs.get(n, *box)
                self.put(1, px, disp(n.name), pw, curses.A_BOLD)
                if "err" in t:
                    self.put(2, px, t["err"], pw)
                else:
                    self.put(2, px, f"{t['orig'][0]}x{t['orig'][1]}  {human(n.size)}", pw)
                    image = ((id(n), box), t, 3, px)
            elif n is not None:
                self.put(1, px, disp(n.name) + ("/" if n.is_dir else ""), pw, curses.A_BOLD)
                self.put(2, px, f"{human(n.size)}  {date(n.mtime)}", pw)
                if n.is_dir:
                    sub = self.kids(n)
                    nimg = sum(1 for k in sub if k.is_image)
                    self.put(3, px, f"{len(sub)} entries, {nimg} images", pw)
                    for r, k in enumerate(sub[:rows - 5]):
                        self.put(5 + r, px, f"{human(k.size):>8} {disp(k.name)}"
                                 f"{'/' if k.is_dir else ''}", pw)
        self.scr.refresh()
        if image:
            key, t, row, col = image
            self.kitty.show(key, t["z"], t["w"], t["h"], row, col)
        else:
            self.kclear()

    def help(self):
        self.kclear()
        self.scr.erase()
        H, W = self.scr.getmaxyx()
        for r, line in enumerate(HELP.splitlines()[:H]):
            self.put(r, 0, line, W)
        self.scr.refresh()
        self.scr.getch()

    def fullscreen(self, imgs, i):
        if not self.images:
            self.msg = "image display needs a kitty-protocol terminal and Pillow"
            return
        self.kreset()
        while True:
            H, W = self.scr.getmaxyx()
            n = imgs[i]
            cw, ch = cell_size(sys.stdout.fileno())
            box = (int(W * cw), int((H - 1) * ch))
            t = self.thumbs.get(n, *box)
            self.scr.erase()
            dims = f"{t['orig'][0]}x{t['orig'][1]}" if "orig" in t else ""
            status = (f" {i + 1}/{len(imgs)}  {'*' if self.is_marked(n) else ' '} "
                      f"{disp(n.relpath())}  {dims}  {human(n.size)}  {date(n.mtime)}"
                      f"   [<-/-> prev/next  m mark  q back]")
            self.put(H - 1, 0, status.ljust(W), W, curses.A_REVERSE)
            if "err" in t:
                self.put(H // 2, 2, t["err"], W - 4)
            self.scr.refresh()
            if "err" in t:
                self.kclear()
            else:
                col = max(0, (W - round(t["w"] / cw)) // 2)
                row = max(0, (H - 1 - round(t["h"] / ch)) // 2)
                self.kitty.show(("fs", id(n), box), t["z"], t["w"], t["h"], row, col)
            for j in (i + 1, i - 1):
                if 0 <= j < len(imgs):
                    self.thumbs.prefetch(imgs[j], *box)
            k = self.scr.getch()
            if k in (curses.KEY_RIGHT, ord("l"), ord("n"), ord("j"), ord(" "), curses.KEY_DOWN):
                i = min(len(imgs) - 1, i + 1)
            elif k in (curses.KEY_LEFT, ord("h"), ord("p"), ord("k"), curses.KEY_UP,
                       curses.KEY_BACKSPACE, 127):
                i = max(0, i - 1)
            elif k == ord("g"):
                i = 0
            elif k == ord("G"):
                i = len(imgs) - 1
            elif k == ord("m"):
                self.toggle_mark(n)
                self.kitty.shown = None
            elif k == ord("S"):
                self.sudo()
            elif k == curses.KEY_RESIZE:
                self.kreset()
            elif k in (ord("q"), 27, 10, 13, curses.KEY_ENTER):
                break
        self.kreset()
        self.select(imgs[i])

    def sudo(self):
        self.kreset()
        curses.endwin()
        subprocess.run(["sudo", "-v"])
        self.thumbs.clear()
        self.scr.refresh()

    # ---- main loop
    def run(self):
        curses.curs_set(0)
        self.scr.keypad(True)
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        try:
            while True:
                self.draw()
                if not self.handle(self.scr.getch()):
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
                self.cwd = n
            elif n and n.is_image:
                imgs = [x for x in self.kids(self.cwd) if x.is_image]
                self.fullscreen(imgs, imgs.index(n))
        elif k in (curses.KEY_LEFT, ord("h"), curses.KEY_BACKSPACE, 127):
            if self.cwd.parent is not None:
                child, self.cwd = self.cwd, self.cwd.parent
                self.select(child)
        elif k == ord("v"):
            imgs = [x for x in self.kids(self.cwd) if x.is_image]
            if imgs:
                self.fullscreen(imgs, imgs.index(n) if n in imgs else 0)
            else:
                self.msg = "no images in this directory"
        elif k == ord("p"):
            if self.images:
                self.preview = not self.preview
                self.kclear()
            else:
                self.msg = "no image support (needs kitty-protocol terminal and Pillow)"
        elif k in (ord("s"), ord("n"), ord("M")):
            self.sort = {ord("s"): "size", ord("n"): "name", ord("M"): "mtime"}[k]
            if n:
                self.select(n)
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
            self.kreset()
        elif k == curses.KEY_RESIZE:
            self.kreset()
        elif k == ord("q"):
            if self.dirty and self.picks_file:
                self.msg = "unsaved marks: w to write them, Q to quit anyway"
            else:
                return False
        elif k == ord("Q"):
            return False
        return True


def browse(root, files_root=None, title="hddview", picks_file=None, save_hint=None,
           images=None):
    """Run the browser on a tree from load_index()/scan_dir()."""
    if images is None:
        images = kitty_capable()
    if images and Image is None:
        print("hddview: Pillow not installed (apt install python3-pil); no previews",
              file=sys.stderr)
        images = False
    os.environ.setdefault("ESCDELAY", "25")
    reader = Reader(str(files_root) if files_root else None)
    curses.wrapper(lambda scr: Browser(scr, root, reader, title, picks_file,
                                       save_hint, images).run())


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("index", nargs="?", help="ncdu JSON export (.zst ok)")
    ap.add_argument("--scan", metavar="DIR", help="scan DIR now instead of loading an index")
    ap.add_argument("--sudo", action="store_true", help="scan with sudo")
    ap.add_argument("--root", help="where the indexed files can be read now")
    ap.add_argument("--picks", help="file to load/save marked paths")
    ap.add_argument("--no-images", action="store_true")
    a = ap.parse_args()
    if a.scan:
        root, files = scan_dir(a.scan, a.sudo), a.root or a.scan
        title = a.scan
    elif a.index:
        root, files, title = load_index(a.index), a.root, os.path.basename(a.index)
    else:
        ap.error("give an INDEX or --scan DIR")
    browse(root, files, title, a.picks, None, False if a.no_images else None)


if __name__ == "__main__":
    main()
