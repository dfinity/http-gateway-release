#!/usr/bin/env python3
"""Boots the image in QEMU and checks that it works.

The VM is started the way the hosts start it, except for SEV-SNP: QEMU loads the kernel on its own,
so the firmware (OVMF.fd) isn't covered. The VM gets a config disk with a test configuration and
a fake CrowdSec API that bans two addresses. The gateway services have no configuration, they are
only checked to be able to start. The checks run in the VM through its root console on the second
serial port, then the VM is asked to shut down with the power button.

Needs qemu-system-x86_64, mkfs.ext4, ssh-keygen and nc. KVM is used if it's available,
otherwise the CPU is emulated, which is several times slower.
"""

import argparse
import codecs
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parent.parent

HOSTNAME = "boot-test"

# For how long the VM lets its services stop when it's shut down (seconds)
SHUTDOWN_TIMEOUT = 10

# Addresses in the network that QEMU emulates
IPV4_ADDRESS, IPV4_GATEWAY = "10.0.2.15/24", "10.0.2.2"
IPV6_ADDRESS, IPV6_GATEWAY = "fec0::15/64", "fec0::2"

# QEMU forwards the connections of the VM to this address to the fake CrowdSec API.
# It's reached on port 80, which the firewall of the image lets out.
API_ADDRESS = "10.0.2.100"
API_KEY = "boot-test"
BANNED_IPV4 = "198.51.100.7"
BANNED_IPV6 = "2001:db8:bad::7"

# Seconds, sized for an emulated CPU. With KVM the whole test takes well under a minute.
BOOT_TIMEOUT = 600
SERVICES_TIMEOUT = 180
BANS_TIMEOUT = 180
METRICS_TIMEOUT = 120
POWER_OFF_TIMEOUT = SHUTDOWN_TIMEOUT + 180

# A service that keeps restarting never runs for this long (seconds)
STABLE_UPTIME = 10

# Lines on the console of the VM that mean a problem even if all the checks pass
CONSOLE_ERRORS = [
    r"Kernel panic",
    r"\bBUG: ",
    r"segfault at",
    r"Out of memory:",
    r"modprobe: (FATAL|ERROR)",
    r"^sysctl: ",
    r"^mount: ",
    r"nftables\.conf.*Error",
    r"^Unknown configuration:",
]

# The kernel starts its lines on the console with the time since boot
KERNEL_LINE = re.compile(r"\[ *\d+\.\d{6}\] .*\n?")

IN_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"


class Failure(Exception):
    """The test can't go on"""


def say(text=""):
    print(text, flush=True)


class Report:
    def __init__(self):
        self.passed = 0
        self.failed = []

    def add(self, name, ok, details=""):
        say(f"  {'ok  ' if ok else 'FAIL'}  {name}")
        if ok:
            self.passed += 1
            return
        self.failed.append(name)
        for line in details.strip().splitlines():
            say(f"        {line}")
        if IN_GITHUB:
            say(f"::error title=Boot test::{name}")


