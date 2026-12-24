"""bitrot view - show files in the terminal according to their type.

    bitrot view FILE...          full-screen viewer (a pager): text, source, markdown,
                                 images and PDF pages (kitty graphics), archives, ...
    cmd | bitrot view            page standard input (so it can be $PAGER)
    bitrot view FILE > out       print the rendered text instead
    bitrot view --rules          list the view rules, and which commands are installed

How a file is shown is decided by rules: yours ([[view.rules]] in
~/.config/bitrot/config.toml, see `bitrot config --example`) first, then the
built-in ones.  A rule matches MIME types or file names and names commands; the
first installed command of the first matching rule is run (and if it fails, the
next rule).  After the rules come mailcap `copiousoutput` entries, then plain
text for anything that looks like text, then a hex dump.

Images and PDF pages are drawn with the kitty graphics protocol (kitty,
ghostty, WezTerm; not inside tmux/screen) and need Pillow.

Keys:  j k  space b  d u  g G     scroll          / n N   search
       < >                         scroll sideways
       ] [                         next / previous file
       left right                  previous / next page (PDF) or file (images)
       o O                         open with a terminal / GUI program (mailcap)
       q Esc                       quit
"""

import argparse
import base64
import curses
import fcntl
import fnmatch
import io
import mimetypes
import os
import re
import select
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import zlib
from collections import OrderedDict

try:
    from PIL import Image, ImageOps
except ImportError:          # no image previews
    Image = None

from . import config as bconfig

# ---------------------------------------------------------------- rules

BAT_ARGS = ("--color=always --style=plain --paging=never --wrap=never "
            "--terminal-width={width} {path}")
TEXT_COMMANDS = [f"bat {BAT_ARGS}", f"batcat {BAT_ARGS}",
                 "pygmentize -f terminal256 -O style=monokai -g {path}"]

DEFAULT_RULES = [
    {"match": ["inode/directory"],
     "command": ["eza -la --color=always {path}", "ls -la --color=always {path}"]},
    {"match": ["*.org"], "command": [f"bat -l org {BAT_ARGS}", f"batcat -l org {BAT_ARGS}"],
     "builtin": "text"},
    {"match": ["text/markdown", "*.md", "*.markdown"],
     "command": ["glow -s dark -w {width} {path}", *TEXT_COMMANDS], "builtin": "text"},
    {"match": ["image/svg+xml", "*.svg"], "output": "image",
     "command": ["rsvg-convert -w {pxwidth} {path}",
                 "magick -background none -density 150 {path} png:-"]},
    {"match": ["image/*"], "builtin": "image"},
    {"match": ["application/pdf"], "builtin": "pdf"},
    {"match": ["text/html", "*.html", "*.htm"],
     "command": ["w3m -dump -cols {width} -T text/html {path}",
                 "lynx -dump -width={width} {path}",
                 "pandoc -f html -t plain --columns {width} {path}"]},
    {"match": ["application/json", "*.json"], "command": ["jq -C . {path}", *TEXT_COMMANDS]},
    {"match": ["application/zip", "application/java-archive", "*.zip", "*.jar", "*.whl"],
     "command": ["unzip -l {path}", "bsdtar -tvf {path}"]},
    {"match": ["application/x-tar", "application/x-compressed-tar", "application/x-*-compressed-tar",
               "*.tar", "*.tar.*", "*.tgz", "*.tbz2", "*.txz", "*.tzst"],
     "command": ["tar -tvf {path}", "bsdtar -tvf {path}"]},
    {"match": ["application/x-7z-compressed", "application/vnd.rar", "application/x-rar",
               "*.7z", "*.rar"], "command": ["7z l {path}", "bsdtar -tvf {path}"]},
    {"match": ["application/vnd.debian.binary-package", "*.deb"],
     "command": ["dpkg-deb -c {path}"]},
    {"match": ["application/x-rpm", "*.rpm"], "command": ["rpm -qlvp {path}"]},
    {"match": ["video/*"], "output": "image", "preview": True,
     "command": ["ffmpegthumbnailer -i {path} -o - -c png -s {pxwidth}"]},
    {"match": ["video/*", "audio/*"],
     "command": ["mediainfo {path}", "ffprobe -hide_banner {path} 2>&1"], "builtin": "info"},
    {"match": ["application/vnd.openxmlformats-officedocument.wordprocessingml.document",
               "application/vnd.oasis.opendocument.text", "application/epub+zip",
               "application/rtf", "*.docx", "*.odt", "*.epub", "*.rtf"],
     "command": ["pandoc -t plain --columns {width} {path}"]},
    {"match": ["application/x-sqlite3", "application/vnd.sqlite3", "*.sqlite", "*.db"],
     "command": ["sqlite3 -readonly {path} .schema"]},
    {"match": ["text/*"], "command": TEXT_COMMANDS, "builtin": "text"},
]

EXTRA_TYPES = {
    ".md": "text/markdown", ".markdown": "text/markdown", ".org": "text/x-org",
    ".toml": "application/toml", ".yaml": "application/yaml", ".yml": "application/yaml",
    ".rs": "text/x-rust", ".go": "text/x-go", ".jsonl": "application/jsonl",
    ".zst": "application/zstd", ".tzst": "application/x-zstd-compressed-tar",
    ".heic": "image/heic", ".webp": "image/webp", ".ts": "text/x-typescript",
}
ENCODINGS = {"gzip": "application/gzip", "bzip2": "application/x-bzip2",
             "xz": "application/x-xz", "br": "application/x-brotli",
             "compress": "application/x-compress"}
