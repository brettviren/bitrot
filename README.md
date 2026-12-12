# bitrot: rescue old drives, back up live ones

`bitrot` is a Python package with one command and two tools. It needs only the standard library; Pillow is
optional and adds image previews.

* **`bitrot backup`** runs nightly [restic](https://restic.net) backups of a host. It prunes by a retention
  policy, backs up `$HOME` (and any other trees you list), and copies the snapshots to a remote repository.
* **`bitrot hdd`** works through a stack of old hard drives. It catalogs them, lets you browse the catalog (with
  image previews in kitty), and salvages files into **the same restic repository**. Salvaged files therefore
  deduplicate against your live backups.

Requirements: Python ≥ 3.11, restic, and on Linux `lsblk`, `ncdu`, `zstd` and `sudo` (for `hdd`). Optional:
ripgrep (fast catalog search), `pass` and `keyctl` (password priming), and Pillow (previews).

## Install

    uv tool install -e . --with Pillow       # or: pip install --user -e '.[images]'
    # or, without installing anything:  PYTHONPATH=src python3 -m bitrot ...

`scripts/backup` is a small wrapper that runs `bitrot backup` from the source tree it lives in. Symlink it to
wherever an existing timer or cron job expects a `backup` script.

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
    bitrot hdd browse D007 p2               # browse the saved index, preview images, mark with space
    bitrot hdd save D007 p2 --picks         # save what you marked
    bitrot hdd save D007 p2 home/bob etc -n # dry run: list what would be saved
    bitrot hdd save D007 p2 home/bob etc    # save these (paths relative to the partition root)
    bitrot hdd save D007 p3                 # no paths = the whole partition (minus excludes)
    bitrot hdd eject D007                   # unmount + power off
    bitrot hdd done D007                    # mark it safe to wipe

### Getting files back

    bitrot hdd restic snapshots --tag hdd                 # every save (host = drive label)
    bitrot hdd restic find --tag hdd '*.tex'              # search inside saved snapshots
    bitrot hdd restic mount ~/salvage                     # everything as files: ~/salvage/hosts/D007/...
    bitrot hdd view ~/salvage/hosts/D007/latest           # ...and browse it with image previews
    bitrot hdd restic restore 1a2b3c4d --target ~/restored --include /home/bob/photos

`bitrot hdd restic ...` is plain restic, run as you, with the shared repository and password preset. Restores
keep modification times.

### Browsing and image previews

`bitrot hdd browse` is an ncdu-style browser over the saved index. It shows sizes and a bar, and sorts by
size, name or mtime (`s` `n` `M`).

Image previews work in kitty, ghostty and WezTerm, but not inside tmux or screen:

* A pane previews the PNG/JPG under the cursor.
* `Enter` or `v` shows the directory's images full screen; `←`/`→` flips through them, decoding the next one in
  the background.
* Previews need the drive mounted (`bitrot hdd mount D007`). `S` runs `sudo -v` for files only root can read.

Other keys: `space` marks files or directories, and `w` writes the marks to `catalog/LABEL/PART.picks` for
`save --picks`. `?` lists all keys, and `--ncdu` gives you plain ncdu instead.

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
      catalog/D007/p2.ncdu.json.zst ncdu export (browse)
      catalog/D007/p2.files.tsv.zst type, size, mtime, path (find; or: zstdcat … | grep)
      catalog/D007/p2.picks         paths marked in browse (save --picks)
      restic-exclude.txt

## Development

    pytest          # ~2 min; needs restic, plus bash and jq for the legacy parity tests

    src/bitrot/cli.py                `bitrot TOOL ...` dispatch
    src/bitrot/config.py             config.toml loading, per-host merging, `bitrot config`
    src/bitrot/backup.py             bitrot backup (and the shared restic/password handling)
    src/bitrot/keyring_password.py   the default restic password command
    src/bitrot/hdd.py                bitrot hdd
    src/bitrot/hddview.py            the browser and kitty image previews
    scripts/backup                   wrapper for timers that run a `backup` script
    tests/legacy/backup.sh           the bash script `bitrot backup` was ported from; the parity tests
                                     check that both produce the same events

## License

GNU Affero General Public License v3.0 or later; see [LICENSE](LICENSE).