class FakeCrowdSec:
    """The part of the CrowdSec API that the firewall bouncer uses, it bans one IPv4 and one IPv6 address"""

    def __init__(self):
        def ban(number, address):
            return {
                "id": number,
                "origin": "crowdsec",
                "scenario": "boot-test",
                "scope": "Ip",
                "type": "ban",
                "value": address,
                "duration": "4h",
            }

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urlparse(self.path)
                if self.headers.get("X-Api-Key") != API_KEY:
                    self.reply(403, {"message": "access forbidden"})
                elif url.path != "/v1/decisions/stream":
                    self.reply(404, {"message": "not found"})
                # The bouncer asks for all the decisions when it starts and for the changes afterwards
                elif parse_qs(url.query).get("startup") == ["true"]:
                    self.reply(200, {"new": [ban(1, BANNED_IPV4), ban(2, BANNED_IPV6)], "deleted": []})
                else:
                    self.reply(200, {"new": None, "deleted": None})

            def do_POST(self):
                # The bouncer reports its usage metrics
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.reply(201, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class Console:
    """The root shell on the second serial port of the VM, agetty logs root in there without a password"""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(path))
        self.sock.settimeout(1)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.buffer = ""
        self.count = 0

    def read_until(self, pattern, timeout):
        """Returns the match of the pattern (None if it didn't come in time) and the output before it"""
        deadline = time.monotonic() + timeout
        while True:
            match = re.search(pattern, self.buffer)
            if match:
                output, self.buffer = self.buffer[: match.start()], self.buffer[match.end() :]
                return match, output
            if time.monotonic() > deadline:
                output, self.buffer = self.buffer, ""
                return None, output
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not data:
                raise Failure("the root console of the VM was closed")
            self.buffer += self.decoder.decode(data)

    def wait_for_shell(self, timeout, alive):
        deadline = time.monotonic() + timeout
        while True:
            alive()
            # The quotes make the output differ from the echo of what is typed
            self.sock.sendall(b'echo shell-is-"here"\n')
            if self.read_until("shell-is-here", 3)[0]:
                break
            if time.monotonic() > deadline:
                raise Failure(f"no root shell on the second serial port after {timeout}s")

        # No echo and no prompt: only the output of the commands is to come back
        self.sock.sendall(b"stty -echo; PS1=; bind 'set enable-bracketed-paste off' 2>/dev/null; echo shell-is-'set'-up\n")
        if not self.read_until("shell-is-set-up", 30)[0]:
            raise Failure("the root shell doesn't respond")

    def run(self, command, timeout=60):
        """Runs the command, returns its exit code (None if it didn't finish in time) and its output"""
        self.count += 1
        # The command gets no input so that it can't take what is typed next.
        # $? is a number only in the output, so an echo of this line doesn't look like the end of the command.
        self.sock.sendall(f'{{ {command}; }} </dev/null 2>&1; echo "<<{self.count}:$?>>"\n'.encode())
        match, output = self.read_until(rf"<<{self.count}:(\d+)>>", timeout)
        # Drop the carriage returns and the terminal control sequences
        output = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]|\r", "", output).strip()
        if not match:
            return None, f"{output}\n(not finished after {timeout}s)"
        return int(match.group(1)), output


class Qmp:
    """The control socket of QEMU"""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(str(path))
        self.file = self.sock.makefile("rw")
        # QEMU greets first, it then needs the capabilities negotiated to accept the commands
        self.read()
        self.execute("qmp_capabilities")

    def read(self):
        line = self.file.readline()
        if not line:
            raise Failure("QEMU closed its control socket")
        return json.loads(line)

    def execute(self, command):
        self.file.write(json.dumps({"execute": command}) + "\n")
        self.file.flush()
        # Skip the events that QEMU sends in between
        while True:
            message = self.read()
            if "return" in message:
                return message["return"]
            if "error" in message:
                raise Failure(f"QEMU refused {command}: {message['error']}")


def find_tools():
    # Not every system has the directories of the system tools in the PATH of its users
    path = os.pathsep.join([os.environ.get("PATH", os.defpath), "/usr/sbin", "/sbin"])
    mkfs = shutil.which("mkfs.ext4", path=path)
    if mkfs:
        mkfs = [mkfs]
    elif shutil.which("mke2fs", path=path):
        mkfs = [shutil.which("mke2fs", path=path), "-t", "ext4"]

    missing = [t for t in ("qemu-system-x86_64", "ssh-keygen", "nc") if not shutil.which(t)]
    if not mkfs:
        missing.append("mkfs.ext4")
    if missing:
        sys.exit(f"boot-test: not found: {', '.join(missing)}")
    return mkfs


