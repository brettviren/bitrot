"""bitrot hdd - catalog old hard drives and salvage files into restic.

Typical session with one drive plugged in:

    bitrot hdd list                       # which drive is /dev/sdX, seen before?
    bitrot hdd index /dev/sdX             # label it, mount ro, record ncdu + file list
    bitrot hdd browse D007 p2             # look around, preview images, space marks, w writes
    bitrot hdd save D007 p2 --picks       # copy the marked paths into the restic repo
    bitrot hdd save D007 p2 home/bob srv  # ...or name paths directly
    bitrot hdd eject D007                 # unmount and power down
    bitrot hdd done D007                  # mark the drive as safe to wipe

Saves go into the restic repository that `bitrot backup` uses (restic.repository
in ~/.config/bitrot/config.toml), so they deduplicate against your live backups.
Each save is a snapshot with host=LABEL and tags hdd, part=PART (and serial=,
uuid= when known); the backup retention policy never removes them.

Run as your normal user; sudo is invoked for mount, reading the old
filesystems and restic backup.  Settings ([hdd] in the config file, or the
environment, which wins):

    hdd.archive     HDD_ARCHIVE  where the catalog lives  (~/.local/share/bitrot/hdd)
    hdd.mount_root  HDD_MNT      where partitions get mounted  (/mnt/hdd)
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from . import backup as bk
from . import config as bconfig

try:
    _HDD = bconfig.load()["hdd"]
    CONFIG_ERROR = None
except bconfig.ConfigError as e:          # reported by main()
    _HDD, CONFIG_ERROR = bconfig.defaults()["hdd"], e
ARCHIVE = bconfig.expand(os.environ.get("HDD_ARCHIVE") or _HDD["archive"])
MNT_ROOT = bconfig.expand(os.environ.get("HDD_MNT") or _HDD["mount_root"])
CATALOG = ARCHIVE / "catalog"
EXCLUDES = ARCHIVE / "restic-exclude.txt"
# restic's own cache (shared with `bitrot backup`)
RESTIC_CACHE = bconfig.expand(os.environ.get("RESTIC_CACHE_DIR") or bconfig.cache_home() / "restic")
DB = CATALOG / "disks.json"

SUDO = [] if (os.geteuid() == 0 or os.environ.get("HDD_NOSUDO")) else ["sudo"]

# Mount points outside MNT_ROOT that we still consider "a removable drive".
AUTOMOUNT_ROOTS = ("/media/", "/run/media/")
UNMOUNTABLE = {None, "", "swap", "LVM2_member", "linux_raid_member",
               "crypto_LUKS", "zfs_member", "bcache"}
LSBLK_COLS = ("NAME,PATH,TYPE,FSTYPE,UUID,LABEL,PARTN,SIZE,"
              "MODEL,SERIAL,WWN,TRAN,MOUNTPOINTS")

DEFAULT_EXCLUDES = """\
# restic exclude patterns applied to every `bitrot hdd save` (see `restic help backup`).
# A pattern starting with / is relative to the partition root (hdd prefixes the
# mount point); any other pattern matches at any depth.  Edit freely.
lost+found
/proc
/sys
/dev
/run
/tmp
/var/tmp
/var/cache
/swapfile
.cache
.thumbnails
.local/share/Trash
.Trash-*
"""


# ---------------------------------------------------------------- helpers

def die(msg):
    print(f"hdd: {msg}", file=sys.stderr)
    sys.exit(1)


def say(msg=""):
    print(msg, flush=True)


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def human(n):
    n = float(n)
    for unit in "BKMGTP":
        if abs(n) < 1024 or unit == "P":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def run(cmd, check=True, **kw):
    return subprocess.run(cmd, check=check, **kw)


def out(cmd, check=True):
    return subprocess.run(cmd, check=check, capture_output=True, text=True).stdout


def sudo_validate():
    if SUDO:
        run(["sudo", "-v"])


def fix_owner(path):
    """Give files root created under PATH back to whoever owns PATH itself.
    restic writes repository files mode 0400, so root-owned ones would be
    unreadable to your own (non-root) backups, pushes and prunes."""
    path = Path(path)
    if not SUDO or not path.exists():
        return
    st = path.stat()
    if st.st_uid != 0:
        run(SUDO + ["chown", "-R", "--from=0", f"{st.st_uid}:{st.st_gid}", str(path)])


def need_archive():
    if not DB.exists():
        die(f"no catalog at {ARCHIVE}; run `bitrot hdd init` (or set hdd.archive)")


class Repo:
    """The restic repository saves go to: the one `bitrot backup` uses."""

    def __init__(self):
        self.cfg = bk.Config()
        if not self.cfg.load():
            die(f"no restic repository: set restic.repository in {self.cfg.path} "
                "(see `bitrot config --example`)")
        self.url = self.cfg.repository
        self.local = bk.repo_location(self.url) == "local"

    def env(self):
        return {**os.environ, "RESTIC_REPOSITORY": self.url,
                "RESTIC_PASSWORD_COMMAND": self.cfg.password_command}

    def password(self):
        try:
            return self.cfg.read_password()
        except RuntimeError as e:
            die(f"{e}\n(if the cached password expired, run `bitrot backup prime`)")

    def check(self):
        r = run(["restic", "cat", "config"], check=False, capture_output=True, text=True,
                env=self.env())
        return r.returncode, (r.stderr.strip().splitlines() or [""])[-1]

    def latest(self, label, part):
        r = run(["restic", "snapshots", "--json", "--no-lock", "--host", label,
                 "--tag", f"{bk.HDD_TAG},part={part}"], check=False, capture_output=True,
                text=True, env=self.env())
        try:
            snaps = json.loads(r.stdout or "[]")
        except ValueError:
            return None
        return max(snaps, key=lambda x: x["time"]) if snaps else None


def write_default_excludes():
    if not EXCLUDES.exists():
        EXCLUDES.write_text(DEFAULT_EXCLUDES)


def restic_excludes(mp, extra=()):
    """Exclude patterns for one save: leading-/ patterns anchored at the mount point."""
    write_default_excludes()
    pats = []
    for line in [*EXCLUDES.read_text().splitlines(), *extra]:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pats.append(f"{str(mp).rstrip('/')}{line}" if line.startswith("/") else line)
    return pats


# ---------------------------------------------------------------- disk db

def load_db():
    if DB.exists():
        return json.loads(DB.read_text())
    return {"disks": {}}


def save_db(db):
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=2, sort_keys=True) + "\n")
    tmp.replace(DB)


def disk_key(d):
    """Stable identity of a physical drive."""
    if d.get("serial"):
        return f"serial:{d['serial'].strip()}"
    if d.get("wwn"):
        return f"wwn:{d['wwn']}"
    return f"model:{(d.get('model') or '?').strip()}:{d.get('size')}"


def label_for_key(db, key):
    for label, rec in db["disks"].items():
        if rec.get("key") == key:
            return label
    return None


def next_label(db):
    nums = [int(m.group(1)) for l in db["disks"] if (m := re.fullmatch(r"D(\d+)", l))]
    return f"D{max(nums, default=0) + 1:03d}"


# ---------------------------------------------------------------- lsblk

def lsblk():
    return json.loads(out(["lsblk", "-J", "-b", "-o", LSBLK_COLS]))["blockdevices"]


def descendants(node):
    for c in node.get("children") or []:
        yield c
        yield from descendants(c)


def mounts_of(node):
    return [m for m in (node.get("mountpoints") or []) if m]


def is_ours(mp):
    return mp.startswith(str(MNT_ROOT) + "/") or mp.startswith(AUTOMOUNT_ROOTS)


def system_mounts(disk):
    """Mount points (incl. [SWAP]) that mark this as a disk in active use."""
    bad = []
    for n in [disk, *descendants(disk)]:
        bad += [m for m in mounts_of(n) if not is_ours(m)]
    return bad


def part_id(disk, node):
    if node is disk:
        return "p0"
    if node.get("type") == "part" and node.get("partn"):
        return f"p{node['partn']}"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", node["name"])


def volumes(disk):
    """(part_id, node) for everything on the disk that holds a filesystem."""
    nodes = list(descendants(disk)) or [disk]
    return [(part_id(disk, n), n) for n in nodes
            if n.get("fstype") not in UNMOUNTABLE]


def resolve(arg, db=None, need_attached=True):
    """Return (label or None, disk node or None) for /dev/sdX or a label."""
    db = db or load_db()
    devs = lsblk()
    if arg.startswith("/dev/"):
        real = os.path.realpath(arg)
        for d in devs:
            if real in (d["path"], *(c["path"] for c in descendants(d))):
                return label_for_key(db, disk_key(d)), d
        die(f"{arg}: no such disk")
    label = arg.upper() if re.fullmatch(r"[dD]\d+", arg) else arg
    if label not in db["disks"]:
        die(f"unknown drive label {arg!r}; see `hdd status`")
    key = db["disks"][label]["key"]
    for d in devs:
        if disk_key(d) == key:
            return label, d
    if need_attached:
        die(f"{label} is not attached right now")
    return label, None


def guard(disk, force=False):
    bad = system_mounts(disk)
    if bad and not force:
        die(f"{disk['path']} has mounts in use ({', '.join(bad)}); "
            "this looks like a system disk.  Use --force if you are sure.")


# ---------------------------------------------------------------- mounting

def mountpoint_for(label, pid, node):
    mps = mounts_of(node) if node else []
    if mps:
        return Path(mps[0])
    p = MNT_ROOT / label / pid
    if p.is_dir() and os.path.ismount(p):
        return p
    return None


def mount_volume(label, pid, node):
    mp = mountpoint_for(label, pid, node)
    if mp:
        return mp
    target = MNT_ROOT / label / pid
    run(SUDO + ["mkdir", "-p", str(target)])
    fs = node["fstype"]
    attempts = [["-t", fs, "-o", "ro,noload"], ["-o", "ro"]] if fs.startswith("ext") \
        else [["-o", "ro"]]
    for opts in attempts:
        r = run(SUDO + ["mount", *opts, node["path"], str(target)], check=False,
                capture_output=True, text=True)
        if r.returncode == 0:
            return target
        err = r.stderr.strip()
    say(f"  ! could not mount {node['path']} ({fs}): {err}")
    run(SUDO + ["rmdir", str(target)], check=False)
    return None


def umount_label(label):
    base = MNT_ROOT / label
    if not base.is_dir():
        return
    for p in sorted(base.iterdir()):
        if os.path.ismount(p):
            say(f"  umount {p}")
            run(SUDO + ["umount", str(p)])
        run(SUDO + ["rmdir", str(p)], check=False)
    run(SUDO + ["rmdir", str(base)], check=False)


# ---------------------------------------------------------------- commands

def cmd_init(a):
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    CATALOG.mkdir(exist_ok=True)
    if not DB.exists():
        save_db({"disks": {}})
    write_default_excludes()
    say(f"catalog ready at {ARCHIVE}")
    say(f"  catalog : {CATALOG}")
    say(f"  excludes: {EXCLUDES}")
    try:
        repo = Repo()
    except SystemExit:
        say("  ! no restic repository yet; `bitrot hdd save` needs one (see above)")
        return
    rc, err = repo.check()
    say(f"  restic  : {repo.url}  " + ("(ok)" if rc == 0 else f"(NOT usable: {err})"))
    if not repo.local:
        say("  ! hdd save needs a local repository path (it runs restic as root)")


def cmd_list(a):
    db = load_db()
    for d in lsblk():
        if d["type"] != "disk" or d["name"].startswith(("loop", "zram", "sr")):
            continue
        label = label_for_key(db, disk_key(d)) or "-"
        sysm = system_mounts(d)
        tag = "SYSTEM" if sysm else ""
        say(f"{d['path']:10} {label:6} {human(d['size']):>7} {d.get('tran') or '':5} "
            f"{(d.get('model') or '').strip():26} {d.get('serial') or '':20} {tag}")
        if a.verbose or not sysm:
            for pid, n in [(part_id(d, n), n) for n in descendants(d)] or [("p0", d)]:
                mp = ",".join(mounts_of(n))
                say(f"   {pid:6} {n['path']:12} {n.get('fstype') or '':10} "
                    f"{human(n['size']):>7} {n.get('label') or '':16} {mp}")


def register(db, disk, label=None, note=None):
    key = disk_key(disk)
    existing = label_for_key(db, key)
    if existing:
        return existing, False
    label = label or next_label(db)
    if label in db["disks"]:
        die(f"label {label} already used")
    db["disks"][label] = {
        "key": key, "model": (disk.get("model") or "").strip(),
        "serial": disk.get("serial"), "wwn": disk.get("wwn"),
        "size": disk["size"], "tran": disk.get("tran"),
        "first_seen": now(), "status": "new", "notes": [], "parts": {}, "saves": [],
    }
    if note:
        db["disks"][label]["notes"].append(f"{now()} {note}")
    save_db(db)
    return label, True


def write_disk_info(label, disk):
    ddir = CATALOG / label
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "lsblk.json").write_text(json.dumps(disk, indent=2) + "\n")
    if shutil.which("smartctl"):
        for extra in ([], ["-d", "sat"]):
            r = run(SUDO + ["smartctl", "-i", "-H", "-A", *extra, disk["path"]],
                    check=False, capture_output=True, text=True)
            if r.stdout and "Unknown USB bridge" not in r.stdout:
                (ddir / "smart.txt").write_text(r.stdout)
                if m := re.search(r"overall-health.*?:\s*(\S+)", r.stdout):
                    say(f"  SMART health: {m.group(1)}")
                break


def cmd_register(a):
    need_archive()
    db = load_db()
    label, disk = resolve(a.device, db)
    if label:
        say(f"{disk['path']} is already registered as {label}")
        return
    guard(disk, a.force)
    label, _ = register(db, disk, a.label, a.note)
    write_disk_info(label, disk)
    sticker(label, db["disks"][label])


def sticker(label, rec):
    say()
    say(f"  >>> Write on the drive:  {label}   "
        f"({rec['model']}  s/n {rec['serial'] or rec['wwn'] or '?'})")
    say()


def cmd_mount(a):
    need_archive()
    sudo_validate()
    db = load_db()
    label, disk = resolve(a.target, db)
    if not label:
        guard(disk, a.force)
        label, _ = register(db, disk)
        sticker(label, db["disks"][label])
    guard(disk, a.force)
    for pid, node in volumes(disk):
        mp = mount_volume(label, pid, node)
        if mp:
            say(f"  {pid:6} {node['fstype']:6} {mp}")


def index_volume(label, pid, mp, node=None):
    """Write ncdu export + flat file list for one mounted volume."""
    ddir = CATALOG / label
    ddir.mkdir(parents=True, exist_ok=True)
    ncdu_out = ddir / f"{pid}.ncdu.json.zst"
    list_out = ddir / f"{pid}.files.tsv.zst"

    say(f"  {pid}: ncdu scan of {mp}")
    with open(ncdu_out, "wb") as f:
        p1 = subprocess.Popen(SUDO + ["ncdu", "-1", "-e", "-x", "-o", "-", str(mp)],
                              stdout=subprocess.PIPE)
        p2 = subprocess.Popen(["zstd", "-q", "-T0", "-c"], stdin=p1.stdout, stdout=f)
        p1.stdout.close()
        p2.wait(), p1.wait()
    if p1.returncode:
        say(f"  ! ncdu exited {p1.returncode}")

    say(f"  {pid}: file list")
    tops, files, total = Counter(), 0, 0
    fmt = r"%y\t%s\t%TY-%Tm-%Td %TH:%TM\t%P\n"
    with open(list_out, "wb") as f:
        p1 = subprocess.Popen(SUDO + ["find", str(mp), "-xdev", "-mindepth", "1",
                                      "-printf", fmt], stdout=subprocess.PIPE)
        p2 = subprocess.Popen(["zstd", "-q", "-T0", "-c"], stdin=subprocess.PIPE, stdout=f)
        for line in p1.stdout:
            p2.stdin.write(line)
            parts = line.rstrip(b"\n").split(b"\t", 3)
            if len(parts) == 4 and parts[0] == b"f":
                size = int(parts[1])
                files += 1
                total += size
                tops[parts[3].split(b"/", 1)[0].decode(errors="replace")] += size
        p2.stdin.close()
        p2.wait(), p1.wait()

    df = out(["df", "-h", "--output=fstype,size,used,avail,pcent", str(mp)], check=False)
    (ddir / f"{pid}.df.txt").write_text(df)
    say(f"  {pid}: {files} files, {human(total)}")
    for name, size in tops.most_common(12):
        say(f"         {human(size):>8}  {name}")

    info = {"indexed_at": now(), "files": files, "bytes": total, "mountpoint": str(mp)}
    if node:
        info.update({k: node.get(k) for k in ("fstype", "uuid", "label", "size")})
    return info


def cmd_index(a):
    need_archive()
    sudo_validate()
    db = load_db()
    label, disk = resolve(a.target, db)
    if not label:
        guard(disk, a.force)
        label, _ = register(db, disk, a.label, a.note)
    guard(disk, a.force)
    rec = db["disks"][label]
    say(f"{label}: {rec['model']}  s/n {rec['serial']}  {human(rec['size'])}  ({disk['path']})")
    write_disk_info(label, disk)
    vols = volumes(disk)
    if not vols:
        say("  no mountable filesystems found (LVM/RAID/LUKS need manual activation)")
    for pid, node in vols:
        if a.parts and pid not in a.parts:
            continue
        mp = mount_volume(label, pid, node)
        if not mp:
            rec["parts"][pid] = {"error": "mount failed", "fstype": node.get("fstype")}
            continue
        rec["parts"][pid] = index_volume(label, pid, mp, node)
        save_db(db)
    if rec["status"] == "new":
        rec["status"] = "indexed"
    save_db(db)
    sticker(label, rec)
    say(f"browse with `hdd browse {label}`; partitions stay mounted under {MNT_ROOT/label}")


def cmd_index_dir(a):
    """Index an arbitrary directory (disk image, already-mounted fs) under a label."""
    need_archive()
    db = load_db()
    if a.label not in db["disks"]:
        db["disks"][a.label] = {"key": f"manual:{a.label}", "model": "manual",
                                "serial": None, "wwn": None, "size": 0, "tran": None,
                                "first_seen": now(), "status": "indexed", "notes": [],
                                "parts": {}, "saves": []}
    info = index_volume(a.label, a.part, Path(a.dir).resolve())
    info["dir"] = True
    db["disks"][a.label]["parts"][a.part] = info
    save_db(db)


def strip_suffix(name, suffix):
    return name[:-len(suffix)] if name.endswith(suffix) else name


def catalog_parts(label):
    ddir = CATALOG / label
    return sorted(strip_suffix(p.name, ".ncdu.json.zst") for p in ddir.glob("*.ncdu.json.zst"))


def cmd_browse(a):
    need_archive()
    label, _ = resolve(a.label, need_attached=False)
    parts = catalog_parts(label)
    if not parts:
        die(f"{label} has no index; run `hdd index`")
    pid = a.part or (parts[0] if len(parts) == 1 else None)
    if not pid:
        for p in parts:
            df = (CATALOG / label / f"{p}.df.txt")
            say(f"  {p:6} {df.read_text().splitlines()[-1] if df.exists() else ''}")
        die(f"{label} has several partitions; say which: hdd browse {label} PART")
    src = CATALOG / label / f"{pid}.ncdu.json.zst"
    if not src.exists():
        die(f"no index for {label} {pid}")
    if a.ncdu:
        with tempfile.NamedTemporaryFile(suffix=".json") as tmp:
            run(["zstd", "-q", "-d", "-f", "-c", str(src)], stdout=tmp)
            tmp.flush()
            run(["ncdu", "-e", "-f", tmp.name], check=False)
        return
    from . import hddview
    files = a.root or files_root(label, pid)
    if not files:
        say(f"note: {label} {pid} is not mounted, so images can't be shown "
            f"(`hdd mount {label}` first)")
    root = hddview.load_index(src)
    hddview.browse(root, files, title=f"{label} {pid}",
                   picks_file=str(picks_path(label, pid)),
                   save_hint=f"hdd save {label} {pid} --picks",
                   images=False if a.no_images else None)


def picks_path(label, pid):
    return CATALOG / label / f"{pid}.picks"


def is_dir_volume(db, label, pid):
    """True for volumes indexed with `hdd index-dir` rather than from a partition."""
    rec = db["disks"].get(label, {})
    return rec.get("key", "").startswith("manual:") or \
        rec.get("parts", {}).get(pid, {}).get("dir", False)


def mounted_roots(db):
    """{(label, part): Path} for every volume whose files are readable right now."""
    roots = {}
    if MNT_ROOT.is_dir():
        for ldir in MNT_ROOT.iterdir():
            if ldir.name in db["disks"] and ldir.is_dir():
                for pdir in ldir.iterdir():
                    if os.path.ismount(pdir):
                        roots[(ldir.name, pdir.name)] = pdir
    for label, rec in db["disks"].items():
        for pid, info in rec.get("parts", {}).items():
            mp = info.get("mountpoint")
            if (label, pid) in roots or not mp or not os.path.isdir(mp):
                continue
            if os.path.ismount(mp) or is_dir_volume(db, label, pid):
                roots[(label, pid)] = Path(mp)
    for disk in lsblk():      # e.g. automounted under /media
        label = label_for_key(db, disk_key(disk))
        if label:
            for pid, node in volumes(disk):
                if (label, pid) not in roots and mounts_of(node):
                    roots[(label, pid)] = Path(mounts_of(node)[0])
    return roots


def canonical_root(db, label, pid):
    """Where a volume's files appear once mounted by `hdd mount`/`hdd index`."""
    mp = db["disks"].get(label, {}).get("parts", {}).get(pid, {}).get("mountpoint")
    if mp and is_dir_volume(db, label, pid):
        return Path(mp)
    return MNT_ROOT / label / pid


