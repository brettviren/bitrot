"""bitrot.config: XDG locations, per-host merging, validation."""

import tomllib

import pytest

from bitrot import config


def write(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text)
    return p


def test_defaults_follow_xdg(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for v in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "BITROT_CONFIG"):
        monkeypatch.delenv(v, raising=False)
    assert config.config_path() == tmp_path / ".config/bitrot/config.toml"
    s = config.load()
    assert not s.exists
    assert s["hdd"]["archive"] == str(tmp_path / ".local/share/bitrot/hdd")
    assert s["backup"]["cache_dir"] == str(tmp_path / ".cache/bitrot/backup")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert config.config_path() == tmp_path / "cfg/bitrot/config.toml"
    assert config.load()["hdd"]["archive"] == str(tmp_path / "data/bitrot/hdd")


def test_host_tables_merge_over_top_level(tmp_path):
    p = write(tmp_path, """
[restic]
repository = "/r"
[restic.env]
A = "top"
B = 2
[backup]
keep = { last = 3 }
[hosts.alpha.restic]
pass_entry = "alpha/restic"
[hosts.alpha.restic.env]
A = "alpha"
[hosts.alpha.backup]
extra_paths = ["~/sync"]
keep = { daily = 1 }
""")
    a = config.load(p, host="alpha")
    assert a["restic"]["repository"] == "/r"
    assert a["restic"]["pass_entry"] == "alpha/restic"
    assert a["restic"]["env"] == {"A": "alpha", "B": "2"}
    assert a["backup"]["extra_paths"] == ["~/sync"]
    assert a["backup"]["keep"] == {"last": 3, "daily": 1, "weekly": 8, "monthly": 12,
                                   "yearly": 10}
    b = config.load(p, host="beta")
    assert b["restic"]["pass_entry"] == "" and b["backup"]["extra_paths"] == []
    assert b["restic"]["env"] == {"A": "top", "B": "2"}


@pytest.mark.parametrize("text, msg", [
    ("[resitc]\nrepository = '/r'\n", "unknown section [resitc]"),
    ("[backup]\nrepo = '/r'\n", "unknown setting backup.repo"),
    ("[backup]\npush_hdd = 'no'\n", "backup.push_hdd must be a bool"),
    ("[restic]\nprime_ttl = true\n", "restic.prime_ttl must be a int"),
    ("[backup]\nkeep = { last = 'x' }\n", "backup.keep.last must be an integer"),
    ("[hosts.h.backup]\nnope = 1\n", "[hosts.h]: unknown setting backup.nope"),
    ("[restic\n", "config.toml"),
])
def test_bad_config(tmp_path, text, msg):
    with pytest.raises(config.ConfigError, match=None) as e:
        config.load(write(tmp_path, text), host="h")
    assert msg in str(e.value)


def test_example_parses_and_only_uses_known_keys(tmp_path):
    text = config.EXAMPLE.replace("{host}", "h")
    tomllib.loads(text)
    # uncommenting every setting still gives a valid config
    lines = [l[1:] if l.startswith("#") and "=" in l or l.startswith("#[") else l
             for l in text.splitlines()]
    p = write(tmp_path, "\n".join(lines))
    s = config.load(p, host="h")
    assert s["hosts"] if "hosts" in s else True
    assert s["backup"]["remote_repository"].startswith("sftp:")
