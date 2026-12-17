#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Build the VM test kernel: the Linux 6.18 release an OpenWrt tree uses, with
# OpenWrt's generic files and backport, pending and hack patches applied as
# OpenWrt applies them, this repository's patches in place of any installed
# copies, and the virtme-ng defaults plus tests/vm-kernel.config.
set -eu

usage() {
	echo "usage: $0 [-x PATCH-PREFIX]... <openwrt-dir>" >&2
	echo "  -x  leave out this repository's patches whose names start with" >&2
	echo "      PATCH-PREFIX, e.g. -x 710-10 to see a test catch that bug" >&2
	exit 2
}

die() {
	echo "ERROR: $*" >&2
	exit 1
}

REPO_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
FRAGMENT=$REPO_DIR/tests/vm-kernel.config

exclude=
while getopts x: opt; do
	case $opt in
	x) exclude="$exclude $OPTARG" ;;
	*) usage ;;
	esac
done
shift $((OPTIND - 1))
[ $# -eq 1 ] || usage

OPENWRT=$(CDPATH='' cd -- "$1" && pwd)
GENERIC=$OPENWRT/target/linux/generic
[ -f "$GENERIC/kernel-6.18" ] || die "$GENERIC/kernel-6.18 not found"

suffix=$(sed -n 's/^LINUX_VERSION-6\.18 = //p' "$GENERIC/kernel-6.18")
VERSION=6.18$suffix
SHA256=$(sed -n "s/^LINUX_KERNEL_HASH-$VERSION = //p" "$GENERIC/kernel-6.18")
[ -n "$suffix" ] && [ -n "$SHA256" ] || die "no 6.18 version or hash in $GENERIC/kernel-6.18"

ROOT=${VM_ROOT:-/root/.cache/openwrt-flowtable-4in6}
KDIR=$ROOT/linux-$VERSION
mkdir -p "$ROOT"

# The series, in the order OpenWrt applies it.
series=$ROOT/series
: > "$series"
for p in "$GENERIC"/backport-6.18/*; do
	echo "$p" >> "$series"
done
{
	for p in "$GENERIC"/pending-6.18/*; do
		case ${p##*/} in
		710-[0-9][0-9]-*) ;;
		*) echo "$p" ;;
		esac
	done
	for p in "$REPO_DIR"/patches/pending-6.18/*.patch; do
		skip=0
		for x in $exclude; do
			case ${p##*/} in
			"$x"*) skip=1 ;;
			esac
		done
		[ $skip -eq 1 ] && echo "leaving out ${p##*/}" >&2 && continue
		echo "$p"
	done
} | awk -F/ '{ print $NF "\t" $0 }' | LC_ALL=C sort | cut -f2- >> "$series"
for p in "$GENERIC"/hack-6.18/*; do
	echo "$p" >> "$series"
done

# Re-extract and re-patch only when the source changes; the config is
# regenerated below on every run and make rebuilds what it affects.
stamp=$( { echo "$VERSION"; while read -r p; do
	echo "${p##*/}"; cat "$p"; done < "$series"; } | sha256sum | cut -d' ' -f1)

if [ ! -f "$KDIR/.ft4in6-stamp" ] || [ "$(cat "$KDIR/.ft4in6-stamp")" != "$stamp" ]; then
	tarball=$ROOT/linux-$VERSION.tar.xz
	if [ ! -f "$tarball" ]; then
		if [ -f "$OPENWRT/dl/linux-$VERSION.tar.xz" ]; then
			cp "$OPENWRT/dl/linux-$VERSION.tar.xz" "$tarball.tmp"
		else
			curl -fsSL -o "$tarball.tmp" \
				"https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-$VERSION.tar.xz"
		fi
		printf '%s  %s\n' "$SHA256" "$tarball.tmp" | sha256sum -c - >/dev/null
		mv "$tarball.tmp" "$tarball"
	fi
	printf '%s  %s\n' "$SHA256" "$tarball" | sha256sum -c - >/dev/null

	rm -rf "$KDIR"
	tar -C "$ROOT" -xf "$tarball"
	for d in "$GENERIC/files" "$GENERIC/files-6.18"; do
		[ -d "$d" ] && cp -a "$d/." "$KDIR/"
	done

	log=$ROOT/patch.log
	: > "$log"
	while read -r p; do
		echo "Applying $p" >> "$log"
		patch -d "$KDIR" -p1 -f --no-backup-if-mismatch < "$p" >> "$log" 2>&1 ||
			die "patch failed: $p (see $log)"
	done < "$series"
	# Report hunks of this repository's patches that needed an offset or fuzz.
	awk -v repo="$REPO_DIR/" '/^Applying /{ cur = $2 }
		index(cur, repo) == 1 && /(offset|fuzz)/ { print "WARNING: " cur ": " $0 }' "$log" >&2
	echo "$stamp" > "$KDIR/.ft4in6-stamp"
fi

cd "$KDIR"
vng --kconfig --config "$FRAGMENT"
make olddefconfig >/dev/null

missing=0
for item in $(sed -n 's/^\(CONFIG_[A-Z0-9_]*\)=y$/\1/p' "$FRAGMENT"); do
	if ! grep -qx "$item=y" .config; then
		echo "ERROR: $item=y was dropped from the VM kernel .config" >&2
		missing=1
	fi
done
[ "$missing" = 0 ] || exit 1

make -j"$(nproc)" bzImage
test -f arch/x86/boot/bzImage
ln -sfn "$KDIR" "$ROOT/current"
echo "VM kernel ready: $KDIR"
