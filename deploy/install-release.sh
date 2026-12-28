#!/bin/sh
# Install one verified quoth release into its own immutable, versioned venv.
#
#   QUOTH_HOME=DIR deploy/install-release.sh --assets DIR --sums FILE [--prefix DIR] [--python VERSION]
#   QUOTH_HOME=DIR deploy/install-release.sh --activate X.Y.Z [--prefix DIR]   # rollback / roll forward only
#   deploy/install-release.sh --assets DIR --sums FILE [--prefix DIR] [--python VERSION] --no-activate
#
# QUOTH_HOME is quoth's state folder (an absolute path); activating needs it.
# --prefix (or $QUOTH_PREFIX) holds every installed version and the quoth-current link.
# DIR holds the three release assets as published (wheel, sdist,
# quoth-<ver>-requirements.txt). FILE is a sha256sum-format list of the expected
# digests, from the accepted release record, never from DIR. The venv is built under
# <prefix>/quoth-<ver>.partial and renamed only after every check passes.
#
# Every caller (s6 services, cron scripts, the Hermes MCP entry, the control container)
# uses <prefix>/quoth-current/bin/..., a relative symlink to the active version,
# replaced atomically. --activate repoints it at an installed version: rollback is
# `--activate <previous version>`, then restart the sidecar and control services.
# First, that version checks the live index ($QUOTH_HOME/staging/serving.db, the nightly
# --pointer) with its own `quoth freshness`: an index it cannot use or cannot look at
# stops the switch, and the old version keeps running.
set -eu

prefix=${QUOTH_PREFIX:-}
python_version=3.13
assets=
sums=
activate=1
activate_only=

while [ $# -gt 0 ]; do
  case "$1" in
    --assets) assets=$2; shift 2 ;;
    --sums) sums=$2; shift 2 ;;
    --prefix) prefix=$2; shift 2 ;;
    --python) python_version=$2; shift 2 ;;
    --no-activate) activate=0; shift ;;
    --activate) activate_only=$2; shift 2 ;;
    *) echo "install-release: unknown argument $1" >&2; exit 2 ;;
  esac
