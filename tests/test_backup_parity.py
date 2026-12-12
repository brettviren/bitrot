"""The Python event builders must produce what the legacy bash/jq functions did.

Real restic output is generated once in a scratch repository and fed to both the
legacy functions (sourced from tests/legacy/backup.sh) and their ports.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from bitrot import backup

LEGACY = Path(__file__).parent / "legacy" / "backup.sh"

pytestmark = pytest.mark.skipif(not (shutil.which("restic") and shutil.which("jq")
                                     and shutil.which("bash")),
                                reason="needs restic, jq and bash")


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("RESTIC_") and k != "XDG_CACHE_HOME"}
    env.update(extra)
    return env


@pytest.fixture(scope="session")
def legacy_funcs(tmp_path_factory):
    """The legacy script without its argc dispatch, so its functions can be sourced."""
    text = LEGACY.read_text()
    text = text[:text.index("# ---- dispatch")]
    p = tmp_path_factory.mktemp("legacy") / "funcs.sh"
    p.write_text(text)
    return p


def bash(funcs, body, env, *args):
    r = subprocess.run(["bash", "-c", f'source "{funcs}"\n{body}', "bash", *args],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture(scope="session")
def outputs(tmp_path_factory):
    """Real restic outputs: backups (ok, partial, fatal), forget, copy (ok, fail)."""
    d = tmp_path_factory.mktemp("restic")
    env = clean_env(RESTIC_PASSWORD="pw", RESTIC_FROM_PASSWORD="pw",
                    RESTIC_CACHE_DIR=str(d / "cache"),
                    RESTIC_REPOSITORY=str(d / "repoA"))

    def restic(*args, repo=None):
        e = dict(env)
        if repo:
            e["RESTIC_REPOSITORY"] = str(repo)
        r = subprocess.run(["restic", *args], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=e)
        return r.returncode, r.stdout.decode()

    restic("init", repo=d / "repoA")
    restic("init", repo=d / "repoB")
    src = d / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("alpha\n")
    (src / "sub" / "b.txt").write_text("beta\n" * 1000)
    out = {"env": env, "dir": d}
    out["backup_ok"] = restic("backup", "--json", str(src))
    (src / "c.txt").write_text("more\n")
    (src / "secret").write_text("x")
    (src / "secret").chmod(0)
    (src / "lockeddir").mkdir()
    (src / "lockeddir").chmod(0)
    out["backup_partial"] = restic("backup", "--json", str(src))
    (src / "secret").chmod(0o644)
    (src / "lockeddir").chmod(0o755)
    out["backup_fatal"] = restic("backup", "--json", str(d / "does-not-exist"))
    out["backup_norepo"] = restic("backup", "--json", str(src), repo=d / "nope")
    restic("backup", "--json", "--tag", "hdd", "--host", "D001", str(src))
    out["forget"] = restic("forget", "--prune", "--keep-last", "1", "--keep-tag", "hdd")
    rc, text = restic("copy", "--from-repo", str(d / "repoA"), repo=d / "repoB")
    out["copy_ok"] = (rc, text)
    out["copy_fail"] = restic("copy", "--from-repo", str(d / "repoA"), repo=d / "missing")
    return out


def test_outputs_cover_cases(outputs):
    assert outputs["backup_ok"][0] == 0
    assert outputs["backup_partial"][0] == 3
    assert outputs["backup_fatal"][0] not in (0, 3)
    assert outputs["copy_ok"][0] == 0 and "saved" in outputs["copy_ok"][1]
    assert outputs["copy_fail"][0] != 0


@pytest.mark.parametrize("case", ["backup_ok", "backup_partial", "backup_fatal", "backup_norepo"])
def test_commit_backup_json(legacy_funcs, outputs, tmp_path, case):
    rc, text = outputs[case]
    f = tmp_path / "out"
    f.write_text(text)
    repo = "rest:https://user:secret@example.org/repo"
    args = [str(rc), str(f), "/home/x", "2026-01-01T00:00:00-05:00",
            "2026-01-01T00:01:00-05:00", "60.5"]
    legacy = json.loads(bash(legacy_funcs, '_commit_backup_json "$@"',
                             clean_env(RESTIC_REPOSITORY=repo), *args))
    port = backup.commit_backup_json(rc, text, "/home/x", args[3], args[4], 60.5, repo)
    assert port == legacy


@pytest.mark.parametrize("case", ["backup_ok", "backup_partial", "backup_fatal"])
def test_show_backup(legacy_funcs, outputs, tmp_path, case):
    f = tmp_path / "out"
    f.write_text(outputs[case][1])
    legacy = bash(legacy_funcs, '_show_backup "$1"', clean_env(), str(f))
    assert backup.show_backup(outputs[case][1]) == legacy.rstrip("\n")


@pytest.mark.parametrize("case", ["forget"])
def test_forget_json(legacy_funcs, outputs, tmp_path, case):
    rc, text = outputs[case]
    f = tmp_path / "out"
    f.write_text(text)
    repo = "/srv/x/restic"
    legacy = json.loads(bash(legacy_funcs, 'restic_out="$1"; shift; _forget_json "$@"',
                             clean_env(RESTIC_REPOSITORY=repo), str(f), str(rc),
                             "S", "E", "1.25"))
    port = backup.forget_json(rc, text, "S", "E", 1.25, repo)
    assert port.pop("keep_tags") == ["hdd"]          # new: reported beside keep_policy
    assert port == legacy


def test_forget_json_failure(legacy_funcs, tmp_path):
    text = "Fatal: unable to open config file: stat /nope/config: no such file or directory\n"
    f = tmp_path / "out"
    f.write_text(text)
    legacy = json.loads(bash(legacy_funcs, 'restic_out="$1"; shift; _forget_json "$@"',
                             clean_env(RESTIC_REPOSITORY="/nope"), str(f), "1", "S", "E", "0.1"))
    port = backup.forget_json(1, text, "S", "E", 0.1, "/nope")
    port.pop("keep_tags")
    assert port == legacy


@pytest.mark.parametrize("case", ["copy_ok", "copy_fail"])
def test_commit_copy_json(legacy_funcs, outputs, tmp_path, case):
    rc, text = outputs[case]
    f = tmp_path / "out"
    f.write_text(text)
    d = outputs["dir"]
    env = dict(outputs["env"], RESTIC_REPOSITORY=str(d / "repoA"))
    remote = str(d / "repoB")
    legacy = json.loads(bash(legacy_funcs,
                             'restic_out="$1"; remote_repo="$2"; shift 2; _commit_copy_json "$@"',
                             env, str(f), remote, str(rc), "S", "E", "2.5"))
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        port = backup.commit_copy_json(rc, text, "S", "E", 2.5, remote, str(d / "repoA"))
    finally:
        os.environ.clear()
        os.environ.update(old)
    assert port == legacy
    if case == "copy_ok":
        assert port["snapshots_copied"] >= 1 and port["total_files_processed"] > 0


EVENTS = [
    {"type": "restic.commit.v1", "subject": "run", "time": "T1",
     "data": {"result": "ok", "method": "backup", "repository": "/r", "location": "local",
              "snapshot_id": "abc", "data_added": 5, "files_new": 3, "duration": 1.5}},
    {"type": "restic.commit.v1", "subject": "push", "time": "T2",
     "data": {"result": "fail", "method": "copy", "repository": "sftp:x", "location": "remote",
              "exit_code": 1, "error": "boom"}},
    {"type": "restic.commit.v1", "subject": "run", "time": "T3",
     "data": {"result": "partial", "exit_code": 3, "error": "unreadable"}},
    {"type": "restic.forget.v1", "subject": "run", "time": "T4",
     "data": {"result": "ok", "snapshots_removed": 2, "prune": True}},
    {"type": "restic.prime.v1", "subject": "local", "time": "T5", "data": {"result": "ok"}},
    {"type": "restic.commit.v1", "subject": None, "time": "T6", "data": {"result": "fail"}},
]


@pytest.mark.parametrize("events", [EVENTS, EVENTS[:1], EVENTS[3:4], []])
def test_status_json(legacy_funcs, tmp_path, events):
    ev = tmp_path / "events"
    ev.write_text("".join(json.dumps(e) + "\n" for e in events))
    out = tmp_path / "emitted"
    body = f"""