def files_root(label, pid):
    """Where the files of an indexed volume can be read right now, if anywhere."""
    return mounted_roots(load_db()).get((label, pid))


def cmd_view(a):
    """Browse a live directory (e.g. a `bitrot hdd restic mount`) with image previews."""
    from . import hddview
    root = hddview.scan_dir(a.dir, sudo=a.sudo)
    hddview.browse(root, a.dir, title=a.dir, picks_file=a.picks,
                   images=False if a.no_images else None)


PATH_START = r"(?:^[^\t]*\t[^\t]*\t[^\t]*\t)"   # start of the path field in a catalog line


def rg_prefilter(pattern):
    """A ripgrep regex matching every catalog line whose *path* field matches
    `pattern` (it may match more; callers re-check the path in Python).
    Each ^ or \\A anchor (outside character classes) is rewritten to mean the
    start of the path field.  Returns None if the pattern can't be scanned."""
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            if pattern[i + 1:i + 2] == "A":
                out.append(PATH_START)
            else:
                out.append(pattern[i:i + 2])
            i += 2
        elif c == "[":                       # copy a character class verbatim
            j = i + 1
            if pattern[j:j + 1] == "^":
                j += 1
            if pattern[j:j + 1] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 2 if pattern[j] == "\\" else 1
            if j >= n:
                return None
            out.append(pattern[i:j + 1])
            i = j + 1
        elif c == "^":
            out.append(PATH_START)
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def catalog_grep(files, pattern, ignore_case):
    """Yield (file, decoded line) for candidate lines; uses ripgrep when it can."""
    rg = None if os.environ.get("HDD_NO_RG") else shutil.which("rg")
    pre = rg_prefilter(pattern) if rg else None
    case = ["-i"] if ignore_case else []
    if pre is not None:   # rg exits 2 on a regex it can't parse (e.g. look-around)
        ok = run([rg, "--no-config", *case, "-e", pre, os.devnull], check=False,
                 capture_output=True).returncode != 2
        if not ok:
            pre = None
    if pre is not None:
        bypath = {str(f): f for f in files}
        p = subprocess.Popen([rg, "--no-config", "-z", "-a", "--sort", "path", "--null",
                              "--with-filename", "--no-line-number", *case, "-e", pre,
                              *bypath], stdout=subprocess.PIPE)
        for raw in p.stdout:
            fname, _, line = raw.partition(b"\0")
            yield bypath[os.fsdecode(fname)], line.decode("utf-8", "surrogateescape")
        if p.wait() == 2:
            print("hdd: ripgrep reported errors (see above)", file=sys.stderr)
        return
    for f in files:       # fallback: decompress and scan everything in Python
        p = subprocess.Popen(["zstd", "-q", "-d", "-c", str(f)], stdout=subprocess.PIPE,
                             text=True, errors="surrogateescape")
        for line in p.stdout:
            yield f, line
        p.wait()


