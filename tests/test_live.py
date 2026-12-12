"""bitrot index / find / view / open / browse on live directories (no drives, no sudo)."""

import io
import json
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import fcntl
import time
from pathlib import Path

import pytest

from bitrot import opener, tree as T, viewer as V

SRC = Path(__file__).parents[1] / "src"


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "bitrot").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RESTIC_", "BACKUP_", "HDD_", "BITROT_", "XDG_"))}
    env.update(HOME=str(home), PYTHONPATH=str(SRC), BITROT_INDEX=str(tmp_path / "idx"),
               HDD_ARCHIVE=str(tmp_path / "archive"), HDD_MNT=str(tmp_path / "mnt"),
               MAILCAPS=str(tmp_path / "mailcap"), TERM="xterm-256color")
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    t = tmp_path / "t"
    for d in ["docs/notes", "src/pkg", "photos", ".cache"]:
        (t / d).mkdir(parents=True)
    (t / "docs/notes/todo.md").write_text("# Todo\n\n* one\n")
    (t / "docs/report.txt").write_text("report\n" * 100)
    (t / "src/pkg/main.py").write_text("print('hi')\n")
    (t / "photos/blob.bin").write_bytes(bytes(range(256)) * 4)
    (t / ".cache/junk").write_text("junk")
    return {"env": env, "t": t, "tmp": tmp_path, "home": home}


def bitrot(world, *args, cwd=None, check=True, input=None):
    r = subprocess.run([sys.executable, "-m", "bitrot", *args], capture_output=True,
                       text=True, env=world["env"], cwd=cwd or world["t"], input=input)
    if check:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


def age(path, seconds=5):
    """Backdate path's mtime so the 'changed too recently to tell' rule doesn't apply."""
    t = time.time() - seconds
    os.utime(path, (t, t))


# ---------------------------------------------------------------- tree

def test_tree_scan_freshen_roundtrip(tmp_path):
    d = tmp_path / "d"
    (d / "a/b").mkdir(parents=True)
    (d / "a/b/f").write_text("x" * 100)
    (d / "g").write_text("y" * 10)
    for p in (d / "a/b", d / "a", d):
        age(p, 60)
    n = T.scan(d)
    since = time.time()
    (d / "a/b/new").write_text("z" * 1000)
    (d / "c/e").mkdir(parents=True)
    (d / "c/e/h").write_text("q" * 5000)
    (d / "g").unlink()
    for p in (d / "c/e", d / "c", d / "a/b", d):
        age(p, 2)
    stats = T.Stats()
    assert T.freshen(n, str(d), since, T.Options(), stats)
    assert (stats.added, stats.removed) == (4, 1)
    assert stats.changed == 2                       # d and a/b; a itself is untouched
    fresh = T.scan(d)
    assert (n.size, T.count(n)) == (fresh.size, T.count(fresh))

    buf = io.BytesIO()
    T.write_ncdu(n, buf, str(d))
    back = T.load_bytes(buf.getvalue())
    assert (back.size, T.count(back)) == (n.size, T.count(n))
    assert T.find_node(back, "c/e/h").size == 5000
    files = io.BytesIO()
    T.write_files(n, files)
    lines = files.getvalue().decode().splitlines()
    assert any(line.startswith("f\t5000\t") and line.endswith("\tc/e/h") for line in lines)
    assert any(line.startswith("d\t") and line.endswith("\tc/e") for line in lines)


def test_tree_exclude_and_lazy(tmp_path):
    (tmp_path / "x/node_modules/deep").mkdir(parents=True)
    (tmp_path / "x/keep").write_text("k")
    n = T.scan(tmp_path / "x", T.Options(exclude=["node_modules"]))
    nm = T.find_node(n, "node_modules")
    assert nm.flag == "<" and not nm.kids
    t = T.lazy_tree(str(tmp_path))
    assert not t.root.listed
    x = next(k for k in t.kids(t.root) if k.name == "x")
    assert not x.listed and {k.name for k in t.kids(x)} == {"node_modules", "keep"}


