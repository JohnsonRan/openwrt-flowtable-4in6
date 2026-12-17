#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Boot the kernel from tests/build-vm-kernel.sh in a throwaway KVM VM with
# virtme-ng and run tests/flowtable_4in6.py inside it. Run as root (KVM).
# The guest uses the host's root filesystem, so the host needs python3,
# iproute2, nftables and ethtool.
set -eu

REPO_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
ROOT=${VM_ROOT:-/root/.cache/openwrt-flowtable-4in6}
KDIR=${1:-$ROOT/current}
CPUS=${VM_CPUS:-2}
MEM=${VM_MEM:-1G}

if [ ! -f "$KDIR/arch/x86/boot/bzImage" ]; then
	echo "ERROR: no VM kernel at $KDIR; run tests/build-vm-kernel.sh first" >&2
	exit 1
fi
for tool in python3 ip nft ethtool vng; do
	command -v "$tool" >/dev/null || { echo "ERROR: $tool not found" >&2; exit 1; }
done

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
cp "$REPO_DIR/tests/flowtable_4in6.py" "$STAGE/"

# --network loop: two virtio NICs wired together, the test's WAN link.
# vng does not reliably return the guest command's status, so decide from
# the marker the test prints last.
vng --run "$KDIR/arch/x86/boot/bzImage" \
	--cpus "$CPUS" \
	--memory "$MEM" \
	--force-9p \
	--network loop \
	--cwd "$STAGE" \
	--exec "python3 -u $STAGE/flowtable_4in6.py 2>&1" </dev/null | tee "$STAGE/out"
tr -d '\r\000' < "$STAGE/out" | grep -qx 'ALL FLOWTABLE 4IN6 TESTS PASSED'
