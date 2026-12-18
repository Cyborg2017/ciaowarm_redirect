#!/usr/bin/env python3
"""Redirect Xiaowo gateway HTTP (80) / MQTT (1883) traffic to the HA local proxy.

Runs inside a Home Assistant add-on with host networking. It uses ARP steering so
the gateway sends its traffic to this host, then DNAT forwards only the gateway's
ports 80/1883 to the Ciaowarm MQTT integration local HTTP/MQTT ports. A health
check removes the DNAT rules when the HA local ports are unavailable so the
gateway can fall back to cloud access.
"""
from __future__ import annotations

import json
import re
import signal
import socket
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

OPTIONS_PATH = "/data/options.json"
CONFIG_ENTRIES_PATH = Path("/config/.storage/core.config_entries")
NAT_CHAIN = "CW_LOCAL_NAT"
POST_CHAIN = "CW_LOCAL_POST"
IPTABLES_BIN = "iptables"


def log(message: str):
    print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)


def run(cmd: list[str], check: bool = False):
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as err:
        result = subprocess.CompletedProcess(cmd, 127, "", str(err))
    if check and result.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)} -> {result.stderr.strip()}")
    return result


def count_nat_rules(binary: str) -> int | None:
    """Number of existing nat rules visible through one iptables backend."""
    result = run([binary, "-t", "nat", "-S"])
    if result.returncode != 0:
        return None
    return sum(1 for line in result.stdout.splitlines() if line.startswith("-A "))


def detect_iptables() -> bool:
    """Pick the iptables backend that owns the live NAT hooks.

    On HA OS the host firewall/docker may register the NAT hooks via
    iptables-legacy while the add-on image's default `iptables` is the nft
    flavor. NAT base chains at the same hook priority are only traversed for
    the framework that registered first, so rules inserted with the wrong
    backend are silently skipped (counters stay at 0). Prefer the backend
    that can actually see the host's existing nat rules.
    """
    global IPTABLES_BIN
    best: str | None = None
    best_rules = -1
    for binary in ("iptables-legacy", "iptables-nft", "iptables"):
        rules = count_nat_rules(binary)
        if rules is None:
            log(f"{binary}: not usable")
            continue
        log(f"{binary}: usable, {rules} existing nat rules")
        if rules > best_rules:
            best_rules = rules
            best = binary
    if best is None:
        return False
    IPTABLES_BIN = best
    log(f"Using {best} for NAT rules ({best_rules} host rules visible)")
    return True


def iptables(*args: str):
    result = run([IPTABLES_BIN, *args])
    if result.returncode != 0:
        error = (result.stderr or result.stdout).strip().replace("\n", " ")[:300]
        log(f"iptables failed ({result.returncode}) {' '.join(args)}: {error}")
    return result


def iptables_ok(*args: str) -> bool:
    return run([IPTABLES_BIN, *args]).returncode == 0


def load_options() -> dict:
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_default_route() -> tuple[str, str]:
    try:
        with open("/proc/net/route", "r", encoding="ascii") as f:
            lines = f.read().splitlines()[1:]
    except OSError:
        return "", ""
    best: tuple[int, str, str] | None = None
    for line in lines:
        cols = line.split()
        if len(cols) < 8 or cols[1] != "00000000":
            continue
        try:
            metric = int(cols[6])
        except ValueError:
            metric = 0
        gateway_hex = cols[2]
        router_ip = ""
        if gateway_hex and gateway_hex != "00000000":
            try:
                router_ip = socket.inet_ntoa(struct.pack("<I", int(gateway_hex, 16)))
            except (ValueError, OSError):
                router_ip = ""
        if best is None or metric < best[0]:
            best = (metric, cols[0], router_ip)
    if best is None:
        return "", ""
    return best[1], best[2]


def get_iface_mac(iface: str) -> str:
    with open(f"/sys/class/net/{iface}/address", "r", encoding="ascii") as f:
        return f.read().strip().lower()


