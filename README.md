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
| 710-09 keep tunnel flows on neighbour xmit | local fix | net-next has the same bug; not reported. Pablo's nf-next series "cache destination hw address for XMIT_NEIGH type" (v15, patchwork series 540868) resolves the outer next hop MAC for tunnels, which would remove the symptom |
| 710-10 clear tunnel offload state when popping the header | local fix | net-next has the same code; the drop needs fraglist GRO, off by default in mainline; not reported |

710-09: with hardware offload enabled in fw4, tunnel flows were switched to
direct xmit with an all-zero destination MAC, and TCP over MAP-E stalled after
the handshake. 710-10: with fraglist GRO (`rx-gro-list`, on by default in
OpenWrt) on the uplink, GRO aggregates kept the tunnel GSO state after the
outer header was removed, and `__dev_queue_xmit()` dropped them as
`SKB_BAD_GSO`.

The base is Linux 6.18.67 with OpenWrt `main` at b46cd5b9d. 710-01 is a squash:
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

## Verification

- Every patch, applied in order, builds `vmlinux` and modules for an x86_64 VM
  config with `CONFIG_WERROR=y`. The `airoha_ppe` and `mtk_ppe_offload` changes
  in 710-01 were compiled with `COMPILE_TEST`.
- In OpenWrt, `make target/linux/prepare` with this set applies every patch
  without fuzz or offset, and gives a kernel source tree identical (sha256 of
  every source, Kconfig and Makefile) to the one the tested image was built
  from.
- On a Cudy TR3000 (MT7981, OpenWrt SNAPSHOT r0-b46cd5b9d) on an NTT IPoE MAP-E
  line, with software and hardware offload enabled in fw4: IPv4 flows over
  MAP-E show `[OFFLOAD]`, none are in hardware, and the MAP-E device counters
  stay flat. A download to a 5 GHz Wi-Fi client moved 125 MiB in 12 s
  at 14% CPU (3% softirq), against 66 MiB at 24% CPU (10% softirq) on the
  normal path. The public sources used were rate-limited, so this shows the
  CPU cost, not the ceiling.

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