done
fail() { echo "install-release: $*" >&2; exit 1; }
[ -n "$prefix" ] || { echo "install-release: --prefix (or QUOTH_PREFIX) is required" >&2; exit 2; }
case "$activate$activate_only:${QUOTH_HOME:-}" in
  0:*|*:/*) ;;  # --no-activate alone switches nothing
  *) echo "install-release: QUOTH_HOME (quoth's state folder, an absolute path) is required to activate" >&2; exit 2 ;;
esac

# Stop unless quoth-$1 (in $dir) can go on from the live index.
check_index() {
  index=$QUOTH_HOME/staging/serving.db
  # Prints the index's vault, or nothing when there is no index; any other failure stops here.
  vault=$("$dir/bin/python" -c 'import json, os, pathlib, sys
try:
    os.lstat(sys.argv[1])
except FileNotFoundError:
    sys.exit()
manifest = pathlib.Path(sys.argv[1]).resolve(strict=True).with_suffix(".manifest.json")
print(json.loads(manifest.read_text())["vault_root"])' "$index") \
    || fail "quoth-$1 is not activated: it cannot read the index $index or its manifest.
Make both readable, or point serving.db at another index, then run --activate $1"
  [ -n "$vault" ] || { echo "index not checked: there is none at $index"; return; }
  code=0
  report=$("$dir/bin/quoth" freshness --source "$index" --vault "$vault") || code=$?
  case $code in
    0|3) echo "index checked: quoth-$1 goes on from $index, no rebuild" ;;
    4) fail "quoth-$1 is not activated: it cannot use the index $index: $report
Point serving.db at an index quoth-$1 built (for a newer version, build one with it while the active one serves),
then run --activate $1: docs/FRESHNESS.md, 'Rebuilding across an index change'" ;;
    *) fail "quoth-$1 is not activated: it could not check the index $index against $vault: $report
Once both can be read and the vault is not changing, run --activate $1. A damaged index: point serving.db at another,
or at one built anew with \`quoth snapshot\`" ;;
  esac
}

# Atomically point <prefix>/quoth-current at quoth-$1 (relative link, so it
# resolves the same inside and outside a container that mounts <prefix> elsewhere).
activate_version() {
  dir=$prefix/quoth-$1
  case "$1" in *[!0-9A-Za-z.+-]*|'') fail "invalid version '$1'" ;; esac
  [ -d "$dir" ] && [ ! -L "$dir" ] || fail "$dir is not an installed version"
  [ -x "$dir/bin/quoth" ] || fail "$dir/bin/quoth missing"
  "$dir/bin/python" -c 'import quoth' || fail "$dir does not run on this interpreter"
  link=$prefix/quoth-current
  if [ -e "$link" ] && [ ! -L "$link" ]; then fail "$link exists and is not a symlink"; fi
  # A first install may have no state folder yet; after that, a missing one is a wrong path.
  [ ! -L "$link" ] || [ -d "$QUOTH_HOME" ] || fail "quoth-$1 is not activated: QUOTH_HOME is no folder: $QUOTH_HOME
Set it to quoth's state folder and run --activate $1"
  check_index "$1"
  tmp=$prefix/.quoth-current.$$
  rm -f "$tmp"
  ln -s "quoth-$1" "$tmp"
  # rename(2) over the old link: readers see the old or the new target, never neither.
  "$dir/bin/python" -I -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$tmp" "$link" \
    || { rm -f "$tmp"; fail "could not replace $link"; }
  echo "active: $link -> quoth-$1"
}

if [ -n "$activate_only" ]; then
  [ -z "$assets" ] && [ -z "$sums" ] || { echo "install-release: --activate takes no --assets/--sums" >&2; exit 2; }
  activate_version "$activate_only"
  exit 0
fi

[ -n "$assets" ] && [ -n "$sums" ] || { echo "install-release: --assets and --sums are required" >&2; exit 2; }
command -v uv >/dev/null || { echo "install-release: uv is required" >&2; exit 2; }

set -- "$assets"/quoth-*-py3-none-any.whl
[ $# -eq 1 ] && [ -f "$1" ] || fail "expected exactly one wheel in $assets"
wheel=$1
version=${wheel##*/quoth-}
version=${version%-py3-none-any.whl}
reqs=$assets/quoth-$version-requirements.txt
[ -f "$reqs" ] || fail "missing $reqs"

# Every installed file must match the externally supplied digest list.
for file in "$wheel" "$reqs"; do
  name=${file##*/}
  expected=$(awk -v n="$name" '{f=$2; sub(/^\*/, "", f); sub(/^.*\//, "", f); if (f == n) print $1}' "$sums")
  [ "$(printf '%s\n' "$expected" | grep -c .)" -eq 1 ] || fail "$name must appear exactly once in $sums"
  if command -v sha256sum >/dev/null; then
    actual=$(sha256sum "$file" | awk '{print $1}')
  else
    actual=$(shasum -a 256 "$file" | awk '{print $1}')
  fi
  [ "$actual" = "$expected" ] || fail "sha256 mismatch for $name"
done

target=$prefix/quoth-$version
partial=$target.partial
[ ! -e "$target" ] || fail "$target already exists; releases are immutable, choose a new version"
mkdir -p "$prefix"
rm -rf "$partial"

# Relocatable: console scripts keep working after the partial -> final rename.
uv venv --quiet --relocatable --python "$python_version" "$partial"
uv pip sync --quiet --require-hashes --python "$partial/bin/python" "$reqs"
uv pip install --quiet --no-deps --python "$partial/bin/python" "$wheel"

installed=$("$partial/bin/python" -c 'import quoth; print(quoth.__version__)')
[ "$installed" = "$version" ] || fail "installed version $installed != release $version"
"$partial/bin/quoth" --help >/dev/null
"$partial/bin/python" -c 'import onnxruntime, tokenizers' || fail "dense extra not importable"

mv "$partial" "$target"
"$target/bin/quoth" --help >/dev/null
chmod -R a-w "$target"

echo "installed quoth $version at $target"
if [ "$activate" -eq 1 ]; then
  activate_version "$version"
  echo "next: restart the sidecar and control services; run $prefix/quoth-current/bin/quoth health"
else
  echo "not activated, index not checked; later (checks it first, needs QUOTH_HOME): $0 --activate $version --prefix $prefix"
fi
