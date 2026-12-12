#!/usr/bin/env python3
"""
spank_multicast_validate.py

Validate the Nessus finding:
    "TCP/IP Multicast Address Handling Remote DoS (spank.c)"

WHAT IT DOES
------------
A conformant TCP/IP stack MUST silently drop any TCP segment whose Layer-3
*destination* is a multicast address (224.0.0.0 - 239.255.255.255). A buggy
stack instead answers with SYN-ACK or RST. That reply is the vulnerability.

This script delivers a TCP SYN to the target's real MAC (so the frame actually
arrives) while setting the IP destination to a multicast address, then watches
for a reply. No login/credentials on the target are needed -- only network
(Layer-2 / same-subnet) reachability, which is exactly how Nessus tests it.

VERDICT LOGIC
-------------
  1) CONTROL : normal unicast SYN to the target to confirm the host is up and
               the path works. If the control gets no reply at all, the test is
               INCONCLUSIVE (host down / filtered / not on the same subnet).
  2) TEST    : multicast-destination SYN delivered to the target's MAC.

  control replies + multicast replies  -> TRUE POSITIVE  (stack is buggy)
  control replies + multicast silent   -> FALSE POSITIVE (correct behavior)
  control silent                       -> INCONCLUSIVE    (can't conclude)

REQUIREMENTS
------------
  pip install scapy
  Windows: install Npcap (https://npcap.com) with "WinPcap compatible" mode.
  Run as Administrator (Windows) or root (Linux/macOS) -- raw sockets.
  Run on the SAME SUBNET as the target.

USAGE
-----
  sudo python3 spank_multicast_validate.py 192.168.1.50
  python  spank_multicast_validate.py 192.168.1.50 --ports 80,443,445,22 --iface "Ethernet"
  python  spank_multicast_validate.py 192.168.1.50 --multicast 224.0.0.1 --count 3 --pcap out.pcap

AUTHORIZATION
-------------
Only run this against hosts you are authorized to test. It sends a small number
of crafted packets (not a flood), but it is still active testing.
"""

import argparse
import os
import sys

try:
    from scapy.all import (
        Ether, IP, TCP, srp, getmacbyip, conf, wrpcap, get_if_list
    )
except ImportError:
    sys.exit("[!] scapy is not installed. Run:  pip install scapy")


def is_privileged():
    if os.name == "nt":
        try:
            import ctypes
            return ctypes.windll.shell32.IsUserAnAdmin() != 0
        except Exception:
            return False
    return os.geteuid() == 0


def parse_ports(s):
    ports = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        ports.append(int(part))
    return ports


def send_probe(target_mac, dst_ip, ports, iface, timeout, count):
    """
    Send one TCP SYN per port to dst_ip, delivered to target_mac at L2.
    Returns (answered, replies) where replies is a list of
    (dport, flags_string) for every TCP response seen.
    """
    pkts = []
    for dport in ports:
        pkts.append(
            Ether(dst=target_mac)
            / IP(dst=dst_ip)
            / TCP(sport=40000 + dport % 20000, dport=dport, flags="S")
        )

    all_replies = []
    sent = []
    for _ in range(count):
        ans, _unans = srp(pkts, iface=iface, timeout=timeout, verbose=0)
        for snd, rcv in ans:
            sent.append(snd)
            if rcv.haslayer(TCP):
                flags = rcv.sprintf("%TCP.flags%")
                all_replies.append((snd[TCP].dport, flags, rcv))
    return all_replies, sent


