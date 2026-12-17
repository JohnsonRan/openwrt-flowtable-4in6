#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""MAP-E (IPv4 over IPv6) flowtable offload tests. Run inside a throwaway VM
(tests/run-vm-test.sh): they create network namespaces and change kernel
tracing state.

    ft-lan            ft-rtr                          ft-br
    client  --veth--  br-lan[lan0]   wan0 --virtio-- br0    brtun (ip6tnl)
                      map0 (ip6tnl ipip6) ===========> 2001:db8:ffff::1
                      192.0.2.1 SNAT                  server 198.51.100.10

The router forwards IPv4 between br-lan and map0 through an nftables
flowtable on lan0 and wan0, as fw4 sets it up for MAP-E. Offloaded traffic
bypasses map0, so its packet counters show which path a flow took.

wan0 and br0 are the two virtio NICs that `vng --network loop` connects
through QEMU. Unlike a veth pair, which hands the sender's skb to the
receiver, they build a fresh skb for every received frame, as real NICs do.
The fraglist GRO case depends on that.
"""
import os
import subprocess
import sys
import time
import traceback

LAN, RTR, BR = "ft-lan", "ft-rtr", "ft-br"
CLIENT = "192.168.1.100"
CE4 = "192.0.2.1"
SNAT_PORTS = (4096, 4111)
SERVER = "198.51.100.10"
CE6 = "2001:db8:1::ce"
BR6 = "2001:db8:ffff::1"
WAN_MAC = "02:00:00:00:00:02"
TRACING = "/sys/kernel/tracing"
GRO_LIST_PROBE = "ft4in6_gro_list"


def sh(cmd, check=True, timeout=60):
    r = subprocess.run(cmd, shell=True, text=True, capture_output=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"command failed ({r.returncode}): {cmd}\n{r.stdout}{r.stderr}")
    return r


def ns(name, cmd, check=True):
    return sh(f"ip netns exec {name} {cmd}", check=check)


def run_py(name, code, timeout):
    return subprocess.run(["ip", "netns", "exec", name, "python3", "-c", code],
                          text=True, capture_output=True, timeout=timeout)


def spawn_py(name, code):
    return subprocess.Popen(["ip", "netns", "exec", name, "python3", "-c", code],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def stat(netns, dev, name):
    return int(ns(netns, f"cat /sys/class/net/{dev}/statistics/{name}").stdout)


def counters():
    return {
        "map_tx": stat(RTR, "map0", "tx_packets"),
        "map_rx": stat(RTR, "map0", "rx_packets"),
        "wan_tx": stat(RTR, "wan0", "tx_packets"),
        "wan_rx": stat(RTR, "wan0", "rx_packets"),
        "lan_drop": stat(RTR, "lan0", "tx_dropped"),
    }


def delta(before):
    after = counters()
    return {k: after[k] - before[k] for k in before}


def looped_nics():
    nics = sorted(n for n in os.listdir("/sys/class/net")
                  if os.path.basename(os.path.realpath(f"/sys/class/net/{n}/device/driver")) == "virtio_net")
    if len(nics) != 2:
        raise RuntimeError(f"need the two virtio NICs of vng --network loop, found {nics}")
    return nics


def setup_topology():
    rtr_nic, br_nic = looped_nics()
    for n in (LAN, RTR, BR):
        sh(f"ip netns del {n}", check=False)
        sh(f"ip netns add {n}")
        ns(n, "ip link set lo up")

    sh(f"ip link add lan_c netns {LAN} type veth peer name lan0 netns {RTR}")
    for nic, netns, name in ((rtr_nic, RTR, "wan0"), (br_nic, BR, "br0")):
        sh(f"ip link set {nic} down")
        sh(f"ip link set {nic} netns {netns}")
        ns(netns, f"ip link set {nic} name {name}")

    ns(LAN, "ip link set lan_c up")
    ns(LAN, f"ip addr add {CLIENT}/24 dev lan_c")
    ns(LAN, "ip route add default via 192.168.1.1")

    ns(RTR, "ip link add br-lan type bridge")
    ns(RTR, "ip link set lan0 master br-lan up")
    ns(RTR, "ip link set br-lan up")
    ns(RTR, "ip addr add 192.168.1.1/24 dev br-lan")
    ns(RTR, f"ip link set wan0 address {WAN_MAC} up")
    ns(RTR, "ip -6 addr add 2001:db8:1::2/64 dev wan0 nodad")
    ns(RTR, f"ip -6 addr add {CE6}/128 dev wan0 nodad")
    ns(RTR, "ip -6 route add default via 2001:db8:1::1 dev wan0")
    ns(RTR, f"ip -6 tunnel add map0 mode ipip6 remote {BR6} local {CE6} "
            "dev wan0 encaplimit none hoplimit 64")
    ns(RTR, "ip link set map0 mtu 1460 up")
    ns(RTR, f"ip addr add {CE4}/32 dev map0")
    ns(RTR, "ip route add default dev map0")
    ns(RTR, "sysctl -qw net.ipv4.ip_forward=1 net.ipv6.conf.all.forwarding=1")

    ns(BR, "ip link set br0 address 02:00:00:00:00:01 up")
    ns(BR, "ip -6 addr add 2001:db8:1::1/64 dev br0 nodad")
    ns(BR, f"ip -6 addr add {BR6}/128 dev lo")
    ns(BR, f"ip -6 tunnel add brtun mode ipip6 remote {CE6} local {BR6} "
           "dev br0 encaplimit none hoplimit 64")
    ns(BR, "ip link set brtun mtu 1460 up")
    ns(BR, f"ip addr add {SERVER}/32 dev lo")
    ns(BR, f"ip route add {CE4}/32 dev brtun")
    ns(BR, "sysctl -qw net.ipv4.ip_forward=1 net.ipv6.conf.all.forwarding=1")


def setup_nft(devices):
    lo, hi = SNAT_PORTS
    rules = f"""
