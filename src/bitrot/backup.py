"""bitrot backup - restic backups for this host (@@host@@).

`run` prunes the repository by the retention policy and backs up $HOME (plus
any backup.extra_paths), `push` copies the snapshots to a remote repository,
and `full` does both; meant for a nightly timer.  Settings come from
~/.config/bitrot/config.toml (`bitrot config --example`).

Commands that need the restic password (run, push, full, snapshots, probe,
status) first try to refresh it implicitly as `prime` does, but only when
gpg-agent already has the key cached; this never prompts.  `run` and `push`
write a timestamped log to the cache directory.  If the `messnet` command is
installed, what happens is also reported as restic.* events.

Snapshots tagged `hdd` (made by `bitrot hdd save`) share the repository: the
retention policy never removes them (--keep-tag hdd), `status`/`snapshots`
show only this host's own snapshots, and `push` copies them to the remote
unless backup.push_hdd is false.
"""

import argparse
import datetime as dt
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import config as bconfig

HOME = Path.home()
HOST = bconfig.hostname()


def set_cache_dir(path):
    """Where logs, run state, the run lock and the password markers live."""
    global CACHE_DIR, STATE_FILE, MARKER_FILE, PASSWORD_EXPIRY_FILE, LOCK_FILE
    CACHE_DIR = Path(path)
    STATE_FILE = CACHE_DIR / "state"
    MARKER_FILE = CACHE_DIR / "laststatus"
    PASSWORD_EXPIRY_FILE = CACHE_DIR / "password-expiry"
    LOCK_FILE = CACHE_DIR / "run.lock"


set_cache_dir(bconfig.cache_home() / "bitrot" / "backup")

KEEP_POLICY = list(bconfig.defaults()["backup"]["keep"].items())
KEEP_ORDER = ["last", "hourly", "daily", "weekly", "monthly", "yearly"]
HDD_TAG = "hdd"                  # snapshots made by `bitrot hdd save`
KEEP_TAGS = [HDD_TAG]            # never removed by the retention policy

KEY_DESC = {"local": "restic-backup-password", "remote": "restic-backup-password-remote"}
DEFAULT_TTL = bconfig.defaults()["restic"]["prime_ttl"]

# A standalone script, so it works as RESTIC_PASSWORD_COMMAND whether or not
# the package is importable from the interpreter restic happens to start.
KEYRING_READER = Path(__file__).resolve().parent / "keyring_password.py"


def keyring_password_command(which="local"):
    cmd = shlex.join([sys.executable, str(KEYRING_READER)])
    return cmd + " remote" if which == "remote" else cmd


# ======================================================================
# configuration

class Config:
    """The [restic] and [backup] settings for this host (see bitrot.config).
    load() also exports what restic needs (RESTIC_REPOSITORY,
    RESTIC_PASSWORD_COMMAND, restic.env) and prepends restic.path to $PATH."""

    def __init__(self, path=None, settings=None):
        self._path = Path(path) if path else None
        self.s = settings
        self.loaded = False

    @property
    def path(self):
        return self.s.path if self.s is not None else (self._path or bconfig.config_path())

    def settings(self):
        if self.s is None:
            try:
                self.s = bconfig.load(self._path)
            except bconfig.ConfigError as e:
                print(f"bitrot: {e}", file=sys.stderr)
                raise SystemExit(1)
        return self.s

    def load(self):
        """Return True if a repository is configured."""
        s = self.settings()
        r, b = s["restic"], s["backup"]
        if r["path"]:
            dirs = [str(bconfig.expand(d)) for d in r["path"]]
            os.environ["PATH"] = os.pathsep.join([*dirs, os.environ.get("PATH", "")])
        if r["repository"]:
            os.environ["RESTIC_REPOSITORY"] = str(bconfig.expand(r["repository"])) \
                if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", r["repository"]) else r["repository"]
        os.environ["RESTIC_PASSWORD_COMMAND"] = (
            bconfig.expand_command(r["password_command"])
            or os.environ.get("RESTIC_PASSWORD_COMMAND") or keyring_password_command())
        os.environ.update(r["env"])
        set_cache_dir(bconfig.expand(b["cache_dir"]))
        self.loaded = True
        return bool(self.repository)

    def restic(self, key):
        return self.settings()["restic"][key]

    def backup(self, key):
        return self.settings()["backup"][key]

    @property
    def repository(self):
        return os.environ.get("RESTIC_REPOSITORY", "")

    @property
    def password_command(self):
        return os.environ["RESTIC_PASSWORD_COMMAND"]

    @property
    def remote_password_command(self):
        if self.backup("remote_password_command"):
            return bconfig.expand_command(self.backup("remote_password_command"))
        if self.backup("remote_pass_entry"):
            return keyring_password_command("remote")
        return self.password_command

    @property
    def remote_repository(self):
        return self.backup("remote_repository")

    @property
    def remote_opts(self):
        """restic options for the remote: an sftp.command when backup.ssh_command is set
        (e.g. a helper that finds a working key when a timer has no ssh-agent)."""
        ssh = self.backup("ssh_command")
        m = re.match(r"sftp:([^:/]+):", self.remote_repository)
        if not (ssh and m):
            return []
        return ["-o", f"sftp.command={bconfig.expand_command(ssh)} -o ServerAliveInterval=60 "
                      f"-o ServerAliveCountMax=240 {m.group(1)} -s sftp"]

    @property
    def keep_policy(self):
        keep = self.backup("keep")
        return sorted(keep.items(), key=lambda kv: (KEEP_ORDER.index(kv[0])
                                                    if kv[0] in KEEP_ORDER else 99, kv[0]))

    def paths(self, key):
        """A [backup] list of paths, with ~/$VARS expanded."""
        return [bconfig.expand(x) for x in self.backup(key)]

    def extra_trees(self):
        """backup.extra_paths, globs expanded; missing ones are skipped (as before)."""
        out = []
        for pat in self.backup("extra_paths"):
            pat = str(bconfig.expand(pat))
            hits = sorted(glob.glob(pat)) if glob.has_magic(pat) else [pat]
            out += [Path(h) for h in hits if os.path.exists(h)]
        return out

    @property
    def events_wanted(self):
        return self.backup("messnet")

    def read_password(self, which="local"):
        """Run the password command (as restic would) and return the password."""
        cmd = self.password_command if which == "local" else self.remote_password_command
        r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)
        if r.returncode or not r.stdout:
            raise RuntimeError(f"password command failed ({cmd}): {r.stderr.strip()}")
        return r.stdout.splitlines()[0]


