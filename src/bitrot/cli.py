"""`bitrot` command line: dispatch to a tool's own argument parser."""

import sys

TOOLS = {
    "backup": ("bitrot.backup", "restic backups of this host (local repo, push to remote)"),
    "hdd": ("bitrot.hdd", "catalog old hard drives and salvage files from them"),
    "config": ("bitrot.config", "show this host's settings (--example: a commented config file)"),
}


def usage(out=sys.stdout):
    from . import __version__
    print(f"usage: bitrot {{{','.join(TOOLS)}}} [ARGS...]   (bitrot {__version__})\n", file=out)
    for name, (_, desc) in TOOLS.items():
        print(f"  {name:8} {desc}", file=out)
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
    mod = importlib.import_module(TOOLS[argv[0]][0])
    return mod.main(argv[1:])


def run():
    sys.exit(main() or 0)
