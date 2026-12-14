"""bitrot hdd against a directory standing in for a mounted partition (no sudo,
no real drives) and a scratch restic repository configured like `bitrot backup`."""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bitrot import hdd

SRC = Path(__file__).parents[1] / "src"
HOST = socket.gethostname().split(".")[0]


@pytest.mark.parametrize("pattern, expect", [
    (r"^home/", r"(?:^[^\t]*\t[^\t]*\t[^\t]*\t)home/"),
    (r"[^/]*\.jpg$", r"[^/]*\.jpg$"),
    (r"a\^b", r"a\^b"),
    (r"[a^b]", r"[a^b]"),
    (r"(x|^y)", r"(x|(?:^[^\t]*\t[^\t]*\t[^\t]*\t)y)"),
    (r"[abc", None),
])
def test_rg_prefilter(pattern, expect):
    assert hdd.rg_prefilter(pattern) == expect


def test_restic_excludes_anchor_leading_slash(tmp_path, monkeypatch):
    monkeypatch.setattr(hdd, "EXCLUDES", tmp_path / "ex.txt")
    pats = hdd.restic_excludes("/mnt/hdd/D1/p2", ["/srv/junk", "*.iso"])
    assert "/mnt/hdd/D1/p2/proc" in pats and "lost+found" in pats
    assert pats[-2:] == ["/mnt/hdd/D1/p2/srv/junk", "*.iso"]


needs_restic = pytest.mark.skipif(not shutil.which("restic"), reason="needs restic")


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RESTIC_", "BACKUP_", "HDD_", "BITROT_", "XDG_"))}
    env.update(HOME=str(home), PYTHONPATH=str(SRC), HDD_NOSUDO="1",
               HDD_ARCHIVE=str(tmp_path / "archive"), HDD_MNT=str(tmp_path / "mnt"))
    (home / ".config" / "bitrot").mkdir(parents=True)
    (home / ".config" / "bitrot" / "config.toml").write_text(
        f'[restic]\nrepository = "{repo}"\npassword_command = "echo pw"\n')
    fs = tmp_path / "fs"                      # stands in for a mounted partition
    for d in ["home/u/photos", "home/u/.cache", "home/proc", "proc/1", "lost+found", "etc"]:
        (fs / d).mkdir(parents=True)
    (fs / "home/u/photos/a.jpg").write_bytes(os.urandom(200_000))
    shutil.copy(fs / "home/u/photos/a.jpg", fs / "home/u/copy-of-a.jpg")
    (fs / "home/u/.cache/junk").write_text("junk")
    (fs / "home/proc/keep.txt").write_text("not the real /proc")
    (fs / "proc/1/status").write_text("x")
    (fs / "etc/hosts").write_text("127.0.0.1 localhost\n")
    old = time.mktime((2009, 5, 1, 12, 0, 0, 0, 0, -1))
    os.utime(fs / "home/u/photos/a.jpg", (old, old))
    return {"env": env, "repo": repo, "fs": fs, "tmp": tmp_path, "home": home}


def bitrot(world, *args, check=True):
    r = subprocess.run([sys.executable, "-m", "bitrot", "hdd", *args], capture_output=True,
                       text=True, env=world["env"])
    if check:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


def restic_json(world, *args):
    r = subprocess.run(["restic", "-r", str(world["repo"]), *args, "--json"],
                       capture_output=True, text=True, check=True,
                       env={**world["env"], "RESTIC_PASSWORD": "pw"})
    return [json.loads(l) for l in r.stdout.splitlines() if l.startswith("{")] \
        if args[0] == "ls" else json.loads(r.stdout)


