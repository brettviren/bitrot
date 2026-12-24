# bitrot: rescue old drives, back up live ones

`bitrot` is a Python package with one command. It needs only the standard library. Two
packages are optional: Pillow adds image previews, and click is used for shell completion and nothing else.

* **`bitrot backup`** runs nightly [restic](https://restic.net) backups of a host. It prunes by a retention
  policy, backs up `$HOME` (and any other trees you list), and copies the snapshots to a remote repository.
* **`bitrot hdd`** works through a stack of old hard drives. It catalogs them, lets you browse the catalog (with
  image previews in kitty), and salvages files into **the same restic repository**. Salvaged files therefore
  deduplicate against your live backups.
* **`bitrot browse`, `view`, `open`, `index` and `find`** do the same browsing and searching on live
  filesystems: a file browser with storage sizes and previews, a file-type-aware pager, a mailcap opener, and
  quickly freshened storage indexes.

Requirements: Python ≥ 3.11, restic, and on Linux `lsblk`, `ncdu`, `zstd` and `sudo` (for `hdd`). Optional:
ripgrep (fast search), `pass` and `keyctl` (password priming), Pillow (image previews), click (shell completion), and for `view`: bat,
glow, poppler-utils (PDF), chafa or timg (images without kitty), w3m, jq, pandoc, mediainfo or ffprobe.

## Install

    uv tool install -e '.[images,completions]'     # or: pip install --user -e '.[images,completions]'
    # or, without installing anything:  PYTHONPATH=src python3 -m bitrot ...

`scripts/backup` is a small wrapper that runs `bitrot backup` from the source tree it lives in. Symlink it to
wherever an existing timer or cron job expects a `backup` script. It uses the system's `python3` and needs neither
Pillow nor click.

### Shell completion

    bitrot completions -i          # for the current shell (bash or fish), where it looks for completions
    bitrot completions -s zsh      # or print the code; see bitrot completions -h

This needs the `completions` extra (click); every other command works without it. Besides commands, options and
fixed choices, these complete: drive labels and partitions from the catalog, attached drives (`/dev/sdX`), paths to
`hdd save` (from the partition's browse catalog, else its mount) and tags of earlier saves, hosts in the config file,
index roots (`index --rm`), MIME types, and restic's commands after `bitrot hdd restic`.

## Configuration

Settings live in `~/.config/bitrot/config.toml` (`$XDG_CONFIG_HOME` is honored, and `$BITROT_CONFIG` names a
different file). Every setting is optional:

    bitrot config --example > ~/.config/bitrot/config.toml   # every setting, commented, with defaults
    bitrot config                                            # what this host ends up with
    bitrot config --host otherhost

The top-level tables apply on every host. Tables under `[hosts.NAME]` (where NAME is `hostname -s`) are merged
over them on that host only, key by key. One file can therefore serve all your machines:

```toml
[restic]
repository = "/srv/backups/restic"
path = ["~/.local/bin"]                  # timers have a minimal PATH

[backup]
exclude_files = ["~/.config/restic/exclude.txt"]
remote_repository = "sftp:me@nas.example.org:/backups/restic"

[hdd]
archive = "/srv/hdd-archive"            # default ~/.local/share/bitrot/hdd

[hosts.laptop.restic]
pass_entry = "host/laptop/restic"

[hosts.desktop.backup]
extra_paths = ["~/sync", "/srv/shared/*"]
```

Defaults follow XDG:

* logs and run state go in `~/.cache/bitrot/backup`
* the drive catalog goes in `~/.local/share/bitrot/hdd`
* restic's cache is `~/.cache/restic`

Unknown keys and wrongly typed values are reported as errors rather than ignored.

## Browsing, viewing and finding files

    bitrot index ~              # index $HOME's storage use (catalog + file list)
    bitrot index                # inside ~: freshen the part of the $HOME index under .
    bitrot browse               # browse . with sizes from that index; p previews, v views, o opens
    bitrot find -i '\.pdf$'     # regex over the paths under . (from the index; ^ = ./)
    bitrot view notes.md        # a pager that knows file types (markdown, source, PDF, images, ...)
    git log -p | bitrot view    # ...and standard input, so PAGER="bitrot view -F" works
    bitrot open report.pdf      # the mailcap program for it (-g: prefer a GUI one)

### Indexes

An index is a catalog of a tree (`tree.db`: SQLite, every entry and each directory's total, about 55 bytes
per entry) plus a flat file list for `find`, kept in `~/.cache/bitrot/index` (`index.dir`). Run
`bitrot index` anywhere inside an indexed tree and it updates *that* index, only below the current directory;
`--new` makes a separate index instead, and a new index absorbs any indexes below it.

Freshening is quick because it only stats directories. A directory whose mtime hasn't changed still has the
same entries, so only changed directories are listed again. On `/usr` (760k entries, 74k directories) a check
takes about half a second, against 10 s for a full ncdu scan. Only changed directories are read from the
catalog and written back into it, so updating a 7-million-entry `$HOME` index takes about 13 s in under 300
MB, most of it remaking the file list (in parallel). The catch is that a file rewritten in place
doesn't change its directory's mtime, so its new size shows up only after `bitrot index --full` (which takes
a path, so you can rescan just part of a tree). `bitrot index --check` counts the changed directories without
saving anything, and `--list` shows every index with its age.

`bitrot find PATTERN [PATH]` searches the index that holds PATH, narrowed to PATH. The regex is matched
against paths relative to PATH, and paths that no longer exist are dropped (`--stale` keeps them). Without an
index it walks PATH. Under `/mnt/hdd/LABEL/PART` it searches that drive's catalog.

### The browser

`bitrot browse [PATH]` starts in **metadata** mode, a listing like `ls -l`. When an index holds PATH, it adds
each directory's total size and a bar. It reads the index's catalog one directory at a time, so it starts at
once even for millions of entries (the catalog of an `hdd` drive's ncdu export is made the first time, in
`~/.cache/bitrot/browse`; an index written by an older bitrot is converted by the next `bitrot index`).
`--ncdu` exports the catalog for plain ncdu. It re-reads any directory you enter whose
mtime changed, so the listing is current even when the index is old; totals of directories you haven't
entered are as of the last `bitrot index`. `R`
rescans the highlighted directory completely and saves the index. Without an index the browser lists the live
filesystem, and `--scan` measures sizes now (ncdu) without saving.

`p` switches to **preview** mode: a side pane shows the highlighted file the way `bitrot view` would,
rendered in the background as you move. `v` or `Enter` views a file full screen, where `]` and `[` step
through the directory's files. `o` opens a file with a terminal program and `O` with a GUI one.

Sorting: `s` size, `t` time (newest first), `n` name, and `r` reverses the order. `.` shows or hides dot
files, `/` jumps to a name, and `?` lists every key. `space` marks files, and `--print` prints the marked
paths on exit (a file chooser), while `--picks FILE` with `w` saves them.

### Viewing: rules

`bitrot view --rules` lists how files are shown. The first matching rule with an installed command wins, and
if that command fails the next one is tried. After the rules come mailcap `copiousoutput` entries, then plain
text for anything that looks like text, then a hex dump. Built-in defaults:

* markdown: glow, falling back to bat
* org, source, config and other text: bat (syntax colors), else pygmentize
* images and PDF pages: kitty graphics (pdftoppm); without kitty, chafa or timg for images and pdftotext for
  PDFs
* HTML: w3m, lynx or pandoc
* JSON: jq
* archives: tar, unzip, 7z or dpkg-deb listings
* video: ffmpegthumbnailer
* video and audio information: mediainfo or ffprobe
* office documents: pandoc
* SQLite: the database schema

Your rules go first, in `config.toml`:

```toml
[[view.rules]]
match = ["*.org"]                                   # file name globs and/or MIME type globs
command = "pandoc -f org -t markdown {path} | glow -s dark -w {width} -"

[[view.rules]]
match = ["image/heic"]
command = ["heif-convert {path} /dev/stdout"]       # several: the first installed one runs
output = "image"                                    # its output is an image to draw
preview = false                                     # too slow for the preview pane
```

`{path}`, `{name}`, `{width}`, `{height}` (in cells), `{pxwidth}`, `{pxheight}` and `{page}` are filled in.
`[view.types]` maps extensions the system doesn't know to MIME types.

### Opening: mailcap

`bitrot open` and `o`/`O` use mailcap (`~/.mailcap`, then `/etc/mailcap`, or `$MAILCAPS`), the standard map
from MIME type to program, which also says how each program runs:

* An entry flagged `needsterminal` runs in the terminal; the browser steps aside meanwhile.
* A `copiousoutput` entry's output is shown in the pager.
* Any other entry is a GUI program, started in the background. It is used only when `$DISPLAY` or
  `$WAYLAND_DISPLAY` is set.

An entry's `test=` command must succeed for the entry to be used. `o` (and `bitrot open`) tries terminal entries
first and `O` (`bitrot open -g`) tries GUI entries first. If mailcap has nothing, text goes to
`$VISUAL`/`$EDITOR` and anything else to `handlr open` or `xdg-open` (`open.terminal` and `open.gui`).
`bitrot open -n FILE` lists the candidates in order. Debian's `/etc/mailcap` maps text to `less`, so put your
own choice in `~/.mailcap`:

    text/*; emacs -nw %s; needsterminal
    application/pdf; zathura %s; test=test -n "$DISPLAY"
    application/pdf; pdftotext -layout %s -; copiousoutput

## bitrot backup

    bitrot backup full          # what a nightly timer runs: `run`, then `push`
    bitrot backup run           # forget --prune by the retention policy, back up $HOME (+ backup.extra_paths)
    bitrot backup push          # restic copy to backup.remote_repository
    bitrot backup status        # last results, latest snapshot, password cache
    bitrot backup probe         # check everything `full` needs, without backing up
    bitrot backup prime         # cache the password from `pass` in the kernel keyring (weekly)
    bitrot backup -q full       # quiet unless something fails (cron mails the summary)

Passwords: by default restic's password command is bitrot's keyring reader (`bitrot backup password`). It hands
out the copy that `bitrot backup prime` cached in the kernel persistent keyring from the `pass` entry
`restic.pass_entry`, so a 3 a.m. timer doesn't need a live gpg-agent. When the password is missing or about to
expire, the reader runs `restic.notify_command`. Any other `restic.password_command`, or
`$RESTIC_PASSWORD_COMMAND`, takes precedence.

Other behavior:

* For an `sftp:` remote, `backup.ssh_command` replaces restic's `ssh`. Use it for a helper that finds a key
  when there is no ssh-agent. `restic.env` passes extra variables to restic and its ssh.
* Snapshots tagged `hdd` are never pruned. `status` and `snapshots` show only this host's snapshots.
* `push` copies the `hdd` snapshots too (`backup.push_hdd = false` keeps them local).
* The nightly prune waits `backup.retry_lock` for a long `hdd save` to finish rather than failing.
* Without a remote repository, `full` just skips the push.
* If the `messnet` command is installed, runs are reported as
  `restic.*` events (turn this off with `backup.messnet = false`).

## bitrot hdd

Each physical drive gets a short label (`D001`, `D002`, …) tied to its serial number, which you write on the
drive. `index` mounts every partition **read-only** (`ro,noload` for ext3/4, so no journal is replayed). It then
saves an ncdu export and a flat file list, which you can browse and search after the drive is gone. `save` puts
the paths you choose into the restic repository as one snapshot. The snapshot's host is the drive label (say
`D007`), and its tags are `hdd` and `part=p2` (plus `serial=`/`uuid=`).

### Per drive

    bitrot hdd init                         # once: create the catalog, check the restic repo
    bitrot hdd list                         # find /dev/sdX; shows the label if the drive was seen before
    bitrot hdd index /dev/sdX               # register + mount ro + index every partition; prints the label
    bitrot hdd index                        # index every mounted volume not indexed yet (--force: reindex)
    bitrot hdd browse D007 p2               # browse the saved index, preview images, mark with space
    bitrot hdd browse                       # every mounted drive (one drive: its partitions)
    bitrot hdd save D007 p2 --picks         # save what you marked
    bitrot hdd save D007 p2 home/bob etc -n # dry run: list what would be saved
    bitrot hdd save D007 p2 home/bob etc    # save these (paths relative to the partition root)
    bitrot hdd save D007 p3                 # no paths = the whole partition (minus excludes)
    bitrot hdd eject D007                   # unmount + power off
    bitrot hdd eject                        # ...every drive mounted under /mnt/hdd
    bitrot hdd done D007                    # mark it safe to wipe

### Getting files back

    bitrot hdd restic snapshots --tag hdd                 # every save (host = drive label)
    bitrot hdd restic find --tag hdd '*.tex'              # search inside saved snapshots
    bitrot hdd restic mount ~/salvage                     # everything as files: ~/salvage/hosts/D007/...
    bitrot browse --scan ~/salvage/hosts/D007/latest      # ...and browse it with sizes and previews
    bitrot hdd restic restore 1a2b3c4d --target ~/restored --include /home/bob/photos

`bitrot hdd restic ...` is plain restic, run as you, with the shared repository and password preset. Restores
keep modification times.

### Browsing and image previews

`bitrot hdd browse D007 p2` (or `bitrot browse /mnt/hdd/D007/p2`, or `bitrot hdd browse .` from inside the
mount) opens the browser described above on the saved index, with sizes and bars. The drive need not be
attached: previews, `v` and `o` need the partition mounted (`bitrot hdd mount D007`), but the tree and sizes
don't. `S` runs `sudo -v` for files only root can read. `space` marks files or directories, and `w` writes the
marks to `catalog/LABEL/PART.picks` for `save --picks`; `--ncdu` gives you plain ncdu instead.

With no drive named, `bitrot hdd browse` shows every mounted drive as one tree, one directory per drive and per
partition. It opens on the partition list when one drive is mounted, and on the list of drives when there are
several. Indexed partitions come with sizes; ones without an index are listed live. Marks go to each
partition's own picks file.

Image previews use the kitty graphics protocol: kitty, ghostty and WezTerm, but not inside tmux or screen. In
the full-screen view, `←`/`→` flip through the directory's images, decoding the next one in the background,
and `m` marks.

### Searching the catalog

    bitrot hdd find -i 'thesis.*\.tex$'      # regex over every drive's file list (^ = start of the path)
    bitrot hdd find -m -i '\.jpe?g$'         # only partitions mounted right now
    bitrot hdd find -a -m -0 -t f '\.pdf$' | xargs -0 ls -l   # -a: bare absolute paths, for piping
    bitrot hdd find -L D007 thesis           # one drive (repeatable)

Search uses ripgrep (`rg -z`) and takes well under a second for millions of entries. For patterns rg can't
parse (look-around, backreferences) it falls back to a slower Python scan; `HDD_NO_RG=1` forces that scan.

### How saves work, and caveats

* `save` runs restic **as root**, because old filesystems belong to other UIDs. The password comes from your
  own password command (run `bitrot backup prime` if it expired) and is passed in on stdin. Restic writes
  repository files with mode 0400, so afterwards any root-owned files in the repo and in restic's cache are
  given back to you. Otherwise your own backups could not read them.
* Because of that, the repository must be a local path; root can't use your ssh keys.
* `save` waits up to 30 minutes for the repository lock if a prune is running.
* Excludes are in `<archive>/restic-exclude.txt`. A pattern starting with `/` is relative to the partition root;
  any other pattern matches at any depth. `-e PATTERN` adds more for one save.
* `save` refuses disks with mounts outside `hdd.mount_root` (`/mnt/hdd`) or `/media`, which keeps it off system
  disks. `--force` overrides this.
* LVM, md-RAID and LUKS volumes need activating by hand first. For ecryptfs, see `index-dir`.
* If `smartmontools` is installed, SMART health is recorded per drive.

### Layout

    <archive>/
      catalog/disks.json            labels <-> serials, status, notes, save history (snapshot ids)
      catalog/D007/lsblk.json       drive + partition info (and smart.txt if smartctl exists)
      catalog/D007/p2.ncdu.json.zst ncdu export (browse; read through ~/.cache/bitrot/browse/D007/p2.db)
      catalog/D007/p2.files.tsv.zst type, size, mtime, path (find; or: zstdcat … | grep)
      catalog/D007/p2.picks         paths marked in browse (save --picks)
      restic-exclude.txt

## Development

    pytest          # ~2 min; needs restic, plus bash and jq for the legacy parity tests

    src/bitrot/cli.py                `bitrot TOOL ...` dispatch
    src/bitrot/completers.py         shell completion: Click commands made from the argparse parsers
    src/bitrot/completions.py        bitrot completions (the same file in several packages)
    src/bitrot/config.py             config.toml loading, per-host merging, `bitrot config`
    src/bitrot/backup.py             bitrot backup (and the shared restic/password handling)
    src/bitrot/keyring_password.py   the default restic password command
    src/bitrot/hdd.py                bitrot hdd
    src/bitrot/tree.py               file trees: catalogs, ncdu export read/write, scanning, freshening
    src/bitrot/index.py              bitrot index and bitrot find (live indexes and hdd catalogs)
    src/bitrot/viewer.py             bitrot view: type rules, renderers, ANSI to curses, kitty, the pager
    src/bitrot/opener.py             bitrot open: mailcap
    src/bitrot/browser.py            bitrot browse: the curses browser
    scripts/backup                   wrapper for timers that run a `backup` script
    tests/legacy/backup.sh           the bash script `bitrot backup` was ported from; the parity tests
                                     check that both produce the same events

## License

GNU Affero General Public License v3.0 or later; see [LICENSE](LICENSE).