def mac_bytes(mac: str) -> bytes:
    return bytes(int(part, 16) for part in mac.split(":"))


def detect_local_ip(router_ip: str, iface: str) -> str:
    targets = []
    if router_ip:
        targets.append((router_ip, 80))
    targets.extend([("223.5.5.5", 53), ("8.8.8.8", 80)])
    for target in targets:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(1)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    result = run(["ip", "-4", "-o", "addr", "show", "dev", iface])
    match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", result.stdout)
    return match.group(1) if match else ""


def arp_packet(op: int, src_mac: bytes, src_ip: str, dst_mac: bytes, dst_ip: str) -> bytes:
    eth = dst_mac + src_mac + struct.pack("!H", 0x0806)
    arp = struct.pack(
        "!HHBBH6s4s6s4s",
        1, 0x0800, 6, 4, op,
        src_mac, socket.inet_aton(src_ip),
        dst_mac, socket.inet_aton(dst_ip),
    )
    return eth + arp + b"\x00" * 18


PROBE_ICMP_ID = 0xC0DE


def _ip_checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def build_icmp_probe(router_ip: str, gateway_ip: str, own_mac: bytes,
                     gateway_mac: bytes, seq: int) -> bytes:
    """Ethernet frame with an ICMP echo request spoofed from the router IP.

    If the gateway's ARP entry for the router points at this host, its echo
    reply is addressed to our MAC and shows up in the packet monitor.
    """
    icmp = struct.pack("!BBHHH", 8, 0, 0, PROBE_ICMP_ID, seq)
    icmp = struct.pack("!BBHHH", 8, 0, _ip_checksum(icmp), PROBE_ICMP_ID, seq)
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, 20 + len(icmp), seq, 0x4000, 64, 1, 0,
        socket.inet_aton(router_ip), socket.inet_aton(gateway_ip))
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, 20 + len(icmp), seq, 0x4000, 64, 1,
        _ip_checksum(ip), socket.inet_aton(router_ip), socket.inet_aton(gateway_ip))
    return gateway_mac + own_mac + struct.pack("!H", 0x0800) + ip + icmp


def iface_is_promisc(iface: str) -> bool:
    """Whether the interface is in promiscuous mode (sees other hosts' frames)."""
    try:
        with open(f"/sys/class/net/{iface}/flags", "r", encoding="ascii") as f:
            return bool(int(f.read().strip(), 16) & 0x100)
    except (OSError, ValueError):
        return False


def get_mac_from_neigh(ip: str) -> str | None:
    result = run(["ip", "neigh", "show", ip])
    match = re.search(r"lladdr\s+([0-9a-fA-F:]{17})", result.stdout)
    return match.group(1).lower() if match else None


def resolve_mac(ip: str, iface: str, own_mac: str, source_ip: str,
                arp_sock: socket.socket | None) -> str | None:
    mac = get_mac_from_neigh(ip)
    if mac:
        return mac
    run(["ping", "-c", "1", "-W", "1", "-I", iface, ip])
    mac = get_mac_from_neigh(ip)
    if mac:
        return mac
    if arp_sock is not None and source_ip:
        try:
            request = arp_packet(
                1, mac_bytes(own_mac), source_ip, b"\xff" * 6, ip)
            arp_sock.send(request)
        except OSError:
            pass
        time.sleep(0.5)
        return get_mac_from_neigh(ip)
    return None


def write_sysctl(path: str, value: str):
    try:
        with open(path, "w", encoding="ascii") as f:
            f.write(value)
    except OSError as err:
        log(f"Warning: could not write {path}: {err}")


