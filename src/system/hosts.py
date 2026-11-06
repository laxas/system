"""Basic hardware facts of this machine and every host in ~/.ssh/config. Read-only."""

import os
import re
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from system.util import human

SSH_CONFIG = Path("~/.ssh/config").expanduser()
SSH_TIMEOUT = 10  # seconds to connect
RUN_TIMEOUT = 30  # seconds for the whole remote probe
WORKERS = 16
RETRIES = 3  # extra attempts for a host that cannot be reached (VPN DNS is flaky)
# ssh errors that will not go away by retrying
PERMANENT_ERRORS = ("Permission denied", "Host key verification failed", "Disallowed")
IGNORED_HOSTS = {"gitlab"}  # ssh config entries that are not shell hosts
MOUNTS = ("/", "/srv", "/home")  # /srv and /home only count if on their own volume

# Runs under sh on every host (local and remote), prints key=value lines.
PROBE = r"""
export LC_ALL=C
echo "hostname=$(hostname)"
echo "kernel=$(uname -r)"
. /etc/os-release 2>/dev/null && echo "os=$NAME|$VERSION_ID|$VERSION"
lscpu > /tmp/.lscpu.$$ 2>/dev/null
echo "cpu=$(sed -n 's/^Model name:[[:space:]]*//p' /tmp/.lscpu.$$ | head -n1)"
echo "cpus=$(sed -n 's/^CPU(s):[[:space:]]*//p' /tmp/.lscpu.$$ | head -n1)"
echo "sockets=$(sed -n 's/^Socket(s):[[:space:]]*//p' /tmp/.lscpu.$$ | head -n1)"
echo "cores_per_socket=$(sed -n 's/^Core(s) per socket:[[:space:]]*//p' /tmp/.lscpu.$$ | head -n1)"
if grep '^Flags:' /tmp/.lscpu.$$ | grep -qw avx512_bf16; then echo bf16=yes; else echo bf16=no; fi
rm -f /tmp/.lscpu.$$
echo "ram=$(awk '/^MemTotal:/ {print $2 * 1024}' /proc/meminfo)"
for p in / /srv /home; do
  [ -d "$p" ] && df -P -B1 "$p" 2>/dev/null | awk -v p="$p" 'NR==2 {print "disk" p "=" $6, $2, $3}'
done
# Newest apt run that upgraded packages (manual or unattended); history.log is world-readable.
echo "upgraded=$( { zcat -f /var/log/apt/history.log.*.gz; cat /var/log/apt/history.log; } 2>/dev/null \
  | awk '/^Start-Date:/ {d = $2} /^Upgrade:/ && d > last {last = d} END {print last}')"
"""


def ssh_hosts(config: Path = SSH_CONFIG) -> list[str]:
    """Concrete host aliases from ssh config (patterns with * ? ! are skipped)."""
    if not config.is_file():
        return []
    hosts: list[str] = []
    for line in config.read_text().splitlines():
        m = re.match(r"\s*Host\s+(.+)", line, re.IGNORECASE)
        if m:
            for name in m.group(1).split():
                if (
                    not re.search(r"[*?!]", name)
                    and name not in IGNORED_HOSTS
                    and name not in hosts
                ):
                    hosts.append(name)
    return hosts


def os_release(value: str) -> dict:
    """'Ubuntu|24.04|24.04.3 LTS (Noble Numbat)' -> name, version, lts, end of standard support."""
    name, version_id, version = (value.split("|") + ["", "", ""])[:3]
    m = re.fullmatch(r"(\d{2})\.(\d{2})", version_id)
    lts = "LTS" in version
    eol = None
    if name == "Ubuntu" and m:
        # Standard support: 5 years for LTS (YY.04), 9 months for interim releases.
        month = int(m.group(1)) * 12 + int(m.group(2)) - 1 + (60 if lts else 9)
        eol = f"20{month // 12:02d}-{month % 12 + 1:02d}"
    return {
        "os": name or None,
        "os_version": version.split(" (")[0] or version_id or None,
        "os_lts": lts,
        "os_eol": eol,
    }