# ======================================================================
# small helpers

def now_iso():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def iso_from_epoch(t):
    return dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def elapsed(t0):
    return round(time.time() - t0, 3)


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def repo_public(repo):
    """A repository name without any password (rest:https://u:pw@h/ -> rest:https://u@h/)."""
    return re.sub(r"(://[^/@:]*):[^/@]*@", r"\1@", repo, count=1)


def repo_location(repo):
    """local: a path on this host; remote: any backend with a scheme (sftp:, rest:, ...)."""
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", repo) and not repo.startswith("local:"):
        return "remote"
    return "local"


_restic_version = None


def restic_version():
    global _restic_version
    if _restic_version is None:
        try:
            out = subprocess.run(["restic", "version"], capture_output=True, text=True).stdout
            _restic_version = out.split()[1] if len(out.split()) > 1 else ""
        except OSError:
            _restic_version = ""
    return _restic_version


def restic_error_text(out, rc):
    """What went wrong, from restic's output: its error/fatal lines, else its last line."""
    errs = sorted({l for l in out.splitlines() if re.match(r"(?i)^(error|fatal)", l)})[:3]
    if errs:
        return "; ".join(errs)
    lines = [l for l in out.splitlines() if l.strip()]
    return lines[-1] if lines else f"restic exited with status {rc}"


def json_messages(out):
    """Objects among the lines of restic --json output."""
    msgs = []
    for line in out.splitlines():
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict):
            msgs.append(v)
    return msgs


def jqnum(x):
    """Format a number the way jq prints it."""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x)


def timeout_seconds(raw):
    """Seconds from a /proc/keys timeout column ("3d", "12h", "45m", "30", "perm", "expd")."""
    if raw in ("perm", "", None):
        return None
    if raw == "expd":
        return 0
    m = re.fullmatch(r"(\d+)([a-zA-Z]?)", raw)
    if not m:
        return None
    mult = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1, "": 1}.get(m.group(2))
    return int(m.group(1)) * mult if mult else None


# ======================================================================
# kernel keyring (where `prime` caches the passwords)

def keyctl(*args, input=None):
    return subprocess.run(["keyctl", *args], capture_output=True, text=True, input=input)


def persistent_keyring():
    r = keyctl("get_persistent", "@s")
    return r.stdout.strip() if r.returncode == 0 else None


def key_id(keyring, desc):
    r = keyctl("search", keyring, "user", desc)
    return r.stdout.strip() if r.returncode == 0 else None


def key_timeout_raw(kid):
    want = f"{int(kid):08x}"
    try:
        for line in Path("/proc/keys").read_text().splitlines():
            f = line.split()
            if f and f[0] == want:
                return f[3]
    except OSError:
        pass
    return ""


def expiry_file(name):
    return PASSWORD_EXPIRY_FILE if name == "local" else Path(f"{PASSWORD_EXPIRY_FILE}-remote")


def key_json(desc, expfile=None):
    """The cached password's state, as the restic.status.v1 'prime' entries."""
    kr = persistent_keyring()
    if not kr:
        return {"primed": False, "error": "persistent keyring unavailable"}
    kid = key_id(kr, desc)
    if not kid:
        return {"primed": False}
    now = int(time.time())
    try:
        exp = int(Path(expfile).read_text().strip()) if expfile else 0
    except (OSError, ValueError):
        exp = 0
    if exp > now:
        return {"primed": True, "ttl_remaining": exp - now, "expires": iso_from_epoch(exp)}
    secs = timeout_seconds(key_timeout_raw(kid))
    if secs is not None:
        return {"primed": True, "ttl_remaining": secs}
    return {"primed": True}


# ======================================================================
# messnet event data (schemas: messnet's src/messnet/schemas/restic.*.json)