events_on=1
messnet() {{
  case "$1 $2" in
    "config show") echo '{{"node": "n"}}' ;;
    "state update") : ;;
    "state get") cat "{ev}" ;;
    "emit "*) cat > "{out}" ;;
  esac
}}
timeout() {{ shift; "$@"; }}
_prime_json() {{ echo '{{"local":{{"primed":false}}}}'; }}
_emit_status
"""
    bash(legacy_funcs, body, clean_env())
    legacy = json.loads(out.read_text())
    port = backup.status_json(events, {"local": {"primed": False}})
    assert port == legacy


@pytest.mark.parametrize("repo", ["/srv/x", "local:/srv/x", "sftp:u@h:/p",
                                  "rest:https://u:pw@h:8000/r/", "s3:https://k@s3/b"])
def test_repo_helpers(legacy_funcs, repo):
    out = bash(legacy_funcs, '_repo_public "$1"; _repo_location "$1"', clean_env(), repo)
    pub, loc = out.splitlines()
    assert backup.repo_public(repo) == pub
    assert backup.repo_location(repo) == loc


@pytest.mark.parametrize("raw", ["3d", "12h", "45m", "30", "2w", "perm", "expd", "", "9x"])
def test_timeout_seconds(legacy_funcs, raw):
    r = subprocess.run(["bash", "-c", f'source "{legacy_funcs}"; _timeout_seconds "$1"',
                        "bash", raw], capture_output=True, text=True, env=clean_env())
    legacy = int(r.stdout) if r.returncode == 0 else None
    assert backup.timeout_seconds(raw) == legacy