def cmd_find(a):
    need_archive()
    db = load_db()
    try:
        rx = re.compile(a.pattern, re.I if a.ignore_case else 0)
    except re.error as e:
        die(f"bad regex {a.pattern!r}: {e}")
    roots = mounted_roots(db) if (a.absolute or a.mounted) else {}
    end = "\0" if a.null else "\n"
    if a.mounted and not roots:
        print("hdd: no indexed volumes are mounted", file=sys.stderr)
    files, where = [], {}
    for f in sorted(CATALOG.glob("*/*.files.tsv.zst")):
        label, pid = f.parent.name, strip_suffix(f.name, ".files.tsv.zst")
        if a.label and label not in a.label:
            continue
        if a.mounted and (label, pid) not in roots:
            continue
        files.append(f)
        where[f] = (label, pid, (roots.get((label, pid)) or canonical_root(db, label, pid))
                    if a.absolute else None)
    try:
        for f, line in catalog_grep(files, a.pattern, a.ignore_case):
            fields = line.rstrip("\n").split("\t", 3)
            if len(fields) != 4:
                continue
            t, size, mtime, path = fields
            if (a.type is None or t == a.type) and rx.search(path):
                label, pid, base = where[f]
                if base:
                    sys.stdout.buffer.write(os.fsencode(f"{base}/{path}{end}"))
                else:
                    say(f"{label} {pid:5} {t} {human(size):>7} {mtime}  {hddview_disp(path)}")
    except BrokenPipeError:            # e.g. piped into head
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    finally:
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            pass