def test_catalog_lazy_roundtrip(tmp_path):
    d = tmp_path / "d"
    (d / "a/b").mkdir(parents=True)
    (d / "a/b/f").write_text("x" * 100)
    (d / "a/n\udcff").write_bytes(b"odd name")        # undecodable bytes survive
    (d / "e").mkdir()
    (d / "g").write_text("y" * 10)
    for p in (d / "a/b", d / "a", d / "e", d):
        age(p, 60)
    full = T.scan(d)
    ncdu = tmp_path / "x.ncdu.json"
    with open(ncdu, "wb") as f:
        T.write_ncdu(full, f, str(d))
    cache = tmp_path / "cache" / "x.db"
    said = []
    root = T.load_catalog(ncdu, cache, say=said.append)
    assert said and cache.exists()
    assert not root.listed and root.kids == [] and root.size == full.size
    assert T.count(root) == T.count(full) and not root.listed     # counting loads nothing
    t = T.Tree(root, base=str(d), sized=True, live=True, since=time.time())
    a = next(k for k in t.kids(root) if k.name == "a")
    asize = T.find_node(full, "a").size
    assert root.listed and not a.listed and a.size == asize
    assert T.find_node(root, "a/b/f").size == 100 and a.listed
    assert T.find_node(root, "e").kids == []
    buf = io.BytesIO()
    T.write_ncdu(root, buf, str(d))                 # half loaded: the rest comes from the db
    assert buf.getvalue().split(b"\n", 1)[1] == ncdu.read_bytes().split(b"\n", 1)[1]

    said.clear()                                    # current: opened, not remade
    assert T.load_catalog(ncdu, cache, say=said.append).size == full.size and not said

    # entering a changed directory re-reads it and fixes the totals above it
    (d / "a/b/new").write_text("z" * 1000)
    age(d / "a/b", 5)
    b = T.find_node(root, "a/b")
    assert t.refresh(b, since=time.time() - 3).changed == 1
    now = T.scan(d)
    assert (root.size, a.size) == (now.size, T.find_node(now, "a").size) != (full.size, asize)

    # a changed export makes a new catalog
    with open(ncdu, "wb") as f:
        T.write_ncdu(T.scan(d), f, str(d))
    said.clear()
    assert T.load_catalog(ncdu, cache, say=said.append).size == now.size and said


def test_catalog_update_in_place(tmp_path):
    d = tmp_path / "d"
    for sub in ["a/b/c", "a/x", "e", "big"]:
        (d / sub).mkdir(parents=True)
    (d / "a/b/c/f").write_text("x" * 100)
    (d / "a/x/gone").write_text("bye")
    for i in range(30):
        (d / "big" / f"f{i}").write_text("y" * i)
    for p in sorted(d.rglob("*"), reverse=True) + [d]:
        if p.is_dir():
            age(p, 60)
    db = tmp_path / "t.db"
    T.write_catalog(T.scan(d), db, "live")
    since = time.time()

    (d / "a/b/c/new").write_text("z" * 1000)             # deep in a; e and big untouched
    (d / "a/x/gone").unlink()
    (d / "a/y/z").mkdir(parents=True)
    (d / "a/y/z/w").write_text("w" * 50)
    for p in (d / "a/b/c", d / "a/x", d / "a/y/z", d / "a/y", d / "a"):
        age(p, 2)

    cat = T.Catalog(db)
    root = cat.root()
    stats = T.Stats()
    assert T.freshen(root, str(d), since, T.Options(), stats, check=True)
    assert (stats.changed, root.listed) == (3, False)       # counted; nothing read in
    stats = T.Stats()
    assert T.freshen(root, str(d), since, T.Options(), stats)
    assert (stats.changed, stats.added, stats.removed) == (3, 4, 1)
    big = next(k for k in root.kids if k.name == "big")
    assert not big.listed                                  # unchanged: never read in
    rows = cat.rows()
    cat.update(root)
    assert rows < cat.rows() < rows + 30                   # only what was read in

    now = T.scan(d)
    back = T.Catalog(db).root()
    assert back.size == now.size and T.find_node(back, "a").size == T.find_node(now, "a").size
    assert T.count(back) == T.count(now) and T.find_node(back, "a/x/gone") is None
    want = io.BytesIO()
    T.write_files(now, want)
    for workers, small in ((1, 200000), (3, 1)):             # one query, or several processes
        out = tmp_path / f"files{workers}.zst"
        assert T.Catalog(db).write_files(out, workers, small) == T.count(now) - 1
        got = subprocess.run(["zstd", "-dc", str(out)], capture_output=True, check=True).stdout
        assert sorted(got.splitlines()) == sorted(want.getvalue().splitlines())

    T.compact(db, "live")
    assert T.Catalog(db).rows() == T.count(now)
    assert T.count(T.Catalog(db).root()) == T.count(now)


