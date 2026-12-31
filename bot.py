#!/usr/bin/env python3
"""ALOOZ HOSTING - Discord VPS deploy bot (Incus: LXC containers + KVM virtual machines)."""
import asyncio
import datetime as dt
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
from pathlib import Path

import discord
from discord.ext import commands, tasks

TOKEN = os.environ.get("DISCORD_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
PREFIX = os.environ.get("PREFIX", "!")
PUBLIC_IP = os.environ.get("PUBLIC_IP", "")
BIND_IP = os.environ.get("BIND_IP", "")
DATA = Path(os.environ.get("DATA_DIR", "/var/lib/alooz")) / "db.json"
VG = "aloozvg"
STORAGE = os.environ.get("STORAGE") or "lvm"     # lvm = enforced disk size, dir = not enforced
PORT_START = int(os.environ.get("PORT_START") or 20000)
PORT_END = int(os.environ.get("PORT_END") or 29999)
MAX_PORTS = int(os.environ.get("MAX_PORTS") or 30)
AUTO_TOOLS = os.environ.get("AUTO_TOOLS", "1") != "0"    # install Docker/LXC/KVM in every VPS
AUTO_NESTED = os.environ.get("AUTO_NESTED", "1") != "0"  # give LXC VPS the host's /dev/kvm
DEDICATED_ONLY = os.environ.get("DEDICATED_ONLY", "1") != "0"  # refuse to sell shared resources
TOOL_LOCKS = {}  # one installer at a time per VPS
TOOL_TASKS = set()
BRAND = "ALOOZ HOSTING"
OS_LIST = {
    "ubuntu24": "images:ubuntu/24.04", "ubuntu22": "images:ubuntu/22.04",
    "debian12": "images:debian/12", "debian13": "images:debian/13",
    "alma9": "images:almalinux/9", "rocky9": "images:rockylinux/9",
}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]{0,80}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,30}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,200}$")
RAM_RESERVE_MB = 1536
VM_OVERHEAD_MB = 256

# ---------------------------------------------------------------- database
def load_db():
    base = {"vps": {}, "admins": [], "maintenance": False, "audit": []}
    if DATA.exists():
        base.update(json.loads(DATA.read_text()))
    # Records left by an older bot lack fields and would break every command.
    # They are set aside under "legacy" (not deleted), after a backup of the file.
    need = {"owner", "type", "os", "ram", "disk", "cpus", "ip", "ssh_port", "ports", "snaps"}
    bad = [n for n, v in base["vps"].items() if not need <= v.keys()]
    if bad:
        backup = DATA.with_suffix(".bak")
        shutil.copy2(DATA, backup)
        for n in bad:
            base.setdefault("legacy", {})[n] = base["vps"].pop(n)
        print(f"Set aside incomplete records: {', '.join(bad)} (backup: {backup})", flush=True)
    for v in base["vps"].values():
        v.setdefault("suspended", False)
    return base

DB = load_db()
LOCK = asyncio.Lock()  # guards every resource allocation

def save():
    DATA.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA.with_suffix(".tmp")
    tmp.write_text(json.dumps(DB, indent=1))
    tmp.chmod(0o600)
    tmp.replace(DATA)

# ---------------------------------------------------------------- helpers
class Fail(commands.CommandError):
    pass

async def run(*argv, timeout=300, check=True):
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise Fail(f"Timed out after {timeout}s")
    text = out.decode(errors="replace").strip()
    if check and proc.returncode != 0:
        raise Fail(text[-1500:] or f"exit code {proc.returncode}")
    return text

async def incus(*args, **kw):
    return await run("incus", *args, **kw)

async def guest(name, script, *args, timeout=120):
    """Run a fixed shell script inside a VPS. User values are passed as $1, $2..."""
    return await incus("exec", name, "--", "sh", "-c", script, "alooz", *args,
                       timeout=timeout, check=False)

async def state(name):
    out = await incus("list", f"^{name}$", "-c", "s", "-f", "csv", check=False)
    return out.strip().upper() or "MISSING"

async def reply(ctx, text, title=BRAND, color=0x00B894, private=False):
    text = text or "(no output)"
    if len(text) > 3800:
        file = discord.File(io.BytesIO(text.encode()), filename="output.txt")
        await ctx.send(f"**{title}**", file=file, ephemeral=private)
        return
    embed = discord.Embed(title=title, description=text, color=color)
    embed.set_footer(text=BRAND)
    await ctx.send(embed=embed, ephemeral=private)

async def code(ctx, text, title, private=True):
    text = (text or "(no output)").replace("```", "'''")
    if len(text) > 3700:
        await reply(ctx, text, title, private=private)
    else:
        await reply(ctx, f"```\n{text}\n```", title, private=private)

def is_admin(uid):
    return uid == OWNER_ID or uid in DB["admins"]

def admin():
    async def predicate(ctx):
        if not is_admin(ctx.author.id):
            raise Fail("Admins only.")
        return True
    return commands.check(predicate)

def owner():
    async def predicate(ctx):
        if ctx.author.id != OWNER_ID:
            raise Fail("Bot owner only.")
        return True
    return commands.check(predicate)

def vps_of(ctx, name, allow_suspended=False):
    name = name.lower()
    v = DB["vps"].get(name)
    if not v or (v["owner"] != ctx.author.id and not is_admin(ctx.author.id)):
        raise Fail("VPS not found, or it is not yours.")
    if not is_admin(ctx.author.id):
        if v.get("suspended") and not allow_suspended:
            raise Fail("This VPS is suspended. Contact an admin.")
        if DB["maintenance"]:
            raise Fail("Maintenance mode is on. Try again later.")
    return name, v

async def running(ctx, name):
    name, v = vps_of(ctx, name)
    if await state(name) != "RUNNING":
        raise Fail("VPS is not running. Start it first.")
    return name, v

def log(ctx, action):
    DB["audit"] = (DB["audit"] + [f"{dt.datetime.utcnow():%m-%d %H:%M} {ctx.author.id} {action}"])[-200:]
    save()

# ---------------------------------------------------------------- dedicated resources
def physical_cores():
    """Return one cpu-set per physical core, e.g. [[0,4],[1,5]]."""
    cores = {}
    for cpu in sorted(os.sched_getaffinity(0) | set(range(os.cpu_count()))):
        base = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
        try:
            key = ((base / "physical_package_id").read_text().strip(),
                   (base / "core_id").read_text().strip())
        except OSError:
            key = ("0", str(cpu))
        cores.setdefault(key, []).append(cpu)
    return sorted(cores.values())

# A one-core server cannot dedicate cores, so they are shared there.
SHARED = len(physical_cores()) < 2

def host_core_count(total):
    return 1 if total <= 8 else 2

def free_cores(skip=None):
    cores = physical_cores()
    if SHARED:
        return cores
    used = {c for n, v in DB["vps"].items() if n != skip for c in v["cpus"]}
    return [c for c in cores[host_core_count(len(cores)):] if not used & set(c)]

def pick_cpus(count, skip=None):
    if SHARED:
        if not 1 <= count <= os.cpu_count():
            raise Fail(f"Cores must be 1-{os.cpu_count()}.")
        return list(range(count))
    free = free_cores(skip)
    if count < 1 or count > len(free):
        raise Fail(f"Only {len(free)} free dedicated core(s) left.")
    return sorted(c for core in free[:count] for c in core)

def cpu_spec(cpus):
    # "3-3" form keeps a single number from being read as a core COUNT
    return ",".join(f"{c}-{c}" for c in cpus)