def hddview_disp(s):
    return s.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def read_paths(a):
    paths = list(a.paths)
    files = [a.from_file] if a.from_file else []
    if a.picks:
        pf = picks_path(a.label_resolved, a.part)
        if not pf.exists():
            die(f"no picks file {pf}; mark files in `hdd browse` and press w")
        files.append(pf)
    for f in files:
        for line in Path(f).read_text(errors="surrogateescape").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                paths.append(line)
    paths = [p.lstrip("/") or "." for p in paths]
    return paths or ["."]


def cmd_save(a):
    need_archive()
    repo = Repo()
    if not repo.local and SUDO:
        die(f"{repo.url} is not a local path; hdd save runs restic as root, "
            "which can't use your ssh keys")
    password = repo.password()
    sudo_validate()
    db = load_db()
    if a.mnt:
        label = a.target
        mp = Path(a.mnt).resolve()
        node = None
        if label not in db["disks"]:
            die(f"unknown label {label}; run `bitrot hdd index-dir` first")
    else:
        label, disk = resolve(a.target, db)
        if not label:
            die(f"{a.target} is not registered; run `bitrot hdd index` first")
        vols = dict(volumes(disk))
        if a.part not in vols:
            die(f"{label} has no partition {a.part}; have: {', '.join(vols)}")
        node = vols[a.part]
        mp = mount_volume(label, a.part, node)
        if not mp:
            die("could not mount")
    rec = db["disks"][label]
    a.label_resolved = label
    paths = read_paths(a)
    tags = [bk.HDD_TAG, f"part={a.part}"]
    if rec.get("serial"):
        tags.append(f"serial={rec['serial']}")
    if node and node.get("uuid"):
        tags.append(f"uuid={node['uuid']}")
    tags += a.tag or []

    with tempfile.NamedTemporaryFile("w", prefix="hdd-exclude-", suffix=".txt") as ex:
        ex.write("\n".join(restic_excludes(mp, a.exclude or [])) + "\n")
        ex.flush()
        os.chmod(ex.name, 0o644)
        restic = ["restic", "backup", "--password-file", "/dev/stdin",
                  "--host", label, "--retry-lock", "30m", "--compression", a.compression,
                  "--cache-dir", str(RESTIC_CACHE), "--exclude-caches",
                  "--exclude-file", ex.name]
        for t in tags:
            restic += ["--tag", t]
        if a.dry_run:
            restic += ["--dry-run", "-vv"]
        elif a.list:
            restic += ["-vv"]
        restic += ["--", *paths]
        say(f"{label} {a.part}: {mp}  ->  {repo.url}")
        say(f"  paths: {' '.join(paths)}")
        say(f"  tags : {','.join(tags)}")
        RESTIC_CACHE.mkdir(parents=True, exist_ok=True)
        # cd into the mount so snapshot paths are relative to the partition root;
        # the password goes in on stdin (never on a command line)
        cmd = SUDO + ["sh", "-c", 'cd "$1" && shift && exec "$@"', "sh", str(mp),
                      "env", "-u", "RESTIC_PASSWORD_COMMAND", "-u", "RESTIC_PASSWORD_FILE",
                      "-u", "RESTIC_PASSWORD", f"RESTIC_REPOSITORY={repo.url}",
                      shutil.which("restic") or "restic",
                      *restic[1:]]
        try:
            r = run(cmd, check=False, input=password + "\n", text=True)
        finally:
            if repo.local:
                fix_owner(repo.url)
            fix_owner(RESTIC_CACHE)
    if a.dry_run:
        return
    if r.returncode not in (0, 3):
        die(f"restic backup failed (rc={r.returncode})")
    snap = repo.latest(label, a.part)
    rec["saves"].append({"snapshot": snap["short_id"] if snap else None, "part": a.part,
                         "paths": paths, "tags": tags, "at": now(), "rc": r.returncode})
    if rec["status"] in ("new", "indexed"):
        rec["status"] = "saving"
    save_db(db)
    if r.returncode == 3:
        say("  restic finished, but some files could not be read; see above")