def make_config_disk(work, mkfs):
    """Creates the disk that the VM takes its configuration from, with the layout that /init documents"""
    root = work / "config"
    files = {
        "hostname": f"{HOSTNAME}\n",
        "shutdown_timeout": f"{SHUTDOWN_TIMEOUT}\n",
        "networking/ipv4.conf": f"ipv4_address {IPV4_ADDRESS}\nipv4_gateway {IPV4_GATEWAY}\n",
        "networking/ipv6.conf": f"ipv6_address {IPV6_ADDRESS}\nipv6_gateway {IPV6_GATEWAY}\n",
        "nftables/defs.ruleset": (
            "define monitoring_saddr = { 2001:db8:1::1, 2001:db8:1::2 }\n"
            "define ssh_saddr = { 2001:db8:2::1 }\n"
            "define gw_saddr_v4 = { 192.0.2.1, 192.0.2.2 }\n"
            "define gw_saddr_v6 = { 2001:db8:3::/64, 2001:db8:4::/64 }\n"
        ),
        "crowdsec/crowdsec-firewall-bouncer.env": f"CROWDSEC_API_URL=http://{API_ADDRESS}/\nCROWDSEC_API_KEY={API_KEY}\n",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    # sshd gets its host key and the key that may log in from the disk.
    # The other half of each is left for the SSH login that the test makes from inside the VM.
    def keygen(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "boot-test", "-f", str(path)], check=True)
        return path.with_name(path.name + ".pub").read_text()

    host_key = keygen(root / "sshd/ssh_host_ed25519_key")
    client_key = keygen(root / "boot-test/client_key")
    (root / "sshd/authorized_keys").write_text(client_key)
    (root / "boot-test/known_hosts").write_text(f"127.0.0.1 {host_key}")

    # The same kind of image as the hosts get: ext4 that is populated from a directory
    image = work / "config.img"
    with open(image, "wb") as f:
        f.truncate(64 << 20)
    subprocess.run([*mkfs, "-q", "-F", "-d", str(root), str(image)], check=True)
    return image


def start_qemu(work, kernel, initrd, disk, api_port):
    command = [
        "qemu-system-x86_64",
        "-machine", "q35",
        # The first one that works is used
        "-accel", "kvm",
        "-accel", "tcg",
        "-cpu", "max",
        "-smp", "2",
        "-m", "4G",
        "-nodefaults",
        "-display", "none",
        "-no-reboot",
        "-kernel", str(kernel),
        "-initrd", str(initrd),
        "-append", "console=ttyS0,115200n8",
        "-device", "virtio-scsi-pci,id=scsi0,disable-legacy=on",
        "-drive", f"file={disk},if=none,id=disk0,format=raw",
        "-device", "scsi-hd,drive=disk0",
        "-netdev", f"user,id=net0,guestfwd=tcp:{API_ADDRESS}:80-cmd:nc 127.0.0.1 {api_port}",
        "-device", "virtio-net-pci,netdev=net0",
        "-serial", f"file:{work / 'console.log'}",
        "-serial", f"unix:{work / 'shell'},server=on,wait=off",
        "-qmp", f"unix:{work / 'qmp'},server=on,wait=off",
    ]
    log = open(work / "qemu.log", "wb")
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)


def banned(ruleset, family, address):
    """Whether a rule of the family drops packets by a set that the address is in"""
    items = [i for entry in ruleset.get("nftables", []) for i in entry.items()]
    sets = {(s["table"], s["name"]): s for kind, s in items if kind == "set" and s["family"] == family}

    for kind, rule in items:
        if kind != "rule" or rule["family"] != family:
            continue
        if not any("drop" in e for e in rule["expr"]):
            continue
        for e in rule["expr"]:
            name = e.get("match", {}).get("right")
            if isinstance(name, str) and name.startswith("@"):
                elements = sets.get((rule["table"], name[1:]), {}).get("elem", [])
                if json.dumps(address) in json.dumps(elements):
                    return True
    return False


