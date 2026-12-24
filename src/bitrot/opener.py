"""bitrot open - open files with the program mailcap names for their type.

    bitrot open FILE...       prefer a terminal program (needsterminal), else a GUI one
    bitrot open -g FILE...    prefer a GUI program (started in the background)
    bitrot open -n FILE       just show what would run, and the alternatives

mailcap (RFC 1524) is the standard map from MIME type to program: ~/.mailcap,
then /etc/mailcap (or the files in $MAILCAPS).  Entries flagged
`needsterminal` run in this terminal (bitrot gives it up meanwhile),
`copiousoutput` ones are shown with `bitrot view`, and the rest are GUI
programs, started in the background and only when $DISPLAY or
$WAYLAND_DISPLAY is set.  An entry's `test=` command must succeed for it to
be used (`test=test -n "$DISPLAY"` is the usual one for GUI programs).

For example, in ~/.mailcap:

    text/*; emacs -nw %s; needsterminal
    image/*; handlr open %s
    application/pdf; zathura %s; test=test -n "$DISPLAY"
    application/pdf; pdftotext -layout %s -; copiousoutput

When mailcap has nothing usable, text files go to the first installed of
open.terminal ($VISUAL, $EDITOR, vi) and anything else to open.gui
(handlr open, xdg-open); see `bitrot config --example`.
"""

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys

from . import config as bconfig

DEFAULT_MAILCAPS = ["~/.mailcap", "/etc/mailcap", "/usr/etc/mailcap", "/usr/local/etc/mailcap"]


class Entry:
    def __init__(self, mtype, cmd, flags, fields, source):
        self.type, self.cmd, self.flags, self.fields, self.source = (
            mtype, cmd, flags, fields, source)

    @property
    def kind(self):
        if "needsterminal" in self.flags:
            return "terminal"
        if "copiousoutput" in self.flags:
            return "page"
        return "gui"

    def __repr__(self):
        return f"Entry({self.type!r}, {self.cmd!r}, {self.kind})"


def split_fields(line):
    """Split a mailcap line on unescaped ;"""
    out, cur, i = [], [], 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i:i + 2] if line[i + 1] != ";" else ";")
            i += 2
            continue
        if c == ";":
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur).strip())
    return out


def parse_mailcap(text, source="mailcap"):
    entries = []
    logical = ""
    for raw in text.splitlines():
        if logical:
            raw = logical + raw.lstrip()
            logical = ""
        if raw.endswith("\\") and not raw.endswith("\\\\"):
            logical = raw[:-1]
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = split_fields(line)
        if len(fields) < 2:
            continue
        mtype = fields[0].lower()
        if "/" not in mtype:
            mtype += "/*"
        flags, kv = set(), {}
        for f in fields[2:]:
            if "=" in f:
                k, v = f.split("=", 1)
                kv[k.strip().lower()] = v.strip()
            elif f:
                flags.add(f.lower())
        entries.append(Entry(mtype, fields[1], flags, kv, source))
    return entries


def mailcap_files():
    env = os.environ.get("MAILCAPS")
    names = env.split(":") if env else DEFAULT_MAILCAPS
    return [os.path.expanduser(n) for n in names if n]


def load_mailcaps(files=None):
    out = []
    for f in files or mailcap_files():
        try:
            with open(f, errors="replace") as fh:
                out += parse_mailcap(fh.read(), f)
        except OSError:
            pass
    return out


def type_matches(pattern, mime):
    if pattern == mime:
        return True
    major, _, minor = pattern.partition("/")
    return minor == "*" and mime.split("/")[0] == major


def matching(entries, mime):
    mime = (mime or "").lower()
    return [e for e in entries if type_matches(e.type, mime)]


SAFE = re.compile(r"[\w./+,:@%=-]+")


def _quote(path, before):
    """path for a %s whose preceding character is `before` (a quote, or not)."""
    if SAFE.fullmatch(path):
        return path
    if before == "'":
        return path.replace("'", "'\\''")
    if before == '"':
        return re.sub(r'([\\"$`])', r"\\\1", path)
    return shlex.quote(path)


def expand(cmd, path, mime):
    """(command with %s %t %% filled in, whether the file goes to stdin)."""
    out, i, used = [], 0, False
    while i < len(cmd):
        c = cmd[i]
        if c == "%" and i + 1 < len(cmd):
            n = cmd[i + 1]
            if n == "s":
                out.append(_quote(path, cmd[i - 1] if i else ""))
                used = True
                i += 2
                continue
            if n == "t":
                out.append(mime)
                i += 2
                continue
            if n == "%":
                out.append("%")
                i += 2
                continue
            if n == "{":
                j = cmd.find("}", i)
                i = j + 1 if j > 0 else len(cmd)
                continue
        if c == "\\" and i + 1 < len(cmd):
            out.append(cmd[i + 1])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out), not used


def command(entry, path, mime):
    return expand(entry.cmd, path, mime)


_tests = {}


def has_display():
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def passes(entry, path, mime):
    t = entry.fields.get("test")
    if entry.kind == "gui" and not has_display():
        return False
    if not t:
        return True
    cmd, _ = expand(t, path, mime)
    if cmd not in _tests:
        _tests[cmd] = subprocess.run(["sh", "-c", cmd], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL).returncode == 0
    return _tests[cmd]