def show_backup(out):
    """restic `backup --json` output as the text restic itself would print."""
    msgs = []
    for line in out.splitlines():
        try:
            msgs.append(json.loads(line))
        except ValueError:
            msgs.append(line)
    lines = [m for m in msgs if isinstance(m, str)]
    lines += sorted({f"error: {m['error']['message']}" for m in msgs
                     if isinstance(m, dict) and m.get("message_type") == "error"})
    for m in msgs:
        if isinstance(m, dict) and m.get("message_type") == "summary":
            dur = round(m["total_duration"] * 100) / 100
            lines += [
                f"Files:       {m['files_new']} new, {m['files_changed']} changed, "
                f"{m['files_unmodified']} unmodified",
                f"Dirs:        {m['dirs_new']} new, {m['dirs_changed']} changed, "
                f"{m['dirs_unmodified']} unmodified",
                f"Added to the repository: {m['data_added']} bytes "
                f"({m['data_added_packed']} stored)",
                f"processed {m['total_files_processed']} files, "
                f"{m['total_bytes_processed']} bytes in {jqnum(dur)}s",
                f"snapshot {m['snapshot_id'][:8]} saved",
            ]
    lines += [m["message"].rstrip("\n") for m in msgs
              if isinstance(m, dict) and m.get("message_type") == "exit_error"]
    return "\n".join(lines)


SUMMARY_KEYS = ("snapshot_id", "files_new", "files_changed", "files_unmodified", "dirs_new",
                "dirs_changed", "dirs_unmodified", "data_blobs", "tree_blobs", "data_added",
                "data_added_packed", "total_files_processed", "total_bytes_processed")


def commit_backup_json(rc, out, path, start, end, secs, repository):
    """restic.commit.v1 data for a `restic backup --json` run (stdout+stderr in OUT)."""
    repo = repo_public(repository)
    msgs = json_messages(out)
    s = ([m for m in msgs if m.get("message_type") == "summary"] or [{}])[-1]
    errs = [m for m in msgs if m.get("message_type") == "error"]
    x = ([m for m in msgs if m.get("message_type") == "exit_error"] or [{}])[-1]
    why = []
    if x.get("message"):
        why.append(x["message"].rstrip("\n").replace("\n", " "))
    why += sorted({e["error"]["message"] for e in errs})[:3]
    d = {"result": "ok" if rc == 0 else "partial" if rc == 3 else "fail",
         "method": "backup", "repository": repo, "location": repo_location(repo),
         "paths": [path], "exit_code": rc,
         "started": s.get("backup_start") or start, "ended": s.get("backup_end") or end,
         "duration": s.get("total_duration") or secs}
    if restic_version():
        d["restic_version"] = restic_version()
    d.update({k: v for k, v in s.items() if k in SUMMARY_KEYS})
    if rc != 0:
        d["error"] = ("; ".join(why) if why else restic_error_text(out, rc))[:1000]
    if errs:
        d["error_count"] = len({json.dumps(e.get("item"), sort_keys=True) for e in errs})
    return d


def parse_copy_output(out):
    """Snapshots `restic copy` reports: 'snapshot SRC of [...]', 'N / N packs copied',
    then 'snapshot NEW saved'."""
    snaps, src, packs = [], "", ""
    for line in out.replace("\r", "\n").splitlines():
        if m := re.match(r"^snapshot ([0-9a-f]+) of \[", line):
            src = m.group(1)
        if m := re.search(r"[0-9]+ / ([0-9]+) packs copied", line):
            packs = m.group(1)
        if m := re.match(r"^snapshot ([0-9a-f]+) saved", line):
            e = {"id": m.group(1)}
            if src:
                e["source_id"] = src
            if packs:
                e["packs"] = int(packs)
            snaps.append(e)
            src, packs = "", ""
    return snaps


def copy_stats(snaps):
    """Files and bytes of the copied snapshots, from their summaries in the source repo."""
    ids = [s["source_id"] for s in snaps if "source_id" in s]
    try:
        out = subprocess.run(["restic", "snapshots", "--json"], capture_output=True,
                             text=True, timeout=120).stdout
        sums = [s["summary"] for s in json.loads(out)
                if s.get("short_id") in ids and s.get("summary")]
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return {}
    if not sums:
        return {}

    def add(key):
        vals = [s.get(key) for s in sums if s.get(key) is not None]
        return sum(vals) if vals else None
    return {"total_files_processed": add("total_files_processed"),
            "total_bytes_processed": add("total_bytes_processed")}


def commit_copy_json(rc, out, start, end, secs, repository, source, stats=None):
    """restic.commit.v1 data for a `restic copy` run."""
    repo, src = repo_public(repository), repo_public(source)
    snaps = parse_copy_output(out)
    if stats is None:
        stats = copy_stats(snaps) if rc == 0 and snaps else {}
    d = {"result": "ok" if rc == 0 else "fail", "method": "copy", "repository": repo,
         "location": repo_location(repo), "source_repository": src,
         "snapshots_copied": len(snaps), "snapshots": snaps, "exit_code": rc,
         "started": start, "ended": end, "duration": secs}
    if restic_version():
        d["restic_version"] = restic_version()
    d.update(stats)
    if rc != 0:
        d["error"] = restic_error_text(out, rc)[:1000]
    return d


def forget_json(rc, out, start, end, secs, repository, keep=None):
    """restic.forget.v1 data for a `forget --prune` run."""
    repo = repo_public(repository)
    kept = sum(int(m.group(1)) for m in re.finditer(r"(?m)^keep ([0-9]+) snapshots?:", out))
    removed = sum(int(m.group(1)) for m in re.finditer(r"(?m)^remove ([0-9]+) snapshots?:", out))
    d = {"result": "ok" if rc == 0 else "fail", "repository": repo,
         "location": repo_location(repo), "prune": True,
         "keep_policy": dict(keep or KEEP_POLICY), "keep_tags": list(KEEP_TAGS), "exit_code": rc,
         "started": start, "ended": end, "duration": secs}
    if restic_version():
        d["restic_version"] = restic_version()
    if rc == 0:
        d.update(snapshots_kept=kept, snapshots_removed=removed)
    else:
        d["error"] = restic_error_text(out, rc)[:1000]
    return d