BINARY_MAJORS = ("image/", "audio/", "video/", "font/")


def prog_of(cmd):
    """The program a shell command runs (skipping VAR=value prefixes)."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        words = cmd.split()
    for w in words:
        if "=" in w and not w.startswith(("=", "/")) and w.split("=")[0].isidentifier():
            continue
        return os.path.expandvars(os.path.expanduser(w))
    return ""


_which = {}


def installed(cmd):
    p = prog_of(cmd)
    if p not in _which:
        _which[p] = bool(p) and shutil.which(p) is not None
    return _which[p]


def as_list(v):
    return [v] if isinstance(v, str) else list(v or [])


class Rule:
    def __init__(self, d, source):
        self.match = as_list(d["match"])
        self.commands = as_list(d.get("command"))
        self.builtin = d.get("builtin")
        self.output = d.get("output", "text")
        self.preview = d.get("preview", True)
        self.source = source

    def matches(self, mime, name):
        lname = name.lower()
        for pat in self.match:
            if "/" in pat:
                if mime and fnmatch.fnmatchcase(mime, pat):
                    return True
            elif fnmatch.fnmatchcase(lname, pat.lower()):
                return True
        return False

    def command(self):
        return next((c for c in self.commands if installed(c)), None)

    def describe(self):
        cmd = self.command()
        how = cmd or (f"builtin {self.builtin}" if self.builtin else
                      "(nothing installed: " + " | ".join(prog_of(c) for c in self.commands) + ")")
        if cmd and self.output == "image":
            how += "   [image]"
        return f"{', '.join(self.match):46} {how}"


def load_rules(cfg):
    return ([Rule(r, "config") for r in cfg["view"]["rules"]]
            + [Rule(r, "builtin") for r in DEFAULT_RULES])


# ---------------------------------------------------------------- file types

_file_cache = {}


def mimetype(path, types=None):
    """Best guess at path's MIME type: config, extension, then file(1)."""
    if os.path.isdir(path):
        return "inode/directory"
    name = os.path.basename(path).lower()
    for ext, mt in sorted({**EXTRA_TYPES, **(types or {})}.items(), key=lambda x: -len(x[0])):
        if name.endswith(ext.lower()):
            return mt
    mt, enc = mimetypes.guess_type(name, strict=False)
    if enc:
        return ("application/x-compressed-tar" if mt == "application/x-tar"
                else ENCODINGS.get(enc, "application/octet-stream"))
    if mt:
        return mt
    return file_mimetype(path)


def file_mimetype(path):
    if path not in _file_cache:
        mt = "application/octet-stream"
        if shutil.which("file"):
            r = subprocess.run(["file", "-b", "-L", "--mime-type", "--", path],
                               capture_output=True, text=True)
            mt = r.stdout.strip() or mt
        _file_cache[path] = mt
    return _file_cache[path]


def describe(path):
    if not shutil.which("file"):
        return ""
    return subprocess.run(["file", "-b", "-L", "--", path], capture_output=True,
                          text=True).stdout.strip()


def looks_text(data):
    if not data:
        return True
    if b"\0" in data[:8192]:
        return False
    try:
        data[:8192].decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        if e.start > 8192 - 4:               # cut in the middle of a character
            return True
    bad = sum(1 for b in data[:8192] if b < 9 or 13 < b < 32)
    return bad < len(data[:8192]) / 100


def read_bytes(path, limit=None):
    """Read a file, falling back to `sudo -n cat` (old drives belong to other users)."""
    try:
        with open(path, "rb") as f:
            return f.read(limit) if limit else f.read()
    except PermissionError:
        r = subprocess.run(["sudo", "-n", "cat", "--", path], capture_output=True)
        if r.returncode:
            raise PermissionError("permission denied (S authenticates sudo in the browser)")
        return r.stdout[:limit] if limit else r.stdout


# ---------------------------------------------------------------- ANSI text

BOLD, DIM, ITALIC, UNDERLINE, REVERSE = 1, 2, 4, 8, 16
PLAIN = (-1, -1, 0)

ESC_RE = re.compile(r"\x1b(?:\[([0-9;:?<=>]*)([ -/]*[@-~])|\][^\x07\x1b]*(?:\x07|\x1b\\)?"
                    r"|[PX^_][^\x1b]*(?:\x1b\\)?|[@-Z\\-_]|.?)")