def read_ip_forward() -> str:
    try:
        with open("/proc/sys/net/ipv4/ip_forward", "r", encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return "1"


def check_port(host: str, port: int, timeout: float = 1.0) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _http_get(ip: str, path: str, timeout: float = 0.4) -> str:
    """Fetch a small HTTP response from a LAN host."""
    sock = socket.create_connection((ip, 80), timeout=timeout)
    try:
        sock.settimeout(timeout)
        request = (
            f"GET {path} HTTP/1.0\r\nHost: {ip}\r\nConnection: close\r\n\r\n"
        )
        sock.sendall(request.encode("ascii"))
        chunks = []
        total = 0
        while total < 4096:
            try:
                chunk = sock.recv(1024)
            except (TimeoutError, OSError):
                break
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks).decode("utf-8", "ignore")
    finally:
        sock.close()


def _is_xiaowo_gateway(ip: str) -> bool:
    """Detect the Xiaowo gateway debug web server on port 80."""
    try:
        heap_response = _http_get(ip, "/sys_info/free_heap")
        if not heap_response:
            return False
        body = heap_response.split("\r\n\r\n", 1)[-1]
        if not any(line.strip().isdigit() for line in body.splitlines()):
            return False
        page = _http_get(ip, "/")
        return (
            "ConnectSlave" in page
            or "btn_erase_spiflash" in page
            or "sys_info/free_heap" in page
        )
    except OSError:
        return False


