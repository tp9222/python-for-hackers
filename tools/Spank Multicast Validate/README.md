# spank-multicast-validate

Validate the Nessus finding **"TCP/IP Multicast Address Handling Remote DoS (spank.c)"** against a live host — remotely, with no credentials on the target.

A conformant TCP/IP stack **MUST silently drop** any TCP segment whose Layer‑3 *destination* is a multicast address. A buggy stack instead answers with a `SYN‑ACK` or `RST`. That reply *is* the vulnerability that `spank.c` abuses.

This script delivers a crafted TCP `SYN` to the target's real MAC (so the frame actually arrives) while setting the IP destination to a multicast address, then watches for a reply — exactly how Nessus tests it. It is an active check that sends a **small number of crafted packets, not a flood**.

> ⚠️ **Authorized testing only.** Only run this against hosts you own or have explicit written permission to test.

---

## How it works

The script runs two steps and compares the results:

1. **CONTROL** — a normal unicast `SYN` to the target, to prove the host is up and the path works.
2. **TEST** — a `SYN` with a **multicast IP destination**, delivered to the target's unicast MAC at Layer 2.

### Verdict logic

| Control (unicast) | Test (multicast) | Verdict | Meaning |
|---|---|---|---|
| Replies | Replies | 🔴 **TRUE POSITIVE** | Stack answers multicast‑destination TCP — non‑conformant, finding confirmed |
| Replies | Silent | 🟢 **FALSE POSITIVE** | Host reachable but correctly drops it — modern/conformant behavior |
| Silent | — | ⚪ **INCONCLUSIVE** | Host down / filtered / not on same subnet — can't conclude |

The host **must be on the same subnet** as the scanner. Routers will not forward the crafted frame, so an off‑subnet target cannot be validated.

---

## Requirements

- **Python 3**
- **[scapy](https://scapy.net/)** — `pip install scapy`
- **Raw‑socket privileges** — run as **Administrator** (Windows) or **root** (Linux/macOS)
- **Windows:** install **[Npcap](https://npcap.com)** with *WinPcap compatible* mode enabled
- The scanner must be on the **same subnet / Layer‑2 segment** as the target

---

## Installation

```bash
git clone https://github.com/<your-username>/spank-multicast-validate.git
cd spank-multicast-validate
pip install scapy
```

---

## Usage

```bash
# Linux / macOS
sudo python3 spank_muticast_poc.py 192.168.1.50

# Windows (elevated prompt)
python spank_muticast_poc.py 192.168.1.50
```

### Examples

```bash
# Pick specific ports and interface
python spank_muticast_poc.py 192.168.1.50 --ports 80,443,445,22 --iface "Ethernet"

# Use a different multicast destination, repeat the probe, and save evidence
python spank_muticast_poc.py 192.168.1.50 --multicast 224.0.0.1 --count 3 --pcap out.pcap

# List the interfaces scapy can see, then exit
python spank_muticast_poc.py --list-ifaces
```

### Options

| Option | Default | Description |
|---|---|---|
| `target` | *(required)* | Target IP address — must be on the same subnet |
| `--ports` | `80,443,445,22,135,3389` | Comma‑separated TCP ports to probe |
| `--multicast` | `224.0.0.1` | Multicast destination IP to forge |
| `--iface` | scapy auto | Interface to send on (e.g. `"Ethernet"` on Windows) |
| `--timeout` | `3.0` | Seconds to wait for replies per round |
| `--count` | `2` | How many times to repeat the probe |
| `--target-mac` | ARP lookup | Override the target MAC (use if ARP fails) |
| `--pcap` | — | Write all sent/received packets to a pcap file |
| `--list-ifaces` | — | List interfaces scapy sees, then exit |

---

## Exit codes

| Code | Verdict |
|---|---|
| `2` | TRUE POSITIVE |
| `0` | FALSE POSITIVE |
| `3` | INCONCLUSIVE |

Useful for scripting and CI pipelines.

---

## Remediation (if TRUE POSITIVE)

- Patch / update the OS or TCP/IP stack to a conformant version.
- Filter inbound packets with multicast destination addresses at the host firewall or network edge.

---

## Disclaimer

This tool is provided for **authorized security testing and educational purposes only**. The author assumes no liability for misuse. Always obtain explicit permission before testing any system you do not own.