# ---------------------------------------------------------------- index + find

def test_index_freshen_and_find(world):
    t = world["t"]
    r = bitrot(world, "index")
    assert "entries" in r.stdout
    idxdir = world["tmp"] / "idx"
    meta = json.loads(next(idxdir.glob("*/meta.json")).read_text())
    assert meta["root"] == str(t) and meta["entries"] >= 9
    assert next(idxdir.glob("*/tree.db")).stat().st_size     # the catalog
    assert not list(idxdir.glob("*/*.ncdu.json.zst"))

    # inside the indexed tree: no new index, the covering one is freshened
    (t / "docs/notes/later.md").write_text("later")
    age(t / "docs/notes")
    r = bitrot(world, "index", cwd=t / "docs")
    assert "1 entries added" in r.stdout
    assert len(list(idxdir.glob("*/meta.json"))) == 1
    assert "directories under" in bitrot(world, "index", "--check", cwd=t).stdout

    # find narrows to the directory; ^ anchors there
    assert sorted(bitrot(world, "find", r"\.md$").stdout.split()) == [
        "docs/notes/later.md", "docs/notes/todo.md"]
    out = bitrot(world, "find", "^notes", cwd=t / "docs").stdout.split()
    assert sorted(out) == ["notes", "notes/later.md", "notes/todo.md"]
    out = bitrot(world, "find", "-t", "f", "^n", "docs", cwd=t).stdout.split()
    assert sorted(out) == ["docs/notes/later.md", "docs/notes/todo.md"]
    out = bitrot(world, "find", "-a", "main", cwd=t / "src").stdout.split()
    assert out == [str(t / "src/pkg/main.py")]
    assert bitrot(world, "find", "-l", "report").stdout.startswith("f    700B ")

    # deleted files drop out of find right away (they are checked), --stale keeps them
    (t / "docs/report.txt").unlink()
    assert bitrot(world, "find", "report").stdout == ""
    assert bitrot(world, "find", "--stale", "report").stdout.strip() == "docs/report.txt"

    # a new index above absorbs the old one
    r = bitrot(world, "index", "--new", str(t.parent))
    assert "dropped the index of" in r.stdout
    assert [json.loads(m.read_text())["root"] for m in idxdir.glob("*/meta.json")] == \
        [str(t.parent)]
    assert str(t.parent) in bitrot(world, "index", "--list").stdout
    bitrot(world, "index", "--rm", str(t.parent))
    assert not list(idxdir.glob("*/meta.json"))


def test_index_from_before_catalogs_is_converted(world):
    t = world["t"]
    bitrot(world, "index")
    d = next((world["tmp"] / "idx").glob("*/"))
    root = T.Catalog(d / "tree.db").root()
    with open(d / "tree.ncdu.json", "wb") as f:              # what older bitrot wrote
        T.write_ncdu(root, f, str(t))
    subprocess.run(["zstd", "-q", "--rm", str(d / "tree.ncdu.json")], check=True)
    (d / "tree.db").unlink()
    assert str(t) in bitrot(world, "index", "--list").stdout    # still listed
    (t / "docs/new.txt").write_text("new")
    age(t / "docs")
    r = bitrot(world, "index")
    assert "making the browse catalog" in r.stderr and "1 entries added" in r.stdout
    assert (d / "tree.db").exists() and not (d / "tree.ncdu.json.zst").exists()
    assert bitrot(world, "find", "new").stdout.split() == ["docs/new.txt"]
    assert "0 entries added" in bitrot(world, "index").stdout


def test_find_and_browse_use_hdd_catalogs(world):
    world["env"]["HDD_NOSUDO"] = "1"
    bitrot(world, "hdd", "init", check=False)
    bitrot(world, "hdd", "index-dir", "D001", "p1", str(world["t"]))
    out = bitrot(world, "find", "-l", "todo", cwd=world["t"] / "docs").stdout
    assert out.split()[-1] == "notes/todo.md"
    assert "no index" not in bitrot(world, "find", "todo").stderr
    r = bitrot(world, "index", check=False)
    assert r.returncode == 1 and "hdd catalog D001 p1" in r.stderr
    rc, screen = run_tty(world, ["browse"], ["q"], cwd=world["t"] / "docs")
    assert rc == 0 and b"D001 p1  /docs" in screen and b"report.txt" in screen