class Action:
    """One way to open a file: kind is terminal, page (show the output) or gui."""

    def __init__(self, kind, cmd, stdin=False, source=""):
        self.kind, self.cmd, self.stdin, self.source = kind, cmd, stdin, source

    def __str__(self):
        return f"{self.kind:8} {self.cmd}   ({self.source})"


def fallback_command(spec, path):
    """A configured fallback ("$EDITOR", "handlr open") as a command, if installed."""
    spec = spec.strip()
    if spec.startswith("$"):
        spec = os.environ.get(spec[1:], "").strip()
    if not spec:
        return None
    try:
        words = shlex.split(spec)
    except ValueError:
        return None
    if not words or not shutil.which(os.path.expanduser(words[0])):
        return None
    return f"{spec} {shlex.quote(path)}"


def actions(path, mime, prefer="terminal", cfg=None, entries=None, textish=None):
    """Every usable way to open path, best first."""
    cfg = cfg or bconfig.load()
    entries = load_mailcaps() if entries is None else entries
    cands = [e for e in matching(entries, mime) if passes(e, path, mime)]
    term = [Action(e.kind, *command(e, path, mime), source=e.source)
            for e in cands if e.kind in ("terminal", "page")]
    gui = [Action("gui", *command(e, path, mime), source=e.source)
           for e in cands if e.kind == "gui"]
    if textish is None:
        from .viewer import looks_text, read_bytes
        try:
            textish = mime.startswith("text/") or (
                os.path.isfile(path) and looks_text(read_bytes(path, 8192)))
        except OSError:
            textish = False
    if textish:
        for spec in cfg["open"]["terminal"]:
            c = fallback_command(spec, path)
            if c:
                term.append(Action("terminal", c, source=f"open.terminal {spec}"))
                break
    if has_display():
        for spec in cfg["open"]["gui"]:
            c = fallback_command(spec, path)
            if c:
                gui.append(Action("gui", c, source=f"open.gui {spec}"))
                break
    return gui + term if prefer == "gui" else term + gui


def run_action(act, path, suspend=None, page=None):
    """Run an Action.  suspend: a context manager that frees the terminal
    (the curses UI uses one); page(text): shows copiousoutput."""
    stdin = open(path, "rb") if act.stdin else None
    try:
        if act.kind == "gui":
            subprocess.Popen(["sh", "-c", act.cmd], stdin=stdin or subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return f"started: {act.cmd}"
        if act.kind == "page":
            out = subprocess.run(["sh", "-c", act.cmd], stdin=stdin or subprocess.DEVNULL,
                                 capture_output=True).stdout.decode("utf-8", "replace")
            if page:
                page(out)
            else:
                sys.stdout.write(out)
            return None
        if suspend is not None:
            with suspend:
                rc = subprocess.run(["sh", "-c", act.cmd], stdin=stdin).returncode
        else:
            rc = subprocess.run(["sh", "-c", act.cmd], stdin=stdin).returncode
        return f"exit {rc}: {act.cmd}" if rc else None
    finally:
        if stdin:
            stdin.close()


def open_path(path, prefer="terminal", suspend=None, page=None, cfg=None):
    """Open path the best available way; returns a message for a status line."""
    from .viewer import mimetype
    cfg = cfg or bconfig.load()
    mime = mimetype(path, cfg["view"]["types"])
    acts = actions(path, mime, prefer, cfg)
    if not acts:
        return f"nothing opens {mime} (add a mailcap entry); v views it"
    return run_action(acts[0], path, suspend=suspend, page=page)


def parser():
    ap = argparse.ArgumentParser(prog="bitrot open", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("-g", "--gui", action="store_true", help="prefer GUI programs")
    g.add_argument("-t", "--terminal", action="store_true",
                   help="prefer terminal programs (the default)")
    ap.add_argument("-T", "--type", help="treat the files as this MIME type")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="list what would run, best first, without running it")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    from .viewer import mimetype
    try:
        cfg = bconfig.load()
    except bconfig.ConfigError as e:
        print(f"bitrot open: {e}", file=sys.stderr)
        return 1
    prefer = "gui" if a.gui else "terminal"
    rc = 0
    for path in a.paths:
        if not os.path.exists(path):
            print(f"bitrot open: {path}: no such file", file=sys.stderr)
            rc = 1
            continue
        mime = a.type or mimetype(path, cfg["view"]["types"])
        acts = actions(path, mime, prefer, cfg)
        if a.dry_run:
            print(f"{path}: {mime}")
            for act in acts:
                print(f"  {act}")
            if not acts:
                print("  (nothing: add a mailcap entry)")
            continue
        if not acts:
            print(f"bitrot open: nothing opens {mime} ({path}); add a mailcap entry",
                  file=sys.stderr)
            rc = 1
            continue
        act = acts[0]
        if act.kind == "page" and sys.stdout.isatty():
            out = subprocess.run(["sh", "-c", act.cmd],
                                 stdin=open(path, "rb") if act.stdin else subprocess.DEVNULL,
                                 capture_output=True).stdout
            p = subprocess.run([sys.executable, "-m", "bitrot", "view"], input=out)
            rc = rc or p.returncode
            continue
        msg = run_action(act, path)
        if msg and msg.startswith("exit"):
            print(f"bitrot open: {msg}", file=sys.stderr)
            rc = 1
    return rc
