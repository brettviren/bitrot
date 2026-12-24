"""`bitrot` command line: dispatch to a tool's own argument parser."""

import os
import sys

COMPLETE_VAR = "_BITROT_COMPLETE"       # set by the shell code of `bitrot completions` on a TAB

TOOLS = {
    "browse": ("bitrot.browser:main", "browse a directory tree (sizes from its index), preview files"),
    "view": ("bitrot.viewer:main", "show a file in the terminal by its type (a pager)"),
    "open": ("bitrot.opener:main", "open a file with its program (mailcap)"),
    "index": ("bitrot.index:main_index", "make or freshen the storage index of a tree"),
    "find": ("bitrot.index:main_find", "regex search for paths under a directory"),
    "backup": ("bitrot.backup:main", "restic backups of this host (local repo, push to remote)"),
    "hdd": ("bitrot.hdd:main", "catalog old hard drives and salvage files from them"),
    "config": ("bitrot.config:main",
               "show this host's settings (--example: a commented config file)"),
    "completions": ("bitrot.cli:main_completions", "generate shell completion code (needs click)"),
}


def usage(out=sys.stdout):
    from . import __version__
    print(f"usage: bitrot {{{','.join(TOOLS)}}} [ARGS...]   (bitrot {__version__})\n", file=out)
    for name, (_, desc) in TOOLS.items():
        print(f"  {name:11} {desc}", file=out)
    print("\nRun `bitrot TOOL -h` for a tool's own help.", file=out)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        usage()
        return 0
    if argv[0] == "--version":
        from . import __version__
        print(__version__)
        return 0
    if argv[0] not in TOOLS:
        print(f"bitrot: unknown tool {argv[0]!r}\n", file=sys.stderr)
        usage(sys.stderr)
        return 2
    import importlib
    modname, func = TOOLS[argv[0]][0].split(":")
    return getattr(importlib.import_module(modname), func)(argv[1:])


def main_completions(argv):
    try:
        from .completers import tree
    except ModuleNotFoundError as e:
        if e.name != "click":
            raise
        print("bitrot completions: needs click (pip install 'bitrot[completions]')",
              file=sys.stderr)
        return 1
    return tree().main(["completions", *argv], prog_name="bitrot")


def complete(instruction):
    """Answer a TAB.  Whatever goes wrong (no click, say) must not garble the command line."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
    try:
        from click.shell_completion import shell_complete
        from .completers import tree
        return shell_complete(tree(), {}, "bitrot", COMPLETE_VAR, instruction)
    except Exception:
        return 1


def run():
    if os.environ.get(COMPLETE_VAR):
        sys.exit(complete(os.environ[COMPLETE_VAR]))
    sys.exit(main() or 0)