def parse(output: str) -> dict:
    raw = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)

    def num(key: str) -> int | None:
        try:
            return int(raw.get(key, "").split()[0])
        except IndexError, ValueError:
            return None

    sockets, per_socket = num("sockets"), num("cores_per_socket")
    disks: dict[str, dict | None] = {}
    for path in MOUNTS:
        parts = raw.get(f"disk{path}", "").split()
        on_root = path != "/" and (not parts or parts[0] == "/")
        disks[path] = (
            None
            if on_root or len(parts) != 3
            else {
                "mount": parts[0],
                "bytes": int(parts[1]),
                "used_bytes": int(parts[2]),
            }
        )
    return {
        "hostname": raw.get("hostname") or None,
        "kernel": raw.get("kernel") or None,
        **os_release(raw.get("os", "")),
        "cpu": raw.get("cpu") or None,
        "avx512_bf16": raw.get("bf16") == "yes",
        "cpus": num("cpus"),
        "cores": sockets * per_socket if sockets and per_socket else None,
        "ram_bytes": num("ram"),
        "disks": disks,  # None = not a separate volume (or missing)
        "last_upgrade": raw.get("upgraded") or None,
    }


def probe(host: str | None) -> dict:
    """Run PROBE locally (host=None) or on host via ssh, retrying unreachable hosts."""
    for retry in range(RETRIES + 1):
        entry = probe_once(host)
        error = entry.get("error")
        if host is None or not error or any(e in error for e in PERMANENT_ERRORS):
            break
        if retry < RETRIES:
            time.sleep(2 * (retry + 1))  # 2, 4, 6 s
    entry["retries"] = retry
    return entry