def collect_scan_prefixes(ha_ip: str) -> list[str]:
    """Return candidate /24 prefixes, preferring the Home Assistant subnet."""
    prefixes: list[str] = []
    if "." in ha_ip:
        prefixes.append(ha_ip.rsplit(".", 1)[0])
    result = run(["ip", "-4", "-o", "addr", "show", "scope", "global"])
    for match in re.finditer(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", result.stdout):
        address = match.group(1)
        if address.startswith("127."):
            continue
        prefix = address.rsplit(".", 1)[0]
        if prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes[:4]


def discover_gateway(ha_ip: str) -> str | None:
    """Scan local /24 subnets for the Xiaowo gateway debug page."""
    prefixes = collect_scan_prefixes(ha_ip)
    if not prefixes:
        return None
    for prefix in prefixes:
        hosts = [f"{prefix}.{index}" for index in range(1, 255)]
        hosts = [host for host in hosts if host != ha_ip]
        with ThreadPoolExecutor(max_workers=64) as pool:
            results = list(pool.map(_is_xiaowo_gateway, hosts))
        found = [host for host, matched in zip(hosts, results) if matched]
        if found:
            if len(found) > 1:
                log(f"Multiple Xiaowo gateways found: {', '.join(found)}; using {found[0]}")
            return found[0]
    return None


def read_integration_options() -> dict:
    """Read Ciaowarm MQTT options from HA storage when available."""
    try:
        with open(CONFIG_ENTRIES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    entries = data.get("data", {}).get("entries", [])
    if not isinstance(entries, list):
        return {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("domain") == "ciaowarm_mqtt":
            options = entry.get("options")
            return options if isinstance(options, dict) else {}
    return {}


class AddonRedirect:
    def __init__(self, options: dict):
        self.options = options
        default_iface, default_router_ip = read_default_route()
        self.iface = str(options.get("iface") or default_iface or "").strip()
        self.router_ip = str(options.get("router_ip") or default_router_ip or "").strip()
        if not self.iface:
            raise SystemExit("Cannot detect network interface; set the iface add-on option")
        if not self.router_ip:
            raise SystemExit("Cannot detect main router IP; set the router_ip add-on option")
        self.own_mac = get_iface_mac(self.iface)
        integration_options = read_integration_options()
        self.ha_ip = str(
            options.get("ha_ip")
            or integration_options.get("local_host")
            or ""
        ).strip()
        if not self.ha_ip:
            self.ha_ip = detect_local_ip(self.router_ip, self.iface)
        if not self.ha_ip:
            raise SystemExit("Cannot detect Home Assistant IP; set the ha_ip add-on option")
        self.gateway_ip = str(options.get("gateway_ip") or "").strip()
        self.http_port = int(
            integration_options.get("local_http_port")
            or options.get("http_port")
            or 8080
        )
        self.mqtt_port = int(
            integration_options.get("local_mqtt_port")
            or options.get("mqtt_port")
            or 18830
        )
        log(f"Using local ports HTTP {self.http_port}, MQTT {self.mqtt_port}; "
            f"HA IP {self.ha_ip}, interface {self.iface}, router {self.router_ip}")
        self.arp_sock: socket.socket | None = None
        try:
            self.arp_sock = socket.socket(
                socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806))
            self.arp_sock.bind((self.iface, 0))
        except OSError as err:
            raise SystemExit(f"Cannot open ARP socket on {self.iface}: {err}")
        self.own_mac_bytes = mac_bytes(self.own_mac)
        self.gateway_mac = str(options.get("gateway_mac") or "").strip().lower() or None
        self.gateway_mac_bytes = b""
        self.router_mac = resolve_mac(
            self.router_ip, self.iface, self.own_mac, self.ha_ip, self.arp_sock)
        if not self.router_mac:
            raise SystemExit(
                f"Cannot resolve MAC for main router {self.router_ip}; check router_ip/iface")
        self.router_mac_bytes = mac_bytes(self.router_mac)
        self.dnat_enabled = False
        self.original_ip_forward = read_ip_forward()
        self.arp_error_logged = False
        self.last_gateway_reboot = 0.0
        self.seen_gateway_flows: set[tuple] = set()
        self.sniff_sock: socket.socket | None = None
        try:
            self.sniff_sock = socket.socket(
                socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
            self.sniff_sock.bind((self.iface, 0))
            self.sniff_sock.setblocking(False)
        except OSError as err:
            log(f"Packet monitor unavailable: {err}")
            self.sniff_sock = None
        if self.sniff_sock is not None and iface_is_promisc(self.iface):
            log("Warning: interface is promiscuous; the packet monitor may observe "
                "frames not addressed to this host")
        self.next_diag_log = 0.0
        self.next_probe = 0.0
        self.probe_seq = 0
        self.poison_verified = False
        self.stop = False

    def ensure_gateway(self, allow_scan: bool = True) -> bool:
        """Resolve the gateway IP/MAC, scanning the LAN only when allowed."""
        if not self.gateway_ip:
            if not allow_scan:
                return False
            self.gateway_ip = discover_gateway(self.ha_ip) or ""
            if not self.gateway_ip:
                return False
            log(f"Detected Xiaowo gateway at {self.gateway_ip}")
        if not self.gateway_mac:
            self.gateway_mac = resolve_mac(
                self.gateway_ip, self.iface, self.own_mac, self.ha_ip, self.arp_sock)
        if not self.gateway_mac:
            return False
        self.gateway_mac_bytes = mac_bytes(self.gateway_mac)
        return True

    # ----- Network configuration -----------------------------------------

    def setup_routing(self):
        write_sysctl("/proc/sys/net/ipv4/ip_forward", "1")
        if read_ip_forward() != "1":
            log("Warning: ip_forward is disabled and cannot be enabled from the add-on; "
                "forwarded gateway traffic will be dropped")
        if not iptables_ok("-t", "nat", "-L", POST_CHAIN):
            iptables("-t", "nat", "-N", POST_CHAIN)
        iptables("-t", "nat", "-F", POST_CHAIN)
        iptables("-t", "nat", "-A", POST_CHAIN, "-j", "MASQUERADE")
        if not iptables_ok("-t", "nat", "-C", "POSTROUTING", "-s", self.gateway_ip,
                           "-o", self.iface, "-j", POST_CHAIN):
            iptables("-t", "nat", "-I", "POSTROUTING", "-s", self.gateway_ip,
                     "-o", self.iface, "-j", POST_CHAIN)

        if not iptables_ok("-t", "nat", "-L", NAT_CHAIN):
            iptables("-t", "nat", "-N", NAT_CHAIN)
        iptables("-t", "nat", "-F", NAT_CHAIN)
        if not iptables_ok("-t", "nat", "-C", "PREROUTING", "-s", self.gateway_ip,
                           "-j", NAT_CHAIN):
            iptables("-t", "nat", "-I", "PREROUTING", "-s", self.gateway_ip,
                     "-j", NAT_CHAIN)

    def _flush_gateway_conntrack(self):
        """Delete the gateway's conntrack entries so its flows hit the DNAT rules.

        NAT rules only apply to NEW connections. The gateway's pre-existing cloud
        connection keeps an ESTABLISHED conntrack entry that bypasses DNAT
        forever, and DROPed retransmits with the same 4-tuple never recover.
        Deleting the entries makes the next packet (old flow or reconnect SYN)
        traverse PREROUTING again, so it gets DNATed to HA.
        """
        result = run(["conntrack", "-D", "-s", self.gateway_ip])
        if result.returncode != 0:
            error = (result.stderr or result.stdout).strip().replace("\n", " ")[:200]
            log(f"conntrack flush failed ({result.returncode}): {error}")
            return
        message = " ".join(result.stdout.split())
        if message:
            log(f"Conntrack flush: {message}")

    def _clear_stale_reset_rules(self):
        for dport in ("1883", "80"):
            for target in (["-j", "REJECT", "--reject-with", "tcp-reset"],
                           ["-j", "DROP"]):
                rule = ["-s", self.gateway_ip, "-p", "tcp", "--dport", dport,
                        "!", "-d", self.ha_ip, *target]
                while iptables_ok("-C", "FORWARD", *rule):
                    iptables_ok("-D", "FORWARD", *rule)

    def _set_stale_connection_reset(self, enabled: bool):
        """Reset existing gateway 80/1883 flows that bypassed DNAT so it reconnects locally."""
        if not enabled:
            self._clear_stale_reset_rules()
            return
        reject_ok = True
        for dport in ("1883", "80"):
            rule = ["-s", self.gateway_ip, "-p", "tcp", "--dport", dport,
                    "!", "-d", self.ha_ip, "-j", "REJECT", "--reject-with", "tcp-reset"]
            if not iptables_ok("-C", "FORWARD", *rule):
                result = iptables("-I", "FORWARD", "1", *rule)
                if result.returncode != 0:
                    reject_ok = False
                    break
        if reject_ok:
            return
        self._clear_stale_reset_rules()
        log("iptables REJECT unavailable; blocking stale flows and restarting gateway")
        for dport in ("1883", "80"):
            rule = ["-s", self.gateway_ip, "-p", "tcp", "--dport", dport,
                    "!", "-d", self.ha_ip, "-j", "DROP"]
            if not iptables_ok("-C", "FORWARD", *rule):
                iptables("-I", "FORWARD", "1", *rule)
        self._request_gateway_reboot()

    def _request_gateway_reboot(self):
        """Ask the gateway debug web server to reboot so it reconnects through DNAT."""
        now = time.monotonic()
        if now - self.last_gateway_reboot < 120:
            return
        self.last_gateway_reboot = now
        request = (
            f"POST /sys_reset HTTP/1.0\r\nHost: {self.gateway_ip}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n"
        )
        try:
            sock = socket.create_connection((self.gateway_ip, 80), timeout=2)
            try:
                sock.settimeout(2)
                sock.sendall(request.encode("ascii"))
            finally:
                sock.close()
            log("Requested gateway soft reboot to force immediate reconnect")
        except OSError as err:
            log(f"Gateway soft reboot request failed: {err}")

    def set_dnat(self, enabled: bool):
        if enabled == self.dnat_enabled:
            return
        iptables("-t", "nat", "-F", NAT_CHAIN)
        if enabled:
            iptables("-t", "nat", "-A", NAT_CHAIN, "-p", "tcp", "--dport", "80",
                     "-j", "DNAT", "--to-destination", f"{self.ha_ip}:{self.http_port}")
            iptables("-t", "nat", "-A", NAT_CHAIN, "-p", "tcp", "--dport", "1883",
                     "-j", "DNAT", "--to-destination", f"{self.ha_ip}:{self.mqtt_port}")
            self._flush_gateway_conntrack()
            self._set_stale_connection_reset(True)
            log(f"Local redirect enabled: {self.gateway_ip}:80 -> {self.ha_ip}:{self.http_port}, "
                f"1883 -> {self.ha_ip}:{self.mqtt_port}")
        else:
            self._set_stale_connection_reset(False)
            log("HA local ports unavailable; redirect removed, gateway falls back to cloud")
        self.dnat_enabled = enabled

    def cleanup_routing(self):
        try:
            self.set_dnat(False)
        except Exception:
            pass
        try:
            self._set_stale_connection_reset(False)
        except Exception:
            pass
        # PREROUTING jump has no -o (-o is invalid there); POSTROUTING jump was added with -o
        for chain, table, parent, with_iface in ((NAT_CHAIN, "nat", "PREROUTING", False),
                                                 (POST_CHAIN, "nat", "POSTROUTING", True)):
            for use_iface in ((True, False) if with_iface else (False,)):
                suffix = ["-o", self.iface] if use_iface else []
                rule = ["-s", self.gateway_ip, *suffix, "-j", chain]
                if iptables_ok("-t", table, "-C", parent, *rule):
                    iptables("-t", table, "-D", parent, *rule)
            try:
                iptables("-t", table, "-F", chain)
                iptables("-t", table, "-X", chain)
            except Exception:
                pass
        write_sysctl("/proc/sys/net/ipv4/ip_forward", self.original_ip_forward)

    # ----- ARP steering and restore --------------------------------------

    def send_arp(self, src_mac: bytes, dst_mac: bytes, src_ip: str, dst_ip: str):
        if self.arp_sock is None:
            return
        reply = arp_packet(2, src_mac, src_ip, dst_mac, dst_ip)
        request = arp_packet(1, src_mac, src_ip, dst_mac, dst_ip)
        try:
            self.arp_sock.send(reply)
            self.arp_sock.send(request)
        except OSError as err:
            if not self.arp_error_logged:
                log(f"ARP send failed: {err}")
                self.arp_error_logged = True

    def poison_gateway(self):
        self.send_arp(self.own_mac_bytes, self.gateway_mac_bytes,
                      self.router_ip, self.gateway_ip)

    def _send_poison_probe(self):
        """Ping the gateway as the router IP to verify the poisoned ARP entry.

        A reply seen by the packet monitor proves the gateway sends
        router-IP traffic to this host; continued silence means the ARP
        poisoning is not taking effect.
        """
        if self.arp_sock is None or not self.gateway_mac_bytes:
            return
        self.probe_seq = (self.probe_seq % 65535) + 1
        frame = build_icmp_probe(self.router_ip, self.gateway_ip,
                                 self.own_mac_bytes, self.gateway_mac_bytes,
                                 self.probe_seq)
        try:
            self.arp_sock.send(frame)
        except OSError:
            return
        if self.poison_verified or self.probe_seq % 6:
            return
        log("ARP poisoning not confirmed: the gateway is not sending router-IP traffic "
            "to this host (router ARP protection or a different gateway default route?)")

    def _handle_gateway_arp(self, frame: bytes):
        """Answer the gateway's broadcast ARP requests for the router with our MAC."""
        if len(frame) < 42:
            return
        op = struct.unpack("!H", frame[20:22])[0]
        if op != 1:
            return
        spa = socket.inet_ntoa(frame[28:32])
        if spa != self.gateway_ip:
            return
        tpa = socket.inet_ntoa(frame[38:42])
        if tpa != self.router_ip:
            return
        key = ("arp-request",)
        if key not in self.seen_gateway_flows:
            self.seen_gateway_flows.add(key)
            log(f"Gateway ARP request for main router {self.router_ip} observed; "
                "answering with our MAC")
        self.send_arp(self.own_mac_bytes, self.gateway_mac_bytes,
                      self.router_ip, self.gateway_ip)

    def log_gateway_packets(self):
        """Log a sample of IPv4 flows originating from the gateway."""
        if self.sniff_sock is None:
            return
        while True:
            try:
                frame = self.sniff_sock.recv(65535)
            except (BlockingIOError, OSError):
                break
            if len(frame) < 14:
                continue
            ethertype = struct.unpack("!H", frame[12:14])[0]
            if ethertype == 0x0806:
                self._handle_gateway_arp(frame)
                continue
            if ethertype != 0x0800 or len(frame) < 34:
                continue
            ihl = (frame[14] & 0x0F) * 4
            if ihl < 20 or len(frame) < 14 + ihl:
                continue
            src_ip = socket.inet_ntoa(frame[26:30])
            if src_ip != self.gateway_ip:
                continue
            dst_ip = socket.inet_ntoa(frame[30:34])
            proto = frame[23]
            dport = None
            if proto in (6, 17) and len(frame) >= 14 + ihl + 4:
                dport = struct.unpack("!H", frame[14 + ihl + 2:14 + ihl + 4])[0]
            dst_mac = frame[0:6]
            if dst_mac == self.own_mac_bytes:
                mac_note = "to us"
            elif dst_mac == self.router_mac_bytes:
                mac_note = "ADDRESSED TO ROUTER (poison not effective)"
            else:
                mac_note = "to " + ":".join(f"{b:02x}" for b in dst_mac)
            if proto == 1 and len(frame) >= 14 + ihl + 8:
                icmp_type = frame[14 + ihl]
                icmp_id = struct.unpack("!H", frame[14 + ihl + 4:14 + ihl + 6])[0]
                if icmp_type == 0 and icmp_id == PROBE_ICMP_ID and not self.poison_verified:
                    if dst_mac == self.own_mac_bytes:
                        self.poison_verified = True
                        log("ARP poisoning verified: gateway routes router-IP traffic "
                            "to this host")
                    else:
                        log(f"Probe reply seen but {mac_note}; poisoning is NOT effective")
            key = (proto, dst_ip, dport)
            if key not in self.seen_gateway_flows and len(self.seen_gateway_flows) < 30:
                self.seen_gateway_flows.add(key)
                proto_name = {6: "TCP", 17: "UDP", 1: "ICMP"}.get(proto, str(proto))
                flags = ""
                if proto == 6 and len(frame) >= 14 + ihl + 14:
                    bits = frame[14 + ihl + 13]
                    names = []
                    for bit, name in ((0x01, "FIN"), (0x02, "SYN"), (0x04, "RST"),
                                      (0x08, "PSH"), (0x10, "ACK")):
                        if bits & bit:
                            names.append(name)
                    flags = " [" + ",".join(names) + "]" if names else ""
                log(f"Gateway packet observed: {src_ip} -> {dst_ip}:{dport} "
                    f"({proto_name}, {mac_note}{flags})")

    def log_nat_counters(self):
        """Log NAT chain hits to verify whether redirected packets reach this host."""
        dnat = run([IPTABLES_BIN, "-t", "nat", "-L", NAT_CHAIN, "-v", "-n"])
        dnat_out = " | ".join(
            line.strip() for line in dnat.stdout.splitlines() if "DNAT" in line)
        jump = run([IPTABLES_BIN, "-t", "nat", "-L", "PREROUTING", "-v", "-n"])
        jump_out = " | ".join(
            line.strip() for line in jump.stdout.splitlines() if "CW_LOCAL_NAT" in line)
        log(f"NAT rule counters: dnat={dnat_out or 'none'} | jump={jump_out or 'none'}")

    def log_gateway_conntrack(self):
        """Dump the gateway's conntrack entries to see their NAT state."""
        result = run(["conntrack", "-L", "-s", self.gateway_ip])
        if result.returncode != 0:
            return
        lines = [line.strip() for line in result.stdout.splitlines()
                 if line.strip() and not line.startswith("conntrack")]
        if not lines:
            log("Gateway conntrack: no entries")
            return
        log("Gateway conntrack: " + " || ".join(lines[:4]))

    def restore_gateway(self):
        for _ in range(8):
            self.send_arp(self.router_mac_bytes, self.gateway_mac_bytes,
                          self.router_ip, self.gateway_ip)
            time.sleep(0.15)
        for _ in range(3):
            self.send_arp(self.own_mac_bytes, b"\xff" * 6, self.router_ip, self.router_ip)
            time.sleep(0.1)

    # ----- Main loop -----------------------------------------------------

    def ha_ready(self) -> bool:
        return (check_port(self.ha_ip, self.http_port)
                and check_port(self.ha_ip, self.mqtt_port))

    def handle_signal(self, _signum, _frame):
        self.stop = True

    def run(self):
        signal.signal(signal.SIGINT, self.handle_signal)
        signal.signal(signal.SIGTERM, self.handle_signal)
        if not detect_iptables():
            raise SystemExit(
                "iptables is unavailable; full_access and NET_ADMIN/NET_RAW privileges are required")
        next_scan = 0.0
        while not self.stop:
            now = time.monotonic()
            allow_scan = bool(self.gateway_ip) or now >= next_scan
            if self.ensure_gateway(allow_scan):
                break
            if now >= next_scan:
                if self.gateway_ip:
                    log(f"Waiting for Xiaowo gateway {self.gateway_ip} to appear on the LAN")
                else:
                    prefixes = ", ".join(collect_scan_prefixes(self.ha_ip))
                    log(f"Scanning LAN ({prefixes}) for a Xiaowo gateway...")
                next_scan = now + 10
            time.sleep(1)
        if self.stop:
            return 0
        self.setup_routing()
        steered = False
        unhealthy_checks = 0
        last_check = 0.0
        next_wait_log = 0.0
        try:
            while not self.stop:
                now = time.monotonic()
                if not steered:
                    if not self.ha_ready():
                        if now >= next_wait_log:
                            log(f"Waiting for HA local ports {self.ha_ip}:{self.http_port}/"
                                f"{self.mqtt_port}; start or reload the Ciaowarm MQTT integration")
                            next_wait_log = now + 15
                        time.sleep(2)
                        continue
                    self.set_dnat(True)
                    steered = True
                    unhealthy_checks = 0
                    log(f"Redirecting gateway {self.gateway_ip} ({self.gateway_mac}) -> "
                        f"{self.ha_ip}; main router {self.router_ip} ({self.router_mac})")
                self.poison_gateway()
                if now >= self.next_probe:
                    self._send_poison_probe()
                    self.next_probe = now + (60 if self.poison_verified else 10)
                self.log_gateway_packets()
                if now >= self.next_diag_log:
                    self.log_nat_counters()
                    self.log_gateway_conntrack()
                    self.next_diag_log = now + 15
                if now - last_check >= 2.0:
                    last_check = now
                    if self.ha_ready():
                        unhealthy_checks = 0
                        self.set_dnat(True)
                    else:
                        unhealthy_checks += 1
                        if unhealthy_checks >= 3:
                            self.set_dnat(False)
                time.sleep(0.8)
        finally:
            log("Restoring gateway ARP and iptables rules...")
            try:
                if steered:
                    self.restore_gateway()
            finally:
                self.cleanup_routing()
                if self.arp_sock is not None:
                    try:
                        self.arp_sock.close()
                    except OSError:
                        pass
            log("Restored")
        return 0


def main():
    options = load_options()
    try:
        return AddonRedirect(options).run()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
