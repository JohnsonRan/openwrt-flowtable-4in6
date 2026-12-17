#!/bin/sh
# Install (or remove with -u) the flowtable tunnel/4in6 patches in an
# OpenWrt tree that builds Linux 6.18.
set -eu

usage() {
	echo "usage: $0 [-u] <openwrt-dir>" >&2
	echo "  -u  remove the patches instead of installing them" >&2
	exit 2
}

remove=0
if [ "${1:-}" = "-u" ]; then
	remove=1
	shift
fi
[ $# -eq 1 ] || usage

src=$(cd "$(dirname "$0")/.." && pwd)/patches/pending-6.18
dst=$1/target/linux/generic/pending-6.18

if [ ! -d "$dst" ]; then
	echo "error: $dst not found; this needs an OpenWrt tree with Linux 6.18" >&2
	exit 1
fi

# Names this set used before; they are replaced on install. Add old names
# here whenever a patch is renamed or dropped.
legacy='710-01-net-dev-forward-path-tunnel-support.patch
710-02-netfilter-flowtable-tunnel-and-4in6-sw-acceleration.patch
710-03-net-ip6_tunnel-and-ipip-flowtable-offload.patch'

is_ours() {
	[ -e "$src/$1" ] || printf '%s\n' "$legacy" | grep -qxF "$1"
}

# OpenWrt applies every file in the directory in glob order. Refuse to run
# next to a 710-NN patch this set does not know, instead of guessing.
for f in "$dst"/710-[0-9][0-9]-*; do
	[ -e "$f" ] || continue
	b=${f##*/}
	if ! is_ours "$b"; then
		echo "error: unknown patch $f; move it away or add its name to legacy" >&2
		exit 1
	fi
done

for f in "$dst"/710-[0-9][0-9]-*; do
	[ -e "$f" ] || continue
	rm -f "$f"
	echo "removed ${f##*/}"
done

[ $remove -eq 1 ] && exit 0

for f in "$src"/*.patch; do
	cp "$f" "$dst/"
	echo "installed ${f##*/}"
done
echo "The next build re-prepares the kernel because the patch directory changed."
