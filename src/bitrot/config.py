"""bitrot configuration: $XDG_CONFIG_HOME/bitrot/config.toml (~/.config/bitrot/config.toml).

Top-level tables hold settings for every host.  A table under [hosts.NAME]
(NAME = the short host name) has the same layout and is merged over them, key
by key, on that host only:

    [restic]
    repository = "/srv/backups/restic"

    [hosts.laptop.restic]
    pass_entry = "host/laptop/restic"

`bitrot config --example` prints every setting with its default and an
explanation; `bitrot config` shows what this host ends up with.

Environment: BITROT_CONFIG names another config file, BITROT_HOST pretends to
be another host.
"""

import copy
import os
import socket
import sys
import tomllib
from pathlib import Path


class ConfigError(Exception):
    pass


def _xdg(var, fallback):
    v = os.environ.get(var)
    return Path(v) if v and os.path.isabs(v) else Path.home() / fallback


def config_home():
    return _xdg("XDG_CONFIG_HOME", ".config") / "bitrot"


def cache_home():
    return _xdg("XDG_CACHE_HOME", ".cache")


def data_home():
    return _xdg("XDG_DATA_HOME", ".local/share")


def config_path():
    return Path(os.environ.get("BITROT_CONFIG") or config_home() / "config.toml").expanduser()


def hostname():
    return os.environ.get("BITROT_HOST") or socket.gethostname().split(".")[0]


def defaults():
    """Every setting and its default; also the schema (types) the file is checked against."""
    return {
        "restic": {
            "repository": "",          # falls back to $RESTIC_REPOSITORY
            "password_command": "",    # falls back to $RESTIC_PASSWORD_COMMAND, then the keyring
            "pass_entry": "",          # `pass` entry `bitrot backup prime` caches
            "prime_ttl": 604800,
            "password_warn": 86400,
            "notify_command": "",
            "path": [],
            "env": {},
        },
        "backup": {
            "exclude_files": [],
            "home_exclude_files": [],
            "extra_paths": [],
            "keep": {"last": 2, "daily": 7, "weekly": 8, "monthly": 12, "yearly": 10},
            "retry_lock": "30m",
            "remote_repository": "",
            "remote_pass_entry": "",
            "remote_password_command": "",
            "ssh_command": "",
            "push_hdd": True,
            "messnet": True,
            "cache_dir": str(cache_home() / "bitrot" / "backup"),
        },
        "hdd": {
            "archive": str(data_home() / "bitrot" / "hdd"),
            "mount_root": "/mnt/hdd",
        },
        "index": {
            "dir": str(cache_home() / "bitrot" / "index"),
            "exclude": [],
            "xdev": True,
        },
        "browse": {
            "preview": False,
            "hidden": False,
        },
        "view": {
            "rules": [],
            "types": {},
            "timeout": 10,
        },
        "open": {
            "terminal": ["$VISUAL", "$EDITOR", "vi"],
            "gui": ["handlr open", "xdg-open"],
        },
    }


def merge(base, over):
    """Merge table OVER into BASE (tables recursively; anything else is replaced)."""
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


FREE_TABLES = {("restic", "env"), ("backup", "keep"), ("view", "types")}  # the user's keys

RULE_KEYS = {"match": (str, list), "command": (str, list), "builtin": (str,),
             "output": (str,), "preview": (bool,)}
BUILTINS = ("image", "pdf", "text", "hex", "info")


def check_rules(rules, where):
    for i, r in enumerate(rules):
        w = f"{where}: view.rules[{i}]"
        if not isinstance(r, dict):
            raise ConfigError(f"{w} must be a table ([[view.rules]])")
        for k, v in r.items():
            if k not in RULE_KEYS:
                raise ConfigError(f"{w}: unknown key {k!r} (expected {', '.join(RULE_KEYS)})")
            if not isinstance(v, RULE_KEYS[k]) or \
                    (isinstance(v, list) and not all(isinstance(x, str) for x in v)):
                raise ConfigError(f"{w}.{k} has the wrong type ({v!r})")
        if "match" not in r or not ("command" in r or "builtin" in r):
            raise ConfigError(f"{w} needs match and command (or builtin)")
        if r.get("builtin", "image") not in BUILTINS:
            raise ConfigError(f"{w}.builtin must be one of {', '.join(BUILTINS)}")
        if r.get("output", "text") not in ("text", "image"):
            raise ConfigError(f"{w}.output must be \"text\" or \"image\"")