def run_checks(shell, report):
    def check(name, command, show=None, timeout=60):
        code, output = shell.run(command, timeout)
        if code != 0 and show:
            output += "\n" + shell.run(show)[1]
        report.add(name, code == 0, output)

    def check_until(name, timeout, attempt, show=None):
        """Repeats the attempt, which returns if it succeeded and the details, until it succeeds"""
        deadline = time.monotonic() + timeout
        while True:
            ok, details = attempt()
            if ok or time.monotonic() > deadline:
                break
            time.sleep(3)
        if not ok and show:
            details += "\n" + shell.run(show)[1]
        report.add(name, ok, f"{details}\n(still the case after {timeout}s)")

    check("the kernel has its modules", 'test -d "/lib/modules/$(uname -r)/kernel"', show="uname -r; ls /lib/modules")
    check("the config disk is mounted", "mountpoint -q /mnt && test -f /mnt/hostname", show="cat /proc/mounts; ls -la /mnt")
    check("the hostname is set", f'test "$(hostname)" = {HOSTNAME}', show="hostname")
    check(
        "IPv4 is configured",
        f"ip -4 -o address show dev eth0 | grep -qF ' {IPV4_ADDRESS} ' && ip -4 route show default | grep -qF 'via {IPV4_GATEWAY} '",
        show="ip -4 address show; ip -4 route show",
    )
    check(
        "IPv6 is configured",
        f"ip -6 -o address show dev eth0 | grep -qF ' {IPV6_ADDRESS} ' && ip -6 route show default | grep -qF 'via {IPV6_GATEWAY} '",
        show="ip -6 address show; ip -6 route show",
    )
    # The ruleset is loaded as a whole, so with these in place all of it is
    policy = "grep -q 'hook input priority filter; policy drop;'"
    check(
        "the firewall is loaded",
        f"nft list ruleset ip | {policy} && nft list ruleset ip6 | {policy}",
        show="nft list ruleset | grep -E '^table|hook'",
    )
    check(
        "the sysctl settings are accepted",
        'out=$(sysctl -p /etc/sysctl.d/local.conf 2>&1 >/dev/null); echo "$out"; test -z "$out"',
    )
    # It isn't if the root directory of the image has the wrong mode
    check("the filesystem is readable for the services' users", "chpst -u _chrony cat /etc/resolv.conf >/dev/null")

    def services():
        status = shell.run("sv status /etc/sv/*")[1]
        # A line per service, e.g. "run: /etc/sv/sshd: (pid 62) 85s; run: log: (pid 61) 85s".
        # Every service, and its logger if it has one, has to run and to have been running for a while.
        states = [state for line in status.splitlines() for state in line.split("; ")]
        uptimes = [re.fullmatch(r"run: \S+ \(pid \d+\) (\d+)s", state) for state in states]
        return bool(uptimes) and all(u and int(u.group(1)) >= STABLE_UPTIME for u in uptimes), status

    check_until("the services run and don't restart", SERVICES_TIMEOUT, services)

    # They aren't configured here, but this far they get only if the image has what they need to run
    check("ic-gateway is able to start", "/usr/bin/ic-gateway --help >/dev/null")
    check("ic-http-lb is able to start", "/usr/bin/ic-http-lb --help >/dev/null")

    # Verifies the host key of sshd and logs in with the key from the config disk
    check(
        "sshd uses the keys from the config disk",
        "install -m 600 /mnt/boot-test/client_key /run/boot-test-key && "
        "ssh -i /run/boot-test-key -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=30 "
        "-o StrictHostKeyChecking=yes -o UserKnownHostsFile=/mnt/boot-test/known_hosts root@127.0.0.1 true",
        show="tail -n 20 /var/log/sshd/current",
        timeout=120,
    )

    metrics = "curl -sf -m 30 http://127.0.0.1:9100/metrics"
    check("node_exporter serves the metrics", f"{metrics} | grep -q '^node_exporter_build_info'", show=f"{metrics} | head")

    def chrony_metrics():
        code, output = shell.run(f"{metrics} | grep -E '^(chrony_up|node_textfile_scrape_error) '")
        return code == 0 and sorted(output.split("\n")) == ["chrony_up 1", "node_textfile_scrape_error 0"], output

    check_until("node_exporter serves the state of chrony", METRICS_TIMEOUT, chrony_metrics, show="ls -la /run/node_exporter")

    def bans(family, address):
        def attempt():
            code, output = shell.run("nft -j list ruleset")
            try:
                ruleset = json.loads(output) if code == 0 else {}
            except ValueError:
                ruleset = {}
            return banned(ruleset, family, address), f"{address} is in no set that a drop rule uses"

        return attempt

    show = "nft list ruleset | grep -E '^table|^\\s+set |elements|@'; tail -n 5 /var/log/crowdsec/current 2>/dev/null"
    check_until("the firewall drops what CrowdSec bans (IPv4)", BANS_TIMEOUT, bans("ip", BANNED_IPV4), show=show)
    check_until("the firewall drops what CrowdSec bans (IPv6)", BANS_TIMEOUT, bans("ip6", BANNED_IPV6), show=show)