def cmd_umount(a):
    label, _ = resolve(a.target, need_attached=False)
    sudo_validate()
    umount_label(label)


def cmd_eject(a):
    label, disk = resolve(a.target)
    sudo_validate()
    umount_label(label)
    if system_mounts(disk):
        die(f"{disk['path']} still has mounts; not powering off")
    run(SUDO + ["udisksctl", "power-off", "-b", disk["path"]], check=False)


def cmd_status(a):
    need_archive()
    db = load_db()
    for label in sorted(db["disks"]):
        r = db["disks"][label]
        if a.label and label != a.label.upper():
            continue
        parts = ",".join(sorted(r["parts"]))
        say(f"{label:6} {r['status']:8} {human(r['size']):>7}  {r['model'][:24]:24} "
            f"{r['serial'] or '':20} parts={parts or '-'} saves={len(r['saves'])}")
        if a.label or a.verbose:
            for pid, p in sorted(r["parts"].items()):
                if "error" in p:
                    say(f"    {pid:6} {p.get('fstype')}: {p['error']}")
                else:
                    say(f"    {pid:6} {p.get('fstype') or '':6} {p.get('label') or '':14} "
                        f"{p['files']:>9} files {human(p['bytes']):>8}  {p['indexed_at']}")
            for s in r["saves"]:
                sid = s.get("snapshot") or s.get("archive") or "?"
                say(f"    save {sid}  {s.get('at', '')}  {s['part']}: {' '.join(s['paths'])}")
            for n in r["notes"]:
                say(f"    note {n}")


