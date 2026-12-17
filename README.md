# openwrt-flowtable-4in6

Kernel patches for OpenWrt with Linux 6.18 that let the netfilter flowtable
software fast path forward traffic routed through IPIP and IP6IP6 tunnels,
including IPv4 over IPv6 (MAP-E).

Without them the flowtable stops at the tunnel device: every packet of a MAP-E
flow is still encapsulated or decapsulated by `ip6_tunnel` and passes the outer
IPv6 stack. With them, an established flow is forwarded from the LAN device to
the uplink (and back) in one step, with the outer IPv6 header added or removed
in the fast path.

## Patches

All patches go in `target/linux/generic/pending-6.18`, after
`709-netfilter-flowtable-advertise-the-vlan-match-in-used_keys.patch` and
before `710-bridge-add-knob-for-filtering-rx-tx-BPDU-pack.patch`.

| Patch | Origin | Upstream status |
|---|---|---|
| 710-01 backport IP tunnel offload from net-next | 42 net-next commits, squashed and adapted to 6.18 and OpenWrt 708 (the patch lists them) | in net-next |
| 710-02 use `skb_pull_rcsum()` to pull IPIP tunnel header | Pablo Neira Ayuso, [nf patch](https://patch.msgid.link/20261020222909.1937894-1-pablo@netfilter.org) | posted, not in net-next when this was taken |
| 710-03 … 710-07 IPv4 over IPv6 flowtable offload | Lorenzo Bianconi, nf-next v4 [1/8](https://patch.msgid.link/20261207-flowtable-sw-accel-ip6ip-sit-v4-1-7c5cfc0eb94d@oss.qualcomm.com) to 5/8 (6/8 is a selftest, 7/8 is SIT, 8/8 a SIT selftest) | posted |
| 710-08 do not offload MAP-E tunnels with FMRs | local; FMRs only exist with OpenWrt patch 666 | OpenWrt-only |
| 710-09 keep tunnel flows on neighbour xmit | local fix | net-next has the same bug; [reported](https://patch.msgid.link/179751081706.6107.14132563313416466562@gmail.com) in the thread of Pablo's nf-next series "cache destination hw address for XMIT_NEIGH type" (v15, patchwork series 540868), which resolves the outer next hop MAC for tunnels. Pablo [suggests removing](https://patch.msgid.link/ayPZzYq-K0964Bwf@chamomile) the forced direct xmit under hardware offload instead, on top of that series; no patch yet |
| 710-10 clear tunnel offload state when popping the header | local fix | net-next has the same code; the drop needs fraglist GRO, off by default in mainline; not reported |
| 710-11 do not transmit to an unresolved neighbour | Miguel Angel Nubla, [nf patch](https://patch.msgid.link/20261211-flowtable-neigh-zero-mac-v1-1-46bf5738021e@gmail.com), context adapted to 710-03 … 710-07 | posted, no review yet when this was taken. Pablo's v15 3/4 fixes the same bug by caching the destination MAC instead; on this set its 30 s GC neighbour check tears every IPv4-in-IPv6 flow down, [reported](https://patch.msgid.link/CAJobxikNqyuP36uH3BbmY_984JTURwxO6S3255q3j_QQ2he-8w@mail.gmail.com) |

710-09: with hardware offload enabled in fw4, tunnel flows were switched to
direct xmit with an all-zero destination MAC, and TCP over MAP-E stalled after
the handshake. 710-10: with fraglist GRO (`rx-gro-list`, on by default in
OpenWrt) on the uplink, GRO aggregates kept the tunnel GSO state after the
outer header was removed, and `__dev_queue_xmit()` dropped them as
`SKB_BAD_GSO`. 710-11: tunnel flows use neighbour xmit, which takes the
destination MAC from the next hop's neighbour entry without checking it. Once
that entry is gone (neighbour GC, or `ip neigh del`), the lookup creates an
empty one, and the flow is sent to 00:00:00:00:00:00 until traffic on the
normal path resolves the address again or the flow ends.

The patches were made against Linux 6.18.67 with OpenWrt `main` at b46cd5b9d,
and apply without offset or fuzz on 6.18.68 at 3bff3809f. 710-01 is a squash:
when OpenWrt moves to a later 6.18.y or changes the 70x flowtable patches,
check that it still applies without fuzz.

## Install

```sh
scripts/install.sh /path/to/openwrt      # copy the patches
scripts/install.sh -u /path/to/openwrt   # remove them
```

The script replaces earlier versions of this set (including the old three-patch
layout) and stops if it finds a `710-NN-*` patch it does not know. OpenWrt
re-prepares the kernel on the next build because the patch directory changed.

## Use

- Enable software flow offloading in fw4 (`flow_offloading '1'` in the
  `defaults` section). With `flow_offloading_hw '1'` other flows still go to
  hardware; tunnel flows stay in the software fast path.
- `ip6_tnl_fill_forward_path()` refuses a tunnel, so its flows keep using the
  normal path, when it has FMRs, a numeric `encaplimit` (netifd's default is
  `ignore`), `collect_md`, or takes the traffic class, flow label or fwmark from
  the inner packet.
- To check: offloaded flows show `[OFFLOAD]` in `/proc/net/nf_conntrack`, and the
  counters of the tunnel device (`ip -s link show map-<name>`) stop growing
  while they run.

## Tests

`tests/` runs MAP-E traffic through a flowtable inside a throwaway KVM VM
(virtme-ng), on an x86_64 kernel built the way OpenWrt builds its generic
kernel: OpenWrt's generic files and backport, pending and hack patches, with
this repository's patches in place of any installed copies.

```sh
# as root (KVM); needs virtme-ng, python3, iproute2, nftables and ethtool
tests/build-vm-kernel.sh /path/to/openwrt   # cached in /root/.cache/openwrt-flowtable-4in6
tests/run-vm-test.sh
```

The build warns when one of this repository's patches needs an offset or fuzz.
In three namespaces (client, router, border relay with a server behind it),
`tests/flowtable_4in6.py` checks, with the flowtable on the physical devices
and then also on the tunnel device as fw4 sets it up:

- TCP and UDP both ways are offloaded and bypass the tunnel device, the
  source port stays in the SNAT range, fast path frames carry the uplink MAC
  as source, and nothing is dropped on the LAN side;
- a 70 s UDP stream is added to the flowtable once (a kprobe on
  `flow_offload_add()` counts it), so no flowtable GC check tears a healthy
  tunnel flow down. The stream alone would not show that: the next packet
  offloads the flow again;
- a download with fraglist GRO on the uplink (`rx-gro-list`, as OpenWrt
  enables by default) completes with nothing dropped on the LAN side. A
  kprobe on `skb_gro_receive_list()` makes sure GRO really built fraglist
  aggregates, so the case cannot pass without exercising 710-10;
- when the uplink next hop's neighbour entry is deleted during an offloaded
  UDP stream, no frame leaves for an all-zero MAC, the entry is resolved
  again and the stream recovers (710-11);
- a datagram over the tunnel MTU still arrives, and dmesg stays clean (the
  kernel has lockdep and RCU checking on).

From the 70 s stream on, a failing case does not stop the run; the run
reports every failed case at the end.

The uplink is a pair of virtio NICs wired to each other
(`vng --network loop`), not a veth pair. veth hands the sender's skb to the
peer, and the inner header offsets left over from the relay's own
encapsulation hide the 710-10 bug; a NIC builds a fresh skb on receive, as
real hardware does.

To see the tests catch a bug, build without the fix into another cache, e.g.
`VM_ROOT=/root/.cache/ft4in6-no-710-10 tests/build-vm-kernel.sh -x 710-10 …`,
then run `tests/run-vm-test.sh /root/.cache/ft4in6-no-710-10/current`. It
fails on the first TCP case already, since fraglist GRO is on by default.
Without 710-11 (`-x 710-11`) the neighbour case fails.

## Verification

- 710-01 to 710-10, applied in order, each build `vmlinux` and modules for an
  x86_64 VM config with `CONFIG_WERROR=y`. The `airoha_ppe` and
  `mtk_ppe_offload` changes in 710-01 were compiled with `COMPILE_TEST`.
  710-11 was compiled on top of them with `W=1` and `CONFIG_WERROR=y`.
- In OpenWrt, `make target/linux/prepare` with 710-01 to 710-10 on 6.18.67
  applied every patch without fuzz or offset, and gave a kernel source tree
  identical (sha256 of every source, Kconfig and Makefile) to the one the
  first tested image was built from. On 6.18.68 the whole set applies without
  fuzz or offset in `tests/build-vm-kernel.sh`, which applies OpenWrt's
  series the same way.
- On a Cudy TR3000 (MT7981, OpenWrt SNAPSHOT r0-3bff3809f, Linux 6.18.68,
  all eleven patches) on an NTT IPoE MAP-E line, with software and hardware
  offload enabled in fw4 and fraglist GRO on the uplink: IPv4 flows over
  MAP-E show `[OFFLOAD]`, none are in hardware, the MAP-E device counters stay
  flat, and the LAN ports drop nothing. Four parallel IPv4 downloads from
  Cloudflare's speed test to a 5 GHz Wi-Fi client, 18 s per run, back to back:

  | Path | Throughput | Router CPU (softirq) |
  |---|---|---|
  | normal path (MAP-E kept out of the fw4 `flow add` rule) | 295 Mbit/s | 90% (55%) |
  | flowtable fast path | 352 Mbit/s | 47% (11%) |

  On the normal path the CPU is the limit. On the fast path most of the
  remaining load is the Wi-Fi driver, and the Wi-Fi link or the server sets
  the rate, so this is not the ceiling. IPv6 to the same client, forwarded by
  the PPE and WED, reached 328 Mbit/s at 8% CPU.

## Limits

- Software fast path only. Tunnel flows are never offloaded to the MT7981 PPE
  or other hardware.
- Not tested: IPIP and IP6IP6 forwarding, DS-Lite, other SoCs, and the
  `airoha_ppe` change at runtime.
- The nf patch "fix pmtu discovery in nf_flow_tunnel_ip6ip6_push()" is not
  included: it targets a function that d0107f381622 replaced.
- 710-08 to 710-10 carry no `Signed-off-by`; add one before sending them
  upstream.

## License

GPL-2.0, as the Linux kernel. See [LICENSE](LICENSE).
