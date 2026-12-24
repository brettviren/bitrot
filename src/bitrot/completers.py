"""Shell completion: the argparse parsers of the tools as Click commands, and what
the config file, the drive catalog and the attached drives offer as values.

Click only completes here (and runs `bitrot completions`); the tools parse their
arguments with argparse.  Only bitrot.cli imports this module, and only for
completion, since click is an optional dependency.

Completers run on every TAB: they are silent on errors and change nothing.  In
particular they avoid hdd.label_for, which may update the catalog.
"""

import argparse
import importlib
import mimetypes
import os
import re
import shutil
import subprocess
import tomllib
from functools import wraps
from pathlib import Path

import click
from click.shell_completion import CompletionItem

from . import __version__
from . import config as bconfig
from .cli import COMPLETE_VAR, TOOLS
from .completions import add_completions

MAX = 200       # most values offered at once


# ---------------------------------------------------------------- completers

def completer(find):
    """Make a Click shell_complete of a function returning {value: help or None}."""

    @wraps(find)
    def shell_complete(ctx, param, incomplete):
        try:
            found = find(ctx, incomplete)
        except Exception:       # a traceback would garble the command line being typed
            return []
        given = ctx.params.get(param.name) or () if param.nargs == -1 or param.multiple else ()
        return [CompletionItem(v, help=" ".join(h.split()) if h else None)
                for v, h in sorted(found.items())
                if v.startswith(incomplete) and v not in given and typeable(v)][:MAX]

    return shell_complete


def typeable(value):
    """Whether the shell can insert value as it is: bash doesn't quote what Click gives it."""
    if not value.isprintable():
        return False
    bash = os.environ.get(COMPLETE_VAR, "bash").startswith("bash")
    return not (bash and re.search(r"""[\s'"\\$`&|;<>()*?\[\]{}!#~]""", value))


def files(ctx, param, incomplete):
    return [CompletionItem(incomplete, type="file")]


def dirs(ctx, param, incomplete):
    return [CompletionItem(incomplete, type="dir")]


@completer
def config_hosts(ctx, incomplete):
    """The hosts with their own tables in the config file."""
    return dict.fromkeys(tomllib.loads(bconfig.config_path().read_text()).get("hosts", {}))


@completer
def mime_types(ctx, incomplete):
    """The types bitrot treats specially, and once past the / all the system knows."""
    from . import viewer
    cfg = bconfig.load()
    found = {*viewer.EXTRA_TYPES.values(), *viewer.ENCODINGS.values(),
             *cfg["view"]["types"].values()}
    found.update(m for r in viewer.load_rules(cfg) for m in r.match if "/" in m and "*" not in m)
    if "/" in incomplete:
        mimetypes.init()
        found.update(mimetypes.types_map.values())
    return dict.fromkeys(found)


@completer
def index_roots(ctx, incomplete):
    from . import index
    return {str(i.root): i.describe() for i in index.live_indexes(index.index_home(bconfig.load()))}


def index_path(ctx, param, incomplete):
    """A directory; with --rm, one that has an index."""
    return (index_roots if ctx.params.get("rm") else dirs)(ctx, param, incomplete)


# ---- drives

def catalog():
    """The hdd module and its drives, {label: record}."""
    from . import hdd
    if hdd.CONFIG_ERROR:
        raise hdd.CONFIG_ERROR
    return hdd, hdd.load_db()["disks"]


def label_of(hdd, disks, disk):
    """hdd.label_for, but it only looks."""
    key = hdd.disk_key(disk)
    return next((label for label, r in disks.items()
                 if r.get("key") == key and hdd.same_drive(r, disk)), None)


def attached(hdd):
    return [d for d in hdd.lsblk()
            if d["type"] == "disk" and not d["name"].startswith(("loop", "zram", "sr"))]


def find_drive(target):
    """(hdd, label or None, record, lsblk node if TARGET is a device), as hdd.resolve does."""
    hdd, disks = catalog()
    if target.startswith("/dev/"):
        real = os.path.realpath(target)
        disk = next(d for d in attached(hdd)
                    if real in (d["path"], *(c["path"] for c in hdd.descendants(d))))
        label = label_of(hdd, disks, disk)
        return hdd, label, disks.get(label, {}), disk
    label = target.upper() if re.fullmatch(r"[dD]\d+", target) else target
    return hdd, label, disks.get(label, {}), None