def probe_once(host: str | None) -> dict:
    if host is None:
        cmd = ["sh", "-s"]
    else:
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={SSH_TIMEOUT}",
            host,
            "sh -s",
        ]  # fmt: skip
    entry: dict = {"host": host or socket.gethostname(), "local": host is None}
    try:
        result = subprocess.run(
            cmd,
            input=PROBE,
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return entry | {"error": "timeout"}
    if result.returncode != 0 and "kernel=" not in result.stdout:
        err = result.stderr.strip().splitlines()
        return entry | {"error": err[-1] if err else f"exit {result.returncode}"}
    return entry | parse(result.stdout)


def survey() -> dict:
    hosts = ssh_hosts()
    with ThreadPoolExecutor(WORKERS) as pool:
        remote = list(pool.map(probe, hosts))
    return {
        "hostname": socket.gethostname(),
        "collected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "hosts": [probe(None), *remote],
    }


def gib(size: int | None) -> str:
    return "-" if size is None else human(size)


# ANSI colors for a light terminal background (no yellow/cyan), like repos.
COLORS = {
    "header": "1;4",
    "host": "1",
    "local": "1;34",
    "error": "31",
    "ok": "32",
    "warn": "35",
    "bad": "1;31",
    "dim": "90",
    "plain": "0",
}


def use_color() -> bool:
    return sys.stdout.isatty() and "NO_COLOR" not in os.environ


def paint(text: str, key: str, color: bool) -> str:
    return f"\033[{COLORS[key]}m{text}\033[0m" if color and key != "plain" else text


def os_cell(h: dict) -> tuple[str, str]:
    if not h["os_version"]:
        return "-", "dim"
    text = h["os_version"] if h["os"] == "Ubuntu" else f"{h['os']} {h['os_version']}"
    if not h["os_eol"]:
        return text, "warn"  # not Ubuntu, support unknown
    today = datetime.now().strftime("%Y-%m")
    return text, "bad" if h["os_eol"] < today else "ok"


def gb(size: int) -> str:
    g = size / 2**30
    return f"{g:.1f}" if g < 10 else f"{g:.0f}"


def disk_cell(disk: dict | None) -> tuple[str, str]:
    if not disk or not disk["bytes"]:
        return "-", "dim"
    pct = 100 * disk["used_bytes"] / disk["bytes"]
    text = f"{gb(disk['used_bytes'])}/{gb(disk['bytes'])}G {pct:.0f}%"
    return text, "bad" if pct >= 90 else "warn" if pct >= 80 else "ok"


def upgrade_cell(h: dict) -> tuple[str, str]:
    if not h["last_upgrade"]:
        return "unknown", "bad"
    days = (datetime.now() - datetime.fromisoformat(h["last_upgrade"])).days
    text = f"{h['last_upgrade']} ({days}d)"
    return text, "bad" if days > 90 else "warn" if days > 30 else "ok"


def short_cpu(name: str | None) -> str:
    return re.sub(r"\((R|TM)\)| CPU", "", name or "-", flags=re.IGNORECASE)


def row(h: dict) -> list[tuple[str, str]]:
    host = (h["host"] + (" *" if h["local"] else ""), "local" if h["local"] else "host")
    if "error" in h:
        tries = f" (after {h['retries']} retries)" if h.get("retries") else ""
        return [host, (f"error: {h['error']}{tries}", "error")]
    return [
        host,
        os_cell(h),
        (h["kernel"] or "-", "dim"),
        (short_cpu(h["cpu"]), "plain"),
        ("yes", "ok") if h["avx512_bf16"] else ("no", "dim"),
        (str(h["cpus"] or "-"), "plain"),
        (str(h["cores"] or "-"), "plain"),
        (gib(h["ram_bytes"]), "plain"),
        *(disk_cell(h["disks"][m]) for m in MOUNTS),
        upgrade_cell(h),
    ]


HEADER = [
    "host", "ubuntu", "kernel", "cpu", "bf16", "cpus", "cores", "ram",
    *MOUNTS, "apt upgrade",
]  # fmt: skip
RIGHT = {"cpus", "cores", "ram"}  # right-aligned columns


def kernel_key(h: dict) -> tuple:
    """Unreachable hosts last, the rest by kernel version (5.4 < 5.15 < 6.8), then host name."""
    if "error" in h:
        return (1, (), h["host"])
    parts = tuple(int(n) for n in re.findall(r"\d+", h["kernel"] or ""))
    return (0, parts, h["host"])


def show(info: dict) -> None:
    color = use_color()
    local = [h for h in info["hosts"] if h["local"]]  # this machine stays on top
    others = sorted((h for h in info["hosts"] if not h["local"]), key=kernel_key)
    rows = [row(h) for h in local + others]
    full = [[(c, "header") for c in HEADER]] + [
        r for r in rows if len(r) == len(HEADER)
    ]
    widths = [max(len(r[i][0]) for r in full) for i in range(len(HEADER))]
    widths[0] = max(widths[0], *(len(r[0][0]) for r in rows))

    def cell(text: str, key: str, i: int) -> str:
        align = ">" if HEADER[i] in RIGHT else "<"
        width = 0 if i == len(HEADER) - 1 else widths[i]  # no trailing padding
        return paint(f"{text:{align}{width}}", key, color)

    print("  ".join(cell(c, "header", i) for i, c in enumerate(HEADER)))
    for r in rows:
        if len(r) == len(HEADER):
            print("  ".join(cell(t, k, i) for i, (t, k) in enumerate(r)))
        else:
            print(f"{cell(*r[0], 0)}  {paint(*r[1], color)}")
    print(
        "\n* = this machine; cpus = logical CPUs, cores = physical cores;"
        " ubuntu red = standard support ended;\n"
        "disks used/size, '-' = not a separate volume, magenta >= 80 %, red >= 90 %;"
        " apt upgrade = last apt run that upgraded packages, magenta > 30 d, red > 90 d"
    )