flush ruleset
table inet fw4 {{
    flowtable ft {{
        hook ingress priority filter
        devices = {{ {", ".join(devices)} }}
        counter
    }}
    chain forward {{
        type filter hook forward priority filter; policy accept;
        meta l4proto {{ tcp, udp }} ct state established,related flow add @ft
    }}
    chain srcnat {{
        type nat hook postrouting priority srcnat; policy accept;
        oifname "map0" meta l4proto {{ tcp, udp }} snat ip to {CE4}:{lo}-{hi}
        oifname "map0" ip protocol icmp snat ip to {CE4}
    }}
}}
"""
    p = subprocess.run(["ip", "netns", "exec", RTR, "nft", "-f", "-"],
                       input=rules, text=True, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"nft failed:\n{p.stderr}")
    ns(LAN, f"ping -c 1 -W 2 {SERVER}")


def assert_offloaded(d, label, min_wan=500, max_map=40):
    assert d["wan_tx"] + d["wan_rx"] > min_wan, f"{label}: too little traffic on wan0: {d}"
    assert d["map_tx"] < max_map and d["map_rx"] < max_map, \
        f"{label}: traffic went through map0, not the flowtable: {d}"
    # TCP recovers from drops, so a passing transfer alone proves little.
    assert d["lan_drop"] == 0, f"{label}: lan0 dropped {d['lan_drop']} packets (SKB_BAD_GSO?): {d}"


SNIFFER = r"""
import socket, sys
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(0x86dd))
s.bind(('br0', 0))
s.settimeout(5.0)
bad, seen = set(), 0
while seen < 200:
    try:
        pkt = s.recv(2048)
    except socket.timeout:
        break
    if len(pkt) >= 54 and pkt[14 + 6] == 4:  # IPv6 next header IPIP
        seen += 1
        src = ':'.join(f'{b:02x}' for b in pkt[6:12])
        if src != sys.argv[1]:
            bad.add(src)
print(f'SNIFF ipip6={seen} bad_src={sorted(bad)}')
sys.exit(1 if bad or seen < 10 else 0)
"""

ECHO_SERVER = r"""
import socket
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('%s', 18080))
s.listen(1)
c, addr = s.accept()
total = 0
while True:
    d = c.recv(65536)
    if not d:
        break
    total += len(d)
    c.sendall(d)