OUTCOME_KEYS = ("method", "location", "repository", "snapshot_id", "snapshots_copied",
                "snapshots_removed", "total_files_processed", "total_bytes_processed",
                "data_added", "duration", "exit_code", "error")


def status_json(events, prime):
    """restic.status.v1 data from messnet's latest restic.* events (one per stream)."""
    def outcome(e):
        data = e.get("data") or {}
        o = {"result": data.get("result"), "time": e.get("time")}
        o.update({k: v for k, v in data.items() if k in OUTCOME_KEYS})
        return o

    def stream(t):
        return {e["subject"]: outcome(e) for e in events
                if e.get("type") == t and e.get("subject") is not None}
    commits, forget = stream("restic.commit.v1"), stream("restic.forget.v1")
    results = [o["result"] for o in [*commits.values(), *forget.values()]]
    result = ("unknown" if not results else "fail" if "fail" in results
              else "partial" if "partial" in results else "ok")
    d = {"result": result, "commits": commits, "prime": prime}
    if forget:
        d["forget"] = forget
    return d


def decode_json_stream(text):
    vals, dec, i = [], json.JSONDecoder(), 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return vals
        v, i = dec.raw_decode(text, i)
        vals.append(v)


# ======================================================================
# a run of the tool: output/log handling, events, locking