def test_find_without_index_walks(world):
    r = bitrot(world, "find", "main")
    assert r.stdout.split() == ["src/pkg/main.py"]
    assert "walking" in r.stderr


def test_index_full_catches_in_place_edits(world):
    t = world["t"]
    bitrot(world, "index")
    for p in [t, *t.rglob("*")]:
        if p.is_dir():
            age(p, 30)
    bitrot(world, "index")                     # settle the "too recent" directories
    st = os.stat(t / "src/pkg")
    with open(t / "src/pkg/main.py", "a") as f:
        f.write("#" * 1000)                    # same name: the directory mtime stays
    os.utime(t / "src/pkg", ns=(st.st_atime_ns, st.st_mtime_ns))
    assert "0 entries added, 0 removed, 0 updated" in bitrot(world, "index").stdout
    bitrot(world, "index", "--full", "src")
    assert bitrot(world, "find", "-l", "main").stdout.split()[1] == "1012B"


# ---------------------------------------------------------------- view

def test_parse_ansi():
    lines = V.parse_ansi("a\x1b[1;31mb\x1b[0mc\n\x1b[38;5;200mx\x1b[38;2;255;0;0my\n"
                         "_\bu b\bb\tz\nold\rnew\x1b]0;title\x07!")
    assert [V.plain(x) for x in lines] == ["abc", "xy", "u b     z", "new!"]
    assert lines[0][1] == ["b", (1, -1, V.BOLD)]
    assert lines[1][0][1][0] == 200 and lines[1][1][1][0] == 196
    assert lines[2][0][1][2] & V.UNDERLINE and lines[2][2][1][2] & V.BOLD


def test_mimetypes_and_rules(world, tmp_path):
    t = world["t"]
    assert V.mimetype(str(t / "docs/notes/todo.md")) == "text/markdown"
    assert V.mimetype(str(t / "docs")) == "inode/directory"
    assert V.mimetype(str(t / "x.tar.gz")) == "application/x-compressed-tar"
    assert V.looks_text(b"hello\n") and not V.looks_text(b"\0\1\2")
    cfg = {"view": {"rules": [{"match": ["*.md"], "command": "echo MINE {name}"}],
                    "types": {}, "timeout": 5}}
    r = V.Renderer(cfg)
    mime, plan = r.plan(str(t / "docs/notes/todo.md"))
    assert plan[0][1] == "echo MINE {name}"
    out = r.render(str(t / "docs/notes/todo.md"), (80, 24, 800, 480))
    assert V.plain(out.lines[0]) == "MINE todo.md"
    out = r.render(str(t / "photos/blob.bin"), (80, 24, 800, 480))
    assert out.how == "hex" and "00000000  00 01 02" in out.raw


def test_view_cli(world):
    (world["home"] / ".config/bitrot/config.toml").write_text(
        '[[view.rules]]\nmatch = ["*.txt"]\ncommand = "tr a-z A-Z < {path}"\n')
    assert bitrot(world, "view", "docs/report.txt").stdout.startswith("REPORT\nREPORT\n")
    assert bitrot(world, "view", input="piped\x1b[1m!\n").stdout == "piped\x1b[1m!\n"
    assert "[config] *.txt" in bitrot(world, "view", "--rules").stdout
    (world["home"] / ".config/bitrot/config.toml").write_text(
        '[[view.rules]]\nmatch = "*.txt"\nbogus = 1\n')
    r = bitrot(world, "view", "docs/report.txt", check=False)
    assert r.returncode == 1 and "unknown key 'bogus'" in r.stderr


# ---------------------------------------------------------------- open (mailcap)

MAILCAP = r"""
# comment
text/markdown; my-md-viewer %s; copiousoutput
text/*; myedit '%s'; needsterminal; \
    description="Edit it"
image/*; mygui %s; test=test -n "$DISPLAY"
application/x-thing; thing \; tool %s; x11-bitmap
"""


