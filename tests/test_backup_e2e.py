"""End-to-end: `bitrot backup` against scratch repositories in a throwaway HOME,
compared with the legacy bash script run the same way."""

import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

SRC = Path(__file__).parents[1] / "src"
LEGACY = Path(__file__).parent / "legacy" / "backup.sh"
HOST = socket.gethostname().split(".")[0]

CLEAN = ("RESTIC_", "BACKUP_", "BITROT_", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")

pytestmark = pytest.mark.skipif(not (shutil.which("restic") and shutil.which("jq")),
                                reason="needs restic and jq")

FAKE_MESSNET = r'''#!/usr/bin/env python3
import json, os, sys
store = os.environ["FAKE_MESSNET_LOG"]
a = sys.argv[1:]
if a[:2] == ["config", "show"]:
    print(json.dumps({"node": "test.node"}))
elif a[:2] == ["state", "update"]:
    pass
elif a[:2] == ["state", "get"]:
    latest = {}
    for line in open(store) if os.path.exists(store) else []:
        e = json.loads(line)
        latest[(e["type"], e["subject"])] = e
    for e in latest.values():
        if e["type"].startswith("restic."):
            print(json.dumps(e))
elif a[:1] == ["emit"]:
    etype, subject = a[1], a[a.index("-s") + 1]
    data = json.load(sys.stdin)
    with open(store, "a") as f:
        f.write(json.dumps({"type": etype, "subject": subject, "time": "T",
                            "data": data}) + "\n")
'''


@pytest.fixture
def world(tmp_path):
    """A HOME with a config, two scratch repos (local and 'remote') and fake messnet."""
    home = tmp_path / "home"
    (home / ".config" / "backup").mkdir(parents=True)
    (home / ".config" / "restic").mkdir(parents=True)
    (home / ".config" / "restic" / "exclude.txt").write_text("*.tmp\n")
    (home / ".config" / "restic" / "exclude-home.txt").write_text("")
    (home / "docs").mkdir()
    (home / "docs" / "a.txt").write_text("hello\n")
    (home / "docs" / "junk.tmp").write_text("skip me\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "messnet").write_text(FAKE_MESSNET)
    (bindir / "messnet").chmod(0o755)
    local, remote = tmp_path / "repoA", tmp_path / "repoB"
    env = {k: v for k, v in os.environ.items() if not k.startswith(CLEAN)}
    env.update(HOME=str(home), PATH=f"{bindir}:{env['PATH']}", PYTHONPATH=str(SRC),
               FAKE_MESSNET_LOG=str(tmp_path / "events.jsonl"))
    for repo in (local, remote):
        subprocess.run(["restic", "init", "-r", str(repo)], check=True, capture_output=True,
                       env={**env, "RESTIC_PASSWORD": "pw"})
    # the legacy script's shell config, and ours
    (home / ".config" / "backup" / HOST).write_text(
        f"RESTIC_REPOSITORY={local}\nRESTIC_PASSWORD_COMMAND='echo pw'\n")
    w = {"home": home, "env": env, "local": local, "remote": remote, "tmp": tmp_path,
         "events": tmp_path / "events.jsonl"}
    write_config(w)
    return w


def write_config(world, backup="", top=""):
    """~/.config/bitrot/config.toml for the scratch repos; BACKUP adds [backup] lines."""
    cfg = world["home"] / ".config" / "bitrot" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f"""{top}
[restic]
repository = "{world['local']}"
password_command = "echo pw"

[backup]
exclude_files = ["~/.config/restic/exclude.txt"]
home_exclude_files = ["~/.config/restic/exclude-home.txt"]
remote_repository = "{world['remote']}"
{backup}
""")


def bitrot(world, *args, env=None):
    return subprocess.run([sys.executable, "-m", "bitrot", "backup", *args],
                          capture_output=True, text=True, env={**world["env"], **(env or {})})


def legacy(world, *args):
    """The legacy script, its hard-coded sftp remote pointed at the scratch 'remote' repo."""
    text = LEGACY.read_text()
    text = re.sub(r'^remote_repo=.*$', f'remote_repo="{world["remote"]}"', text, flags=re.M)
    text = re.sub(r'^remote_opts=\(.*?^\)', 'remote_opts=()', text, flags=re.M | re.S)
    script = world["tmp"] / "legacy-backup"
    script.write_text(text)
    script.chmod(0o755)
    return subprocess.run([str(script), *args], capture_output=True, text=True,
                          env=world["env"])


def snapshots(world, repo, *args):
    out = subprocess.run(["restic", "-r", str(repo), "snapshots", "--json", *args],
                         capture_output=True, text=True, check=True,
                         env={**world["env"], "RESTIC_PASSWORD": "pw"}).stdout
    return json.loads(out)


def events(world):
    if not world["events"].exists():
        return []
    return [json.loads(l) for l in world["events"].read_text().splitlines()]


def shape(evs):
    """What must match between implementations: event order, subjects, results, keys."""
    return [(e["type"], e["subject"], e["data"].get("result"),
             sorted(set(e["data"]) - {"keep_tags", "error_count"})) for e in evs]


def test_full_matches_legacy(world, tmp_path):
    r = legacy(world, "full")
    assert r.returncode == 0, r.stdout + r.stderr
    legacy_events = events(world)
    world["events"].unlink()
    legacy_state = (world["home"] / ".cache/backup/state").read_text().splitlines()

    r = bitrot(world, "full")
    assert r.returncode == 0, r.stdout + r.stderr
    port_events = events(world)
    assert shape(port_events) == shape(legacy_events)
    types = [(e["type"], e["subject"]) for e in port_events]
    assert types == [("restic.forget.v1", "run"), ("restic.commit.v1", "run"),
                     ("restic.commit.v1", "push"), ("restic.status.v1", "backup")]
    push = port_events[2]["data"]
    assert push["snapshots_copied"] == 1          # the legacy run's snapshot was already there
    assert port_events[3]["data"]["result"] == "ok"

    state = (world["home"] / ".cache/bitrot/backup/state").read_text().splitlines()
    assert len(state) == 2
    assert [l.split()[1:3] for l in state[-2:]] == [["local", "ok"], ["push", "ok"]]
    assert (world["home"] / ".cache/bitrot/backup/laststatus").read_text() == "ok"
    log = Path(state[-1].split()[3]).read_text()
    assert "+ restic backup" in log and "push succeeded" in log
    assert "snapshot " in r.stdout and "saved" in r.stdout      # restic-style summary shown

    files = subprocess.run(["restic", "-r", str(world["local"]), "ls", "latest"],
                           capture_output=True, text=True, check=True,
                           env={**world["env"], "RESTIC_PASSWORD": "pw"}).stdout
    assert "docs/a.txt" in files and "junk.tmp" not in files   # exclude files honoured
    assert len(snapshots(world, world["remote"])) == 2


def test_hdd_snapshots_kept_filtered_and_optionally_not_pushed(world):
    env = {**world["env"], "RESTIC_PASSWORD": "pw"}
    src = world["tmp"] / "drive"
    src.mkdir()
    (src / "old.txt").write_text("from an old drive\n")
    for i in range(3):        # more than --keep-last 2 would keep, were they not tagged
        subprocess.run(["restic", "-r", str(world["local"]), "backup", "--host", "D001",
                        "--tag", "hdd", str(src)], check=True, capture_output=True, env=env)
    r = bitrot(world, "run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(snapshots(world, world["local"], "--tag", "hdd")) == 3

    r = bitrot(world, "status")
    assert "D001" not in r.stdout and HOST in r.stdout

    write_config(world, "push_hdd = false")
    r = bitrot(world, "push")
    assert r.returncode == 0, r.stdout + r.stderr
    remote = snapshots(world, world["remote"])
    assert len(remote) == 1 and remote[0]["hostname"] == HOST

    write_config(world)
    r = bitrot(world, "push")
    assert r.returncode == 0
    assert len(snapshots(world, world["remote"], "--tag", "hdd")) == 3


def test_quiet_failure_reports_to_stderr(world):
    world["local"] = world["tmp"] / "missing"
    write_config(world)
    r = bitrot(world, "-q", "run")
    assert r.returncode == 1
    assert r.stdout == ""
    assert "backup: FAILED (log: " in r.stderr
    assert (world["home"] / ".cache/bitrot/backup/laststatus").read_text() == "fail"
    assert events(world)[-1]["data"]["result"] == "fail"


def test_lock_blocks_second_run(world):
    lock = world["home"] / ".cache" / "bitrot" / "backup" / "run.lock"
    lock.parent.mkdir(parents=True)
    with open(lock, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        r = bitrot(world, "run")
    assert r.returncode == 1
    assert "another backup is already running" in r.stdout


def test_probe(world):
    r = bitrot(world, "probe")
    assert "[OK]   local repo" in r.stdout
    assert "[OK]   remote repo" in r.stdout
    assert "[OK]   password command (local) (echo pw) -- returned 2 characters" in r.stdout


def test_no_args_prints_help(world):
    r = bitrot(world)
    assert r.returncode == 0 and "usage: bitrot backup" in r.stderr


def test_config_example_is_valid(world):
    r = bitrot(world, "config")
    cfg = tomllib.loads(r.stdout)
    assert cfg["restic"]["repository"] == "/srv/backups/restic"


def test_full_without_remote_skips_push(world):
    cfg = world["home"] / ".config" / "bitrot" / "config.toml"
    cfg.write_text(cfg.read_text().replace("remote_repository", "#remote_repository"))
    r = bitrot(world, "full")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "not pushing" in r.stdout
    r = bitrot(world, "push")
    assert r.returncode == 1 and "no backup.remote_repository" in r.stdout


def test_extra_paths_and_cache_dir(world):
    for name in ("one", "two"):
        (world["tmp"] / "trees" / name).mkdir(parents=True)
        (world["tmp"] / "trees" / name / "f").write_text(name)
    write_config(world, f'extra_paths = ["{world['tmp']}/trees/*", "~/nope"]\n'
                        'cache_dir = "~/elsewhere"')
    r = bitrot(world, "run")
    assert r.returncode == 0, r.stdout + r.stderr
    paths = sorted(s["paths"][0] for s in snapshots(world, world["local"]))
    assert paths == sorted([str(world["home"]), *(str(world["tmp"] / "trees" / n)
                                                  for n in ("one", "two"))])
    subjects = [e["subject"] for e in events(world) if e["type"] == "restic.commit.v1"]
    assert subjects == ["run", "run/one", "run/two"]
    assert (world["home"] / "elsewhere" / "state").exists()


def test_per_host_settings(world):
    write_config(world, top=f'''[hosts.{HOST}.backup]
keep = {{ last = 1 }}
[hosts.not-{HOST}.backup]
keep = {{ last = 99 }}
''')
    bitrot(world, "run")
    forget = [e for e in events(world) if e["type"] == "restic.forget.v1"][-1]
    assert forget["data"]["keep_policy"] == {"last": 1, "daily": 7, "weekly": 8,
                                             "monthly": 12, "yearly": 10}


FAKE_KEYCTL = r'''#!/bin/sh
case "$1" in
  get_persistent) echo 111 ;;
  search) [ -f "$FAKE_KEY" ] && echo 222 || exit 1 ;;
  pipe) cat "$FAKE_KEY" ;;
esac
'''


def test_keyring_password_reader(world):
    """The default password command, with a fake keyctl (never the real keyring)."""
    bindir = world["tmp"] / "bin"
    (bindir / "keyctl").write_text(FAKE_KEYCTL)
    (bindir / "keyctl").chmod(0o755)
    (bindir / "notify").write_text(f'#!/bin/sh\necho "$1" >> {world["tmp"]}/notes\n')
    (bindir / "notify").chmod(0o755)
    cfg = world["home"] / ".config" / "bitrot" / "config.toml"
    cfg.write_text(f'[restic]\nrepository = "{world["local"]}"\nnotify_command = "notify"\n')
    env = {"FAKE_KEY": str(world["tmp"] / "key")}

    r = bitrot(world, "password", env=env)
    assert r.returncode == 1 and "not primed" in r.stderr
    assert "not primed" in (world["tmp"] / "notes").read_text()

    (world["tmp"] / "key").write_text("pw\nmetadata\n")
    r = bitrot(world, "password", env=env)
    assert r.returncode == 0 and r.stdout == "pw"
    # what restic runs by default: the standalone script, needing no PYTHONPATH
    script = SRC / "bitrot" / "keyring_password.py"
    r = subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                       env={**world["env"], **env, "PYTHONPATH": ""})
    assert r.returncode == 0 and r.stdout == "pw", r.stderr
    r = bitrot(world, "probe", env=env)
    assert "[OK]   password command (local)" in r.stdout and "keyring_password.py" in r.stdout
    assert "[OK]   local repo" in r.stdout


def test_scripts_backup_wrapper_runs_full(world):
    """A symlinked scripts/backup runs the source tree it lives in."""
    wrapper = Path(__file__).parents[1] / "scripts" / "backup"
    link = world["tmp"] / "bin" / "backup"
    link.symlink_to(wrapper)
    env = {k: v for k, v in world["env"].items() if k != "PYTHONPATH"}
    r = subprocess.run([str(link), "full"], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "push succeeded" in r.stdout
    assert len(snapshots(world, world["remote"])) == 1