c.close()
print(f'peer={addr[0]}:{addr[1]} bytes={total}')
""" % SERVER

ECHO_CLIENT = r"""
import hashlib, os, socket, threading
payload = os.urandom(2 * 1024 * 1024)
s = socket.create_connection(('%s', 18080), timeout=10)
got = bytearray()
def reader():
    while len(got) < len(payload):
        d = s.recv(65536)
        if not d:
            break
        got.extend(d)
t = threading.Thread(target=reader)
t.start()
mv = memoryview(payload)
for off in range(0, len(payload), 1300):
    s.sendall(mv[off:off + 1300])
s.shutdown(socket.SHUT_WR)
t.join()
assert hashlib.sha256(got).digest() == hashlib.sha256(payload).digest(), 'echo mismatch'
print(f'sent={len(payload)} got={len(got)}')
""" % SERVER


def tcp_echo(label):
    """TCP both ways; checks SNAT and the source MAC of fast path frames."""
    before = counters()
    sniffer = subprocess.Popen(["ip", "netns", "exec", BR, "python3", "-c", SNIFFER, WAN_MAC],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    srv = spawn_py(BR, ECHO_SERVER)
    time.sleep(0.3)
    cli = run_py(LAN, ECHO_CLIENT, timeout=30)
    srv_out, srv_err = srv.communicate(timeout=15)
    snf_out, snf_err = sniffer.communicate(timeout=15)
    d = delta(before)
    print(f"[{label}] tcp echo: {cli.stdout.strip()} | {srv_out.strip()} | {snf_out.strip()} | {d}")
    assert cli.returncode == 0, f"{label}: client failed: {cli.stderr}"
    assert srv.returncode == 0, f"{label}: server failed: {srv_err}"
    assert sniffer.returncode == 0, f"{label}: bad source MAC on fast path frames: {snf_out}{snf_err}"
    peer_ip, peer_port = srv_out.split()[0].split("=")[1].split(":")
    assert peer_ip == CE4, f"{label}: unexpected SNAT address {peer_ip}"
    assert SNAT_PORTS[0] <= int(peer_port) <= SNAT_PORTS[1], f"{label}: SNAT port {peer_port}"
    assert_offloaded(d, label)


UDP_SERVER = r"""
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(('%s', 19090))
s.settimeout(5.0)
for _ in range(400):
    d, a = s.recvfrom(2048)
    s.sendto(d, a)
print('udp server ok')
""" % SERVER

UDP_CLIENT = r"""
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(5.0)
for i in range(400):
    m = b'%%04d' %% i + b'X' * 1000
    s.sendto(m, ('%s', 19090))
    r, _ = s.recvfrom(2048)
    assert r == m, f'mismatch at {i}'
print('udp client ok')
""" % SERVER


def udp_echo(label):
    before = counters()
    srv = spawn_py(BR, UDP_SERVER)
    time.sleep(0.2)
    cli = run_py(LAN, UDP_CLIENT, timeout=30)
    srv_out, srv_err = srv.communicate(timeout=15)
    d = delta(before)
    print(f"[{label}] udp echo: {cli.stdout.strip()} | {srv_out.strip()} | {d}")
    assert cli.returncode == 0 and srv.returncode == 0, f"{label}: {cli.stderr}{srv_err}"
    assert_offloaded(d, label, min_wan=790, max_map=20)


def udp_oversize():
    """A datagram over the tunnel MTU leaves the fast path and still arrives."""
    srv = spawn_py(BR, "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); "
                       f"s.bind(('{SERVER}',19091)); s.settimeout(5); d,a=s.recvfrom(4096); s.sendto(d,a)")
    time.sleep(0.2)
    cli = run_py(LAN, "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(5); "
                      f"m=b'Z'*2200; s.sendto(m,('{SERVER}',19091)); r,_=s.recvfrom(4096); assert r==m",
                 timeout=15)
    srv.communicate(timeout=10)
    assert cli.returncode == 0 and srv.returncode == 0, f"oversize UDP failed: {cli.stderr}"
    print("udp oversize: ok")


def write(path, value, append=False):
    # tracefs files cannot seek, which open(..., "a") does.
    fd = os.open(path, os.O_WRONLY | (os.O_APPEND if append else os.O_TRUNC))
    try:
        os.write(fd, value.encode())
    finally:
        os.close(fd)


def kprobe_hits(name):
    with open(f"{TRACING}/kprobe_profile") as f:
        for line in f:
            fields = line.split()
            if fields and fields[0] == name:
                return int(fields[1])
    raise RuntimeError(f"kprobe {name} not in kprobe_profile")


DOWNLOAD_SERVER = r"""
import hashlib, os, socket
data = os.urandom(32 * 1024 * 1024)
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('%s', 18081))
s.listen(1)
c, _ = s.accept()
c.sendall(data)
c.close()
print(hashlib.sha256(data).hexdigest())
""" % SERVER

DOWNLOAD_CLIENT = r"""
import hashlib, socket, sys
s = socket.create_connection(('%s', 18081), timeout=10)
h, total = hashlib.sha256(), 0
try:
    while True:
        d = s.recv(1 << 20)
        if not d:
            break
        h.update(d)
        total += len(d)