def test_mailcap_parse_and_quote():
    es = opener.parse_mailcap(MAILCAP)
    assert [(e.type, e.kind) for e in es] == [
        ("text/markdown", "page"), ("text/*", "terminal"), ("image/*", "gui"),
        ("application/x-thing", "gui")]
    assert es[1].fields["description"] == '"Edit it"'
    assert es[3].cmd == "thing ; tool %s"
    assert opener.expand(es[1].cmd, "/a b/it's", "text/plain") == \
        ("myedit '/a b/it'\\''s'", False)
    assert opener.expand("cat", "/x", "text/plain") == ("cat", True)       # file on stdin
    assert opener.expand("v %s %t 100%%", "/x y", "a/b") == ("v '/x y' a/b 100%", False)
    assert [e.cmd for e in opener.matching(es, "text/markdown")] == \
        ["my-md-viewer %s", "myedit '%s'"]


def test_open_order(world, monkeypatch, tmp_path):
    es = opener.parse_mailcap(MAILCAP)
    cfg = {"open": {"terminal": ["$EDITOR"], "gui": ["sh"]}}
    monkeypatch.setenv("EDITOR", "cat")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    p = str(world["t"] / "docs/notes/todo.md")
    kinds = [a.kind for a in opener.actions(p, "text/markdown", "terminal", cfg, es)]
    assert kinds == ["page", "terminal", "terminal"]           # no display: no GUI
    monkeypatch.setenv("DISPLAY", ":0")
    opener._tests.clear()
    acts = opener.actions(str(world["t"] / "a.png"), "image/png", "terminal", cfg, es,
                          textish=False)
    assert [a.kind for a in acts] == ["gui", "gui"] and acts[0].cmd.startswith("mygui ")
    acts = opener.actions(p, "text/markdown", "gui", cfg, es)
    assert [a.kind for a in acts] == ["gui", "page", "terminal", "terminal"]


def test_open_cli(world):
    (world["tmp"] / "mailcap").write_text("text/plain; cat %s; needsterminal\n")
    r = bitrot(world, "open", "-n", "docs/report.txt")
    assert "terminal cat docs/report.txt" in r.stdout
    r = bitrot(world, "open", "docs/report.txt")
    assert r.stdout.startswith("report\n")


# ---------------------------------------------------------------- browse (in a pty)

def run_tty(world, args, keys, cwd=None, size=(30, 120)):
    """Run bitrot in a pseudo terminal, type keys, return (exit status, screen bytes)."""
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd or world["t"])
        os.execvpe(sys.executable, [sys.executable, "-m", "bitrot", *args], world["env"])
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", size[0], size[1], 0, 0))
    out = bytearray()

    def drain(t):
        end = time.time() + t
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if r:
                try:
                    b = os.read(fd, 65536)
                except OSError:
                    return
                if not b:
                    return
                out.extend(b)
    drain(1.5)
    for k in keys:
        os.write(fd, k.encode())
        drain(0.4)
    drain(1)
    _, status = os.waitpid(pid, 0)
    os.close(fd)
    return os.waitstatus_to_exitcode(status), bytes(out)


def test_browse_with_index_in_pty(world):
    bitrot(world, "index")
    (world["t"] / "newfile.txt").write_text("new")       # not in the index yet
    rc, screen = run_tty(world, ["browse", "--print"], ["j", "l", "p", " ", "q", "q"])
    assert rc == 0, screen[-2000:]
    assert b"[size" in screen and b"newfile.txt" in screen and b"preview]" in screen
    assert b"report.txt" in screen                       # docs/ entered, its listing drawn


def test_browse_rescan_saves_index_in_pty(world):
    t = world["t"]
    bitrot(world, "index")
    (t / "src/pkg/later.py").write_text("x" * 5000)
    os.utime(t / "src/pkg", (0, 0))       # look unchanged, so only the rescan can find it
    rc, screen = run_tty(world, ["browse", "src"], ["R", "q"])
    assert rc == 0 and b"the index (" in screen, screen[-2000:]   # "... saved the index (0.0s)"
    assert bitrot(world, "find", "later").stdout.split() == ["src/pkg/later.py"]
    d = next((world["tmp"] / "idx").glob("*/"))
    assert T.find_node(T.Catalog(d / "tree.db").root(), "src/pkg/later.py").size == 5000


def test_browse_without_index_in_pty(world):
    rc, screen = run_tty(world, ["browse", "--print", "src/pkg/main.py"], [" ", "q"])
    assert rc == 0, screen[-2000:]
    assert b"[name a-z]" in screen and b"main.py" in screen
    assert screen.rstrip().endswith(str(world["t"] / "src/pkg/main.py").encode())