def check(tables, schema, where):
    """Complain about unknown sections/keys and wrongly typed values."""
    for name, table in tables.items():
        if name not in schema:
            raise ConfigError(f"{where}: unknown section [{name}]")
        if not isinstance(table, dict):
            raise ConfigError(f"{where}: [{name}] must be a table")
        for k, v in table.items():
            if k not in schema[name]:
                raise ConfigError(f"{where}: unknown setting {name}.{k}")
            want = type(schema[name][k])
            ok = isinstance(v, want) and not (want is int and isinstance(v, bool))
            if not ok:
                raise ConfigError(f"{where}: {name}.{k} must be a {want.__name__}, "
                                  f"not {type(v).__name__} ({v!r})")
            if (name, k) == ("backup", "keep"):
                bad = [x for x, n in v.items() if not isinstance(n, int) or isinstance(n, bool)]
                if bad:
                    raise ConfigError(f"{where}: backup.keep.{bad[0]} must be an integer")
            if (name, k) == ("restic", "env"):
                v.update({x: str(n) for x, n in v.items()})
            if (name, k) == ("view", "rules"):
                check_rules(v, where)
            if (name, k) == ("view", "types"):
                bad = [x for x, n in v.items() if not isinstance(n, str)]
                if bad:
                    raise ConfigError(f"{where}: view.types.{bad[0]} must be a MIME type string")


class Settings(dict):
    """The effective settings for one host: {section: {key: value}}."""
    path: Path
    host: str
    exists: bool


def load(path=None, host=None):
    path = Path(path) if path else config_path()
    host = host or hostname()
    raw = {}
    if path.is_file():
        try:
            raw = tomllib.loads(path.read_text())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
            raise ConfigError(f"{path}: {e}") from None
    hosts = raw.pop("hosts", {})
    if not isinstance(hosts, dict) or not all(isinstance(h, dict) for h in hosts.values()):
        raise ConfigError(f"{path}: [hosts] must hold one table per host, e.g. [hosts.{host}.restic]")
    schema = defaults()
    check(raw, schema, str(path))
    for name, tables in hosts.items():
        check(tables, schema, f"{path} [hosts.{name}]")
    s = Settings(merge(merge(schema, raw), hosts.get(host, {})))
    s.path, s.host, s.exists = path, host, path.is_file()
    return s


def expand(p):
    """A path setting with ~ and $VARS expanded."""
    return Path(os.path.expandvars(os.path.expanduser(str(p))))


def expand_command(cmd):
    """A command setting with a leading ~ expanded (it is split by restic or shlex, not a shell)."""
    return os.path.expanduser(cmd) if cmd.startswith("~") else cmd


