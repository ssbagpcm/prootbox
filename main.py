#!/usr/bin/env python3
"""proot-based Debian/Alpine sandboxes."""
import json
import os
import platform
import shlex
import shutil
import signal
import subprocess as sp
import sys
import tarfile
import tempfile
import time
import urllib.request


ARCH_MAP = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "arm64",
    "arm64": "arm64",
}

RELEASE_BASE = "https://github.com/ssbagpcm/linux/releases/download/squashfs"

DISTROS = {
    "debian": "debian-trixie",
    "alpine": "alpine-23",
}
DEFAULT_DISTRO = "debian"

STORE = "machines"
SESSIONS = "sessions"

HOOK_MARKER = "# __prootbox_hook_v2__"
SHELL_HOOK = HOOK_MARKER + """
if [ -d "$HOME/.local/bin" ]; then PATH="$HOME/.local/bin:$PATH"; fi
if command -v sudo >/dev/null 2>&1; then
    sudo_filter(){ command sudo "$@" 2>&1 | grep -v "unable to send audit message" >&2; }
    alias sudo='sudo_filter'
fi
"""

USAGE = """Usage: main.py <command> [args]

Machines:
  run [--distro debian|alpine]      ephemeral sandbox
  list                              list persistent machines
  create <name> [--distro D]        create persistent machine
  attach <name>                     open shell in persistent machine
  delete <name>                     remove persistent machine

Sessions:
  session list                      list sessions
  session start <name> [<machine>]  start detached session
  session attach <name>             open shell on session's machine
  session stop <name>               send SIGHUP to session

  help                              show this message
"""


def die(msg):
    sys.stderr.write(msg.rstrip() + "\n")
    sys.exit(1)


def get_arch():
    m = platform.machine()
    if m not in ARCH_MAP:
        die("[!] unsupported architecture: " + m)
    return ARCH_MAP[m]


def base_dir(distro):
    return "base-" + distro


def proot_bin_for(arch):
    return "proot-" + arch


def proot_url(arch):
    return RELEASE_BASE + "/proot-v5.3.0-" + arch + "-static"


def image_url(distro, arch):
    return RELEASE_BASE + "/" + DISTROS[distro] + "-" + arch + ".tar.xz"


def dl(url, dst):
    """Atomic download: writes to dst.part, renames on success."""
    if os.path.exists(dst):
        return
    print("[+] " + os.path.basename(dst))
    tmp = dst + ".part"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, length=1 << 20)
        os.chmod(tmp, 0o755)
        os.rename(tmp, dst)
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise


def _write_safe(path, content):
    """Write content, breaking hardlinks so we don't mutate shared inodes."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    if os.path.lexists(path):
        os.unlink(path)
    with open(path, "w") as f:
        f.write(content)


def _read_or_empty(path):
    if not os.path.isfile(path):
        return ""
    with open(path) as f:
        return f.read()


def fix(root):
    """Patch rootfs via direct file I/O (idempotent, no proot needed)."""
    resolv = os.path.join(root, "etc", "resolv.conf")
    _write_safe(resolv, "nameserver 1.1.1.1\n")
    try:
        os.chmod(resolv, 0o644)
    except OSError:
        pass

    passwd = os.path.join(root, "etc", "passwd")
    c = _read_or_empty(passwd)
    if c:
        nc = c.replace("/bin/bash", "/bin/sh")
        if nc != c:
            _write_safe(passwd, nc)

    sudoers = os.path.join(root, "etc", "sudoers.d", "proot")
    sudoers_content = "Defaults !requiretty\nDefaults !use_pty\n"
    if _read_or_empty(sudoers) != sudoers_content:
        _write_safe(sudoers, sudoers_content)
        try:
            os.chmod(sudoers, 0o440)
        except OSError:
            pass

    # Stop apt from sandboxing to user _apt — proot can't chown across UIDs,
    # which triggers "Continue anyway?" prompts and spurious warnings.
    apt_conf = os.path.join(root, "etc", "apt", "apt.conf.d", "99-prootbox")
    apt_content = (
        'APT::Sandbox::User "root";\n'
        'Acquire::AllowInsecureRepositories "false";\n'
        'Dpkg::Use-Pty "0";\n'
    )
    if os.path.isdir(os.path.join(root, "etc", "apt")) and _read_or_empty(apt_conf) != apt_content:
        _write_safe(apt_conf, apt_content)

    # Write the hook to both .bashrc (bash) and .profile (sh login shell).
    for rc_name in (".bashrc", ".profile"):
        rc = os.path.join(root, "root", rc_name)
        existing = _read_or_empty(rc)
        if HOOK_MARKER not in existing:
            tail = "" if (not existing or existing.endswith("\n")) else "\n"
            _write_safe(rc, existing + tail + SHELL_HOOK)


def ensure_base(distro, arch):
    """Download + extract the base rootfs if missing. Returns its path."""
    root = base_dir(distro)
    if os.path.isdir(os.path.join(root, "bin")):
        return root
    print("[+] " + DISTROS[distro] + " " + arch)
    tar = DISTROS[distro] + "-" + arch + ".tar.xz"
    dl(image_url(distro, arch), tar)
    print("[*] extracting...")
    os.makedirs(root, exist_ok=True)
    with tarfile.open(tar, "r:xz") as tf_:
        try:
            tf_.extractall(root, filter="tar")
        except TypeError:
            tf_.extractall(root)
    os.remove(tar)
    rf = os.path.join(root, "rootfs")
    if os.path.isdir(rf) and not os.path.exists(os.path.join(root, "bin")):
        for n in os.listdir(rf):
            shutil.move(os.path.join(rf, n), os.path.join(root, n))
        shutil.rmtree(rf, ignore_errors=True)
    fix(root)
    return root


def ensure_proot(arch):
    path = proot_bin_for(arch)
    dl(proot_url(arch), path)
    return path


PROOT_BINDS = ["-w", "/root", "-b", "/dev", "-b", "/proc", "-b", "/sys"]


_uts_support = None


def _can_fake_hostname():
    """Check once whether `unshare -Uur --uts` works on this host.

    Requires unprivileged user namespaces (Linux 3.8+, sometimes disabled).
    """
    global _uts_support
    if _uts_support is not None:
        return _uts_support
    try:
        r = sp.run(
            ["unshare", "-Uur", "--uts", "--", "true"],
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            timeout=2,
        )
        _uts_support = r.returncode == 0
    except (OSError, sp.TimeoutExpired):
        _uts_support = False
    return _uts_support


def pick_shell(root):
    """Return argv tail: bash if present, else sh."""
    if os.path.exists(os.path.join(root, "bin", "bash")):
        return ["/bin/bash", "--noprofile", "--rcfile", "/root/.bashrc", "-i"]
    return ["/bin/sh", "-l"]


def run_interactive_shell(proot_bin, work, user, hostname):
    # Persist hostname inside the rootfs so /etc/hostname and /etc/hosts match $HOSTNAME.
    _write_safe(os.path.join(work, "etc", "hostname"), hostname + "\n")
    hosts = os.path.join(work, "etc", "hosts")
    existing = _read_or_empty(hosts)
    if "127.0.1.1" not in existing or hostname not in existing:
        tail = "" if (not existing or existing.endswith("\n")) else "\n"
        _write_safe(hosts, existing + tail + "127.0.1.1\t" + hostname + "\n")

    env = {
        "PROOT_NO_SECCOMP": "1",
        "HOME": "/root",
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "HOSTNAME": hostname,
        "USER": user,
        "LOGNAME": user,
        "ENV": "/root/.profile",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    }
    proot_cmd = (
        [os.path.abspath(proot_bin), "-r", os.path.abspath(work)]
        + PROOT_BINDS
        + ["-0"]
        + pick_shell(work)
    )
    if _can_fake_hostname():
        # Enter a new UTS namespace and set hostname in it, so gethostname(2)
        # — what `hostname`, fastfetch, bash \h all call — returns the fake name.
        inner = "hostname " + shlex.quote(hostname) + ' && exec "$@"'
        cmd = ["unshare", "-Uur", "--uts", "--", "sh", "-c", inner, "_"] + proot_cmd
    else:
        cmd = proot_cmd
    sp.run(cmd, env=env)


def machine_path(name):
    return os.path.join(STORE, name)


def session_path(name):
    return os.path.join(SESSIONS, name)


def is_machine(name):
    return bool(name) and os.path.isdir(machine_path(name))


def write_machine_meta(root, distro, arch):
    meta = {"distro": distro, "arch": arch, "created": time.time()}
    with open(os.path.join(root, ".fakeroot-meta"), "w") as f:
        json.dump(meta, f)


def read_machine_meta(root):
    p = os.path.join(root, ".fakeroot-meta")
    if not os.path.isfile(p):
        return {}
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# --- commands ---


def cmd_list():
    if not os.path.isdir(STORE):
        return
    for d in sorted(os.listdir(STORE)):
        p = machine_path(d)
        if not os.path.isdir(p):
            continue
        meta = read_machine_meta(p)
        distro = meta.get("distro", "?")
        print(d + "\t" + distro)


def cmd_delete(name):
    if not is_machine(name):
        die("[!] machine '" + name + "' not found")
    shutil.rmtree(machine_path(name), ignore_errors=True)
    print("[-] " + name)


def cmd_run_ephemeral(distro, arch, proot_bin):
    base = ensure_base(distro, arch)
    work = tempfile.mkdtemp(prefix=DISTROS[distro] + "-")
    try:
        sp.run(["cp", "-alT", base, work], check=True)
        fix(work)
        print("[*] ephemeral (" + distro + ")")
        run_interactive_shell(proot_bin, work, user="root", hostname="ephemeral")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def cmd_create(name, distro, arch, proot_bin):
    os.makedirs(STORE, exist_ok=True)
    work = machine_path(name)
    if os.path.isdir(work):
        die("[!] machine '" + name + "' already exists")
    base = ensure_base(distro, arch)
    sp.run(["cp", "-alT", base, work], check=True)
    fix(work)
    write_machine_meta(work, distro, arch)
    print("[+] created " + name + " (" + distro + ")")


def cmd_attach(name, proot_bin):
    work = machine_path(name)
    if not os.path.isdir(work):
        die("[!] machine '" + name + "' not found")
    fix(work)
    print("[*] attach " + name)
    run_interactive_shell(proot_bin, work, user="root", hostname=name)


def cmd_session_list():
    if not os.path.isdir(SESSIONS):
        return
    for s in sorted(os.listdir(SESSIONS)):
        info_f = os.path.join(SESSIONS, s, "info")
        if not os.path.isfile(info_f):
            continue
        try:
            with open(info_f) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        running = False
        pidfile = os.path.join(SESSIONS, s, "pid")
        try:
            with open(pidfile) as pf:
                running = _pid_alive(int(pf.read().strip()))
        except (OSError, ValueError):
            pass
        status = "running" if running else "stopped"
        print("{}\t{}\t{}".format(s, status, d.get("machine", "?")))


def cmd_session_stop(name):
    pidfile = os.path.join(SESSIONS, name, "pid")
    if not os.path.isfile(pidfile):
        die("[!] no pid for session '" + name + "'")
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
        os.kill(pid, signal.SIGHUP)
        print("[*] stopped " + name)
    except (OSError, ValueError) as e:
        die("[!] stop failed: " + str(e))


def cmd_session_attach(name, proot_bin):
    ses = session_path(name)
    if not os.path.isdir(ses):
        die("[!] session '" + name + "' not found")
    info_f = os.path.join(ses, "info")
    if not os.path.isfile(info_f):
        die("[!] session info missing for '" + name + "'")
    with open(info_f) as f:
        d = json.load(f)
    machine = d.get("machine")
    if not is_machine(machine):
        die("[!] machine '" + str(machine) + "' not found")
    print("[*] exec shell on session " + name + " (machine=" + machine + ")")
    run_interactive_shell(proot_bin, machine_path(machine), user="root", hostname=name)


def cmd_session_start(name, machine, proot_bin):
    if not is_machine(machine):
        die("[!] machine '" + machine + "' not found")
    os.makedirs(SESSIONS, exist_ok=True)
    ses = session_path(name)
    os.makedirs(ses, exist_ok=True)
    with open(os.path.join(ses, "info"), "w") as f:
        json.dump({"machine": machine, "start": time.time()}, f)

    pidfile = os.path.join(ses, "pid")
    try:
        os.unlink(pidfile)
    except OSError:
        pass

    wrapper = os.path.join(ses, "session.sh")
    # The wrapper writes its PID before exec — race-free vs /proc scanning.
    with open(wrapper, "w") as f:
        f.write("#!/bin/sh\n")
        f.write("trap '' HUP\n")
        f.write("echo $$ > " + shlex.quote(os.path.abspath(pidfile)) + "\n")
        f.write(
            "exec {p} -r {r} -w / -b /dev -b /proc -b /sys -0 "
            "/bin/sh -c 'while true; do sleep 3600; done'\n".format(
                p=shlex.quote(os.path.abspath(proot_bin)),
                r=shlex.quote(os.path.abspath(machine_path(machine))),
            )
        )
    os.chmod(wrapper, 0o755)

    log = os.path.join(ses, "log")
    with open(log, "wb") as logf:
        sp.Popen(["setsid", "-f", wrapper], stdout=logf, stderr=sp.STDOUT)

    deadline = time.time() + 5.0
    pid = None
    while time.time() < deadline:
        if os.path.isfile(pidfile):
            try:
                with open(pidfile) as f:
                    pid = int(f.read().strip())
                break
            except (OSError, ValueError):
                pass
        time.sleep(0.02)

    if pid is None:
        die("[!] session " + name + " failed to start (check " + log + ")")
    print("[*] session " + name + " on " + machine + " started (pid " + str(pid) + ")")


# --- argument parsing ---


def _take_flag_value(args, flag):
    """Extract --flag VALUE or --flag=VALUE from args, mutating the list."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == flag:
            if i + 1 >= len(args):
                die("[!] " + flag + " needs a value")
            val = args[i + 1]
            del args[i:i + 2]
            return val
        if a.startswith(flag + "="):
            val = a[len(flag) + 1:]
            del args[i]
            return val
        i += 1
    return None