class Session:
    def __init__(self, cfg, quiet=False):
        self.cfg = cfg
        self.quiet = quiet
        self.log_file = None
        self.real_err = sys.stderr
        self._threads = []
        self._lock_fd = None
        self.prime_implicit = False

    # ---- output
    def log_setup(self):
        """Send everything (ours and restic's) to a log file, and also the
        terminal unless --quiet."""
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.log_file = CACHE_DIR / time.strftime("%Y%m%d-%H%M%S.log")
        sys.stdout.flush()
        sys.stderr.flush()
        out_fd, err_fd = os.dup(1), os.dup(2)
        self.real_err = os.fdopen(err_fd, "w", buffering=1)
        logfd = os.open(self.log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        if self.quiet:
            os.dup2(logfd, 1)
            os.dup2(logfd, 2)
        else:
            for fd, real in ((1, out_fd), (2, err_fd)):
                r, w = os.pipe()
                t = threading.Thread(target=_tee, args=(r, real, logfd), daemon=True)
                t.start()
                os.dup2(w, fd)
                os.close(w)
                self._threads.append(t)
        log(f"logging to {self.log_file}")

    def close(self):
        if not self._threads:
            return
        sys.stdout.flush()
        sys.stderr.flush()
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.dup2(null, 2)
        for t in self._threads:
            t.join(timeout=10)

    def write_marker(self, rc):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        MARKER_FILE.write_text("ok" if rc == 0 else "fail")

    def report_failure(self, rc):
        """Write the ok/fail marker; under --quiet, put a failure summary where cron sees it."""
        self.write_marker(rc)
        if rc != 0 and self.quiet:
            print(f"backup: FAILED (log: {self.log_file})", file=self.real_err)
            try:
                lines = Path(self.log_file).read_text(errors="replace").splitlines()
            except OSError:
                lines = []
            errs = sorted(l for l in lines if re.match(r"(?i)^(error|fatal)", l))
            if errs:
                counts = {}
                for l in errs:
                    counts[l] = counts.get(l, 0) + 1
                for l, n in counts.items():
                    print(f"{n:7d} {l}", file=self.real_err)
            else:
                print("\n".join(lines[-20:]), file=self.real_err)
        return rc

    def record_state(self, phase, rc):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
        with open(STATE_FILE, "a") as f:
            f.write(f"{stamp} {phase} {'ok' if rc == 0 else 'fail'} {self.log_file or ''}\n")

    # ---- locking (one backup at a time; released automatically if we die)
    def lock(self):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            log("another backup is already running; exiting")
            if self.quiet:
                print("backup: another backup is already running; exiting", file=self.real_err)
            raise SystemExit(1)
        self._lock_fd = fd
        log("grabbed lock")

    # ---- events
    @property
    def events_on(self):
        return self.cfg.events_wanted and shutil.which("messnet") is not None

    def emit(self, etype, subject, data):
        """Send one event; failures are logged, never fatal."""
        if not self.events_on:
            return
        if not data:
            log(f"no data for {etype} event; not reported")
            return
        try:
            r = subprocess.run(["messnet", "emit", etype, "-P", "backup", "-s", subject,
                                "-d", "-"], input=json.dumps(data, separators=(",", ":")),
                               text=True, timeout=60)
            ok = r.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            ok = False
        if not ok:
            log(f"messnet emit {etype} ({subject}) failed; continuing")

    def prime_json(self):
        d = {"local": key_json(KEY_DESC["local"], expiry_file("local"))}
        if self.cfg.backup("remote_pass_entry"):
            d["remote"] = key_json(KEY_DESC["remote"], expiry_file("remote"))
        return d

    def emit_status(self):
        """restic.status.v1: newest commit/forget event per stream, plus the password cache."""
        if not self.events_on:
            return
        try:
            conf = json.loads(subprocess.run(["messnet", "config", "show"], capture_output=True,
                                             text=True).stdout or "{}")
        except ValueError:
            conf = {}
        node = conf.get("node")
        if not node:
            log("cannot tell the messnet node name; status not reported")
            return
        subprocess.run(["messnet", "state", "update"], capture_output=True)
        r = subprocess.run(["messnet", "state", "get", "restic.*", "-o", node,
                            "--format", "json"], capture_output=True, text=True)
        if r.returncode:
            log("cannot read messnet state; status not reported")
            return
        try:
            events = [e for e in decode_json_stream(r.stdout) if isinstance(e, dict)]
            data = status_json(events, self.prime_json())
        except (ValueError, KeyError, TypeError):
            data = None
        self.emit("restic.status.v1", "backup", data)

    # ---- restic
    def run_restic(self, args, env=None):
        """Run restic, showing its output (and logging it), and return (rc, output)."""
        log("+ restic " + " ".join(args))
        sys.stdout.flush()
        p = subprocess.Popen(["restic", *args], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env={**os.environ, **(env or {})})
        chunks = []
        while chunk := p.stdout.read1(65536):
            sys.stdout.buffer.write(chunk)
            sys.stdout.flush()
            chunks.append(chunk)
        rc = p.wait()
        return rc, b"".join(chunks).decode("utf-8", "replace")

    def run_forget(self):
        start, t0 = now_iso(), time.time()
        # wait (rather than fail) if e.g. a long `bitrot hdd save` holds a lock
        args = ["forget", "--prune", "--retry-lock", self.cfg.backup("retry_lock")]
        for k, v in self.cfg.keep_policy:
            args += [f"--keep-{k}", str(v)]
        for tag in KEEP_TAGS:
            args += ["--keep-tag", tag]
        rc, out = self.run_restic(args)
        self.emit("restic.forget.v1", "run",
                  forget_json(rc, out, start, now_iso(), elapsed(t0), self.cfg.repository,
                              self.cfg.keep_policy))
        return rc

    def run_backup(self, subject, path, opts):
        """`restic backup PATH`, shown as restic's usual text, reported as restic.commit.v1."""
        log(f"+ restic backup {' '.join(opts)} {path}")
        start, t0 = now_iso(), time.time()
        r = subprocess.run(["restic", "backup", "--json", *opts, str(path)],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = r.stdout.decode("utf-8", "replace")
        text = show_backup(out)
        if text:
            print(text, flush=True)
        self.emit("restic.commit.v1", subject,
                  commit_backup_json(r.returncode, out, str(path), start, now_iso(),
                                     elapsed(t0), self.cfg.repository))
        return r.returncode

    # ---- password priming
    def pass_show(self, entry):
        """`pass ENTRY`; in implicit mode never prompt (gpg fails if the key isn't cached)."""
        if self.prime_implicit:
            env = {**os.environ, "PASSWORD_STORE_GPG_OPTS":
                   (os.environ.get("PASSWORD_STORE_GPG_OPTS", "") + " --pinentry-mode error")}
            try:
                r = subprocess.run(["pass", entry], env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, timeout=30)
            except subprocess.TimeoutExpired:
                return None
        else:
            r = subprocess.run(["pass", entry], stdout=subprocess.PIPE, text=True)
        return r.stdout if r.returncode == 0 else None

    def prime_fail(self, name, msg, event_msg=None):
        if self.prime_implicit:
            return 1
        print(msg, file=sys.stderr)
        self.emit("restic.prime.v1", name, {"result": "fail", "error": event_msg or msg})
        return 1

    def prime_one(self, name, entry, ttl):
        desc = KEY_DESC[name]
        raw = self.pass_show(entry)
        if raw is None:
            return self.prime_fail(name, f"failed to read '{entry}' from pass",
                                   "failed to read the password from pass")
        # pass entries often carry metadata after the first line
        pw = raw.split("\n", 1)[0]
        if not pw:
            return self.prime_fail(name, f"pass returned an empty password for '{entry}'",
                                   "pass returned an empty password")
        kr = persistent_keyring()
        if not kr:
            return self.prime_fail(name, "cannot access persistent keyring")
        old = key_id(kr, desc)
        if old:
            keyctl("unlink", old, kr)
        kid = keyctl("padd", "user", desc, kr, input=pw).stdout.strip()
        keyctl("timeout", kid, str(ttl))
        exp = int(time.time()) + ttl
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        expiry_file(name).write_text(f"{exp}\n")
        (CACHE_DIR / f"password-warned-{name}").unlink(missing_ok=True)
        if not self.prime_implicit:
            print(f"primed {desc}; valid {ttl // 86400} day(s), until "
                  f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(exp))}")
        self.emit("restic.prime.v1", name, {"result": "ok", "ttl": ttl,
                                            "expires": iso_from_epoch(exp)})
        return 0

    def prime(self, ttl):
        entry, remote = self.cfg.restic("pass_entry"), self.cfg.backup("remote_pass_entry")
        if not entry:
            return self.prime_fail(
                "local", f"restic.pass_entry must be set in {self.cfg.path} "
                "(the 'pass' entry holding the restic password)", "restic.pass_entry is not set")
        rc = self.prime_one("local", entry, ttl)
        if remote:
            rc |= self.prime_one("remote", remote, ttl)
        return rc

    def auto_prime(self):
        """Refresh the cached password(s) if gpg-agent can decrypt without prompting."""
        if not self.cfg.restic("pass_entry") or not shutil.which("pass"):
            return
        self.prime_implicit = True
        try:
            ok = self.prime(self.cfg.restic("prime_ttl")) == 0
        finally:
            self.prime_implicit = False
        log("implicit prime: ok" if ok else
            "implicit prime: not done (pass could not decrypt without prompting)")


def _tee(r, outfd, logfd):
    while chunk := os.read(r, 65536):
        for fd in (outfd, logfd):
            mv = memoryview(chunk)
            while mv:
                try:
                    mv = mv[os.write(fd, mv):]
                except OSError:
                    break


# ======================================================================
# the work

def do_local(s):
    rc = 0
    if s.run_forget():
        rc = 1
    common = [x for f in s.cfg.paths("exclude_files") for x in ("--exclude-file", str(f))]
    home = [x for f in s.cfg.paths("home_exclude_files") for x in ("--exclude-file", str(f))]
    if s.run_backup("run", HOME, ["--one-file-system", "--exclude-caches", *common, *home]):
        rc = 1
    for one in s.cfg.extra_trees():          # backup.extra_paths: a snapshot each
        if s.run_backup(f"run/{one.name}", one, ["--quiet", *common]):
            rc = 1
    log("local backup succeeded" if rc == 0 else "local backup FAILED")
    s.record_state("local", rc)
    return rc


def push_snapshot_ids(s):
    """Snapshot IDs to copy when hdd snapshots are kept out of the push, else None (= all)."""
    if s.cfg.backup("push_hdd"):
        return None
    r = subprocess.run(["restic", "snapshots", "--json", "--no-lock"], capture_output=True,
                       text=True)
    if r.returncode:
        raise RuntimeError(f"cannot list snapshots: {r.stderr.strip()}")
    return [x["id"] for x in json.loads(r.stdout or "[]") if HDD_TAG not in (x.get("tags") or [])]


def do_push(s, required=True):
    start, t0 = now_iso(), time.time()
    cfg = s.cfg
    if not cfg.remote_repository:
        if not required:
            log("no backup.remote_repository configured; not pushing")
            return 0
        log(f"push FAILED: no backup.remote_repository in {cfg.path}")
        s.record_state("push", 1)
        return 1
    # The remote repo is -r, so it needs RESTIC_PASSWORD_COMMAND; the local repo
    # is --from-repo, so it needs RESTIC_FROM_PASSWORD_COMMAND.  Both are set
    # explicitly so this works the same under cron as interactively.
    env = {"RESTIC_PASSWORD_COMMAND": cfg.remote_password_command,
           "RESTIC_FROM_PASSWORD_COMMAND": cfg.password_command}
    try:
        ids = push_snapshot_ids(s)
    except (RuntimeError, ValueError) as e:
        log(f"push FAILED: {e}")
        s.record_state("push", 1)
        return 1
    if ids is not None and not ids:
        log("no snapshots to push")
        rc, out = 0, ""
    else:
        rc, out = s.run_restic(["-r", cfg.remote_repository, *cfg.remote_opts, "copy",
                                "--from-repo", cfg.repository, *(ids or [])], env=env)
    if s.events_on:
        s.emit("restic.commit.v1", "push",
               commit_copy_json(rc, out, start, now_iso(), elapsed(t0),
                                cfg.remote_repository, cfg.repository))
    ok = rc == 0
    log("push succeeded" if ok else "push FAILED")
    s.record_state("push", 0 if ok else 1)
    return 0 if ok else 1


def guarded(s, fn):
    try:
        return fn(s)
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        return 1


# ---- status reporting

def since(stamp):
    try:
        then = dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return "unknown"
    d = int(time.time() - then)
    if d < 60:
        return f"{d}s ago"
    if d < 3600:
        return f"{d // 60}m ago"
    if d < 86400:
        return f"{d // 3600}h ago"
    return f"{d // 86400}d ago"


def phase_report(phase):
    try:
        rows = [l.split() for l in STATE_FILE.read_text().splitlines()]
    except OSError:
        rows = []
    rows = [r for r in rows if len(r) >= 3 and r[1] == phase]
    if not rows:
        print(f"  {phase}: never run")
        return
    last = rows[-1]
    ts, result, logf = last[0], last[2], (last[3] if len(last) > 3 else "")
    if result == "ok":
        print(f"  {phase}: ok, succeeded {since(ts)}")
        return
    good = [r for r in rows if r[2] == "ok"]
    if good:
        print(f"  {phase}: FAILED {since(ts)} (last success {since(good[-1][0])})")
    else:
        print(f"  {phase}: FAILED {since(ts)}; no prior success recorded")
    if logf and Path(logf).is_file():
        errs = sorted(l for l in Path(logf).read_text(errors="replace").splitlines()
                      if re.match(r"(?i)^(error|fatal)", l))
        if errs:
            print(f"    errors from {logf}:")
            counts = {}
            for l in errs:
                counts[l] = counts.get(l, 0) + 1
            for l, n in counts.items():
                print(f"      {n:7d} {l}")
        else:
            print(f"    see {logf}")
    else:
        print(f"    see {CACHE_DIR}")


def snapshot_status():
    r = subprocess.run(["restic", "snapshots", "--compact", "--latest=1", "--no-lock",
                        "--host", HOST], capture_output=True, text=True)
    out = (r.stdout + r.stderr).rstrip("\n")
    if r.returncode == 0:
        print("  latest snapshot:")
        print("\n".join("    " + l for l in out.splitlines()))
    else:
        print(f"  latest snapshot: unavailable ({out})")


def password_status(cfg):
    names = ["local"] + (["remote"] if cfg.backup("remote_pass_entry") else [])
    for name in names:
        label = f"password agent ({name})"
        kr = persistent_keyring()
        if not kr:
            print(f"  {label}: persistent keyring unavailable")
            continue
        kid = key_id(kr, KEY_DESC[name])
        if not kid:
            print(f"  {label}: NOT PRIMED -- run 'backup prime'")
            continue
        print(f"  {label}: primed, expires in {key_timeout_raw(kid) or 'unknown'}")


# ---- probe

def probe_result(name, ok, detail=""):
    tag = "[OK]  " if ok else "[FAIL]"
    print(f"  {tag} {name}{' -- ' + detail if detail else ''}")
    return 0 if ok else 1


def probe_password_agent(cfg):
    rc = 0
    names = ["local"] + (["remote"] if cfg.backup("remote_pass_entry") else [])
    for name in names:
        label = f"password agent ({name})"
        kr = persistent_keyring()
        if not kr:
            rc |= probe_result(label, False, "persistent keyring unavailable")
            continue
        kid = key_id(kr, KEY_DESC[name])
        if not kid:
            rc |= probe_result(label, False, "not primed -- run 'backup prime'")
            continue
        rc |= probe_result(label, True, f"primed, expires in {key_timeout_raw(kid) or 'unknown'}")
    return rc


def probe_password_command_one(cmd, label):
    r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)
    pw = r.stdout.rstrip("\n")
    if r.returncode:
        return probe_result(f"{label} ({cmd})", False,
                            f"exited {r.returncode}: {r.stderr.rstrip(chr(10))}")
    if not pw:
        return probe_result(f"{label} ({cmd})", False, "produced an empty password")
    return probe_result(f"{label} ({cmd})", True, f"returned {len(pw)} characters")


