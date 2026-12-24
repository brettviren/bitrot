"""Shell completion as the shell asks for it, and click staying optional."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bitrot import tree as T

SRC = Path(__file__).parents[1] / "src"

CONFIG = """
[view.types]
".foo" = "text/x-foo"
[hosts.alpha.backup]
messnet = false
[hosts.beta.backup]
messnet = false
"""


def drive(status, **kw):
    return {"key": f"serial:{status}1234", "model": "Old Disk", "size": 5 * 10**11, "serial": None,
            "status": status, "notes": [], "saves": [], "parts": {}, **kw}


@pytest.fixture
def world(tmp_path):
    pytest.importorskip("click")
    home, archive = tmp_path / "home", tmp_path / "archive"
    (home / ".config/bitrot").mkdir(parents=True)
    (home / ".config/bitrot/config.toml").write_text(CONFIG)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("RESTIC_", "BACKUP_", "HDD_", "BITROT_", "XDG_"))}
    # no lsblk or restic of this host's
    env.update(HOME=str(home), PYTHONPATH=str(SRC), HDD_ARCHIVE=str(archive),
               HDD_MNT=str(tmp_path / "mnt"), PATH=str(tmp_path / "bin"))
    (tmp_path / "bin").mkdir()
    part = {"fstype": "ext4", "label": "root", "bytes": 1000, "files": 3}
    (archive / "catalog/D001").mkdir(parents=True)
    (archive / "catalog/disks.json").write_text(json.dumps({"disks": {
        "D001": drive("saving", parts={"p1": part, "p2": {**part, "label": "data"}}, saves=[
            {"tags": ["hdd", "part=p1", "serial=x", "family"], "paths": ["."], "part": "p1"}]),
        "D002": drive("done")}}))
    (archive / "catalog/D001/p1.ncdu.json.zst").write_bytes(b"")
    return {"env": env, "tmp": tmp_path, "home": home, "archive": archive}


def script(world, name, text):
    p = world["tmp"] / "bin" / name
    p.write_text(f"#!/bin/sh\n{text}\n")
    p.chmod(0o755)


def bitrot(world, *args, **env):
    return subprocess.run([sys.executable, "-m", "bitrot", *args], capture_output=True, text=True,
                          env={**world["env"], **env}, cwd=world["tmp"])


def complete(world, line, shell="fish"):
    """{value: help} offered for the last word of line (fish), or what bash gets."""
    *_, last = line.split(" ")
    words = {"COMP_WORDS": f"bitrot {line}", "COMP_CWORD": last} if shell == "fish" else \
        {"COMP_WORDS": f"bitrot {line}", "COMP_CWORD": str(len(line.split(" ")))}
    before = sorted(world["tmp"].rglob("*"))
    r = bitrot(world, _BITROT_COMPLETE=f"{shell}_complete", **words)
    assert r.stderr == "" and sorted(world["tmp"].rglob("*")) == before
    out = [l.split(",", 1) for l in r.stdout.splitlines() if l]
    if any(t != "plain" for t, _ in out):
        return out[0][0]
    return {v.split("\t")[0]: v.partition("\t")[2] for _, v in out}


def test_tree_follows_the_parsers(world):
    assert list(complete(world, "b")) == ["browse", "backup"]
    assert "completions" in complete(world, "")
    assert complete(world, "backup pu")["push"].startswith("copy the local repository")
    assert {"-q", "--quiet", "--ttl", "-h"} <= {
        *complete(world, "backup prime -"), *complete(world, "backup prime --")}
    assert list(complete(world, "backup password ")) == ["local", "remote"]
    assert list(complete(world, "backup -q password re")) == ["remote"]
    assert list(complete(world, "hdd save --compression ")) == ["auto", "max", "off"]
    assert "--quiet" in complete(world, "backup local --q")               # an alias


def test_every_value_is_accounted_for():
    """A new parameter needs a completer, choices, or a place in this list."""
    click = pytest.importorskip("click")
    from bitrot import completers
    free = {"view page", "find pattern", "backup prime ttl", "hdd register label",
            "hdd register note", "hdd index label", "hdd index note", "hdd find pattern",
            "hdd save exclude", "hdd note text"}
    seen = set()

    def visit(cmd, where):
        for p in cmd.params:
            if not getattr(p, "is_flag", False) and not isinstance(p.type, click.Choice):
                seen.add(f"{where} {p.name}")
        for name, sub in getattr(cmd, "commands", {}).items():
            if not sub.hidden:
                visit(sub, f"{where} {name}")
    cli = completers.tree()
    for name in completers.TOOLS:
        cmd = cli.get_command(None, name)
        if name != "completions":
            visit(cmd, name)
    assert seen == free | set(completers.COMPLETERS)


def test_config_and_files(world):
    assert list(complete(world, "config --host ")) == ["alpha", "beta"]
    assert {"text/x-foo", "text/markdown"} <= set(complete(world, "view -t text/"))
    assert complete(world, "view x") == "file"
    assert complete(world, "find pat ") == "dir"
    assert complete(world, "index ") == "dir"


def test_index_roots(world):
    root = world["tmp"] / "some"
    root.mkdir()
    env = {**world, "env": {**world["env"], "PATH": os.environ["PATH"]}}
    assert bitrot(env, "index", str(root)).returncode == 0
    assert list(complete(world, "index --rm ")) == [str(root)]


def test_drives(world):
    assert list(complete(world, "hdd status ")) == ["D001", "D002"]
    assert complete(world, "hdd done ") == {"D001": "saving 465.7G Old Disk"}
    assert list(complete(world, "hdd note d")) == ["d001", "d002"]
    assert complete(world, "hdd index-dir d") == {}
    assert list(complete(world, "hdd browse ")) == ["D001"]               # the indexed one
    assert complete(world, "hdd browse .") == "dir"
    assert complete(world, "hdd browse D001 ") == {"p1": "ext4 1000B root"}
    assert list(complete(world, "hdd save d001 ")) == ["p1", "p2"]
    assert list(complete(world, "hdd index D001 p1 ")) == ["p2"]
    assert complete(world, "hdd find x -L D001 -L ") == {}
    assert list(complete(world, "hdd save -t ")) == ["family"]
    assert complete(world, "hdd umount ") == {}                           # none is mounted
    assert complete(world, "hdd save D009 ") == {}


def test_attached_drives(world):
    def disk(name, serial, mount):
        return {"name": name, "path": f"/dev/{name}", "type": "disk", "size": 5 * 10**11,
                "model": "Old Disk", "serial": serial, "mountpoints": [], "children": [
                    {"name": f"{name}1", "path": f"/dev/{name}1", "type": "part", "partn": 1,
                     "fstype": "ext4", "size": 1000, "mountpoints": [mount]}]}
    devs = [disk("sdx", None, "/"), disk("sdy", "saving1234", None), disk("sdz", "new56789", None)]
    script(world, "lsblk", f"echo '{json.dumps({'blockdevices': devs})}'")
    db = world["archive"] / "catalog/disks.json"
    was = db.read_bytes()
    assert complete(world, "hdd register ") == {"/dev/sdy": "D001 465.7G Old Disk",
                                                "/dev/sdz": "(new) 465.7G Old Disk"}
    assert list(complete(world, "hdd mount ")) == ["/dev/sdy", "/dev/sdz", "D001", "D002"]
    assert list(complete(world, "hdd index /dev/sdz ")) == ["p1"]
    assert db.read_bytes() == was


def test_save_paths(world):
    mnt = world["tmp"] / "mnt/D001/p1"
    for d in ["home/bob", "home/a b", "etc"]:
        (mnt / d).mkdir(parents=True)
    (mnt / "home/x.txt").write_text("x")
    assert list(complete(world, "hdd save D001 p1 ")) == ["etc/", "home/"]
    assert list(complete(world, "hdd save D001 p1 etc/ ")) == ["home/"]
    assert list(complete(world, "hdd save D001 p1 home/")) == ["home/a b/", "home/bob/",
                                                             "home/x.txt"]
    assert list(complete(world, "hdd save D001 p1 home/", "bash")) == ["home/bob/", "home/x.txt"]
    assert list(complete(world, f"hdd save D001 p2 --mnt {mnt} /h")) == ["/home/"]
    # the catalog the browser made of the index is preferred
    ncdu = world["archive"] / "catalog/D001/p1.ncdu.json.zst"
    cat = world["home"] / ".cache/bitrot/browse/D001/p1.db"
    cat.parent.mkdir(parents=True)
    (mnt / "home/bob/deep").mkdir()
    T.write_catalog(T.scan(mnt), cat, T.source_key(ncdu))
    (mnt / "home/bob/later").mkdir()
    assert list(complete(world, "hdd save D001 p1 home/bob/")) == ["home/bob/deep/"]
    assert complete(world, "hdd save D001 p1 nope/") == {}


def test_restic_commands(world):
    script(world, "restic", '[ "$1" = __complete ] && printf "find\\tFind a file\\nls\\tList\\n:4\\n"')
    assert complete(world, "hdd restic ") == {"find": "Find a file", "ls": "List"}
    assert complete(world, "hdd restic ls ") == {}
    assert complete(world, "hdd restic ls --tag ") == {}


LINES = ["config --host ", "view -t ", "index --rm ", "hdd status ", "hdd mount ", "hdd browse ",
         "hdd save D001 ", "hdd save D001 p1 ", "hdd save -t ", "hdd umount ", "hdd restic "]


def test_missing_config_and_catalog(world):
    world["env"].update(HOME=str(world["tmp"] / "nohome"), HDD_ARCHIVE=str(world["tmp"] / "none"))
    for line in LINES:
        if line != "view -t ":              # these are built in
            assert complete(world, line) == {}, line


def test_broken_config_and_catalog(world):
    (world["archive"] / "catalog/disks.json").write_text("{")
    assert complete(world, "hdd status ") == {}
    (world["home"] / ".config/bitrot/config.toml").write_text("[hosts\n")
    for line in LINES:
        assert complete(world, line) == {}, line


def test_completions_command(world):
    r = bitrot(world, "completions", "-s", "fish")
    assert r.returncode == 0 and "_BITROT_COMPLETE=fish_complete" in r.stdout
    r = bitrot(world, "completions", "-i", "-s", "fish")
    out = world["home"] / ".config/fish/completions/bitrot.fish"
    assert r.stdout == f"{out}\n" and out.exists()
    r = bitrot(world, "completions", "-i", "-s", "fish")
    assert r.returncode == 1 and "--force" in r.stderr


def test_click_is_optional(world):
    block = world["tmp"] / "block"
    block.mkdir()
    (block / "click.py").write_text("raise ModuleNotFoundError('no click', name='click')\n")
    env = {"PYTHONPATH": f"{block}:{SRC}", "PYTHONDONTWRITEBYTECODE": "1"}
    r = bitrot(world, "completions", **env)
    assert r.returncode == 1 and len(r.stderr.splitlines()) == 1 and "needs click" in r.stderr
    r = bitrot(world, _BITROT_COMPLETE="bash_complete", COMP_WORDS="bitrot ", COMP_CWORD="1", **env)
    assert r.stdout == r.stderr == ""
    for args in [["-h"], ["config"], *([t, "-h"] for t in
                                       ("browse", "view", "open", "index", "find", "backup", "hdd"))]:
        assert bitrot(world, *args, **env).returncode == 0, args