except socket.timeout:
    print(f'stalled after {total} bytes')
    sys.exit(1)
print(h.hexdigest(), total)
""" % SERVER


def tcp_download_fraglist():
    """Download over the tunnel with fraglist GRO on the uplink (710-10).

    OpenWrt enables rx-gro-list by default. GRO then aggregates the IPv4 in
    IPv6 packets into fraglist skbs marked as encapsulated, without an inner
    transport header. If popping the tunnel header keeps that state,
    __dev_queue_xmit() drops every aggregate as SKB_BAD_GSO. On the router
    bulk downloads stalled; here TCP gets through on retransmits, so the case
    counts the drops on lan0 instead of relying on the transfer failing.

    Over a veth pair the bug does not show: the receiver gets the sender's
    skb, whose inner header offsets from the tunnel encapsulation are still
    valid. That is why wan0 is a looped virtio NIC.
    """
    if not os.path.exists(f"{TRACING}/kprobe_events"):
        sh(f"mount -t tracefs nodev {TRACING}")
    write(f"{TRACING}/kprobe_events", f"p:{GRO_LIST_PROBE} skb_gro_receive_list\n", append=True)
    write(f"{TRACING}/tracing_on", "0")
    write(f"{TRACING}/events/kprobes/{GRO_LIST_PROBE}/enable", "1")

    # The QEMU hub between the NICs has no offloads, so br0 sends MTU-sized
    # frames and wan0 has them to aggregate.
    ns(RTR, "ethtool -K wan0 gro on rx-gro-list on")
    try:
        before = counters()
        hits0 = kprobe_hits(GRO_LIST_PROBE)
        srv = spawn_py(BR, DOWNLOAD_SERVER)
        time.sleep(0.3)
        cli = run_py(LAN, DOWNLOAD_CLIENT, timeout=60)
        if cli.returncode != 0:
            srv.kill()
        srv_out, srv_err = srv.communicate(timeout=30)
        hits = kprobe_hits(GRO_LIST_PROBE) - hits0
        d = delta(before)
        print(f"[fraglist] download: {cli.stdout.strip()} | gro_list merges={hits} | {d}")
        assert hits > 100, f"fraglist GRO did not aggregate on wan0 (merges={hits}); the case tests nothing"
        assert d["lan_drop"] == 0, f"lan0 dropped {d['lan_drop']} packets (SKB_BAD_GSO?)"
        assert cli.returncode == 0, f"download failed: {cli.stdout}{cli.stderr}"
        assert cli.stdout.split()[0] == srv_out.strip(), "download corrupted"
        assert_offloaded(d, "fraglist")
    finally:
        write(f"{TRACING}/events/kprobes/{GRO_LIST_PROBE}/enable", "0")
        write(f"{TRACING}/kprobe_events", f"-:{GRO_LIST_PROBE}\n", append=True)


STREAM_SERVER = r"""
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(('%s', 19092))
s.settimeout(3.0)
n = 0
try:
    while True:
        d, a = s.recvfrom(2048)
        s.sendto(d, a)
        n += 1