@needs_restic
def test_save_into_shared_restic_repo(world):
    subprocess.run(["restic", "init", "-r", str(world["repo"])], check=True,
                   capture_output=True, env={**world["env"], "RESTIC_PASSWORD": "pw"})
    r = bitrot(world, "init")
    assert "(ok)" in r.stdout
    bitrot(world, "index-dir", "D001", "p1", str(world["fs"]))

    r = bitrot(world, "save", "D001", "p1", "--mnt", str(world["fs"]), "home", "-n")
    assert "home/u/photos/a.jpg" in r.stdout
    assert restic_json(world, "snapshots") == []                  # dry run saved nothing

    bitrot(world, "save", "D001", "p1", "--mnt", str(world["fs"]))
    snaps = restic_json(world, "snapshots")
    assert len(snaps) == 1
    s = snaps[0]
    assert s["hostname"] == "D001" and {"hdd", "part=p1"} <= set(s["tags"])
    names = {n["path"] for n in restic_json(world, "ls", "latest") if "path" in n}
    assert "/home/u/photos/a.jpg" in names and "/etc/hosts" in names
    assert "/home/proc/keep.txt" in names                         # only the root /proc is out
    assert not any(p.startswith(("/proc", "/lost+found")) for p in names)
    assert not any("/.cache" in p for p in names)

    db = json.loads((world["tmp"] / "archive/catalog/disks.json").read_text())
    save = db["disks"]["D001"]["saves"][0]
    assert save["snapshot"] == s["short_id"] and save["rc"] == 0
    assert s["short_id"] in bitrot(world, "status", "D001").stdout

    # saving more of the same partition stores (almost) nothing new: deduplicated
    (world["fs"] / "home/u/picks.txt").write_text("home/u\n")
    (world["tmp"] / "archive/catalog/D001/p1.picks").write_text("# marks\nhome/u\n")
    r = bitrot(world, "save", "D001", "p1", "--mnt", str(world["fs"]), "--picks")
    snaps = restic_json(world, "snapshots")
    assert len(snaps) == 2
    assert snaps[-1]["summary"]["data_added"] < 10_000

    # restore as the user via the restic passthrough: mtimes come back
    out = world["tmp"] / "restored"
    bitrot(world, "restic", "restore", s["short_id"], "--target", str(out),
           "--include", "/home/u/photos")
    st = (out / "home/u/photos/a.jpg").stat()
    assert time.localtime(st.st_mtime)[:3] == (2009, 5, 1)


@needs_restic
def test_save_without_repo_config_explains(world):
    (world["home"] / ".config" / "bitrot" / "config.toml").unlink()
    r = bitrot(world, "init")
    assert "no restic repository yet" in r.stdout
    bitrot(world, "index-dir", "D001", "p1", str(world["fs"]))
    r = bitrot(world, "save", "D001", "p1", "--mnt", str(world["fs"]), check=False)
    assert r.returncode == 1 and "restic.repository" in r.stderr


