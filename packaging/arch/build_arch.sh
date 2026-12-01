#!/usr/bin/env bash
# Build the Arch package without makepkg.
#
#   packaging/arch/build_arch.sh [--out DIR]
#
# makepkg insists on running as a normal user under fakeroot, which a container
# does not always have. This PKGBUILD has no sources and no build step, so the
# only thing makepkg would do is run package() into $pkgdir and tar the result
# up. This script does exactly that with bash, reads the metadata out of the
# PKGBUILD, and writes a .pkg.tar.zst.
#
# The result is a valid Arch package: .PKGINFO first, then the file tree. It is
# not signed and its mtimes are the build time, which is what makepkg does too.
# It prints the path of the package it wrote.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
out=$root

while [ $# -gt 0 ]; do
  case "$1" in
    --out) out=$2; shift 2 ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "build_arch: unknown option: $1" >&2; exit 2 ;;
  esac
done

for tool in tar zstd; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "build_arch: $tool not found (Arch: pacman -S zstd)" >&2
    exit 1
  fi
done

PKGBUILD="$root/packaging/arch/PKGBUILD"
scratch=$(mktemp -d "${TMPDIR:-/tmp}/gamepadspeak-arch-XXXXXX")
trap 'rm -rf "$scratch"' EXIT
pkgdir="$scratch/pkg"
mkdir -p "$pkgdir"

# Read the metadata out of the PKGBUILD the way makepkg does: source it with
# package() replaced, then ask bash for the variables. Each value is written on
# its own line, so an array keeps its order and a scalar keeps its spaces.
# bash is what evaluates the file, so nothing is quoted a second time.
metadata=$(
  # shellcheck disable=SC1090  # the PKGBUILD, by design
  { . "$PKGBUILD" && cat <<EOF
scalar-pkgname $pkgname
scalar-pkgver $pkgver
scalar-pkgrel $pkgrel
scalar-pkgdesc $pkgdesc
scalar-url $url
EOF
    for v in "${license[@]}";    do printf 'license %s\n' "$v"; done
    for v in "${depends[@]}";    do printf 'depends %s\n' "$v"; done
    for v in "${optdepends[@]}"; do printf 'optdepends %s\n' "$v"; done
  }
)

# Turn those lines into the variables. Each list keeps its order, each scalar
# keeps its spaces, and nothing is re-parsed as shell code.
license=()
depends=()
optdepends=()
while IFS= read -r line; do
  kind=${line%% *}
  value=${line#* }
  case "$kind" in
    scalar-pkgname) pkgname=$value ;;
    scalar-pkgver) pkgver=$value ;;
    scalar-pkgrel) pkgrel=$value ;;
    scalar-pkgdesc) pkgdesc=$value ;;
    scalar-url) url=$value ;;
    license) license+=("$value") ;;
    depends) depends+=("$value") ;;
    optdepends) optdepends+=("$value") ;;
  esac
done <<< "$metadata"

# Run the PKGBUILD's own package() function, so this script and makepkg cannot
# drift: there is one description of the installed layout.
# startdir and pkgdir are read by the PKGBUILD below, not by this script.
# shellcheck disable=SC2034
startdir=$root
# shellcheck disable=SC1090
. "$PKGBUILD"
package


# .PKGINFO, in the key names pacman uses.
{
  printf 'pkgname = %s\n' "$pkgname"
  printf 'pkgbase = %s\n' "$pkgname"
  printf 'pkgver = %s-%s\n' "$pkgver" "$pkgrel"
  printf 'pkgdesc = %s\n' "$pkgdesc"
  printf 'url = %s\n' "$url"
  printf 'builddate = %s\n' "$(date +%s)"
  printf 'packager = %s\n' "TODO set a real maintainer before publishing"
  printf 'size = %s\n' "$(du -sb "$pkgdir" | cut -f1)"
  printf 'arch = any\n'
  for value in "${license[@]}"; do
    printf 'license = %s\n' "$value"
  done
  for value in "${depends[@]}"; do
    printf 'depend = %s\n' "$value"
  done
  for value in "${optdepends[@]}"; do
    printf 'optdepend = %s\n' "$value"
  done
} > "$pkgdir/.PKGINFO"

# One tar, one walk of the tree, with .PKGINFO first. GNU tar expands any
# directory it is given, so a -T list of paths duplicates files (once per
# ancestor), and dropping recursion loses the directory entries: neither is a
# package pacman would accept at its real size. Walking "." once is exact, and
# --sort=name keeps the result stable between builds.
mkdir -p "$out"
pkgfile="$out/${pkgname}-${pkgver}-${pkgrel}-any.pkg.tar.zst"

(
  cd "$pkgdir" || exit 1
  # .PKGINFO is named first so pacman reads it before any file, and it is
  # excluded from the walk of "." that follows so it is stored once. The
  # --no-anchored applies the exclusion to "." only; anchored to the whole
  # command it would drop the first member as well.
  tar --sort=name --mtime='@0' --owner=0 --group=0 --numeric-owner \
      -cf "$scratch/pkg.tar" ./.PKGINFO --no-anchored --exclude=./.PKGINFO .
)
zstd -q -19 --threads=0 -f -o "$pkgfile" "$scratch/pkg.tar"

echo "$pkgfile"