def _parse_distro(args):
    v = _take_flag_value(args, "--distro")
    if v is None:
        return DEFAULT_DISTRO
    if v not in DISTROS:
        die("[!] unknown distro '" + v + "' (choices: " + ", ".join(DISTROS) + ")")
    return v


def _expect_name(args, cmd):
    if not args:
        die("[!] " + cmd + " requires a NAME\n\n" + USAGE)
    return args[0]


def _no_extra(args, cmd):
    if args:
        die("[!] " + cmd + ": unexpected arguments: " + " ".join(args) + "\n\n" + USAGE)


def main():
    argv = sys.argv[1:]

    if not argv:
        sys.stdout.write(USAGE)
        return 0

    cmd = argv[0]
    rest = list(argv[1:])

    if cmd in ("help", "-h", "--help"):
        sys.stdout.write(USAGE)
        return 0
    if cmd == "list":
        _no_extra(rest, "list")
        cmd_list()
        return 0
    if cmd == "delete":
        name = _expect_name(rest, "delete")
        _no_extra(rest[1:], "delete")
        cmd_delete(name)
        return 0

    if cmd == "session":
        if not rest:
            die("[!] session requires a subcommand (list|start|attach|stop)\n\n" + USAGE)
        sub = rest[0]
        sub_rest = rest[1:]
        if sub == "list":
            _no_extra(sub_rest, "session list")
            cmd_session_list()
            return 0
        arch = get_arch()
        proot_bin = ensure_proot(arch)
        if sub == "stop":
            name = _expect_name(sub_rest, "session stop")
            _no_extra(sub_rest[1:], "session stop")
            cmd_session_stop(name)
            return 0
        if sub == "attach":
            name = _expect_name(sub_rest, "session attach")
            _no_extra(sub_rest[1:], "session attach")
            cmd_session_attach(name, proot_bin)
            return 0
        if sub == "start":
            name = _expect_name(sub_rest, "session start")
            machine = sub_rest[1] if len(sub_rest) >= 2 else name
            _no_extra(sub_rest[2:], "session start")
            cmd_session_start(name, machine, proot_bin)
            return 0
        die("[!] unknown session subcommand '" + sub + "'\n\n" + USAGE)

    arch = get_arch()
    proot_bin = ensure_proot(arch)

    if cmd == "run":
        distro = _parse_distro(rest)
        _no_extra(rest, "run")
        cmd_run_ephemeral(distro, arch, proot_bin)
        return 0
    if cmd == "create":
        distro = _parse_distro(rest)
        name = _expect_name(rest, "create")
        _no_extra(rest[1:], "create")
        cmd_create(name, distro, arch, proot_bin)
        return 0
    if cmd == "attach":
        name = _expect_name(rest, "attach")
        _no_extra(rest[1:], "attach")
        cmd_attach(name, proot_bin)
        return 0

    die("[!] unknown command '" + cmd + "'\n\n" + USAGE)


if __name__ == "__main__":
    sys.exit(main())