def test_archive_from_config(world):
    env = {k: v for k, v in world["env"].items() if k != "HDD_ARCHIVE"}
    cfg = world["home"] / ".config" / "bitrot" / "config.toml"
    cfg.write_text(cfg.read_text() + f'\n[hdd]\narchive = "~/drives"\n')
    r = subprocess.run([sys.executable, "-m", "bitrot", "hdd", "init"], capture_output=True,
                       text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert (world["home"] / "drives" / "catalog" / "disks.json").exists()
    env.pop("HOME")
    env["HOME"] = str(world["tmp"] / "other")          # default: XDG data dir
    r = subprocess.run([sys.executable, "-m", "bitrot", "hdd", "init"], capture_output=True,
                       text=True, env=env)
    assert (world["tmp"] / "other/.local/share/bitrot/hdd/catalog/disks.json").exists()


def test_browse_path_resolves_label_and_part(tmp_path, monkeypatch):
    mnt = tmp_path / "mnt"
    (mnt / "D007/p8/home/.config").mkdir(parents=True)
    (mnt / "junk").mkdir()
    loose = tmp_path / "image"                  # an `hdd index-dir` volume
    (loose / "srv").mkdir(parents=True)
    monkeypatch.setattr(hdd, "MNT_ROOT", mnt)
    monkeypatch.setattr(hdd, "mounted_roots", lambda db: {("D009", "p1"): loose})
    db = {"disks": {"D007": {}, "D009": {}}}
    assert hdd.locate_path(db, mnt / "D007") == ("D007", None, "")
    assert hdd.locate_path(db, mnt / "D007/p8") == ("D007", "p8", "")
    assert hdd.locate_path(db, mnt / "D007/p8/home/.config") == ("D007", "p8", "home/.config")
    assert hdd.locate_path(db, loose) == ("D009", "p1", "")
    assert hdd.locate_path(db, loose / "srv") == ("D009", "p1", "srv")
    monkeypatch.chdir(mnt / "D007/p8/home")
    assert hdd.locate_path(db, ".") == ("D007", "p8", "home")
    assert hdd.is_path_arg(".") and hdd.is_path_arg("./p8") and not hdd.is_path_arg("D007")
    with pytest.raises(SystemExit):
        hdd.locate_path(db, mnt / "junk")


def test_find_dir():
    from bitrot import browser, tree
    root = tree.Node("", 0, 0, None, [])
    home = tree.Node("home", 0, 0, root, [])
    root.kids.append(home)
    home.kids.append(tree.Node("f", 0, 0, home, None))
    assert browser.find_dir(root, "") is root
    assert browser.find_dir(root, "home") is home
    assert browser.find_dir(root, "home/f") is home        # files and misses stop the walk
    assert browser.find_dir(root, "home/gone/x") is home


def test_eject_without_target(world, monkeypatch):
    r = bitrot(world, "eject")                     # nothing mounted: not an error
    assert r.returncode == 0 and "nothing to eject" in r.stdout
    mnt = world["tmp"] / "mnt"
    for d in ["D001/p1", "D001/p2", "D002/p1", "D003"]:
        (mnt / d).mkdir(parents=True)
    monkeypatch.setattr(hdd, "MNT_ROOT", mnt)
    monkeypatch.setattr(hdd.os.path, "ismount", lambda p: str(p).endswith(("D001/p2", "D002/p1")))
    assert hdd.mounted_labels() == ["D001", "D002"]


def test_index_mounted_volumes(tmp_path, monkeypatch, capsys):
    cat, mnt = tmp_path / "catalog", tmp_path / "mnt"
    (cat / "D001").mkdir(parents=True)
    (cat / "D001/p1.ncdu.json.zst").write_bytes(b"")
    (mnt / "X9/p1").mkdir(parents=True)
    db = {"disks": {"D001": {"key": "k1", "status": "new",
                             "parts": {"p1": {"files": 1}, "p3": {"error": "mount failed"}}}}}
    (cat / "disks.json").write_text("{}")
    monkeypatch.setattr(hdd, "CATALOG", cat)
    monkeypatch.setattr(hdd, "DB", cat / "disks.json")
    monkeypatch.setattr(hdd, "MNT_ROOT", mnt)
    monkeypatch.setattr(hdd, "load_db", lambda: db)
    monkeypatch.setattr(hdd, "save_db", lambda d: None)
    monkeypatch.setattr(hdd, "sudo_validate", lambda: None)
    monkeypatch.setattr(hdd, "lsblk", lambda: [])
    monkeypatch.setattr(hdd.os.path, "ismount", lambda p: str(p).endswith("X9/p1"))
    done = []
    monkeypatch.setattr(hdd, "index_volume",
                        lambda label, pid, mp, node: done.append((label, pid)) or {"files": 2})
    a = hdd.argparse.Namespace(target=None, parts=[], force=False)

    monkeypatch.setattr(hdd, "mounted_roots", lambda db: {})
    hdd.cmd_index(a)
    out = capsys.readouterr().out
    assert "nothing to index" in out and "X9 is not a registered drive" in out

    roots = {("D001", p): mnt / "D001" / p for p in ("p1", "p2", "p3")}
    monkeypatch.setattr(hdd, "mounted_roots", lambda db: roots)
    hdd.cmd_index(a)
    assert done == [("D001", "p2"), ("D001", "p3")]      # p1 has an index; p3 had failed
    assert "D001 p1: already indexed" in capsys.readouterr().out
    assert db["disks"]["D001"]["status"] == "indexed"
    done.clear()
    hdd.cmd_index(hdd.argparse.Namespace(target=None, parts=[], force=True))
    assert done == [("D001", "p1"), ("D001", "p2"), ("D001", "p3")]


def test_browse_mounted_drives(tmp_path, monkeypatch, capsys):
    import io
    from bitrot import browser, tree as T
    cat, mnt = tmp_path / "catalog", tmp_path / "mnt"
    for d in ["D001/p1/home/u", "D001/p2/etc", "D002/p1/srv"]:
        (mnt / d).mkdir(parents=True)
    (mnt / "D001/p1/home/u/a.txt").write_text("a" * 100)
    (mnt / "D001/p2/etc/hosts").write_text("h")
    (cat / "D001").mkdir(parents=True)
    (cat / "disks.json").write_text("{}")
    buf = io.BytesIO()                         # D001 p1 is indexed, the others aren't
    T.write_ncdu(T.scan(mnt / "D001/p1"), buf, str(mnt / "D001/p1"))
    zst = subprocess.run(["zstd", "-q", "-c"], input=buf.getvalue(), capture_output=True)
    (cat / "D001/p1.ncdu.json.zst").write_bytes(zst.stdout)
    db = {"disks": {"D001": {"key": "k1", "parts": {"p1": {"files": 1}}},
                    "D002": {"key": "k2", "parts": {}}}}
    for name, val in [("CATALOG", cat), ("DB", cat / "disks.json"), ("MNT_ROOT", mnt)]:
        monkeypatch.setattr(hdd, name, val)
    monkeypatch.setattr(hdd, "load_db", lambda: db)
    roots = {("D001", "p1"): mnt / "D001/p1", ("D001", "p2"): mnt / "D001/p2"}
    monkeypatch.setattr(hdd, "mounted_roots", lambda db: roots)
    seen = []
    monkeypatch.setattr(browser, "browse", lambda tree, title, start, **kw: seen.append((tree, start)))
    a = hdd.argparse.Namespace(label=None, part=None, ncdu=False, root=None, no_images=True)

    hdd.cmd_browse(a)                          # one drive: start on its partitions
    t, start = seen[-1]
    assert start == "D001" and "D001 p2 is not indexed" in capsys.readouterr().out
    u = T.find_node(t.root, "D001/p1/home/u")
    assert t.path(u) == str(mnt / "D001/p1/home/u") and t.path(t.root) is None
    assert t.is_sized(u) and t.root.size >= 100
    p2 = T.find_node(t.root, "D001/p2")
    assert not t.is_sized(p2) and [k.name for k in t.kids(p2)] == ["etc"]   # live listing
    assert t.unmarkable(p2) and not t.unmarkable(u)
    assert not t.is_sized(T.find_node(t.root, "D001"))     # p2 has no sizes
    assert "hdd save D001 p1 --picks" in t.save_marks({"D001/p1/home/u": 100})
    assert (cat / "D001/p1.picks").read_text().splitlines()[1:] == ["home/u"]
    assert t.load_marks() == {"D001/p1/home/u": u.size}

    roots[("D002", "p1")] = mnt / "D002/p1"    # two drives: start on the drive list
    hdd.cmd_browse(a)
    assert seen[-1][1] == "" and [k.name for k in seen[-1][0].root.kids] == ["D001", "D002"]

    roots.clear()
    hdd.cmd_browse(a)
    assert "no drive volumes are mounted" in capsys.readouterr().out


def _disk(serial="0000000000000000W", model="ST340015A", size=40020664320, parts=()):
    return {"name": "sde", "path": "/dev/sde", "type": "disk", "serial": serial, "wwn": None,
            "model": model, "size": size, "pttype": "dos", "ptuuid": "0001a2b3",
            "children": [{"name": f"sde{n}", "path": f"/dev/sde{n}", "type": "part", "partn": n,
                          "size": sz, "fstype": "ext3", "uuid": uuid} for n, sz, uuid in parts]}


@pytest.mark.parametrize("s, ok", [
    ("0000000000000000W", False), ("", False), (None, False), ("FFFFFFFF", False),
    ("0x0000000000000000", False), ("5VJDPCVZ", True), ("JG40006PGKWUEC", True),
    ("0x5000cca22bc4d1e2", True),
])
def test_usable_id(s, ok):
    assert (hdd.usable_id(s) is not None) == ok


def test_placeholder_serial_drives_get_their_own_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(hdd, "DB", tmp_path / "disks.json")
    db = {"disks": {}}
    a = _disk(parts=[(1, 100, "u-a1"), (5, 200, "u-a5")])
    b = _disk(model="IC25N040ATCS05-0", parts=[(1, 100, "u-b1")])
    assert hdd.disk_key(a).startswith("fp:") and hdd.disk_key(a) != hdd.disk_key(b)
    assert hdd.register(db, a) == ("D001", True)
    assert hdd.register(db, b) == ("D002", True)
    assert hdd.label_for(db, a) == "D001" and hdd.label_for(db, b) == "D002"


def test_serial_match_of_another_size_is_another_drive(tmp_path, monkeypatch):
    monkeypatch.setattr(hdd, "DB", tmp_path / "disks.json")
    db = {"disks": {}}
    hdd.register(db, _disk(serial="123456789ABC", size=1000))
    assert hdd.register(db, _disk(serial="123456789ABC", size=2000)) == ("D002", True)


def test_legacy_placeholder_key_migrates_on_uuid_match(tmp_path, monkeypatch):
    monkeypatch.setattr(hdd, "DB", tmp_path / "disks.json")
    old = _disk(parts=[(1, 100, "u-a1"), (5, 200, "u-a5")])
    rec = {"key": "serial:0000000000000000W", "model": "ST340015A", "size": 40020664320,
           "parts": {"p1": {"uuid": "u-a1"}, "p5": {"uuid": "u-a5"}}}
    db = {"disks": {"D008": dict(rec)}}
    other = _disk(model="IC25N040ATCS05-0", parts=[(1, 100, "u-b1")])
    same_model = _disk(parts=[(1, 100, "u-c1")])
    assert hdd.label_for(db, other) is None
    assert hdd.label_for(db, same_model) is None
    assert hdd.label_for(db, old) == "D008"
    assert db["disks"]["D008"]["key"] == hdd.disk_key(old)
    assert json.loads((tmp_path / "disks.json").read_text())["disks"]["D008"]["key"] == \
        hdd.disk_key(old)