except socket.timeout:
    pass
print(f'echoed={n}')
""" % SERVER

# 50 datagrams/s for 6 s (or argv[1] seconds); reports how many of the last
# third came back.
STREAM_CLIENT = r"""
import socket, sys, threading, time
secs = float(sys.argv[1]) if len(sys.argv) > 1 else 6.0
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.connect(('%s', 19092))
s.settimeout(0.5)
got, done = set(), threading.Event()
def reader():
    while True:
        try:
            got.add(int(s.recv(2048)[:6]))
        except socket.timeout:
            if done.is_set():
                break
t = threading.Thread(target=reader)
t.start()
i, t0 = 0, time.monotonic()
while time.monotonic() - t0 < secs:
    s.send(b'%%06d' %% i + b'N' * 200)
    i += 1
    time.sleep(0.02)
done.set()
t.join()
tail = range(2 * i // 3, i)
print(f'sent={i} got={len(got)} tail={sum(n in got for n in tail)}/{len(tail)}')
""" % SERVER

# Destination MACs of the tunnel frames the router sends on wan0. Only
# ETH_P_ALL sockets see outgoing frames.
EGRESS_SNIFFER = r"""
import socket, sys, time
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(3))
s.bind(('wan0', 0))
s.settimeout(0.2)
end, dst = time.monotonic() + float(sys.argv[1]), {}
while time.monotonic() < end:
    try:
        pkt, addr = s.recvfrom(2048)
    except socket.timeout:
        continue
    if (addr[2] == socket.PACKET_OUTGOING and len(pkt) >= 54
            and pkt[12:14] == b'\x86\xdd' and pkt[20] == 4):
        mac = ':'.join(f'{b:02x}' for b in pkt[:6])
        dst[mac] = dst.get(mac, 0) + 1