def set_field(a, fn):
    need_archive()
    db = load_db()
    label, _ = resolve(a.label, db, need_attached=False)
    fn(db["disks"][label])
    save_db(db)


def cmd_note(a):
    set_field(a, lambda r: r["notes"].append(f"{now()} {' '.join(a.text)}"))


def cmd_done(a):
    set_field(a, lambda r: r.update(status="done", done_at=now()))
    say(f"{a.label.upper()} marked done (safe to wipe/dispose)")


def cmd_restic(a):
    """restic on the shared repository, as you (snapshots, mount, restore, find...)."""
    repo = Repo()
    args = a.args[1:] if a.args[:1] == ["--"] else a.args
    os.execvpe("restic", ["restic", *args], repo.env())


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(prog="bitrot hdd", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create the catalog dir and check the restic repo")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("list", help="show attached disks and their labels")
    p.add_argument("-v", "--verbose", action="store_true", help="show system disk partitions too")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("register", help="assign a label (D001...) to a drive")
    p.add_argument("device")
    p.add_argument("--label")
    p.add_argument("--note")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_register)

    p = sub.add_parser("index", help="register, mount ro and index every partition")
    p.add_argument("target", help="/dev/sdX or label")
    p.add_argument("parts", nargs="*", help="only these partitions (p1 p2 ...)")
    p.add_argument("--label", help="label to use when registering (default: next D###)")
    p.add_argument("--note", help="note to attach when registering")
    p.add_argument("--force", action="store_true", help="skip system-disk check")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("index-dir", help="index a directory (disk image, odd mount) under a label")
    p.add_argument("label")
    p.add_argument("part")
    p.add_argument("dir")
    p.set_defaults(fn=cmd_index_dir)

    p = sub.add_parser("mount", help="mount all partitions read-only")
    p.add_argument("target")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_mount)

    p = sub.add_parser("umount", help="unmount a drive's partitions")
    p.add_argument("target")
    p.set_defaults(fn=cmd_umount)

    p = sub.add_parser("eject", help="unmount and power off a drive")
    p.add_argument("target")
    p.set_defaults(fn=cmd_eject)

    p = sub.add_parser("browse", help="open the saved ncdu index (drive not needed)")
    p.add_argument("label")
    p.add_argument("part", nargs="?")
    p.add_argument("--ncdu", action="store_true", help="use plain ncdu instead")
    p.add_argument("--root", help="read files (images) from here instead of the drive mount")
    p.add_argument("--no-images", action="store_true")
    p.set_defaults(fn=cmd_browse)

    p = sub.add_parser("view", help="browse a live directory (e.g. a restic mount) with images")
    p.add_argument("dir")
    p.add_argument("--sudo", action="store_true", help="scan with sudo")
    p.add_argument("--picks", help="file to load/save marked paths")
    p.add_argument("--no-images", action="store_true")
    p.set_defaults(fn=cmd_view)

    p = sub.add_parser("find", help="regex search over all indexed file lists")
    p.add_argument("pattern")
    p.add_argument("-i", "--ignore-case", action="store_true")
    p.add_argument("-t", "--type", choices=["f", "d", "l"], help="only this file type")
    p.add_argument("-a", "--absolute", action="store_true",
                   help="print only absolute paths as they appear with the volume mounted")
    p.add_argument("-m", "--mounted", action="store_true",
                   help="only search volumes that are mounted right now")
    p.add_argument("-0", "--null", action="store_true",
                   help="with -a, end paths with NUL (for xargs -0)")
    p.add_argument("-L", "--label", action="append", type=str.upper,
                   help="only search this drive (repeatable)")
    p.set_defaults(fn=cmd_find)

    p = sub.add_parser("save", help="copy paths from a partition into the restic repo")
    p.add_argument("target", help="/dev/sdX or label")
    p.add_argument("part", help="partition id, e.g. p2")
    p.add_argument("paths", nargs="*", help="paths relative to partition root (default: all)")
    p.add_argument("-f", "--from", dest="from_file", help="file with one path per line")
    p.add_argument("-p", "--picks", action="store_true",
                   help="use the paths marked in `hdd browse` (catalog/LABEL/PART.picks)")
    p.add_argument("-e", "--exclude", action="append",
                   help="extra exclude pattern (leading / = partition root)")
    p.add_argument("-n", "--dry-run", action="store_true", help="list what would be saved")
    p.add_argument("--list", action="store_true", help="list new/changed files while saving")
    p.add_argument("-t", "--tag", action="append", help="extra snapshot tag")
    p.add_argument("--compression", default="auto", choices=["auto", "max", "off"])
    p.add_argument("--mnt", help="save from this directory instead of the drive (with index-dir)")
    p.set_defaults(fn=cmd_save)

    p = sub.add_parser("status", help="show every drive seen and what was done with it")
    p.add_argument("label", nargs="?")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("note", help="attach a note to a drive")
    p.add_argument("label")
    p.add_argument("text", nargs="+")
    p.set_defaults(fn=cmd_note)

    p = sub.add_parser("done", help="mark a drive as fully handled / safe to wipe")
    p.add_argument("label")
    p.set_defaults(fn=cmd_done)

    p = sub.add_parser("restic", help="run restic on the shared repo (snapshots, mount, "
                       "restore, find...)")
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_restic)

    a = ap.parse_args(argv)
    if CONFIG_ERROR:
        die(str(CONFIG_ERROR))
    try:
        a.fn(a)
    except subprocess.CalledProcessError as e:
        die(f"command failed ({e.returncode}): {' '.join(map(str, e.cmd))}")
    except KeyboardInterrupt:
        die("interrupted")

