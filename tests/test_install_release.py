"""deploy/install-release.sh: the fixed quoth-current path, atomic repoint, rollback, the index check."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import quoth

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "install-release.sh"


def fake_version(prefix: Path, version: str, freshness: tuple[int, str] = (0, "fresh")) -> Path:
    """An installed version whose `quoth freshness` exits and reports as given."""
    venv = prefix / f"quoth-{version}"
    (venv / "bin").mkdir(parents=True)
    python = venv / "bin" / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    cli = venv / "bin" / "quoth"
    cli.write_text(f'#!/bin/sh\n[ "$1" = freshness ] || exit 0\necho "$@" >>"{prefix}/checks"\n'
                   f'echo \'{{"state": "{freshness[1]}"}}\'\nexit {freshness[0]}\n')
    cli.chmod(0o755)
    return venv


def activate(prefix: Path, version: str) -> subprocess.CompletedProcess:
    (prefix / "state").mkdir(exist_ok=True)
    return subprocess.run(["sh", str(SCRIPT), "--activate", version, "--prefix", str(prefix)],
                          capture_output=True, text=True, timeout=60, check=False,
                          env={**os.environ, "QUOTH_HOME": str(prefix / "state")})


def live_index(prefix: Path) -> Path:
    """The serving pointer of an install, to a snapshot whose manifest names its vault."""
    staging = prefix / "state" / "staging"
    staging.mkdir(parents=True)
    (staging / "nightly-1.db").write_bytes(b"x")
    (staging / "nightly-1.manifest.json").write_text(json.dumps({"vault_root": "/an invented/vault"}))
    (staging / "serving.db").symlink_to("nightly-1.db")
    return staging / "serving.db"


def test_activate_and_roll_back(tmp_path):
    fake_version(tmp_path, "1.0.0")
    fake_version(tmp_path, "1.1.0")
    current = tmp_path / "quoth-current"
    assert activate(tmp_path, "1.0.0").returncode == 0
    assert os.readlink(current) == "quoth-1.0.0"  # relative: same inside and outside a container
    assert current.resolve() == (tmp_path / "quoth-1.0.0").resolve()
    out = activate(tmp_path, "1.1.0")
    assert out.returncode == 0 and "quoth-current -> quoth-1.1.0" in out.stdout
    assert os.readlink(current) == "quoth-1.1.0"
    assert activate(tmp_path, "1.0.0").returncode == 0  # rollback = repoint
    assert os.readlink(current) == "quoth-1.0.0"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".quoth-current")]


@pytest.mark.parametrize("version", ["9.9.9", "../evil", ""])
def test_activate_refuses_unknown_versions_and_keeps_the_link(tmp_path, version):
    fake_version(tmp_path, "1.0.0")
    assert activate(tmp_path, "1.0.0").returncode == 0
    out = activate(tmp_path, version)
    assert out.returncode != 0
    assert os.readlink(tmp_path / "quoth-current") == "quoth-1.0.0"


def test_activate_refuses_a_version_whose_interpreter_is_gone(tmp_path):
    venv = fake_version(tmp_path, "1.0.0")
    (venv / "bin" / "python").write_text("#!/bin/sh\nexit 127\n")
    out = activate(tmp_path, "1.0.0")
    assert out.returncode != 0 and not (tmp_path / "quoth-current").is_symlink()


def test_an_upgrade_with_a_mistyped_quoth_home_keeps_the_link(tmp_path):
    """Only a first install may find no state folder: there is no index to check then."""
    run = ["sh", str(SCRIPT), "--prefix", str(tmp_path), "--activate"]
    env = {**os.environ, "QUOTH_HOME": str(tmp_path / "stat")}
    for version, code in (("1.0.0", 0), ("1.1.0", 1)):
        fake_version(tmp_path, version)
        out = subprocess.run([*run, version], capture_output=True, text=True, timeout=60, check=False, env=env)
        assert out.returncode == code, out.stderr
    assert "QUOTH_HOME is no folder" in out.stderr and "run --activate 1.1.0" in out.stderr
    assert os.readlink(tmp_path / "quoth-current") == "quoth-1.0.0"


def test_activate_never_replaces_a_real_directory(tmp_path):
    fake_version(tmp_path, "1.0.0")
    (tmp_path / "quoth-current").mkdir()
    out = activate(tmp_path, "1.0.0")
    assert out.returncode != 0 and "not a symlink" in out.stderr


def test_activate_takes_no_assets(tmp_path):
    out = subprocess.run(["sh", str(SCRIPT), "--activate", "1.0.0", "--assets", str(tmp_path), "--sums", "x",
                          "--prefix", str(tmp_path)], capture_output=True, text=True, timeout=60, check=False,
                         env={**os.environ, "QUOTH_HOME": str(tmp_path / "state")})
    assert out.returncode == 2 and "takes no --assets" in out.stderr


def test_prefix_is_required(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "QUOTH_PREFIX"}
    out = subprocess.run(["sh", str(SCRIPT), "--activate", "1.0.0"], capture_output=True, text=True,
                         timeout=60, check=False, env=env)
    assert out.returncode == 2 and "--prefix" in out.stderr


# ---------------------------------------------------------------- the index check before the switch

@pytest.mark.parametrize("code,state", [(0, "fresh"), (3, "stale")])
def test_activation_checks_the_live_index_with_the_version_being_activated(tmp_path, code, state):
    index = live_index(tmp_path)
    fake_version(tmp_path, "1.1.0", (code, state))
    out = activate(tmp_path, "1.1.0")
    assert out.returncode == 0 and "no rebuild" in out.stdout
    assert (tmp_path / "checks").read_text() == f"freshness --source {index} --vault /an invented/vault\n"
    assert os.readlink(tmp_path / "quoth-current") == "quoth-1.1.0"


@pytest.mark.parametrize("code,state,said", [(4, "incompatible", "Rebuilding across an index change"),
                                             (5, "invalid", "could not check"), (1, "", "could not check")])
def test_activation_stops_when_the_index_does_not_fit(tmp_path, code, state, said):
    fake_version(tmp_path, "1.0.0")
    assert activate(tmp_path, "1.0.0").returncode == 0
    live_index(tmp_path)
    fake_version(tmp_path, "1.1.0", (code, state))
    out = activate(tmp_path, "1.1.0")
    assert out.returncode == 1 and said in out.stderr and f'"state": "{state}"' in out.stderr
    assert "run --activate 1.1.0" in out.stderr  # it is installed: the install command would refuse it
    assert os.readlink(tmp_path / "quoth-current") == "quoth-1.0.0"


def test_a_refused_index_names_the_way_on_for_an_older_version_too(tmp_path):
    live_index(tmp_path)
    fake_version(tmp_path, "0.9.0", (4, "incompatible"))
    out = activate(tmp_path, "0.9.0")
    assert "Point serving.db at an index quoth-0.9.0 built" in out.stderr and "newer version" in out.stderr


def test_a_pointer_to_nothing_stops_the_activation(tmp_path):
    live_index(tmp_path).resolve().unlink()
    fake_version(tmp_path, "1.0.0")
    out = activate(tmp_path, "1.0.0")
    assert out.returncode == 1 and "cannot read the index" in out.stderr and "run --activate 1.0.0" in out.stderr
    assert not (tmp_path / "quoth-current").is_symlink()


def test_a_first_install_without_an_index_says_so_and_activates(tmp_path):
    fake_version(tmp_path, "1.0.0")
    out = activate(tmp_path, "1.0.0")
    said = [line for line in out.stdout.splitlines() if "index not checked" in line]
    assert out.returncode == 0 and len(said) == 1 and str(tmp_path / "state" / "staging") in said[0]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder of mode 000")
def test_an_index_that_cannot_be_looked_at_stops_the_activation(tmp_path):
    index = live_index(tmp_path)
    fake_version(tmp_path, "1.0.0")
    index.parent.chmod(0)
    try:
        out = activate(tmp_path, "1.0.0")
    finally:
        index.parent.chmod(0o755)
    assert out.returncode == 1 and "cannot read the index" in out.stderr
    assert not (tmp_path / "quoth-current").is_symlink() and not (tmp_path / "checks").exists()


def install(tmp_path: Path, *flags: str, quoth_home: str | None) -> subprocess.CompletedProcess:
    """The whole script, with a `uv` that puts a fake version where the venv would be; the
    live index needs a rebuild, so only a switch that skips the check can move the link."""
    version, prefix, assets = quoth.__version__, tmp_path / "venvs", tmp_path / "assets"
    live_index(prefix)
    venv = fake_version(prefix, version, (4, "incompatible"))
    python = venv / "bin" / "python"  # the dense extra is not installed here
    python.write_text(python.read_text().replace("exec", 'case "$*" in *onnxruntime*) exit 0;; esac\nexec'))
    venv.rename(tmp_path / "ready")
    assets.mkdir()
    names = [f"quoth-{version}-py3-none-any.whl", f"quoth-{version}-requirements.txt"]
    for name in names:
        (assets / name).write_text(name)
    (tmp_path / "sums").write_text("".join(
        f"{hashlib.sha256(name.encode()).hexdigest()}  {name}\n" for name in names))
    (tmp_path / "bin").mkdir()
    uv = tmp_path / "bin" / "uv"
    uv.write_text(f'#!/bin/sh\n[ "$1" = venv ] || exit 0\nfor last; do :; done\nmv "{tmp_path}/ready" "$last"\n')
    uv.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "QUOTH_HOME"}
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
    if quoth_home is not None:
        env["QUOTH_HOME"] = quoth_home
    out = subprocess.run(["sh", str(SCRIPT), "--assets", str(assets), "--sums", str(tmp_path / "sums"),
                          "--prefix", str(prefix), *flags], capture_output=True, text=True, timeout=60, check=False,
                         env=env, cwd=tmp_path)
    if (prefix / f"quoth-{version}").exists():
        (prefix / f"quoth-{version}").chmod(0o755)  # so pytest can delete it
        (prefix / f"quoth-{version}" / "bin").chmod(0o755)
    assert not (prefix / "quoth-current").is_symlink()
    return out


def test_an_install_checks_the_index_before_it_switches(tmp_path):
    out = install(tmp_path, quoth_home=str(tmp_path / "venvs" / "state"))
    assert out.returncode == 1 and f"installed quoth {quoth.__version__}" in out.stdout
    assert "cannot use the index" in out.stderr and "--activate " + quoth.__version__ in out.stderr


def test_an_install_without_activation_needs_no_quoth_home(tmp_path):
    out = install(tmp_path, "--no-activate", quoth_home=None)
    assert out.returncode == 0 and "index not checked" in out.stdout
    assert not (tmp_path / "venvs" / "checks").exists()


# A relative or unexpanded path would be looked up from wherever the script runs.
NO_HOME = [None, "", "venvs/state", "~/state"]


@pytest.mark.parametrize("quoth_home", NO_HOME)
def test_an_install_that_activates_needs_quoth_home_before_it_installs(tmp_path, quoth_home):
    out = install(tmp_path, quoth_home=quoth_home)
    assert out.returncode == 2 and "QUOTH_HOME" in out.stderr and len(out.stderr.splitlines()) == 1
    assert not (tmp_path / "venvs" / f"quoth-{quoth.__version__}").exists()


@pytest.mark.parametrize("quoth_home", NO_HOME)
def test_activate_needs_quoth_home(tmp_path, quoth_home):
    live_index(tmp_path)
    fake_version(tmp_path, "1.0.0", (4, "incompatible"))
    env = {k: v for k, v in os.environ.items() if k != "QUOTH_HOME"}
    if quoth_home is not None:
        env["QUOTH_HOME"] = quoth_home
    out = subprocess.run(["sh", str(SCRIPT), "--activate", "1.0.0", "--prefix", str(tmp_path)],
                         capture_output=True, text=True, timeout=60, check=False, env=env, cwd=tmp_path)
    assert out.returncode == 2 and "QUOTH_HOME" in out.stderr
    assert not (tmp_path / "quoth-current").is_symlink()