CTRL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def rgb256(r, g, b):
    if abs(r - g) < 10 and abs(g - b) < 10:
        if r < 8:
            return 16
        if r > 238:
            return 231
        return 232 + round((r - 8) / 247 * 24)
    q = [0 if v < 48 else 1 if v < 115 else (v - 35) // 40 for v in (r, g, b)]
    return 16 + 36 * q[0] + 6 * q[1] + q[2]


def sgr(style, params):
    fg, bg, fl = style
    ps = [int(p) if p.isdigit() else 0 for p in params.replace(":", ";").split(";")] or [0]
    i = 0
    while i < len(ps):
        p = ps[i]
        if p == 0:
            fg, bg, fl = -1, -1, 0
        elif p == 1:
            fl |= BOLD
        elif p == 2:
            fl |= DIM
        elif p == 3:
            fl |= ITALIC
        elif p == 4:
            fl |= UNDERLINE
        elif p == 7:
            fl |= REVERSE
        elif p == 22:
            fl &= ~(BOLD | DIM)
        elif p == 23:
            fl &= ~ITALIC
        elif p == 24:
            fl &= ~UNDERLINE
        elif p == 27:
            fl &= ~REVERSE
        elif 30 <= p <= 37:
            fg = p - 30
        elif 90 <= p <= 97:
            fg = p - 90 + 8
        elif 40 <= p <= 47:
            bg = p - 40
        elif 100 <= p <= 107:
            bg = p - 100 + 8
        elif p == 39:
            fg = -1
        elif p == 49:
            bg = -1
        elif p in (38, 48) and i + 1 < len(ps):
            if ps[i + 1] == 5 and i + 2 < len(ps):
                c, i = ps[i + 2] & 255, i + 2
            elif ps[i + 1] == 2 and i + 4 < len(ps):
                c, i = rgb256(*(min(255, v) for v in ps[i + 2:i + 5])), i + 4
            else:
                c = -1
            if p == 38:
                fg = c
            else:
                bg = c
        i += 1
    return fg, bg, fl


def _text(line, chunk, style, tab):
    """Append chunk (which may hold \\t \\r \\b) to line, a list of [text, style]."""
    if not CTRL_RE.search(chunk) and "\t" not in chunk:
        if line and line[-1][1] == style:
            line[-1][0] += chunk
        else:
            line.append([chunk, style])
        return
    col = sum(len(t) for t, _ in line)
    for c in chunk:
        if c == "\t":
            n = tab - col % tab
            c, col = " " * n, col + n - 1
        elif c == "\r":
            line.clear()
            col = 0
            continue
        elif c == "\b":
            if line and line[-1][0]:
                prev = line[-1][0][-1]
                line[-1][0] = line[-1][0][:-1]
                if not line[-1][0]:
                    line.pop()
                col -= 1
                line.append(["", ("bs", prev)])      # marker for the next char
            continue
        elif ord(c) < 32 or c == "\x7f":
            continue
        st = style
        if line and isinstance(line[-1][1][0], str):  # overstrike: _\bx underlines, x\bx bolds
            prev = line.pop()[1][1]
            fg, bg, fl = style
            st = (fg, bg, fl | (UNDERLINE if prev == "_" and c != "_" else BOLD))
        if line and line[-1][1] == st:
            line[-1][0] += c
        else:
            line.append([c, st])
        col += len(c)


def parse_ansi(text, tab=8, max_lines=200000):
    """Lines of [text, (fg, bg, flags)] segments from text with ANSI escapes,
    tabs, carriage returns and backspace overstrikes."""
    out = []
    style = PLAIN
    for raw in text.split("\n"):
        if len(out) >= max_lines:
            break
        line = []
        pos = 0
        if "\x1b" in raw:
            for m in ESC_RE.finditer(raw):
                if m.start() > pos:
                    _text(line, raw[pos:m.start()], style, tab)
                if m.group(2) == "m":
                    style = sgr(style, m.group(1) or "0")
                pos = m.end()
        if pos < len(raw):
            _text(line, raw[pos:], style, tab)
        out.append([seg for seg in line if seg[0] and not isinstance(seg[1][0], str)])
    while out and not out[-1]:
        out.pop()
    return out


def plain(line):
    return "".join(t for t, _ in line)


# ---------------------------------------------------------------- rendering

class Rendered:
    """What a view shows: text lines or an image (plus a one-line description)."""

    def __init__(self, kind, lines=None, image=None, info="", raw=None, pages=0, page=1,
                 how=""):
        self.kind, self.lines, self.image = kind, lines or [], image
        self.info, self.raw, self.pages, self.page, self.how = info, raw, pages, page, how


def error(msg, info=""):
    return Rendered("text", parse_ansi(f"\x1b[31m{msg}\x1b[0m"), info=info, raw=msg + "\n")


def subst(cmd, path, box, page):
    cols, rows, pxw, pxh = box
    vals = {"path": shlex.quote(path), "name": shlex.quote(os.path.basename(path)),
            "width": str(cols), "height": str(rows), "pxwidth": str(pxw),
            "pxheight": str(pxh), "page": str(page)}
    return re.sub(r"\{(path|name|width|height|pxwidth|pxheight|page)\}",
                  lambda m: vals[m.group(1)], cmd)


def run_capped(cmd, cap, timeout, env=None, stdin=None):
    """(returncode or None if killed, stdout up to cap bytes, stderr)."""
    p = subprocess.Popen(["sh", "-c", cmd], stdin=stdin or subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                         start_new_session=True)
    out, err = bytearray(), bytearray()
    deadline = time.monotonic() + timeout
    fds = {p.stdout.fileno(): out, p.stderr.fileno(): err}
    killed = False
    while fds:
        left = deadline - time.monotonic()
        if left <= 0 or len(out) >= cap:
            killed = True
            break
        r, _, _ = select.select(list(fds), [], [], left)
        for fd in r:
            b = os.read(fd, 65536)
            if b:
                fds[fd] += b
            else:
                del fds[fd]
    if killed:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass
    rc = p.wait()
    p.stdout.close()
    p.stderr.close()
    return (None if killed and len(out) < cap else rc), bytes(out[:cap]), bytes(err)


def hexdump(data):
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        hx = " ".join(f"{b:02x}" for b in chunk[:8]) + "  " + " ".join(f"{b:02x}" for b in chunk[8:])
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{off:08x}  {hx:<49} |{asc}|")
    return "\n".join(lines)


def thumb(data, maxw, maxh):
    """Image bytes -> {z, w, h, orig} for kitty (zlib RGB scaled to fit)."""
    im = Image.open(io.BytesIO(data))
    orig = im.size
    im.draft("RGB", (maxw, maxh))           # fast JPEG downscale on decode
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((max(1, maxw), max(1, maxh)))
    return {"z": zlib.compress(im.tobytes(), 1), "w": im.width, "h": im.height,
            "orig": orig, "format": im.format or Image.open(io.BytesIO(data)).format}


class Renderer:
    """Renders files per the rules, with a cache and an optional background worker."""

    def __init__(self, cfg=None, graphics=False):
        self.cfg = cfg or bconfig.load()
        self.rules = load_rules(self.cfg)
        self.types = self.cfg["view"]["types"]
        self.timeout = self.cfg["view"]["timeout"]
        self.graphics = graphics and Image is not None
        self.cache = OrderedDict()
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.want = None
        self.worker = None
        self.mailcap = None

    # ---- cache
    def key(self, path, box, page, preview):
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        return (path, sig, box, page, preview)

    def cached(self, key):
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
        return None

    def store(self, key, val):
        with self.lock:
            self.cache[key] = val
            while len(self.cache) > 48:
                self.cache.popitem(last=False)

    def clear(self):
        with self.lock:
            self.cache.clear()

    def render(self, path, box, page=1, preview=False):
        key = self.key(path, box, page, preview)
        r = self.cached(key)
        if r is None:
            try:
                r = self._render(path, box, page, preview)
            except Exception as e:           # never let a viewer kill the browser
                r = error(f"{type(e).__name__}: {e}")
            self.store(key, r)
        return r

    def request(self, path, box, page=1, preview=True):
        """The cached rendering, or None after asking the worker to make it."""
        key = self.key(path, box, page, preview)
        r = self.cached(key)
        if r is not None:
            return r
        with self.cond:
            self.want = (key, path, box, page, preview)
            if self.worker is None:
                self.worker = threading.Thread(target=self._work, daemon=True)
                self.worker.start()
            self.cond.notify()
        return None

    def prefetch(self, path, box, page=1, preview=False):
        threading.Thread(target=self.render, args=(path, box, page, preview),
                         daemon=True).start()

    def _work(self):
        while True:
            with self.cond:
                while self.want is None:
                    self.cond.wait()
                key, path, box, page, preview = self.want
                self.want = None
            self.render(path, box, page, preview)

    # ---- the rules
    def mime(self, path):
        return mimetype(path, self.types)

    def plan(self, path, mime=None, head=None, preview=False):
        """[(rule, command or None)] to try, in order."""
        mime = mime or self.mime(path)
        name = os.path.basename(path)
        out = []
        for r in self.rules:
            if (preview and not r.preview) or (r.output == "image" and not self.graphics):
                continue
            if r.matches(mime, name):
                out += [(r, c) for c in r.commands if installed(c)]
                if r.builtin:
                    out.append((r, None))
        return mime, out

    def _render(self, path, box, page, preview):
        cap = (256 << 10) if preview else (32 << 20)
        if not os.path.exists(path) and not os.path.islink(path):
            return error("no such file (not mounted?)")
        mime, plan = self.plan(path, preview=preview)
        tried = []
        for rule, cmd in plan:
            r = self._apply(rule, cmd, path, mime, box, page, cap, preview)
            if r is not None:
                r.info = r.info or mime
                return r
            tried.append(cmd or rule.builtin)
        try:
            head = read_bytes(path, 65536) if os.path.isfile(path) else b""
        except OSError as e:
            return error(str(e), mime)
        r = self.mailcap_view(path, mime, box, cap)
        if r is not None:
            return r
        if mime != "text/plain" and not mime.startswith(BINARY_MAJORS) and looks_text(head):
            _, plan = self.plan(path, "text/plain", preview=preview)
            for rule, cmd in plan:
                r = self._apply(rule, cmd, path, mime, box, page, cap, preview)
                if r is not None:
                    r.info = r.info or mime
                    return r
        return self.builtin_hex(path, mime, head=head)

    def _apply(self, rule, cmd, path, mime, box, page, cap, preview):
        if cmd:
            env = {**os.environ, "COLUMNS": str(box[0]), "LINES": str(box[1])}
            rc, out, err = run_capped(subst(cmd, path, box, page), cap, self.timeout, env)
            if (rc == 0 or rc is None) and out.strip():
                if rule.output == "image":
                    try:
                        return Rendered("image", image=thumb(out, box[2], box[3]),
                                        info=mime, how=prog_of(cmd))
                    except Exception:
                        return None
                text = out.decode("utf-8", "replace")
                if rc is None:
                    text += "\n\x1b[2m[... cut]\x1b[0m"
                return Rendered("text", parse_ansi(text), info=mime, raw=text,
                                how=prog_of(cmd))
            return None
        return getattr(self, "builtin_" + rule.builtin)(path, mime, box, page, cap, preview)

    def mailcap_view(self, path, mime, box, cap):
        from . import opener
        if self.mailcap is None:
            self.mailcap = opener.load_mailcaps()
        for e in opener.matching(self.mailcap, mime):
            if "copiousoutput" in e.flags and opener.passes(e, path, mime):
                cmd, stdin = opener.command(e, path, mime)
                with open(path, "rb") if stdin else open(os.devnull, "rb") as f:
                    rc, out, _ = run_capped(cmd, cap, self.timeout, stdin=f)
                if out.strip():
                    text = out.decode("utf-8", "replace")
                    return Rendered("text", parse_ansi(text), info=mime, raw=text,
                                    how="mailcap: " + prog_of(cmd))
        return None

    # ---- built-in viewers
    def builtin_text(self, path, mime, box, page, cap, preview):
        data = read_bytes(path, cap)
        text = data.decode("utf-8", "replace")
        return Rendered("text", parse_ansi(text), info=mime, raw=text, how="text")

    def builtin_hex(self, path, mime, *_, head=None):
        if head is None:
            head = read_bytes(path, 65536)
        desc = describe(path)
        body = hexdump(head[:4096])
        text = f"\x1b[1m{desc}\x1b[0m\n\n{body}" if desc else body
        return Rendered("text", parse_ansi(text), info=mime, raw=text, how="hex")

    def builtin_info(self, path, mime, *_):
        desc = describe(path) or mime
        return Rendered("text", parse_ansi(desc), info=mime, raw=desc + "\n", how="file")

    def builtin_image(self, path, mime, box, page, cap, preview):
        cols, rows, pxw, pxh = box
        if self.graphics:
            try:
                t = thumb(read_bytes(path), pxw, pxh)
            except Exception as e:
                return error(f"{type(e).__name__}: {e}", mime)
            return Rendered("image", image=t, how="image",
                            info=f"{t['format'] or mime} {t['orig'][0]}x{t['orig'][1]}")
        for cmd in (f"chafa -f symbols -s {cols}x{rows} {{path}}",
                    f"timg -pq -g{cols}x{rows} {{path}}"):
            if installed(cmd):
                rc, out, _ = run_capped(subst(cmd, path, box, page), cap, self.timeout)
                if rc == 0 and out.strip():
                    text = out.decode("utf-8", "replace")
                    return Rendered("text", parse_ansi(text), info=mime, raw=text,
                                    how=prog_of(cmd))
        info = describe(path) or mime
        if Image is not None:
            try:
                im = Image.open(path)
                info = f"{im.format} {im.size[0]}x{im.size[1]} {im.mode}"
            except Exception:
                pass
        return Rendered("text", parse_ansi(info + "\n\n(images need a kitty-protocol "
                                           "terminal and Pillow, or chafa/timg)"),
                        info=mime, raw=info + "\n", how="image info")

    def builtin_pdf(self, path, mime, box, page, cap, preview):
        cols, rows, pxw, pxh = box
        pages = 0
        if shutil.which("pdfinfo"):
            r = subprocess.run(["pdfinfo", "--", path], capture_output=True, text=True,
                               errors="replace")
            m = re.search(r"^Pages:\s+(\d+)", r.stdout, re.M)
            pages = int(m.group(1)) if m else 0
        page = max(1, min(page, pages or page))
        if self.graphics and shutil.which("pdftoppm"):
            r = subprocess.run(["pdftoppm", "-png", "-f", str(page), "-l", str(page),
                                "-scale-to", str(max(pxw, pxh)), "--", path],
                               capture_output=True, timeout=self.timeout)
            if r.returncode == 0 and r.stdout:
                t = thumb(r.stdout, pxw, pxh)
                return Rendered("image", image=t, pages=pages, page=page, how="pdftoppm",
                                info=f"PDF page {page}/{pages or '?'}")
        if shutil.which("pdftotext"):
            args = ["pdftotext", "-layout"]
            if preview:
                args += ["-f", str(page), "-l", str(page)]
            r = subprocess.run(args + ["--", path, "-"], capture_output=True,
                               timeout=self.timeout)
            if r.returncode == 0:
                rule = "\n\x1b[2m" + "─" * 20 + "\x1b[0m\n"
                text = r.stdout.decode("utf-8", "replace").rstrip("\f").replace("\f", rule)
                return Rendered("text", parse_ansi(text), raw=text,
                                info=f"PDF, {pages or '?'} pages", how="pdftotext")
        return None


# ---------------------------------------------------------------- kitty graphics

def kitty_capable():
    if os.environ.get("TMUX") or os.environ.get("TERM", "").startswith("screen"):
        return False
    term = os.environ.get("TERM", "")
    return ("kitty" in term or "ghostty" in term or "KITTY_WINDOW_ID" in os.environ
            or os.environ.get("TERM_PROGRAM") in ("WezTerm", "ghostty"))


def cell_size(fd=None):
    fd = sys.stdout.fileno() if fd is None else fd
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

    def reset(self):
        self.clear()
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


# ---------------------------------------------------------------- curses drawing

class Painter:
    """Maps (fg, bg, flags) styles to curses attributes, allocating color pairs."""

    def __init__(self):
        self.pairs = {}
        self.ok = False
        try:
            curses.start_color()
            curses.use_default_colors()
            self.ok = curses.has_colors()
        except curses.error:
            pass
        self.ncolors = curses.COLORS if self.ok else 0
        self.npairs = curses.COLOR_PAIRS if self.ok else 0

    def color(self, c):
        if c < 0 or c < self.ncolors:
            return c
        if c < 16:
            return c % 8
        if c >= 232:
            return 7 if c > 243 else 0
        c -= 16
        r, g, b = c // 36, (c // 6) % 6, c % 6
        return (1 if r > 2 else 0) | (2 if g > 2 else 0) | (4 if b > 2 else 0)

    def attr(self, style):
        fg, bg, fl = style
        a = 0
        if fl:
            a |= ((curses.A_BOLD if fl & BOLD else 0) | (curses.A_DIM if fl & DIM else 0)
                  | (curses.A_UNDERLINE if fl & UNDERLINE else 0)
                  | (curses.A_REVERSE if fl & REVERSE else 0)
                  | (getattr(curses, "A_ITALIC", 0) if fl & ITALIC else 0))
        if self.ok and (fg >= 0 or bg >= 0):
            key = (self.color(fg), self.color(bg))
            n = self.pairs.get(key)
            if n is None:
                n = len(self.pairs) + 1
                if n >= self.npairs:
                    return a
                try:
                    curses.init_pair(n, *key)
                except (curses.error, ValueError, OverflowError):
                    n = 0
                self.pairs[key] = n
            if n:
                a |= curses.color_pair(n)
        return a

    def line(self, scr, y, x, segs, width, left=0):
        """Draw one parsed line clipped to width, skipping `left` columns."""
        col = 0
        for text, style in segs:
            if col + len(text) <= left:
                col += len(text)
                continue
            if col < left:
                text, col = text[left - col:], left
            room = width - (col - left)
            if room <= 0:
                break
            try:
                scr.addnstr(y, x + col - left, text, room, self.attr(style))
            except curses.error:
                pass
            col += len(text)


def disp(s):
    """Make a (possibly undecodable) file name safe for curses."""
    s = s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return "".join(c if c.isprintable() else "?" for c in s)


def human(n):
    n = float(n)
    for unit in "BKMGTP":
        if abs(n) < 1024 or unit == "P":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


# ---------------------------------------------------------------- the pager

PAGER_HELP = """\
 bitrot view keys

   j k  Down Up  Enter     scroll a line          space f PgDn / b PgUp   a page
   d u                     half a page            g Home / G End          top / bottom
   < >                     scroll sideways        / n N                   search, next, previous
   ] [                     next / previous file
   Right Left  l h         next / previous page (PDF) or file (images)
   o O                     open with a terminal / GUI program (mailcap)
   m                       mark / unmark (in `bitrot hdd browse`)
   q Esc                   back
"""


class Pager:
    """Full-screen view of one of several files.

    items    list of paths (or None for `text`, the given Rendered)
    names    display names (default: the paths)
    marker   optional (is_marked(i), toggle(i)) for the browser's marks
    opener   optional callable(path, prefer) used for o / O
    """

    def __init__(self, scr, renderer, items, i=0, names=None, kitty=None, painter=None,
                 marker=None, opener=None, given=None, quit_if_one_screen=False):
        self.scr, self.r, self.items, self.i = scr, renderer, items, i
        self.names = names or [p or "-" for p in items]
        self.kitty = kitty
        self.painter = painter or Painter()
        self.marker, self.opener, self.given = marker, opener, given
        self.page = {}
        self.top = 0
        self.left = 0
        self.search = None
        self.msg = ""
        self.quit_one = quit_if_one_screen

    def box(self):
        H, W = self.scr.getmaxyx()
        cw, ch = cell_size()
        return (W, max(1, H - 1), int(W * cw), int(max(1, H - 1) * ch))

    def rendered(self):
        if self.given is not None:
            return self.given
        path = self.items[self.i]
        page = self.page.get(self.i, 1)
        r = self.r.cached(self.r.key(path, self.box(), page, False))
        if r is None:
            self.status(f" rendering {disp(self.names[self.i])} ...")
            r = self.r.render(path, self.box(), page)
        return r

    def status(self, text):
        H, W = self.scr.getmaxyx()
        self.put(H - 1, 0, text.ljust(W), W, curses.A_REVERSE)
        self.scr.refresh()

    def put(self, y, x, s, n, attr=0):
        try:
            self.scr.addnstr(y, x, s, n, attr)
        except curses.error:
            pass

    def kclear(self):
        if self.kitty:
            self.kitty.reset()

    def draw(self, r):
        H, W = self.scr.getmaxyx()
        rows = max(1, H - 1)
        self.scr.erase()
        n = len(r.lines)
        self.top = max(0, min(self.top, n - rows))
        image = None
        if r.kind == "image":
            if self.kitty:
                cw, ch = cell_size()
                t = r.image
                col = max(0, (W - round(t["w"] / cw)) // 2)
                row = max(0, (rows - round(t["h"] / ch)) // 2)
                image = (t, row, col)
            else:
                self.put(rows // 2, 2, "(no image display here)", W - 4)
        else:
            for y in range(rows):
                if self.top + y >= n:
                    break
                line = r.lines[self.top + y]
                self.painter.line(self.scr, y, 0, line, W, self.left)
                if self.search and self.search.search(plain(line)):
                    self.put(y, W - 1, "<", 1, curses.A_REVERSE)
        name = disp(self.names[self.i])
        mark = ""
        if self.marker:
            mark = "* " if self.marker[0](self.i) else "  "
        where = ""
        if r.pages:
            where = f"page {r.page}/{r.pages}  "
        if r.kind == "text" and n > rows:
            where += f"{min(100, 100 * (self.top + rows) // n)}%  "
        count = f"{self.i + 1}/{len(self.items)} " if len(self.items) > 1 else ""
        info = f"{r.info}  " if r.info else ""
        status = self.msg or f" {count}{mark}{name}  {info}{where}[{r.how}]  ? help"
        self.msg = ""
        self.put(H - 1, 0, status.ljust(W), W, curses.A_REVERSE)
        self.scr.refresh()
        if image:
            t, row, col = image
            self.kitty.show((id(r), row, col), t["z"], t["w"], t["h"], row, col)
        elif self.kitty:
            self.kitty.clear()

    def prefetch(self):
        if not self.items or self.given is not None:
            return
        for j in (self.i + 1, self.i - 1):
            if 0 <= j < len(self.items) and self.items[j]:
                self.r.prefetch(self.items[j], self.box())

    def goto(self, j):
        if 0 <= j < len(self.items) and j != self.i:
            self.i, self.top, self.left = j, 0, 0
            self.kclear()

    def find(self, r, start, step):
        n = len(r.lines)
        for k in range(1, n + 1):
            j = (start + k * step) % n
            if self.search.search(plain(r.lines[j])):
                return j
        return None

    def prompt(self, label):
        H, W = self.scr.getmaxyx()
        self.kclear()
        self.put(H - 1, 0, label.ljust(W), W, curses.A_REVERSE)
        curses.echo()
        curses.curs_set(1)
        try:
            s = self.scr.getstr(H - 1, len(label), max(1, W - len(label) - 1))
        except curses.error:
            s = b""
        finally:
            curses.noecho()
            curses.curs_set(0)
        return s.decode("utf-8", "replace")

    def run(self):
        curses.curs_set(0)
        self.scr.keypad(True)
        try:
            while True:
                r = self.rendered()
                H, W = self.scr.getmaxyx()
                if self.quit_one and r.kind == "text" and len(r.lines) <= H - 1 \
                        and max((len(plain(x)) for x in r.lines), default=0) <= W:
                    return "fits"
                self.quit_one = False
                self.draw(r)
                self.prefetch()
                if not self.handle(self.scr.getch(), r):
                    return None
        finally:
            self.kclear()

    def handle(self, k, r):
        H, W = self.scr.getmaxyx()
        rows = max(1, H - 1)
        flip = r.kind == "image" and not r.pages      # images: arrows move between files
        paged = bool(r.pages) and r.kind == "image"
        if k in (ord("q"), 27):
            return False
        if k in (10, 13, curses.KEY_ENTER) and r.kind == "image":
            return False
        if k == ord("]"):
            self.goto(self.i + 1)
        elif k == ord("["):
            self.goto(self.i - 1)
        elif paged and k in (curses.KEY_RIGHT, ord("l"), ord(" "), curses.KEY_NPAGE,
                             ord("j"), curses.KEY_DOWN):
            if r.page < r.pages:
                self.page[self.i] = r.page + 1
        elif paged and k in (curses.KEY_LEFT, ord("h"), ord("b"), curses.KEY_PPAGE,
                             ord("k"), curses.KEY_UP, curses.KEY_BACKSPACE, 127):
            if r.page > 1:
                self.page[self.i] = r.page - 1
        elif paged and k in (ord("g"), curses.KEY_HOME):
            self.page[self.i] = 1
        elif paged and k in (ord("G"), curses.KEY_END):
            self.page[self.i] = r.pages
        elif flip and k in (curses.KEY_RIGHT, ord("l"), ord("n"), ord("j"), ord(" "),
                            curses.KEY_DOWN):
            self.goto(self.i + 1)
        elif flip and k in (curses.KEY_LEFT, ord("h"), ord("p"), ord("k"), curses.KEY_UP,
                            curses.KEY_BACKSPACE, 127):
            self.goto(self.i - 1)
        elif flip and k == ord("g"):
            self.goto(0)
        elif flip and k == ord("G"):
            self.goto(len(self.items) - 1)
        elif k in (curses.KEY_DOWN, ord("j"), 10, 13, curses.KEY_ENTER):
            self.top += 1
        elif k in (curses.KEY_UP, ord("k")):
            self.top = max(0, self.top - 1)
        elif k in (ord(" "), ord("f"), curses.KEY_NPAGE):
            self.top += rows
        elif k in (ord("b"), curses.KEY_PPAGE):
            self.top = max(0, self.top - rows)
        elif k == ord("d"):
            self.top += rows // 2
        elif k == ord("u"):
            self.top = max(0, self.top - rows // 2)
        elif k in (ord("g"), curses.KEY_HOME):
            self.top = 0
        elif k in (ord("G"), curses.KEY_END):
            self.top = max(0, len(r.lines) - rows)
        elif k in (ord(">"), curses.KEY_RIGHT):
            self.left += 8
        elif k in (ord("<"), curses.KEY_LEFT):
            self.left = max(0, self.left - 8)
        elif k == ord("/"):
            s = self.prompt("/")
            if s:
                try:
                    self.search = re.compile(s, 0 if any(c.isupper() for c in s) else re.I)
                except re.error as e:
                    self.msg = f" bad regex: {e}"
                    return True
                j = self.find(r, self.top - 1, 1) if r.lines else None
                if j is None:
                    self.msg = f" not found: {s}"
                else:
                    self.top = j
        elif k in (ord("n"), ord("N")) and self.search and r.lines:
            j = self.find(r, self.top, 1 if k == ord("n") else -1)
            if j is not None:
                self.top = j
        elif k in (ord("o"), ord("O")) and self.opener and self.items[self.i]:
            self.kclear()
            self.msg = self.opener(self.items[self.i], "gui" if k == ord("O") else "terminal") or ""
        elif k == ord("m") and self.marker:
            self.marker[1](self.i)
            self.kclear()
        elif k == ord("?"):
            self.kclear()
            self.scr.erase()
            for y, line in enumerate(PAGER_HELP.splitlines()[:H]):
                self.put(y, 0, line, W)
            self.scr.refresh()
            self.scr.getch()
        elif k == curses.KEY_RESIZE:
            self.kclear()
        return True


# ---------------------------------------------------------------- bitrot view

def tty_stdin():
    """Point fd 0 at the terminal (stdin was a pipe we've read)."""
    fd = os.open("/dev/tty", os.O_RDONLY)
    os.dup2(fd, 0)
    os.close(fd)


def standalone_opener(scr):
    from . import opener

    def run(path, prefer):
        return opener.open_path(path, prefer, suspend=suspend(scr))
    return run


class suspend:
    """Context manager: give the terminal to a program, then take it back."""

    def __init__(self, scr, kitty=None):
        self.scr, self.kitty = scr, kitty

    def __enter__(self):
        if self.kitty:
            self.kitty.reset()
        curses.def_prog_mode()
        curses.endwin()

    def __exit__(self, *exc):
        curses.reset_prog_mode()
        self.scr.refresh()
        return False


def parser():
    ap = argparse.ArgumentParser(prog="bitrot view", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="files (default: standard input, or .)")
    ap.add_argument("-t", "--type", help="treat the input as this MIME type")
    ap.add_argument("-p", "--page", type=int, default=1, help="start at this PDF page")
    ap.add_argument("-F", "--quit-if-one-screen", action="store_true",
                    help="just print text that fits on one screen (like less -F)")
    ap.add_argument("--no-images", action="store_true")
    ap.add_argument("--rules", action="store_true", help="list the view rules and exit")
    ap.add_argument("--plan", metavar="FILE", help="show how FILE would be viewed and exit")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        cfg = bconfig.load()
    except bconfig.ConfigError as e:
        print(f"bitrot view: {e}", file=sys.stderr)
        return 1
    to_tty = sys.stdout.isatty()
    graphics = to_tty and not a.no_images and kitty_capable()
    r = Renderer(cfg, graphics)
    if a.rules:
        print("# first match wins; [config] = yours, then built-in; "
              "then mailcap copiousoutput, text, hex")
        for rule in r.rules:
            print(f"[{rule.source[:6]:6}] {rule.describe()}")
        return 0
    if a.plan:
        mime, plan = r.plan(a.plan, a.type)
        print(f"{a.plan}: {mime}")
        for rule, cmd in plan:
            print(f"  {cmd or 'builtin ' + rule.builtin}")
        return 0

    given = None
    tmp = None
    paths = a.paths
    if not paths and not sys.stdin.isatty():
        data = sys.stdin.buffer.read()
        if a.type or not looks_text(data):
            tmp = tempfile.NamedTemporaryFile(prefix="bitrot-view-", delete=False)
            tmp.write(data)
            tmp.close()
            paths = [tmp.name]
            if a.type:
                r.types = {**r.types, os.path.basename(tmp.name): a.type}
        else:
            text = data.decode("utf-8", "replace")
            if not to_tty:
                sys.stdout.write(text)
                return 0
            given = Rendered("text", parse_ansi(text), raw=text, how="stdin")
        if to_tty:
            tty_stdin()
    elif not paths:
        paths = ["."]
    if a.type and paths and not tmp:
        r.types = {**r.types, **{os.path.basename(p): a.type for p in paths}}
    try:
        if not to_tty:
            for p in paths:
                cols = shutil.get_terminal_size().columns
                out = r.render(p, (cols, 50, cols * 10, 1000), a.page)
                sys.stdout.write(out.raw if out.raw is not None else out.info + "\n")
            return 0
        os.environ.setdefault("ESCDELAY", "25")
        result = []

        def ui(scr):
            kitty = Kitty(sys.stdout.fileno()) if graphics else None
            pg = Pager(scr, r, [None] if given else paths, 0,
                       names=["(stdin)"] if given else None, kitty=kitty, given=given,
                       opener=standalone_opener(scr), quit_if_one_screen=a.quit_if_one_screen)
            if a.page > 1:
                pg.page[0] = a.page
            result.append(pg.run())
            if result[-1] == "fits":
                result.append(pg.rendered())
        curses.wrapper(ui)
        if result and result[0] == "fits":
            rr = result[1]
            sys.stdout.write(rr.raw if rr.raw is not None else "")
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        if tmp:
            os.unlink(tmp.name)