print('dst=' + ','.join(f'{m}/{n}' for m, n in sorted(dst.items())))
"""


def udp_neigh_deleted():
    """A flow keeps a valid next hop after its neighbour entry goes (710-11).

    Tunnel flows use neighbour xmit, which looks the outer next hop up per
    packet. When the entry is gone (neighbour GC, or "ip neigh del" as here),
    the lookup creates an empty one. Without 710-11 the fast path then sends
    to 00:00:00:00:00:00 and never starts resolution, so the flow stays dead.
    """
    gw = "2001:db8:1::1"
    before = counters()
    srv = spawn_py(BR, STREAM_SERVER)
    time.sleep(0.2)
    cli = spawn_py(LAN, STREAM_CLIENT)
    time.sleep(1.5)
    ct = ns(RTR, "cat /proc/net/nf_conntrack").stdout
    offloaded = any("dport=19092" in l and "[OFFLOAD]" in l for l in ct.splitlines())
    sniffer = subprocess.Popen(["ip", "netns", "exec", RTR, "python3", "-c", EGRESS_SNIFFER, "4"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.3)
    ns(RTR, f"ip -6 neigh del {gw} dev wan0")
    snf_out, snf_err = sniffer.communicate(timeout=15)
    cli_out, cli_err = cli.communicate(timeout=20)
    srv_out, srv_err = srv.communicate(timeout=20)
    neigh = ns(RTR, f"ip -6 neigh show {gw} dev wan0").stdout.strip()
    d = delta(before)
    print(f"[neigh] udp stream: {cli_out.strip()} | {srv_out.strip()} | {snf_out.strip()} "
          f"| neigh: {neigh or 'none'} | {d}")
    assert offloaded, "the stream was not offloaded before the neighbour was deleted"
    assert cli.returncode == 0 and srv.returncode == 0, f"stream failed: {cli_err}{srv_err}"
    assert sniffer.returncode == 0 and snf_out.startswith("dst="), f"sniffer failed: {snf_err}"
    frames = {m: int(n) for m, n in (e.rsplit("/", 1) for e in snf_out.strip()[4:].split(",") if e)}
    assert sum(frames.values()) > 100, f"the sniffer saw too few tunnel frames: {snf_out}"
    assert "00:00:00:00:00:00" not in frames, f"fast path sent to an all-zero MAC: {snf_out}"
    tail_got, tail_sent = map(int, cli_out.split("tail=")[1].split("/"))
    assert tail_got >= tail_sent * 9 // 10, f"the stream did not recover: {cli_out}"
    assert "lladdr" in neigh, f"the next hop was not resolved again: {neigh!r}"
    assert_offloaded(d, "neigh", min_wan=400, max_map=20)


FLOW_ADD_PROBE = "ft4in6_flow_add"


def udp_long_stream(secs=70):
    """A busy tunnel flow stays offloaded across the flowtable GC checks.

    The GC re-checks every offloaded flow once a second, and some checks
    (the 30 s neighbour check in the nf-next "cache destination hw address
    for XMIT_NEIGH type" series) only after a flow is 30 s old. A check that
    fails for a healthy flow tears it down, and the next packet through the
    forward chain offloads it again, so the stream itself still gets
    through. Count the offloads instead: a stream that stays offloaded is
    added to the flowtable exactly once.
    """
    if not os.path.exists(f"{TRACING}/kprobe_events"):
        sh(f"mount -t tracefs nodev {TRACING}")
    write(f"{TRACING}/kprobe_events", f"p:{FLOW_ADD_PROBE} flow_offload_add\n", append=True)
    write(f"{TRACING}/tracing_on", "0")
    write(f"{TRACING}/events/kprobes/{FLOW_ADD_PROBE}/enable", "1")
    try:
        before = counters()
        adds0 = kprobe_hits(FLOW_ADD_PROBE)
        srv = spawn_py(BR, STREAM_SERVER)
        time.sleep(0.2)
        cli = subprocess.Popen(["ip", "netns", "exec", LAN, "python3", "-c", STREAM_CLIENT, str(secs)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        cli_out, cli_err = cli.communicate(timeout=secs + 30)
        srv_out, srv_err = srv.communicate(timeout=30)
        adds = kprobe_hits(FLOW_ADD_PROBE) - adds0
        d = delta(before)
        print(f"[long] {secs}s udp stream: {cli_out.strip()} | {srv_out.strip()} "
              f"| flow adds={adds} | {d}")
        assert cli.returncode == 0 and srv.returncode == 0, f"stream failed: {cli_err}{srv_err}"
        assert adds == 1, f"the flow was offloaded {adds} times in {secs}s, so it was torn down in between"
        assert_offloaded(d, "long", min_wan=secs * 80, max_map=20)
    finally:
        write(f"{TRACING}/events/kprobes/{FLOW_ADD_PROBE}/enable", "0")
        write(f"{TRACING}/kprobe_events", f"-:{FLOW_ADD_PROBE}\n", append=True)


def check_dmesg():
    bad = [l for l in sh("dmesg").stdout.splitlines()
           if any(k in l for k in ("WARNING:", "BUG:", "Oops", "Call Trace:", "KASAN",
                                   "UBSAN", "possible recursive locking",
                                   "inconsistent lock", "rcu_sched", "refcount_t:"))]
    if bad:
        raise RuntimeError("kernel diagnostics in dmesg:\n" + "\n".join(bad[:30]))
    print("dmesg: clean")


def main():
    sh("dmesg -C")
    setup_topology()

    # Flowtable on the physical devices only, then also on map0 as fw4 does.
    for label, devices in (("phys", ["lan0", "wan0"]), ("fw4", ["lan0", "wan0", "map0"])):
        setup_nft(devices)
        tcp_echo(label)
        udp_echo(label)

    # Run the remaining cases even if one fails, so one run shows them all.
    failed = []
    for case in (udp_long_stream, tcp_download_fraglist, udp_neigh_deleted,
                 udp_oversize, check_dmesg):
        try:
            case()
        except Exception:
            traceback.print_exc(file=sys.stdout)
            failed.append(case.__name__)
    if failed:
        raise RuntimeError("failed cases: " + ", ".join(failed))
    print("ALL FLOWTABLE 4IN6 TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    except Exception:  # report and fail the VM run
        traceback.print_exc(file=sys.stdout)
        print("FAIL", flush=True)
        sys.exit(1)