def total_ram_mb():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal"):
            total = int(line.split()[1]) // 1024
            try:  # inside a container, meminfo may show the whole host
                total = min(total, int(Path("/sys/fs/cgroup/memory.max").read_text()) // 1048576)
            except (OSError, ValueError):
                pass
            return total
    return 0

def ram_cost(v):
    return v["ram"] * 1024 + (VM_OVERHEAD_MB if v["type"] == "kvm" else 0)

def free_ram_mb(skip=None):
    used = sum(ram_cost(v) for n, v in DB["vps"].items() if n != skip)
    total = total_ram_mb()
    return total - min(RAM_RESERVE_MB, max(512, total // 5)) - used

async def free_disk_gb():
    if STORAGE == "dir":
        promised = sum(v["disk"] for v in DB["vps"].values())
        return max(shutil.disk_usage(DATA.parent).free / 1024 ** 3 - promised, 0)
    out = await run("vgs", "--noheadings", "--nosuffix", "--units", "g", "-o", "vg_free", VG)
    return float(out.split()[-1])

def next_ip():
    used = {v["ip"] for v in DB["vps"].values()}
    for host in ipaddress.ip_network("10.77.0.0/16").hosts():
        if int(host) & 0xFFFF >= 10 and str(host) not in used:
            return str(host)
    raise Fail("No internal IP left.")

def port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False

def next_port():
    used = {int(p) for v in DB["vps"].values() for p in [v["ssh_port"], *v["ports"]]}
    for port in range(PORT_START, PORT_END + 1):
        if port not in used and port_free(port):
            return port
    raise Fail("No free port left.")

async def apply_limits(name, v):
    cpu = len(v["cpus"]) if SHARED else cpu_spec(v["cpus"])
    await incus("config", "set", name, f"limits.cpu={cpu}")
    await incus("config", "set", name, f"limits.memory={v['ram']}GiB")
    if v["type"] == "lxc":
        await incus("config", "set", name, "limits.memory.swap=false")
        # memory.min: the kernel may never reclaim this RAM from the container
        await incus("config", "set", name, "raw.lxc",
                    f"lxc.cgroup2.memory.min={v['ram'] * 1024 ** 3}")

async def docker_ready(name):
    """Settings an LXC VPS needs to run Docker (Pterodactyl) and its own containers."""
    for key, value in (("security.nesting", "true"), ("security.syscalls.intercept.mknod", "true"),
                       ("security.syscalls.intercept.setxattr", "true"), ("security.idmap.size", "655360")):
        await incus("config", "set", name, f"{key}={value}")

NESTED_DEVICES = {"kvm": "/dev/kvm", "vhost-net": "/dev/vhost-net", "vsock": "/dev/vsock"}

async def set_nested(name, on):
    """Pass the host virtualisation devices into an LXC VPS, or take them away."""
    for device, path in NESTED_DEVICES.items():
        await incus("config", "device", "remove", name, device, check=False)
        if on and Path(path).exists():
            await incus("config", "device", "add", name, device, "unix-char",
                        f"source={path}", f"path={path}", "mode=0666")

async def add_udp(name, v, port):
    await incus("config", "device", "add", name, f"u{port}", "proxy", "nat=true",
                f"listen=udp:{BIND_IP}:{port}", f"connect=udp:{v['ip']}:{port}")

async def add_proxy(name, v, public, private):
    await incus("config", "device", "add", name, f"p{public}", "proxy", "nat=true",
                f"listen=tcp:{BIND_IP}:{public}", f"connect=tcp:{v['ip']}:{private}")

async def power_on(name):
    await incus("start", name, timeout=600)
    for _ in range(120):
        if await incus("exec", name, "--", "true", timeout=30, check=False) == "":
            return
        await asyncio.sleep(3)
    raise Fail("VPS started but did not become ready.")

async def lock_vm_ram(name):
    """Try to pin all VM RAM into physical memory. Returns True on success."""
    try:
        await incus("config", "set", name, "raw.qemu=-overcommit mem-lock=on")
        await power_on(name)
        return True
    except Fail:
        await incus("stop", name, "--force", check=False)
        await incus("config", "unset", name, "raw.qemu")
        await power_on(name)
        return False

SSH_SETUP = r'''
set -e
for i in $(seq 1 30); do getent hosts deb.debian.org >/dev/null 2>&1 && break; sleep 2; done
if command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y -qq openssh-server sudo curl iproute2 procps >/dev/null
else
  dnf install -y -q openssh-server sudo curl iproute procps-ng >/dev/null
fi
mkdir -p /etc/ssh/sshd_config.d
printf 'PermitRootLogin yes\nPasswordAuthentication yes\n' > /etc/ssh/sshd_config.d/00-alooz.conf
grep -q '^Include /etc/ssh/sshd_config.d' /etc/ssh/sshd_config || sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config
printf 'root:%s\n' "$1" | chpasswd
systemctl enable ssh >/dev/null 2>&1 || systemctl enable sshd >/dev/null 2>&1
systemctl restart ssh 2>/dev/null || systemctl restart sshd
'''

async def build(name, v, password):
    """Create the instance described by v. Deletes it again if anything fails."""
    args = ["init", OS_LIST[v["os"]], name, "--profile", "alooz", "--quiet", "-d", f"root,size={v['disk']}GiB"]
    if v["type"] == "kvm":
        args += ["--vm", "-c", "security.secureboot=false"]
    else:
        args += ["-c", "security.nesting=true", "-c", "security.idmap.isolated=true"]
    try:
        await incus(*args, timeout=1800)
        await incus("config", "device", "override", name, "eth0", f"ipv4.address={v['ip']}")
        await apply_limits(name, v)
        if v["type"] == "lxc":
            v.setdefault("nested", AUTO_NESTED)
            await docker_ready(name)
            if v.get("nested"):
                await set_nested(name, True)
        await incus("config", "set", name, "boot.autostart=true")
        locked = False
        if v["type"] == "kvm":
            locked = await lock_vm_ram(name)
        else:
            await power_on(name)
        out = await guest(name, SSH_SETUP + "echo ALOOZ_OK", password, timeout=900)
        if "ALOOZ_OK" not in out:
            raise Fail("SSH setup failed:\n" + out[-900:])
        await add_proxy(name, v, v["ssh_port"], 22)
        for public, private in v["ports"].items():
            await add_proxy(name, v, public, private)
        for port in v.get("udp", []):
            await add_udp(name, v, port)
        return locked
    except BaseException:
        await incus("delete", name, "--force", check=False)
        raise

def disk_word():
    return "limit (not enforced)" if STORAGE == "dir" else "dedicated"

def shared_reasons():
    """Why this server cannot give fully dedicated resources (empty list = it can)."""
    reasons = []
    if SHARED:
        reasons.append("CPU: only 1 physical core. At least 2 are needed (1 for the host).")
    if STORAGE == "dir":
        reasons.append("Disk: directory storage cannot reserve space. An LVM pool is needed (45GB+ free).")
    return reasons

async def ram_is_limited(name, ram_gb):
    """Ask the container itself whether the kernel really applies its RAM limit."""
    value = await guest(name, "cat /sys/fs/cgroup/memory.max")
    return value.isdigit() and int(value) <= ram_gb * 1024 ** 3

def login_text(name, v, password):
    return (f"**VPS:** `{name}` ({v['type'].upper()}, {v['os']})\n"
            f"**RAM/CPU/Disk:** {v['ram']}GB / {cores_of(v)} core / {v['disk']}GB\n"
            f"**SSH:** `ssh root@{PUBLIC_IP} -p {v['ssh_port']}`\n**Password:** ||{password}||")

def cores_of(v):
    if SHARED:
        return len(v["cpus"])
    return sum(1 for core in physical_cores() if set(core) & set(v["cpus"]))

async def dm(user_id, text):
    try:
        user = await bot.fetch_user(user_id)
        await user.send(embed=discord.Embed(title=BRAND, description=text, color=0x00B894))
        return True
    except discord.HTTPException:
        return False

# ---------------------------------------------------------------- bot
class Alooz(commands.Bot):
    async def setup_hook(self):
        await self.tree.sync()
        expiry_watch.start()
        if AUTO_TOOLS:
            task = asyncio.create_task(backfill_tools())
            TOOL_TASKS.add(task)
            task.add_done_callback(TOOL_TASKS.discard)

intents = discord.Intents.default()
intents.message_content = True
bot = Alooz(command_prefix=PREFIX, intents=intents, help_command=None,
            allowed_mentions=discord.AllowedMentions.none())

def cmd(name, desc):
    """Register one command as both prefix and slash, with auto defer."""
    def wrap(func):
        command = commands.hybrid_command(name=name, description=desc[:100])(func)
        command.before_invoke(defer)
        bot.add_command(command)
        return command
    return wrap

async def defer(ctx):
    await ctx.defer()

@bot.event
async def on_ready():
    print(f"{BRAND} online as {bot.user} | {len(bot.commands)} commands", flush=True)
    await bot.change_presence(activity=discord.Game(f"{BRAND} | {PREFIX}help"))

@bot.event
async def on_command_error(ctx, error):
    error = getattr(error, "original", error)
    error = getattr(error, "original", error)
    if isinstance(error, commands.CommandNotFound):
        return
    if not isinstance(error, (Fail, commands.UserInputError)):
        print(f"ERROR in {ctx.command}: {error!r}", flush=True)
    await reply(ctx, str(error)[:1500], "❌ Error", 0xD63031, private=True)

@tasks.loop(minutes=10)
async def expiry_watch():
    today = dt.date.today().isoformat()
    for name, v in list(DB["vps"].items()):
        if v.get("expires") and v["expires"] < today and not v.get("suspended"):
            v["suspended"] = True
            save()
            await incus("stop", name, "--force", check=False)
            await dm(v["owner"], f"Your VPS `{name}` expired and was suspended.")

# ---------------------------------------------------------------- general
@cmd("help", "List all commands")
async def help_(ctx):
    lines = sorted(f"`{c.name}` - {c.description}" for c in bot.commands)
    pages, page = [], ""
    for line in lines:
        if len(page) + len(line) > 3800:
            pages.append(page)
            page = ""
        page += line + "\n"
    pages.append(page)
    for i, text in enumerate(pages, 1):
        await reply(ctx, text, f"{BRAND} commands {i}/{len(pages)} (prefix {PREFIX} or /)")

@cmd("ping", "Bot latency")
async def ping(ctx):
    await reply(ctx, f"{bot.latency * 1000:.0f} ms")

# ---------------------------------------------------------------- my VPS
@cmd("myvps", "List your VPS")
async def myvps(ctx):
    rows = [f"`{n}` {v['type']} {v['ram']}GB {cores_of(v)}c {v['disk']}GB - {await state(n)}"
            for n, v in DB["vps"].items() if v["owner"] == ctx.author.id]
    await reply(ctx, "\n".join(rows) or "You have no VPS.", private=True)

@cmd("info", "Plan, status and expiry of a VPS")
async def info(ctx, name: str):
    name, v = vps_of(ctx, name, allow_suspended=True)
    await reply(ctx, f"Type: {v['type']}\nOS: {v['os']}\nRAM: {v['ram']}GB dedicated\n"
                f"Cores: {cores_of(v)} {'shared' if SHARED else 'dedicated'} (threads {v['cpus']})\n"
                f"Disk: {v['disk']}GB {disk_word()}\n"
                f"State: {await state(name)}\nSuspended: {v.get('suspended', False)}\n"
                f"Expires: {v.get('expires') or 'never'}\nOwner: <@{v['owner']}>", name, private=True)

@cmd("usage", "Live CPU, RAM, disk and network usage")
async def usage(ctx, name: str):
    name, _ = vps_of(ctx, name)
    await code(ctx, await incus("info", name), f"Usage: {name}")

@cmd("consolelog", "Boot console log of a VPS")
async def consolelog(ctx, name: str):
    name, _ = vps_of(ctx, name)
    await code(ctx, (await incus("console", name, "--show-log", check=False))[-3500:], "Console log")

@cmd("start", "Start a VPS")
async def start(ctx, name: str):
    name, _ = vps_of(ctx, name)
    await power_on(name)
    await reply(ctx, f"`{name}` started.")

@cmd("stop", "Shut down a VPS")
async def stop(ctx, name: str):
    name, _ = vps_of(ctx, name)
    await incus("stop", name, "--timeout", "60")
    await reply(ctx, f"`{name}` stopped.")

@cmd("forcestop", "Power off a hung VPS")
async def forcestop(ctx, name: str):
    name, _ = vps_of(ctx, name)
    await incus("stop", name, "--force")
    await reply(ctx, f"`{name}` powered off.")

@cmd("restart", "Restart a VPS")
async def restart(ctx, name: str):
    name, _ = vps_of(ctx, name)
    await incus("restart", name, "--force", timeout=600)
    await reply(ctx, f"`{name}` restarted.")

@cmd("ssh", "Show SSH address")
async def ssh(ctx, name: str):
    name, v = vps_of(ctx, name)
    await reply(ctx, f"`ssh root@{PUBLIC_IP} -p {v['ssh_port']}`", name, private=True)

@cmd("resetpass", "Set a new random root password (sent by DM)")
async def resetpass(ctx, name: str):
    name, v = await running(ctx, name)
    password = secrets.token_urlsafe(14)
    await incus("exec", name, "--", "sh", "-c", 'printf "root:%s\\n" "$1" | chpasswd', "alooz", password)
    sent = await dm(v["owner"], login_text(name, v, password))
    await reply(ctx, "New password sent by DM." if sent else "Password changed but DM is closed. Open DMs and run again.")

@cmd("reinstall", "Wipe a VPS and install an OS again (type the name twice)")
async def reinstall(ctx, name: str, confirm: str, os_name: str = ""):
    name, v = vps_of(ctx, name)
    os_name = os_name or v["os"]
    if confirm.lower() != name or os_name not in OS_LIST:
        raise Fail(f"Usage: reinstall <name> <name> [{'|'.join(OS_LIST)}]")
    async with LOCK:
        await incus("delete", name, "--force", check=False)
        v["os"] = os_name
        v["snaps"] = []
        v.pop("tools_ok", None)
        password = secrets.token_urlsafe(14)
        await build(name, v, password)
        log(ctx, f"reinstall {name}")
    await dm(v["owner"], login_text(name, v, password))
    start_tools(name, v["owner"])
    await reply(ctx, f"`{name}` reinstalled. Login sent by DM.")

@cmd("oslist", "Available operating systems")
async def oslist(ctx):
    await reply(ctx, ", ".join(OS_LIST))

# ---------------------------------------------------------------- inside-guest read commands
READ = {
    "uptime": ("Uptime and load", "uptime"),
    "cpuinfo": ("CPU details", "lscpu"),
    "meminfo": ("Memory usage", "free -h"),
    "diskusage": ("Disk space", "df -hT -x tmpfs -x devtmpfs"),
    "inodes": ("Inode usage", "df -i -x tmpfs -x devtmpfs"),
    "bigdirs": ("Largest directories", "du -xh --max-depth=2 / 2>/dev/null | sort -rh | head -25"),
    "processes": ("Top CPU processes", "ps aux --sort=-%cpu | head -20"),
    "memtop": ("Top memory processes", "ps aux --sort=-%mem | head -20"),
    "osinfo": ("OS release and kernel", "cat /etc/os-release; uname -a"),
    "netinfo": ("Network interfaces", "ip -br addr"),
    "routes": ("Routing table", "ip route"),
    "openports": ("Listening ports", "ss -tulpn"),
    "connections": ("Active connections", "ss -tun state established | head -40"),
    "dnsinfo": ("DNS settings", "cat /etc/resolv.conf"),
    "who": ("Logged-in sessions", "who -a"),
    "logins": ("Recent logins", "last -n 20 2>/dev/null || journalctl -u ssh -u sshd -n 20 --no-pager"),
    "users": ("User accounts", "awk -F: '$3==0||$3>=1000{print $1, $3, $7}' /etc/passwd"),
    "services": ("Running services", "systemctl list-units --type=service --state=running --no-pager"),
    "failed": ("Failed services", "systemctl --failed --no-pager"),
    "journal": ("Latest system log", "journalctl -n 40 --no-pager"),
    "errors": ("Latest error log", "journalctl -p err -n 40 --no-pager"),
    "sshlog": ("SSH login log", "journalctl -u ssh -u sshd -n 30 --no-pager"),
    "timers": ("Scheduled timers", "systemctl list-timers --no-pager"),
    "crontab": ("Root crontab", "crontab -l 2>&1"),
    "packages": ("Installed package count", "(dpkg -l | grep -c ^ii) 2>/dev/null || rpm -qa | wc -l"),
    "updates": ("Pending updates", "if command -v apt >/dev/null; then apt-get update -qq; apt list --upgradable 2>/dev/null; else dnf check-update -q; fi"),
}
MAINT = {
    "upgrade": ("Upgrade all packages", "if command -v apt-get >/dev/null; then export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get upgrade -y; else dnf upgrade -y; fi"),
    "cleanup": ("Free disk space", "if command -v apt-get >/dev/null; then apt-get autoremove -y && apt-get clean; else dnf autoremove -y && dnf clean all; fi; journalctl --vacuum-size=50M"),
}
# name: (description, script, validator)
ARG = {
    "installpkg": ("Install a package", 'if command -v apt-get >/dev/null; then apt-get update -qq; DEBIAN_FRONTEND=noninteractive apt-get install -y "$1"; else dnf install -y "$1"; fi', PKG_RE),
    "removepkg": ("Remove a package", 'if command -v apt-get >/dev/null; then DEBIAN_FRONTEND=noninteractive apt-get remove -y "$1"; else dnf remove -y "$1"; fi', PKG_RE),
    "searchpkg": ("Search packages", 'if command -v apt-cache >/dev/null; then apt-cache search "$1" | head -30; else dnf search "$1" | head -30; fi', PKG_RE),
    "svcstatus": ("Service status", 'systemctl status "$1" --no-pager', PKG_RE),
    "svcstart": ("Start a service", 'systemctl start "$1" && echo started', PKG_RE),
    "svcstop": ("Stop a service", 'systemctl stop "$1" && echo stopped', PKG_RE),
    "svcrestart": ("Restart a service", 'systemctl restart "$1" && echo restarted', PKG_RE),
    "svcenable": ("Enable a service at boot", 'systemctl enable "$1"', PKG_RE),
    "svcdisable": ("Disable a service at boot", 'systemctl disable "$1"', PKG_RE),
    "svclogs": ("Logs of one service", 'journalctl -u "$1" -n 40 --no-pager', PKG_RE),
    "pinghost": ("Ping a host from the VPS", 'ping -c 4 "$1"', HOST_RE),
    "dnslookup": ("DNS lookup from the VPS", 'getent ahosts "$1"', HOST_RE),
    "adduser": ("Create a user (set password over SSH)", 'useradd -m -s /bin/bash "$1" && echo created', USER_RE),
    "deluser": ("Delete a user and home folder", '[ "$1" != root ] && userdel -r "$1" && echo deleted', USER_RE),
    "settimezone": ("Set timezone, e.g. Asia/Dhaka", 'timedatectl set-timezone "$1" && date', re.compile(r"^[A-Za-z]+(/[A-Za-z0-9_+-]+){0,2}$")),
    "sethostname": ("Change the hostname", 'hostnamectl set-hostname "$1" && hostname', re.compile(r"^[a-zA-Z0-9-]{1,60}$")),
    "killproc": ("Kill a process by PID", 'kill "$1" && echo killed', re.compile(r"^[1-9][0-9]{0,6}$")),
    "listdir": ("List a directory", 'ls -lah -- "$1"', re.compile(r"^/.{0,200}$")),
    "readfile": ("Show the end of a file", 'tail -c 3000 -- "$1"', re.compile(r"^/.{0,200}$")),
    "sshkey": ("Add an SSH public key for root", 'mkdir -p /root/.ssh; chmod 700 /root/.ssh; printf "%s\\n" "$1" >> /root/.ssh/authorized_keys; chmod 600 /root/.ssh/authorized_keys; echo added', re.compile(r"^(ssh-(ed25519|rsa)|ecdsa-sha2-\S+) [A-Za-z0-9+/=]+( [^\r\n]{0,100})?$")),
}

def make_read(cname, desc, script, timeout):
    async def func(ctx, name: str):
        name, _ = await running(ctx, name)
        await code(ctx, await guest(name, script + " 2>&1", timeout=timeout), f"{cname}: {name}")
    func.__name__ = cname
    cmd(cname, desc)(func)

def make_arg(cname, desc, script, pattern):
    async def func(ctx, name: str, *, value: str):
        name, _ = await running(ctx, name)
        if not pattern.fullmatch(value.strip()):
            raise Fail("Invalid value.")
        await code(ctx, await guest(name, f"{{ {script}; }} 2>&1", value.strip(), timeout=900), f"{cname}: {name}")
    func.__name__ = cname
    cmd(cname, desc)(func)

for key, (d, s) in READ.items():
    make_read(key, d, s, 180)
for key, (d, s) in MAINT.items():
    make_read(key, d, s, 1800)
for key, (d, s, p) in ARG.items():
    make_arg(key, d, s, p)

@cmd("run", "Run a shell command inside your VPS")
async def run_(ctx, name: str, *, command: str):
    name, _ = await running(ctx, name)
    await code(ctx, await guest(name, 'timeout 100 sh -c "$1" 2>&1', command), f"run: {name}")

# ---------------------------------------------------------------- snapshots
def snap_ok(label):
    if not PKG_RE.fullmatch(label):
        raise Fail("Invalid snapshot name.")

@cmd("snapshot", "Create a backup snapshot (max 3)")
async def snapshot(ctx, name: str, label: str):
    name, v = vps_of(ctx, name)
    snap_ok(label)
    async with LOCK:
        if len(v["snaps"]) >= 3:
            raise Fail("Limit of 3 snapshots reached.")
        if await free_disk_gb() < v["disk"] + 2:
            raise Fail("Not enough free dedicated disk for a snapshot.")
        await incus("snapshot", "create", name, label, timeout=900)
        v["snaps"].append(label)
        save()
    await reply(ctx, f"Snapshot `{label}` created.")

@cmd("snapshots", "List snapshots")
async def snapshots(ctx, name: str):
    name, v = vps_of(ctx, name)
    await reply(ctx, "\n".join(v["snaps"]) or "No snapshots.", name)

@cmd("restore", "Restore a snapshot")
async def restore(ctx, name: str, label: str):
    name, v = vps_of(ctx, name)
    if label not in v["snaps"]:
        raise Fail("No such snapshot.")
    await incus("stop", name, "--force", check=False)
    await incus("snapshot", "restore", name, label, timeout=900)
    await power_on(name)
    await reply(ctx, f"`{name}` restored to `{label}`.")

@cmd("delsnapshot", "Delete a snapshot")
async def delsnapshot(ctx, name: str, label: str):
    name, v = vps_of(ctx, name)
    if label not in v["snaps"]:
        raise Fail("No such snapshot.")
    await incus("snapshot", "delete", name, label)
    v["snaps"].remove(label)
    save()
    await reply(ctx, f"Snapshot `{label}` deleted.")

# ---------------------------------------------------------------- port forwarding
@cmd("addport", "Open a public TCP port to a port in your VPS")
async def addport(ctx, name: str, private_port: int):
    name, v = vps_of(ctx, name)
    if not 1 <= private_port <= 65535 or len(v["ports"]) >= MAX_PORTS:
        raise Fail(f"Invalid port, or limit of {MAX_PORTS} reached.")
    async with LOCK:
        public = next_port()
        await add_proxy(name, v, public, private_port)
        v["ports"][str(public)] = private_port
        save()
    await reply(ctx, f"`{PUBLIC_IP}:{public}` -> VPS port {private_port} (TCP)")

@cmd("delport", "Remove a forwarded port")
async def delport(ctx, name: str, public_port: int):
    name, v = vps_of(ctx, name)
    if str(public_port) not in v["ports"]:
        raise Fail("That port is not forwarded.")
    await incus("config", "device", "remove", name, f"p{public_port}")
    if public_port in v.get("udp", []):
        await incus("config", "device", "remove", name, f"u{public_port}", check=False)
        v["udp"].remove(public_port)
    del v["ports"][str(public_port)]
    save()
    await reply(ctx, "Port removed.")

@cmd("ports", "List forwarded ports")
async def ports(ctx, name: str):
    name, v = vps_of(ctx, name)
    rows = [f"SSH {v['ssh_port']} -> 22"] + [f"{a} -> {b}{' (TCP+UDP)' if int(a) in v.get('udp', []) else ''}" for a, b in v["ports"].items()]
    await reply(ctx, "\n".join(rows), name)

# ---------------------------------------------------------------- game hosting (Docker, Pterodactyl)
async def open_same(name, v, count, udp=True):
    """Forward ports with the SAME number outside and inside, which Pterodactyl requires."""
    if count < 1 or len(v["ports"]) + count > MAX_PORTS:
        raise Fail(f"Port limit is {MAX_PORTS}. Free: {MAX_PORTS - len(v['ports'])}")
    opened = []
    async with LOCK:
        for _ in range(count):
            port = next_port()
            await add_proxy(name, v, port, port)
            v["ports"][str(port)] = port
            if udp:
                await add_udp(name, v, port)
                v.setdefault("udp", []).append(port)
            save()
            opened.append(port)
    return opened

@cmd("gameports", "Open game ports (TCP+UDP, same number inside and outside)")
async def gameports(ctx, name: str, count: int = 1):
    name, v = vps_of(ctx, name)
    opened = await open_same(name, v, count)
    await reply(ctx, "Use these as Pterodactyl allocations:\n" +
                "\n".join(f"`{PUBLIC_IP}:{p}`" for p in opened), name)

DOCKER_SETUP = r"""
log=/tmp/docker-install.log; : >$log
for i in $(seq 1 30); do getent hosts download.docker.com >/dev/null 2>&1 && break; sleep 2; done
if ! command -v docker >/dev/null; then
  if command -v apt-get >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    A="apt-get -o DPkg::Lock::Timeout=600"
    dpkg --configure -a >>$log 2>&1
    $A update -qq >>$log 2>&1
    $A install -y -qq curl ca-certificates iptables >>$log 2>&1
  else
    dnf install -y -q curl >>$log 2>&1
  fi
  # official script first (two tries), then the distribution's own package
  for try in 1 2; do
    curl -fsSL https://get.docker.com -o /tmp/get-docker.sh && sh /tmp/get-docker.sh >>$log 2>&1
    command -v docker >/dev/null && break
    sleep 10
  done
  if ! command -v docker >/dev/null; then
    if command -v apt-get >/dev/null; then $A install -y -qq docker.io >>$log 2>&1
    else dnf install -y -q moby-engine >>$log 2>&1; fi
  fi
fi
command -v docker >/dev/null || { tail -n 15 $log; exit 1; }
systemctl enable docker >/dev/null 2>&1
systemctl start docker >>$log 2>&1
works() { docker run --rm hello-world >>$log 2>&1; }
if ! works && [ -x /usr/sbin/iptables-legacy ]; then  # kernels without nftables
  update-alternatives --set iptables /usr/sbin/iptables-legacy >>$log 2>&1
  systemctl reset-failed docker; systemctl restart docker >>$log 2>&1
fi
# last resort for kernels without overlayfs; never changes a Docker that already holds images
if ! works && [ ! -e /etc/docker/daemon.json ] && [ -z "$(docker images -q 2>/dev/null)" ]; then
  mkdir -p /etc/docker; echo '{"storage-driver":"vfs"}' >/etc/docker/daemon.json
  systemctl reset-failed docker; systemctl restart docker >>$log 2>&1
fi
works || { tail -n 8 $log; journalctl -u docker -n 8 --no-pager; exit 1; }
echo ALOOZ_OK
"""

async def ensure_docker(name):
    out = await guest(name, "{ " + DOCKER_SETUP + "; } 2>&1", timeout=1500)
    if "ALOOZ_OK" not in out:
        raise Fail("Docker could not run in this VPS:\n" + out[-900:])

@cmd("installdocker", "Install Docker inside your VPS")
async def installdocker(ctx, name: str):
    name, _ = await running(ctx, name)
    await reply(ctx, "Installing Docker, please wait...")
    await ensure_docker(name)
    await reply(ctx, f"Docker works in `{name}`.")

PANEL_SETUP = r"""
set -e
mkdir -p /srv/pterodactyl && cd /srv/pterodactyl
[ ! -e docker-compose.yml ] || { echo "Panel is already installed."; exit 1; }
umask 077
cat >docker-compose.yml <<EOF
services:
  database:
    image: mariadb:10.11
    restart: always
    command: --default-authentication-plugin=mysql_native_password
    volumes: ["./database:/var/lib/mysql"]
    environment:
      MYSQL_DATABASE: panel
      MYSQL_USER: pterodactyl
      MYSQL_PASSWORD: "$3"
      MYSQL_ROOT_PASSWORD: "$4"
  cache:
    image: redis:alpine
    restart: always
  panel:
    image: ghcr.io/pterodactyl/panel:latest
    restart: always
    ports: ["$1:80"]
    depends_on: [database, cache]
    volumes: ["./var:/app/var", "./logs:/app/storage/logs"]
    environment:
      APP_URL: "http://$2:$1"
      APP_ENV: production
      APP_ENVIRONMENT_ONLY: "false"
      APP_TIMEZONE: UTC
      APP_SERVICE_AUTHOR: "admin@alooz.local"
      CACHE_DRIVER: redis
      SESSION_DRIVER: redis
      QUEUE_DRIVER: redis
      REDIS_HOST: cache
      DB_HOST: database
      DB_PORT: "3306"
      DB_PASSWORD: "$3"
EOF
docker compose up -d >/tmp/panel-install.log 2>&1 || { tail -n 20 /tmp/panel-install.log; exit 1; }
for i in $(seq 1 60); do
  sleep 5
  if docker compose exec -T panel php artisan p:user:make --email="admin@alooz.local" --username=admin \
       --name-first=Panel --name-last=Admin --password="$5" --admin=1 >/tmp/panel-user.log 2>&1; then
    echo ALOOZ_OK; exit 0
  fi
done
tail -n 20 /tmp/panel-user.log; exit 1
"""

@cmd("installpanel", "Install the Pterodactyl panel in your VPS")
async def installpanel(ctx, name: str):
    name, v = await running(ctx, name)
    await reply(ctx, "Installing the panel. This takes several minutes...")
    await ensure_docker(name)
    if "yes" in await guest(name, "[ -e /srv/pterodactyl/docker-compose.yml ] && echo yes"):
        raise Fail("Panel is already installed in this VPS.")
    port = (await open_same(name, v, 1, udp=False))[0]
    password = secrets.token_urlsafe(14)
    out = await guest(name, "{ " + PANEL_SETUP + "; } 2>&1", str(port), PUBLIC_IP, secrets.token_hex(16),
                      secrets.token_hex(16), password, timeout=1800)
    if "ALOOZ_OK" not in out:
        raise Fail("Panel install failed:\n" + out[-900:])
    text = (f"**Pterodactyl panel** for `{name}`\nhttp://{PUBLIC_IP}:{port}\n"
            f"User: `admin`\nPassword: ||{password}||\nHTTP only, change the password after login.")
    sent = await dm(v["owner"], text)
    await reply(ctx, "Panel installed. Login sent by DM." if sent
                else f"Panel is at http://{PUBLIC_IP}:{port} but your DMs are closed. Create a new login inside "
                     f"the VPS: `cd /srv/pterodactyl && docker compose exec panel php artisan p:user:make`")

WINGS_SETUP = r"""
set -e
case $(uname -m) in x86_64) a=amd64 ;; aarch64) a=arm64 ;; *) echo "Unsupported CPU"; exit 1 ;; esac
mkdir -p /etc/pterodactyl
curl -fsSL -o /usr/local/bin/wings "https://github.com/pterodactyl/wings/releases/latest/download/wings_linux_$a"
chmod +x /usr/local/bin/wings
cat >/etc/systemd/system/wings.service <<'EOF'
[Unit]
Description=Pterodactyl Wings Daemon
After=docker.service
Requires=docker.service
PartOf=docker.service

[Service]
User=root
WorkingDirectory=/etc/pterodactyl
LimitNOFILE=4096
PIDFile=/var/run/wings/daemon.pid
ExecStart=/usr/local/bin/wings
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable wings >/dev/null 2>&1
echo ALOOZ_OK
"""

@cmd("installwings", "Install Pterodactyl Wings in your VPS")
async def installwings(ctx, name: str):
    name, v = await running(ctx, name)
    await reply(ctx, "Installing Wings, please wait...")
    await ensure_docker(name)
    out = await guest(name, "{ " + WINGS_SETUP + "; } 2>&1", timeout=900)
    if "ALOOZ_OK" not in out:
        raise Fail("Wings install failed:\n" + out[-900:])
    daemon, sftp = await open_same(name, v, 2, udp=False)
    await reply(ctx, f"Wings installed. In the panel create a Node with:\n"
                f"FQDN `{PUBLIC_IP}`, SSL off\nDaemon port `{daemon}`, SFTP port `{sftp}`\n"
                f"Then paste the node's config.yml to /etc/pterodactyl/config.yml (over SSH) "
                f"and run `startwings {name}`.", name)

@cmd("startwings", "Start Wings after adding config.yml")
async def startwings(ctx, name: str):
    name, _ = await running(ctx, name)
    out = await guest(name, "[ -s /etc/pterodactyl/config.yml ] || { echo 'config.yml is missing'; exit 1; }; "
                            "systemctl restart wings; sleep 5; systemctl status wings --no-pager; "
                            "journalctl -u wings -n 15 --no-pager")
    await code(ctx, out, f"Wings: {name}")

@cmd("nested", "Admin: allow KVM/LXC inside a VPS (on/off)")
@admin()
async def nested(ctx, name: str, on: bool):
    name, v = vps_of(ctx, name)
    flags = "".join(p.read_text() for p in Path("/sys/module").glob("kvm_*/parameters/nested"))
    host_kvm = Path("/dev/kvm").exists()
    if v["type"] == "kvm":
        ok = "Y" in flags or "1" in flags
        await reply(ctx, "A KVM VPS has nested KVM when the host allows it. Host: " +
                    ("enabled." if ok else "NOT enabled (reboot the host, or the provider blocks it)."))
        return
    async with LOCK:
        was_on = await state(name) == "RUNNING"
        if was_on:
            await incus("stop", name, "--force")
        await docker_ready(name)
        await set_nested(name, on)
        v["nested"] = on
        log(ctx, f"nested {name} {on}")
        if was_on:
            await power_on(name)
    note = "LXC inside: yes. KVM inside: " + ("yes" if on and host_kvm else "no")
    await reply(ctx, f"`{name}` updated. {note}")

# ---------------------------------------------------------------- web terminal (sshx) and SSH tunnel (Pinggy)
TOOLS_SETUP = r"""
if command -v apt-get >/dev/null; then export DEBIAN_FRONTEND=noninteractive; apt-get update -qq; fi
if ! command -v incus >/dev/null; then
  if command -v apt-get >/dev/null; then apt-get install -y -qq incus >/tmp/incus-install.log 2>&1; fi
fi
if command -v incus >/dev/null; then
  incus storage list -f csv 2>/dev/null | grep -q . || incus admin init --minimal
  # Docker blocks forwarding by default, which would cut the network of inner containers
  cat >/etc/systemd/system/alooz-forward.service <<'EOF'
[Unit]
Description=Allow inner container traffic next to Docker
After=docker.service incus.service
[Service]
Type=oneshot
ExecStart=/bin/sh -c 'iptables -C DOCKER-USER -i incusbr0 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -i incusbr0 -j ACCEPT; iptables -C DOCKER-USER -o incusbr0 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -o incusbr0 -j ACCEPT'
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload; systemctl enable --now alooz-forward >/dev/null 2>&1
fi
if [ -e /dev/kvm ] && command -v apt-get >/dev/null; then
  q="qemu-system ovmf"; [ "$(uname -m)" = aarch64 ] && q="qemu-system-arm qemu-efi-aarch64"
  apt-get install -y -qq $q >/tmp/qemu-install.log 2>&1 && systemctl restart incus 2>/dev/null
fi
echo "Docker: $(docker info >/dev/null 2>&1 && echo yes || echo no)"
echo "LXC (incus): $(incus storage list >/dev/null 2>&1 && echo yes || echo no)"
echo "KVM: $([ -e /dev/kvm ] && command -v qemu-img >/dev/null && echo yes || echo no)"
"""

TOOLS_CHECK = r"""
echo "Docker: $(docker info >/dev/null 2>&1 && echo yes || echo no)"
echo "LXC (incus): $(incus storage list -f csv 2>/dev/null | grep -q . && echo yes || echo no)"
echo "KVM: $([ -e /dev/kvm ] && command -v qemu-img >/dev/null && echo yes || echo no)"
"""

async def auto_nested(name):
    """VPS created before this feature get it once, with a single restart."""
    v = DB["vps"][name]
    if not AUTO_NESTED or v["type"] != "lxc" or "nested" in v:
        return  # "nested" already set: keep the admin's choice
    await incus("stop", name, "--timeout", "60", check=False)
    if await state(name) == "RUNNING":
        await incus("stop", name, "--force")
    await docker_ready(name)
    await set_nested(name, True)
    v["nested"] = True
    save()
    await power_on(name)

async def ensure_tools(name):
    async with TOOL_LOCKS.setdefault(name, asyncio.Lock()):
        await auto_nested(name)
        report = await guest(name, TOOLS_CHECK)
        missing = "Docker: yes" not in report or "LXC (incus): yes" not in report
        if "KVM: no" in report and "yes" in await guest(name, "[ -e /dev/kvm ] && echo yes"):
            missing = True
        return await install_tools(name) if missing else report

async def tools_later(name, user_id):
    """Runs after deploy, so the command does not have to wait for it."""
    try:
        report = await ensure_tools(name)
        ready = "Docker: yes" in report and "LXC (incus): yes" in report
        if ready and name in DB["vps"]:
            DB["vps"][name]["tools_ok"] = True
            save()
        head = "are ready" if ready else "are NOT fully installed"
        await dm(user_id, f"Tools in `{name}` {head}:\n{report}")
    except Exception as e:  # background task: report instead of losing the error
        print(f"tools in {name}: {e!r}", flush=True)
        await dm(user_id, f"Tool install in `{name}` failed. Run `devtools {name}` to try again.")

async def backfill_tools():
    await bot.wait_until_ready()
    for name, v in list(DB["vps"].items()):
        # VPS that would need a restart are left for their owner to run devtools
        if v.get("tools_ok") or v.get("suspended") or (v["type"] == "lxc" and "nested" not in v):
            continue
        if name in DB["vps"] and await state(name) == "RUNNING":
            await tools_later(name, v["owner"])  # one at a time, to spare the host

def start_tools(name, user_id):
    if AUTO_TOOLS:
        task = asyncio.create_task(tools_later(name, user_id))
        TOOL_TASKS.add(task)
        task.add_done_callback(TOOL_TASKS.discard)

async def install_tools(name):
    """Install Docker, LXC and (when /dev/kvm exists) KVM. Returns a short report."""
    error = ""
    try:
        await ensure_docker(name)
    except Fail as e:
        error = str(e)[-700:]
        print(f"docker in {name}: {e}", flush=True)
    out = await guest(name, "{ " + TOOLS_SETUP + "; } 2>&1", timeout=1800)
    report = "\n".join(l for l in out.splitlines() if l.startswith(("Docker:", "LXC", "KVM:")))
    if not report:
        report = "Install did not finish:\n" + (out[-700:] or "(no output)")
    return f"{report}\n{error}".strip()

SSHX_START = r"""
command -v curl >/dev/null || apt-get install -y -qq curl || dnf install -y -q curl
command -v sshx >/dev/null || curl -sSf https://sshx.io/get | sh >/tmp/sshx-install.log 2>&1
command -v sshx >/dev/null || { tail -n 10 /tmp/sshx-install.log; exit 1; }
systemctl stop alooz-sshx 2>/dev/null; systemctl reset-failed alooz-sshx 2>/dev/null
rm -f /run/alooz-sshx.log
systemd-run --quiet --unit=alooz-sshx -p UMask=0077 -p StandardOutput=file:/run/alooz-sshx.log \
  -p WorkingDirectory=/root -E HOME=/root -E TERM=xterm-256color \
  "$(command -v sshx)" --quiet --shell /bin/bash || exit 1
for i in $(seq 1 30); do
  grep -oE 'https://sshx\.io/s/[^[:space:]]+' /run/alooz-sshx.log && exit 0
  sleep 1
done
journalctl -u alooz-sshx -n 10 --no-pager; exit 1
"""

PINGGY_START = r"""
command -v ssh >/dev/null || apt-get install -y -qq openssh-client || dnf install -y -q openssh-clients
systemctl stop alooz-pinggy 2>/dev/null; systemctl reset-failed alooz-pinggy 2>/dev/null
rm -f /run/alooz-pinggy.log
printf '#!/bin/sh\necho\n' >/usr/local/bin/alooz-askpass; chmod 700 /usr/local/bin/alooz-askpass
systemd-run --quiet --unit=alooz-pinggy -p UMask=0077 -p StandardOutput=file:/run/alooz-pinggy.log \
  -p StandardError=file:/run/alooz-pinggy.log -E HOME=/root \
  -E SSH_ASKPASS=/usr/local/bin/alooz-askpass -E SSH_ASKPASS_REQUIRE=force \
  "$(command -v ssh)" -T -p 443 -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 \
  -o ExitOnForwardFailure=yes -R0:localhost:22 tcp@free.pinggy.io || exit 1
for i in $(seq 1 30); do
  grep -m1 -oE 'tcp://[A-Za-z0-9.-]+:[0-9]+' /run/alooz-pinggy.log && exit 0
  sleep 1
done
cat /run/alooz-pinggy.log; exit 1
"""

async def stop_sessions(name):
    if await state(name) == "RUNNING":
        await guest(name, "systemctl stop alooz-sshx alooz-pinggy 2>/dev/null")

async def open_session(ctx, name, v, unit, script, pattern, make_text):
    await reply(ctx, "Preparing the terminal. The first time takes several minutes and may restart the VPS once...")
    report = await ensure_tools(name)
    out = await guest(name, script, timeout=300)
    found = re.search(pattern, out)
    if not found:
        await guest(name, f"systemctl stop {unit}")
        raise Fail("Could not start:\n" + out[-900:])
    sent = await dm(v["owner"], f"{make_text(found)}\n\n{report}")
    if not sent:  # never post a login link in a public channel
        await guest(name, f"systemctl stop {unit}")
        raise Fail("Your DMs are closed. Open them and run the command again.")
    log(ctx, f"{unit} {name}")
    await reply(ctx, "Sent by DM.")

@cmd("sshx", "Browser terminal link by DM (use: name start|stop)")
async def sshx(ctx, name: str, action: str = "start"):
    name, v = await running(ctx, name)
    if action.lower() == "stop":
        await guest(name, "systemctl stop alooz-sshx")
        await reply(ctx, "sshx session closed.")
        return
    if action.lower() != "start":
        raise Fail("Use start or stop.")
    await open_session(ctx, name, v, "alooz-sshx", SSHX_START, r"https://sshx\.io/s/\S+",
                       lambda m: f"**sshx terminal for `{name}`** (root access, do not share)\n||{m.group(0)}||\n"
                                 f"Close it with `sshx {name} stop`.")

@cmd("pinggy", "Public SSH through Pinggy by DM (use: name start|stop)")
async def pinggy(ctx, name: str, action: str = "start"):
    name, v = await running(ctx, name)
    if action.lower() == "stop":
        await guest(name, "systemctl stop alooz-pinggy")
        await reply(ctx, "Pinggy tunnel closed.")
        return
    if action.lower() != "start":
        raise Fail("Use start or stop.")

    def text(m):
        host, port = m.group(0)[6:].rsplit(":", 1)
        return (f"**Pinggy SSH for `{name}`**\n`ssh root@{host} -p {port}`\n"
                f"Password: your VPS root password.\nThe free tunnel ends after 60 minutes; "
                f"run `pinggy {name}` again for a new address.")

    await open_session(ctx, name, v, "alooz-pinggy", PINGGY_START, r"tcp://[A-Za-z0-9.-]+:\d+", text)

@cmd("devtools", "Install Docker, LXC and KVM inside your VPS")
async def devtools(ctx, name: str):
    name, _ = await running(ctx, name)
    await reply(ctx, "Installing tools, please wait. The VPS may restart once...")
    await reply(ctx, await ensure_tools(name) or "Installation failed.", name)

# ---------------------------------------------------------------- admin
@cmd("create", "Admin: deploy a dedicated VPS")
@admin()
async def create(ctx, member: discord.User, name: str, vps_type: str, ram_gb: int,
                 cores: int, disk_gb: int, os_name: str = "ubuntu24", days: int = 0):
    name, vps_type = name.lower(), vps_type.lower()
    if not NAME_RE.fullmatch(name) or vps_type not in ("lxc", "kvm") or os_name not in OS_LIST:
        raise Fail(f"Name: a-z 0-9 -. Type: lxc/kvm. OS: {', '.join(OS_LIST)}")
    if not 1 <= ram_gb <= 1024 or not 10 <= disk_gb <= 10000 or not 0 <= days <= 3650:
        raise Fail("RAM 1GB+, disk 10GB+, days 0-3650.")
    if vps_type == "kvm" and not Path("/dev/kvm").exists():
        raise Fail("This server cannot run KVM. Create an lxc type VPS instead.")
    if DEDICATED_ONLY and shared_reasons():
        raise Fail("This server cannot make a dedicated VPS:\n" + "\n".join(shared_reasons()))
    async with LOCK:
        if name in DB["vps"] or await state(name) != "MISSING":
            raise Fail("That name is taken.")
        v = {"owner": member.id, "type": vps_type, "os": os_name, "ram": ram_gb, "disk": disk_gb,
             "cpus": pick_cpus(cores), "ip": next_ip(), "ssh_port": next_port(), "ports": {},
             "snaps": [], "suspended": False,
             "expires": (dt.date.today() + dt.timedelta(days=days)).isoformat() if days else ""}
        if ram_cost(v) > free_ram_mb():
            raise Fail(f"Not enough dedicated RAM. Free: {max(free_ram_mb(), 0) / 1024:.1f}GB")
        need = disk_gb + (12 if vps_type == "kvm" else 11)  # + image cache
        if await free_disk_gb() < need:
            raise Fail(f"Not enough dedicated disk. Free: {await free_disk_gb():.0f}GB, need {need}GB")
        await reply(ctx, f"Deploying `{name}`... this can take a few minutes.")
        password = secrets.token_urlsafe(14)
        locked = await build(name, v, password)
        if DEDICATED_ONLY and vps_type == "lxc" and not await ram_is_limited(name, ram_gb):
            await incus("delete", name, "--force", check=False)
            raise Fail("The kernel of this server does not apply the RAM limit, so the VPS was removed.")
        DB["vps"][name] = v
        log(ctx, f"create {name}")
    sent = await dm(member.id, login_text(name, v, password))
    start_tools(name, member.id)
    note = "" if vps_type == "lxc" else f"\nRAM locked in memory: {'yes' if locked else 'no (reserved by the bot only)'}"
    msg = f"`{name}` deployed for {member.mention}.{note}"
    if not sent:
        msg += "\nMember DMs are closed: they should open DMs and run resetpass."
    await reply(ctx, msg)

@cmd("delete", "Admin: permanently delete a VPS (type the name twice)")
@admin()
async def delete(ctx, name: str, confirm: str):
    name, _ = vps_of(ctx, name)
    if confirm.lower() != name:
        raise Fail("Type the name twice to confirm.")
    async with LOCK:
        if await state(name) != "MISSING":
            await incus("delete", name, "--force")
        del DB["vps"][name]
        log(ctx, f"delete {name}")
    await reply(ctx, f"`{name}` deleted.")

@cmd("resize", "Admin: change RAM, cores, disk (disk can only grow)")
@admin()
async def resize(ctx, name: str, ram_gb: int, cores: int, disk_gb: int):
    name, v = vps_of(ctx, name)
    async with LOCK:
        if ram_gb < 1 or disk_gb < v["disk"]:
            raise Fail("RAM 1GB+, and disk cannot shrink.")
        new = dict(v, ram=ram_gb, disk=disk_gb, cpus=pick_cpus(cores, skip=name))
        if ram_cost(new) > free_ram_mb(skip=name):
            raise Fail("Not enough dedicated RAM.")
        if disk_gb - v["disk"] > await free_disk_gb():
            raise Fail("Not enough dedicated disk.")
        was_on = await state(name) == "RUNNING"
        if was_on:
            await incus("stop", name, "--force")
        if disk_gb > v["disk"]:
            await incus("config", "device", "set", name, "root", f"size={disk_gb}GiB", timeout=900)
            v["disk"] = disk_gb
        v.update(new)
        await apply_limits(name, v)
        if was_on:
            await power_on(name)
        log(ctx, f"resize {name} {ram_gb}/{cores}/{disk_gb}")
    await reply(ctx, f"`{name}` is now {ram_gb}GB / {cores} core / {disk_gb}GB.")

@cmd("suspend", "Admin: suspend and stop a VPS")
@admin()
async def suspend(ctx, name: str):
    name, v = vps_of(ctx, name)
    v["suspended"] = True
    log(ctx, f"suspend {name}")
    await incus("stop", name, "--force", check=False)
    await reply(ctx, f"`{name}` suspended.")

@cmd("unsuspend", "Admin: unsuspend and start a VPS")
@admin()
async def unsuspend(ctx, name: str):
    name, v = vps_of(ctx, name)
    v["suspended"] = False
    if v.get("expires") and v["expires"] < dt.date.today().isoformat():
        v["expires"] = ""
    log(ctx, f"unsuspend {name}")
    await power_on(name)
    await reply(ctx, f"`{name}` active.")

@cmd("transfer", "Admin: give a VPS to another member (run resetpass after)")
@admin()
async def transfer(ctx, name: str, member: discord.User):
    name, v = vps_of(ctx, name)
    await stop_sessions(name)
    v["owner"] = member.id
    log(ctx, f"transfer {name} {member.id}")
    await reply(ctx, f"`{name}` now belongs to {member.mention}. Run resetpass, and reinstall if data must be wiped.")

@cmd("setexpiry", "Admin: expire after N days (0 = never)")
@admin()
async def setexpiry(ctx, name: str, days: int):
    name, v = vps_of(ctx, name)
    if not 0 <= days <= 3650:
        raise Fail("Days 0-3650.")
    v["expires"] = (dt.date.today() + dt.timedelta(days=days)).isoformat() if days else ""
    log(ctx, f"setexpiry {name} {days}")
    await reply(ctx, f"Expiry: {v['expires'] or 'never'}")

async def table(items):
    return "\n".join([f"`{n}` <@{v['owner']}> {v['type']} {v['ram']}G/{cores_of(v)}c/{v['disk']}G {await state(n)}"
                      for n, v in items]) or "None."

@cmd("listvps", "Admin: list every VPS")
@admin()
async def listvps(ctx):
    await reply(ctx, await table(DB["vps"].items()), private=True)

@cmd("uservps", "Admin: list one member's VPS")
@admin()
async def uservps(ctx, member: discord.User):
    await reply(ctx, await table([(n, v) for n, v in DB["vps"].items() if v["owner"] == member.id]), private=True)

@cmd("resources", "Admin: free dedicated RAM, cores and disk")
@admin()
async def resources(ctx):
    cores = physical_cores()
    await reply(ctx, f"CPU {'shared' if SHARED else 'dedicated'}, storage {STORAGE}\n"
                f"Cores free: {len(free_cores())}/{len(cores) - (0 if SHARED else host_core_count(len(cores)))}\n"
                f"RAM free: {max(free_ram_mb(), 0) / 1024:.1f}GB of {total_ram_mb() / 1024:.1f}GB\n"
                f"Disk free in pool: {await free_disk_gb():.0f}GB\n"
                f"KVM: {'yes' if Path('/dev/kvm').exists() else 'no'}", private=True)

@cmd("hostinfo", "Admin: host load, memory and disk")
@admin()
async def hostinfo(ctx):
    total, used, free = shutil.disk_usage("/")
    await code(ctx, f"{await run('uptime')}\n{await run('free', '-h')}\n"
               f"root disk: {used >> 30}G used, {free >> 30}G free", "Host")

@cmd("startall", "Admin: start all unsuspended VPS")
@admin()
async def startall(ctx):
    for n, v in DB["vps"].items():
        if not v["suspended"]:
            await incus("start", n, check=False, timeout=600)
    log(ctx, "startall")
    await reply(ctx, "Start sent to all VPS.")

@cmd("stopall", "Admin: stop all VPS")
@admin()
async def stopall(ctx):
    for n in DB["vps"]:
        await incus("stop", n, "--timeout", "30", check=False)
    log(ctx, "stopall")
    await reply(ctx, "All VPS stopped.")

@cmd("notify", "Admin: DM the owner of a VPS")
@admin()
async def notify(ctx, name: str, *, message: str):
    name, v = vps_of(ctx, name)
    sent = await dm(v["owner"], f"About `{name}`: {message}")
    await reply(ctx, "Sent." if sent else "Member DMs are closed.")

@cmd("broadcast", "Admin: DM all VPS owners")
@admin()
async def broadcast(ctx, *, message: str):
    results = [await dm(uid, message) for uid in {v["owner"] for v in DB["vps"].values()}]
    log(ctx, "broadcast")
    await reply(ctx, f"Sent to {sum(results)}/{len(results)} members.")

@cmd("maintenance", "Admin: block member actions on/off")
@admin()
async def maintenance(ctx, on: bool):
    DB["maintenance"] = on
    log(ctx, f"maintenance {on}")
    await reply(ctx, f"Maintenance: {'ON' if on else 'OFF'}")

@cmd("auditlog", "Admin: recent actions")
@admin()
async def auditlog(ctx):
    await code(ctx, "\n".join(DB["audit"][-30:]), "Audit log")

@cmd("addadmin", "Owner: add a bot admin")
@owner()
async def addadmin(ctx, member: discord.User):
    if member.id not in DB["admins"]:
        DB["admins"].append(member.id)
    log(ctx, f"addadmin {member.id}")
    await reply(ctx, f"{member.mention} is an admin.")

@cmd("removeadmin", "Owner: remove a bot admin")
@owner()
async def removeadmin(ctx, member: discord.User):
    if member.id in DB["admins"]:
        DB["admins"].remove(member.id)
    log(ctx, f"removeadmin {member.id}")
    await reply(ctx, "Removed.")

@cmd("admins", "Admin: list bot admins")
@admin()
async def admins(ctx):
    await reply(ctx, " ".join(f"<@{i}>" for i in [OWNER_ID, *DB["admins"]]))

if __name__ == "__main__":
    bot.run(TOKEN)