def probe_lock():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return probe_result("run lock", True)
    except BlockingIOError:
        return probe_result("run lock", False, "another backup appears to be running")
    finally:
        os.close(fd)


def probe_excludes(cfg):
    rc = 0
    for f in [*cfg.paths("exclude_files"), *cfg.paths("home_exclude_files")]:
        if os.access(f, os.R_OK):
            rc |= probe_result(f"exclude file {f}", True)
        else:
            rc |= probe_result(f"exclude file {f}", False, "missing or unreadable")
    return rc


def probe_repo_auth(label, repo, secs, opts=(), env=None):
    """Reachable, and the password opens it?  `cat config` is the cheapest
    authenticated read; restic's exit codes say what went wrong."""
    try:
        r = subprocess.run(["restic", "-r", repo, *opts, "cat", "config"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                           timeout=secs, env={**os.environ, **(env or {})})
        rc, err = r.returncode, r.stderr
    except subprocess.TimeoutExpired:
        rc, err = 124, ""
    msgs = {0: (True, "repository exists, password is correct"),
            10: (False, f"repository not found at {repo}"),
            11: (False, f"repository is already locked (stale lock? try: restic -r {repo} unlock)"),
            12: (False, "wrong password -- RESTIC_PASSWORD_COMMAND's output does not open this repo"),
            124: (False, f"timed out after {secs}s -- host unreachable, or hung (network/sftp issue)")}
    ok, detail = msgs.get(rc, (False, f"restic exited {rc}: "
                                      f"{(err.strip().splitlines() or [''])[-1]}"))
    probe_result(label, ok, detail)
    return 0 if ok else 1


# ======================================================================
# commands

def require_config(cfg):
    if not cfg.load():
        print(f"bitrot: restic.repository must be set in {cfg.path} "
              "(see `bitrot config --example`)", file=sys.stderr)
        raise SystemExit(1)


def cmd_run(a, cfg):
    require_config(cfg)
    s = Session(cfg, a.quiet)
    s.log_setup()
    try:
        s.auto_prime()
        s.lock()
        rc = guarded(s, do_local)
        s.emit_status()
        return s.report_failure(rc)
    finally:
        s.close()


def cmd_push(a, cfg):
    require_config(cfg)
    s = Session(cfg, a.quiet)
    s.log_setup()
    try:
        s.auto_prime()
        s.lock()
        rc = guarded(s, do_push)
        s.emit_status()
        return s.report_failure(rc)
    finally:
        s.close()


def cmd_full(a, cfg):
    require_config(cfg)
    s = Session(cfg, a.quiet)
    s.log_setup()
    try:
        s.auto_prime()
        s.lock()
        rc = 0
        if guarded(s, do_local):
            rc = 1
        if guarded(s, lambda s: do_push(s, required=False)):
            rc = 1
        s.emit_status()
        return s.report_failure(rc)
    finally:
        s.close()


def cmd_snapshots(a, cfg):
    require_config(cfg)
    Session(cfg).auto_prime()
    return subprocess.run(["restic", "snapshots", "--compact", "--latest=1",
                           "--host", HOST]).returncode


def cmd_status(a, cfg):
    print(f"backup status for {HOST}")
    s = Session(cfg)
    loaded = cfg.load()
    if loaded:
        s.auto_prime()
    phase_report("local")
    phase_report("push")
    if loaded:
        snapshot_status()
    else:
        print(f"  latest snapshot: not configured ({cfg.path} missing or incomplete)")
    password_status(cfg)
    s.emit_status()
    return 0


def cmd_prime(a, cfg):
    require_config(cfg)
    s = Session(cfg)
    rc = s.prime(a.ttl or cfg.restic("prime_ttl"))
    s.emit_status()
    return rc


def cmd_probe(a, cfg):
    print(f"backup probe for {HOST}")
    if cfg.load():
        probe_result(f"config ({cfg.path})", True)
    else:
        probe_result(f"config ({cfg.path})", False, "no restic.repository (or $RESTIC_REPOSITORY)")
        print("cannot continue without a valid config")
        return 1
    Session(cfg).auto_prime()
    rc = 0
    rc |= probe_password_agent(cfg)
    rc |= probe_password_command_one(cfg.password_command, "password command (local)")
    if cfg.remote_password_command != cfg.password_command:
        rc |= probe_password_command_one(cfg.remote_password_command, "password command (remote)")
    rc |= probe_lock()
    rc |= probe_excludes(cfg)
    rc |= probe_repo_auth(f"local repo ({cfg.repository})", cfg.repository, 10)
    if cfg.remote_repository:
        rc |= probe_repo_auth(f"remote repo ({cfg.remote_repository})", cfg.remote_repository,
                              20, cfg.remote_opts,
                              {"RESTIC_PASSWORD_COMMAND": cfg.remote_password_command})
    else:
        probe_result("remote repo", True, "none configured; `full` will not push")
    print("all checks passed -- 'backup full' should get past auth/locking" if rc == 0
          else "one or more checks FAILED -- see above")
    return rc


def cmd_config(a, cfg):
    """The example config file (the same as `bitrot config --example`)."""
    print(bconfig.EXAMPLE.replace("{host}", HOST), end="")
    return 0


# ---- the keyring password reader (restic's password command by default)

def notify(cfg, msg):
    cmd = cfg.restic("notify_command")
    if cmd:
        try:
            subprocess.run([*shlex.split(bconfig.expand_command(cmd)), msg],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass


def cmd_password(a, cfg):
    """Print the password `prime` cached in the kernel persistent keyring (first line only,
    no newline).  Fails, rather than printing nothing, when it is missing or expired; warns
    once a day (restic.notify_command) when it expires within restic.password_warn."""
    which = a.which
    cfg.load()
    who = f"restic password ({which}) on {HOST}"
    kr = persistent_keyring()
    if not kr:
        print("bitrot backup password: persistent keyring unavailable; run 'bitrot backup prime'",
              file=sys.stderr)
        notify(cfg, f"{who}: persistent keyring unavailable; run 'bitrot backup prime'")
        return 1
    kid = key_id(kr, KEY_DESC[which])
    if not kid:
        print("bitrot backup password: not primed or has expired; run 'bitrot backup prime'",
              file=sys.stderr)
        notify(cfg, f"{who}: not primed or expired; run 'bitrot backup prime'")
        return 1
    raw = key_timeout_raw(kid)
    secs = timeout_seconds(raw)
    if secs is not None and secs < cfg.restic("password_warn"):
        marker = CACHE_DIR / f"password-warned-{which}"
        today = time.strftime("%Y-%m-%d")
        try:
            seen = marker.read_text().strip()
        except OSError:
            seen = ""
        if seen != today:
            notify(cfg, f"{who}: expires in ~{raw}; re-run 'bitrot backup prime' soon")
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                marker.write_text(today + "\n")
            except OSError:
                pass
    r = subprocess.run(["keyctl", "pipe", kid], capture_output=True)
    if r.returncode:
        print("bitrot backup password: cannot read the key", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(r.stdout.split(b"\n", 1)[0])
    sys.stdout.flush()
    return 0


def parser():
    quiet = argparse.ArgumentParser(add_help=False)
    quiet.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS,
                       help="suppress run/push/full output unless something fails (for cron)")
    ap = argparse.ArgumentParser(
        prog="bitrot backup", parents=[quiet],
        description=__doc__.replace("@@host@@", HOST),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    def add(name, fn, help, aliases=()):
        p = sub.add_parser(name, help=help, description=help, aliases=list(aliases),
                           parents=[quiet])
        p.set_defaults(fn=fn)
        return p
    add("run", cmd_run, "run the local restic backup: prune old snapshots, then back up "
        "$HOME (and backup.extra_paths)", aliases=["local"])
    add("push", cmd_push, "copy the local repository to the remote repo via `restic copy`")
    add("full", cmd_full, "do a `run` and then a `push`")
    add("snapshots", cmd_snapshots, "show this host's most recent snapshot")
    add("status", cmd_status, "summarize backup health: last local/push results, latest "
        "snapshot, password agent")
    p = add("prime", cmd_prime, "fetch the restic password(s) via `pass` (may prompt) and cache "
            "them in the kernel persistent keyring for cron-driven runs; run about weekly")
    p.add_argument("--ttl", type=int, default=None,
                   help="how long the cached password stays valid, seconds (default: restic.prime_ttl)")
    add("probe", cmd_probe, "check every gate `full` depends on (config, password agent and "
        "command, run lock, exclude files, repo auth) without backing up")
    add("config", cmd_config, "print an example ~/.config/bitrot/config.toml "
        "(same as `bitrot config --example`)")
    p = add("password", cmd_password, "print the restic password cached by `prime` (the default "
            "restic password command)")
    p.add_argument("which", nargs="?", choices=["local", "remote"], default="local")
    return ap


def main(argv=None):
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    ap = parser()
    a = ap.parse_args(argv)
    if not getattr(a, "fn", None):
        ap.print_help(sys.stderr)
        return 0
    a.quiet = getattr(a, "quiet", False)
    return a.fn(a, Config())