def about(hdd, rec):
    return f"{rec.get('status', '')} {hdd.human(rec.get('size') or 0)} {rec.get('model') or ''}"


def either_case(found, incomplete):
    """Labels as they are or, once a d is typed, in the lower case hdd.resolve also takes."""
    if incomplete[:1] == "d":
        return {k.lower(): v for k, v in found.items() if re.fullmatch(r"D\d+", k)} | found
    return found


def drives(want=lambda hdd, label, rec: True, devices=False):
    """A completer of the labels want() accepts and, if asked, of attached drives not in
    use by the system."""

    def find(ctx, incomplete):
        hdd, disks = catalog()
        found = {label: about(hdd, r) for label, r in disks.items() if want(hdd, label, r)}
        found = either_case(found, incomplete)
        if devices and "/dev/".startswith(incomplete[:5]):
            try:
                for d in attached(hdd):
                    if not hdd.system_mounts(d):
                        found[d["path"]] = " ".join([label_of(hdd, disks, d) or "(new)",
                                                     hdd.human(d["size"]), d.get("model") or ""])
            except (OSError, subprocess.SubprocessError, ValueError):
                pass                        # still offer the labels
        return found

    return completer(find)


def indexed(hdd, label, rec):
    return bool(hdd.catalog_parts(label))


any_label = drives()
any_drive = drives(devices=True)
indexed_label = drives(indexed)
undone_label = drives(lambda hdd, label, rec: rec.get("status") != "done")
device = drives(lambda *_: False, devices=True)


@completer
def exact_label(ctx, incomplete):
    """Any label; `index-dir` would take one in lower case for a new one."""
    hdd, disks = catalog()
    return {label: about(hdd, r) for label, r in disks.items()}


@completer
def mounted_label(ctx, incomplete):
    hdd, disks = catalog()
    return either_case({label: about(hdd, disks[label]) for label in hdd.mounted_labels()
                        if label in disks}, incomplete)


def browse_label(ctx, param, incomplete):
    """An indexed drive, or a directory under a mount."""
    path = incomplete.startswith(".") or "/" in incomplete
    return (dirs if path else indexed_label)(ctx, param, incomplete)


def about_part(hdd, info):
    size = info.get("bytes") or info.get("size") or 0
    return " ".join([info.get("fstype") or "", hdd.human(size), info.get("label") or "",
                     info.get("error") or ""])


@completer
def parts(ctx, incomplete):
    """The partitions of the drive already given."""
    hdd, _, rec, disk = find_drive(ctx.params.get("target") or ctx.params["label"])
    found = {pid: about_part(hdd, info) for pid, info in rec.get("parts", {}).items()}
    if disk:
        found.update((pid, about_part(hdd, node)) for pid, node in hdd.volumes(disk))
    return found


@completer
def indexed_parts(ctx, incomplete):
    hdd, label, rec, _ = find_drive(ctx.params["label"])
    return {pid: about_part(hdd, rec.get("parts", {}).get(pid, {}))
            for pid in hdd.catalog_parts(label)}


@completer
def save_paths(ctx, incomplete):
    """Paths in the partition, a directory at a time: from its browse catalog if that is
    made and current, else from where it is mounted."""
    from . import index, tree
    hdd, label, _, _ = find_drive(ctx.params["target"])
    part = ctx.params["part"]
    top = ctx.params.get("mnt")
    above = incomplete[:incomplete.rfind("/") + 1]
    names = [n for n in above.split("/") if n]
    if not top:
        top = hdd.canonical_root(hdd.load_db(), label, part)
        idx = index.hdd_index(label, part, top)
        cat = idx.ncdu.exists() and tree.open_catalog(idx.catalog, tree.source_key(idx.ncdu))
        if cat:
            node = cat.root()
            for name in names:
                node = next(k for k in cat.entries(node.ref[1], node)
                            if k.name == name and k.is_dir)
            return {above + k.name + "/" * k.is_dir: hdd.human(k.size)
                    for k in cat.entries(node.ref[1], node)}
    with os.scandir(Path(top).joinpath(*names)) as it:
        return {above + e.name + "/" * e.is_dir(follow_symlinks=False): None for e in it}


@completer
def save_tags(ctx, incomplete):
    """Extra tags given to earlier saves."""
    from . import backup
    _, disks = catalog()
    return {t: None for r in disks.values() for s in r.get("saves", []) for t in s.get("tags", [])
            if t != backup.HDD_TAG and not t.startswith(("part=", "serial=", "uuid="))}