def main():
    ap = argparse.ArgumentParser(
        description="Validate Nessus spank.c multicast-handling DoS remotely "
                    "(no login on target).")
    ap.add_argument("target", help="Target IP address (must be on same subnet)")
    ap.add_argument("--ports", default="80,443,445,22,135,3389",
                    help="Comma-separated TCP ports to probe "
                         "(default: 80,443,445,22,135,3389)")
    ap.add_argument("--multicast", default="224.0.0.1",
                    help="Multicast destination IP to forge (default 224.0.0.1)")
    ap.add_argument("--iface", default=None,
                    help="Network interface to send on (default: scapy auto). "
                         "On Windows use the adapter name, e.g. \"Ethernet\".")
    ap.add_argument("--timeout", type=float, default=3.0,
                    help="Seconds to wait for replies per round (default 3)")
    ap.add_argument("--count", type=int, default=2,
                    help="How many times to repeat the probe (default 2)")
    ap.add_argument("--target-mac", default=None,
                    help="Override target MAC (skip ARP). Use if ARP fails but "
                         "you know the MAC.")
    ap.add_argument("--pcap", default=None,
                    help="Write all sent/received packets to this pcap file")
    ap.add_argument("--list-ifaces", action="store_true",
                    help="List interfaces scapy sees, then exit")
    args = ap.parse_args()

    if args.list_ifaces:
        print("Interfaces scapy can see:")
        for i in get_if_list():
            print("  ", i)
        return

    if not is_privileged():
        print("[!] Not running with admin/root privileges. Raw packet send "
              "will likely fail. Re-run elevated.", file=sys.stderr)

    if args.iface:
        conf.iface = args.iface

    ports = parse_ports(args.ports)
    if not ports:
        sys.exit("[!] No valid ports parsed from --ports")

    # ---- Resolve target MAC (proves same-subnet reachability) ----
    target_mac = args.target_mac
    if not target_mac:
        print(f"[*] Resolving MAC for {args.target} via ARP ...")
        target_mac = getmacbyip(args.target)
    if not target_mac:
        sys.exit(
            "[!] Could not resolve the target's MAC address.\n"
            "    The host must be on the SAME SUBNET as this machine for a\n"
            "    valid test (routers will not deliver the forged frame).\n"
            "    If it IS on the same subnet, check interface/--iface, firewall,\n"
            "    or supply --target-mac manually.")
    print(f"[*] Target MAC: {target_mac}")

    captured = []

    # ---- Step 1: CONTROL (unicast) ----
    print(f"\n[*] CONTROL: unicast SYN to {args.target} on ports {ports} ...")
    ctrl_replies, ctrl_sent = send_probe(
        target_mac, args.target, ports, args.iface, args.timeout, args.count)
    captured += [s for s in ctrl_sent]
    captured += [r[2] for r in ctrl_replies]

    if ctrl_replies:
        seen = sorted({(p, f) for p, f, _ in ctrl_replies})
        print("    [+] Host reachable. Unicast replies:")
        for p, f in seen:
            print(f"        port {p}: flags={f}")
        control_ok = True
    else:
        print("    [-] No unicast reply on any probed port.")
        control_ok = False

    # ---- Step 2: TEST (multicast destination) ----
    print(f"\n[*] TEST: SYN with multicast dest {args.multicast} delivered to "
          f"{target_mac} ...")
    mc_replies, mc_sent = send_probe(
        target_mac, args.multicast, ports, args.iface, args.timeout, args.count)
    captured += [s for s in mc_sent]
    captured += [r[2] for r in mc_replies]

    if mc_replies:
        seen = sorted({(p, f) for p, f, _ in mc_replies})
        print("    [!] Target REPLIED to multicast-destination TCP:")
        for p, f in seen:
            print(f"        port {p}: flags={f}")
    else:
        print("    [+] No reply to multicast-destination TCP (correct behavior).")

    # ---- Verdict ----
    print("\n" + "=" * 60)
    if not control_ok:
        verdict = "INCONCLUSIVE"
        print("VERDICT: INCONCLUSIVE")
        print("  The host did not answer even normal unicast SYNs, so a silent")
        print("  multicast result proves nothing. Causes: host down, host-based")
        print("  firewall dropping all probes, wrong interface, or the target is")
        print("  not actually on this subnet. Fix reachability and re-run.")
    elif mc_replies:
        verdict = "TRUE POSITIVE"
        print("VERDICT: TRUE POSITIVE")
        print("  The stack answered TCP sent to a multicast destination. This is")
        print("  the non-conformant behavior spank.c abuses. Finding confirmed.")
        print("  Remediation: patch/update the OS or TCP/IP stack; filter inbound")
        print("  packets with multicast destination addresses at the host/edge.")
    else:
        verdict = "FALSE POSITIVE"
        print("VERDICT: FALSE POSITIVE")
        print("  Host is reachable (control replied) yet correctly dropped the")
        print("  multicast-destination TCP. Modern, conformant behavior -- the")
        print("  Nessus alert does not reproduce. Document as false positive.")
    print("=" * 60)

    if args.pcap and captured:
        try:
            wrpcap(args.pcap, captured)
            print(f"\n[*] Evidence written to {args.pcap} "
                  f"({len(captured)} packets)")
        except Exception as e:
            print(f"[!] Could not write pcap: {e}", file=sys.stderr)

    # exit code: 2=true positive, 0=false positive, 3=inconclusive
    sys.exit({"TRUE POSITIVE": 2, "FALSE POSITIVE": 0,
              "INCONCLUSIVE": 3}[verdict])


if __name__ == "__main__":
    main()