def read_console(path):
    """Returns what the services and what the kernel wrote to the console of the VM.

    The kernel writes a line whenever it has one, also in the middle of a line that a service is
    writing ("shutdown: poweri[   24.642626] sysrq: Power Off"), so the two are taken apart.
    """
    text = path.read_text(errors="replace").replace("\r", "") if path.exists() else ""
    return KERNEL_LINE.sub("", text), "".join(KERNEL_LINE.findall(text))


def run_test(work, qemu, report):
    def console():
        return read_console(work / "console.log")

    def alive():
        if qemu.poll() is not None:
            raise Failure(f"QEMU exited with code {qemu.returncode}")
        if "Kernel panic" in console()[1]:
            raise Failure("the kernel panicked")

    # QEMU creates its sockets when it starts
    deadline = time.monotonic() + 60
    while not ((work / "qmp").exists() and (work / "shell").exists()):
        alive()
        if time.monotonic() > deadline:
            raise Failure("QEMU didn't create its sockets")
        time.sleep(0.2)

    qmp = Qmp(work / "qmp")
    shell = Console(work / "shell")
    kvm = qmp.execute("query-kvm")["enabled"]
    say(f"boot-test: QEMU runs {'with KVM' if kvm else 'without KVM, the CPU is emulated'}")

    started = time.monotonic()
    shell.wait_for_shell(BOOT_TIMEOUT, alive)
    say(f"boot-test: the VM is up after {time.monotonic() - started:.0f}s, kernel {shell.run('uname -r')[1]}")

    run_checks(shell, report)

    # The power button is how the hosts shut the VM down, QEMU exits when the VM powers off
    qmp.execute("system_powerdown")
    try:
        qemu.wait(POWER_OFF_TIMEOUT)
        services, kernel = console()
        # The shutdown service says the first before it powers the VM off, the kernel the second when it does
        expected = (("shutdown: powering off", services), ("reboot: Power down", kernel))
        missing = [text for text, log in expected if text not in log]
        report.add("the power button shuts the VM down", not missing, f"not on the console: {', '.join(missing)}")
    except subprocess.TimeoutExpired:
        report.add("the power button shuts the VM down", False, f"the VM still runs after {POWER_OFF_TIMEOUT}s")

    lines = "\n".join(console()).splitlines()
    errors = [line for line in lines if any(re.search(p, line) for p in CONSOLE_ERRORS)]
    report.add("the console shows no errors", not errors, "\n".join(errors))


def show_log(title, path):
    text = path.read_text(errors="replace").replace("\r", "") if path.exists() else ""
    if not text.strip():
        return
    if not IN_GITHUB:
        say(f"\n--- {title} ---\n{text}")
        return
    # Folded in the log of the job. The text is the VM's, so it mustn't be taken for workflow commands.
    token = secrets.token_hex(16)
    say(f"::group::{title}\n::stop-commands::{token}\n{text}\n::{token}::\n::endgroup::")


def main():
    parser = argparse.ArgumentParser(description="Boots the image in QEMU and checks that it works")
    parser.add_argument("--kernel", type=Path, default=REPO / "deps/vmlinuz")
    parser.add_argument("--initrd", type=Path, default=REPO / "initramfs.cpio.xz")
    parser.add_argument("--keep", action="store_true", help="keep the working directory (logs, config disk)")
    args = parser.parse_args()

    for path in (args.kernel, args.initrd):
        if not path.is_file():
            sys.exit(f"boot-test: {path} is not found, build the image first (make initramfs)")
    mkfs = find_tools()

    work = Path(tempfile.mkdtemp(prefix="boot-test-"))
    report = Report()
    api = FakeCrowdSec()
    disk = make_config_disk(work, mkfs)

    say(f"boot-test: booting {args.kernel} with {args.initrd}")
    qemu = start_qemu(work, args.kernel.resolve(), args.initrd.resolve(), disk, api.port)
    try:
        run_test(work, qemu, report)
    except Failure as e:
        report.add(str(e), False)
    finally:
        if qemu.poll() is None:
            qemu.kill()
            qemu.wait()

    ok = not report.failed
    say(f"boot-test: {report.passed} passed, {len(report.failed)} failed")
    if not ok or IN_GITHUB:
        show_log("Output of QEMU", work / "qemu.log")
        show_log("Console of the VM", work / "console.log")

    if args.keep:
        say(f"boot-test: the working directory is {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