@completer
def restic_command(ctx, incomplete):
    """restic's commands, from its own completion (which doesn't open the repository)."""
    if ctx.params.get("args"):
        return {}
    out = subprocess.run([shutil.which("restic"), "__complete", ""], capture_output=True,
                         text=True, stdin=subprocess.DEVNULL, timeout=2).stdout
    return dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)


# "TOOL [COMMAND] DEST" -> completer; choices need none, they come from the parsers
COMPLETERS = {
    "browse path": files,
    "browse picks": files,
    "view paths": files,
    "view type": mime_types,
    "view plan": files,
    "open paths": files,
    "open type": mime_types,
    "index path": index_path,
    "find path": dirs,
    "config host": config_hosts,
    "hdd register device": device,
    "hdd index target": any_drive,
    "hdd index parts": parts,
    "hdd index-dir label": exact_label,
    "hdd index-dir part": parts,
    "hdd index-dir dir": dirs,
    "hdd mount target": any_drive,
    "hdd umount target": mounted_label,
    "hdd eject target": any_drive,
    "hdd browse label": browse_label,
    "hdd browse part": indexed_parts,
    "hdd browse root": dirs,
    "hdd view dir": dirs,
    "hdd view picks": files,
    "hdd find label": indexed_label,
    "hdd save target": any_drive,
    "hdd save part": parts,
    "hdd save paths": save_paths,
    "hdd save from_file": files,
    "hdd save tag": save_tags,
    "hdd save mnt": dirs,
    "hdd status label": any_label,
    "hdd note label": any_label,
    "hdd done label": undone_label,
    "hdd restic args": restic_command,
}


# ---------------------------------------------------------------- argparse to Click

def parameter(parser, action, where):
    """The Click parameter that completes like an argparse action."""
    kw = {"shell_complete": COMPLETERS.get(f"{where} {action.dest}")}
    if action.choices:
        kw["type"] = click.Choice(list(action.choices))
    if not action.option_strings:
        many = action.nargs in ("*", "+", argparse.REMAINDER)
        return click.Argument([action.dest], nargs=-1 if many else 1, required=False, **kw)
    if action.help:
        kw["help"] = parser._get_formatter()._expand_help(action)
    if action.nargs == 0:
        kw["is_flag"] = True
    return click.Option([*action.option_strings, action.dest],
                        multiple=isinstance(action, argparse._AppendAction), **kw)


def command(parser, where, help=None, hidden=False):
    """The Click command, or group, that completes like an argparse parser."""
    params, subs, settings = [], None, {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subs = action
        elif not isinstance(action, argparse._HelpAction):      # Click adds its own
            params.append(parameter(parser, action, where))
            if action.nargs == argparse.REMAINDER:
                settings = {"ignore_unknown_options": True, "allow_interspersed_args": False}
    kw = {"name": where.split()[-1], "params": params, "help": help, "hidden": hidden,
          "context_settings": settings}
    if subs is None:
        return click.Command(**kw)
    helps = {a.dest: a.help for a in subs._choices_actions}     # aliases aren't in it
    return click.Group(commands={
        name: command(p, f"{where} {p.prog.split()[-1]}", helps.get(name), name not in helps)
        for name, p in subs.choices.items()}, **kw)


class Tools(click.Group):
    """The `bitrot` command.  A tool is imported only to complete its own arguments."""

    def list_commands(self, ctx):
        return list(TOOLS)

    def get_command(self, ctx, name):
        if name not in self.commands and name in TOOLS:
            module, func = TOOLS[name][0].split(":")
            parser = getattr(importlib.import_module(module), func.replace("main", "parser"))
            self.add_command(command(parser(), name, TOOLS[name][1]))
        return super().get_command(ctx, name)

    def shell_complete(self, ctx, incomplete):
        return [CompletionItem(name, help=desc) for name, (_, desc) in TOOLS.items()
                if name.startswith(incomplete)] + click.Command.shell_complete(self, ctx, incomplete)


def tree():
    """The whole command line, for completion only."""
    cli = Tools("bitrot", context_settings={"help_option_names": ["-h", "--help"]})
    click.version_option(__version__)(cli)
    add_completions(cli, "bitrot")
    return cli