EXAMPLE = """\
# bitrot configuration: ~/.config/bitrot/config.toml (or $XDG_CONFIG_HOME/bitrot/).
#
# The top-level tables apply on every host.  [hosts.NAME.SECTION] tables (NAME
# is `hostname -s`) are merged over them on that host only, key by key.
# Every setting is optional; the values shown commented out are the defaults.
# Paths may use ~ and $VARS.

[restic]
# The restic repository `bitrot backup` backs up to and `bitrot hdd save`
# salvages into (shared, so salvaged files deduplicate against your backups).
# Defaults to $RESTIC_REPOSITORY.
repository = "/srv/backups/restic"

# How restic gets the password.  Defaults to $RESTIC_PASSWORD_COMMAND, else
# bitrot's own keyring reader (`bitrot backup password`), which hands out the
# copy `bitrot backup prime` cached in the kernel persistent keyring, so
# timer-driven runs need no gpg-agent.
#password_command = ""

# The `pass` entry `bitrot backup prime` reads the password from.
#pass_entry = "host/{host}/restic"

# How long a primed password stays valid (seconds), and how long before that
# the keyring reader starts warning (via notify_command).
#prime_ttl = 604800
#password_warn = 86400

# A command run with one message argument when the primed password is missing
# or about to expire, e.g. "notify-send" or a push notification script.
#notify_command = ""

# Directories put in front of $PATH (timers and cron have a minimal PATH),
# e.g. where restic is installed.
#path = ["~/.local/bin"]

# Extra environment for restic and the commands it runs (e.g. ssh helpers).
#[restic.env]
#SOME_VARIABLE = "value"

[backup]
# restic --exclude-file lists: for every backup, and only for the $HOME backup.
#exclude_files = []
#home_exclude_files = []

# More trees to back up after $HOME, each its own snapshot (globs allowed).
#extra_paths = []

# Retention policy for `forget --prune` (restic --keep-* options).  Snapshots
# tagged `hdd` (from `bitrot hdd save`) are always kept.
#keep = { last = 2, daily = 7, weekly = 8, monthly = 12, yearly = 10 }

# How long the prune waits for a lock held by something else (a long
# `bitrot hdd save`, say) before giving up.
#retry_lock = "30m"

# The repository `bitrot backup push` copies snapshots to with `restic copy`.
# Without one, `full` skips the push.
#remote_repository = "sftp:user@backup.example.org:/backups/restic"

# The `pass` entry for the remote repository's password, if it differs from
# the local one; `prime` caches it too.  Or name a command directly.
#remote_pass_entry = ""
#remote_password_command = ""

# For an sftp: remote, the ssh program restic runs (it adds the host and
# `-s sftp`).  Useful when timers have no ssh-agent.
#ssh_command = ""

# Copy `hdd` snapshots to the remote too (an off-site copy of salvaged files).
#push_hdd = true

# Report runs as messnet events when the `messnet` command is installed.
#messnet = true

# Logs, run state and the run lock.
#cache_dir = "~/.cache/bitrot/backup"

[hdd]
# Where `bitrot hdd` keeps its catalog (the drive indexes).  $HDD_ARCHIVE overrides.
#archive = "~/.local/share/bitrot/hdd"

# Where drive partitions get mounted.  $HDD_MNT overrides.
#mount_root = "/mnt/hdd"

[index]
# Where `bitrot index` keeps the storage indexes of live trees (they can be
# rebuilt, so they're cache).
#dir = "~/.cache/bitrot/index"

# Names (globs) never indexed, e.g. [".cache", "node_modules"].
#exclude = []

# Stay on one filesystem (like ncdu -x / find -xdev).
#xdev = true

[browse]
# Start `bitrot browse` in preview mode (p toggles), and show dot files (. toggles).
#preview = false
#hidden = false

[view]
# Seconds a view command may take.
#timeout = 10

# File name extensions mapped to MIME types, for files the system doesn't know.
#[view.types]
#".tpl" = "text/plain"

# How `bitrot view` and the browser's previews show a file.  Your rules are
# tried before the built-in ones (`bitrot view --rules` lists them all); the
# first rule that matches the file and has an installed command wins.
#   match    MIME type globs ("text/*") and/or file name globs ("*.md")
#   command  a shell command, or a list of them: the first whose program is
#            installed is used.  {path} {name} {width} {height} {page} are
#            filled in ({width}/{height} in character cells).
#   builtin  instead of a command: image, pdf, text, hex or info
#   output   "text" (may carry ANSI colors; the default) or "image" (image
#            bytes, e.g. PNG, shown with kitty graphics)
#   preview  false: don't run it for the preview pane (slow converters)
#[[view.rules]]
#match = ["*.org"]
#command = "pandoc -f org -t markdown {path} | glow -s dark -w {width} -"
#
#[[view.rules]]
#match = ["application/vnd.sqlite3", "*.db"]
#command = "sqlite3 {path} .tables"


[open]
# `bitrot open` (o / O in the browser) uses mailcap: ~/.mailcap, then
# /etc/mailcap ($MAILCAPS overrides).  Entries marked needsterminal take over
# the terminal, copiousoutput ones are shown with `bitrot view`, the rest are
# GUI programs started in the background (when $DISPLAY or $WAYLAND_DISPLAY is
# set).  `o` prefers terminal entries, `O` (or `bitrot open -g`) GUI ones.
# When mailcap has nothing, text files go to the first of `terminal` that is
# set and installed, anything else to the first of `gui`.
#terminal = ["$VISUAL", "$EDITOR", "vi"]
#gui = ["handlr open", "xdg-open"]

# Per-host settings, for example:
#[hosts.{host}.restic]
#pass_entry = "host/{host}/restic"
#[hosts.{host}.backup]
#extra_paths = ["~/sync"]
"""


def toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(v)


def parser():
    import argparse
    ap = argparse.ArgumentParser(prog="bitrot config", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--example", action="store_true",
                    help="print a commented example config file")
    ap.add_argument("--host", help="show the settings another host would get")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    if a.example:
        print(EXAMPLE.replace("{host}", hostname()), end="")
        return 0
    try:
        s = load(host=a.host)
    except ConfigError as e:
        print(f"bitrot config: {e}", file=sys.stderr)
        return 1
    print(f"# effective settings for host {s.host!r}, from "
          f"{s.path}{'' if s.exists else ' (missing: all defaults)'}")
    for section, table in s.items():
        print(f"\n[{section}]")
        for k, v in table.items():
            print(f"{k} = {toml_value(v)}")
    return 0
