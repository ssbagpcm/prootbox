# prootbox

Lightweight **proot-based Linux sandboxes** (Debian/Alpine) — no root required,
pure Python stdlib, works on any modern Linux (x86_64 / arm64).

- Full Debian trixie or Alpine 23 rootfs, running as fake-root via [proot](https://proot-me.github.io/)
- Persistent machines (create / attach / delete)
- Ephemeral sandboxes that vanish on exit
- Detached background sessions
- Per-sandbox hostname (via unprivileged UTS namespace)
- Zero runtime dependencies — Python ≥ 3.6

---

## Table of contents

- [Install from PyPI](#install-from-pypi)
- [Install locally from source](#install-locally-from-source)
- [Build the package yourself](#build-the-package-yourself)
- [Use without installing (standalone script)](#use-without-installing-standalone-script)
- [CLI reference](#cli-reference)
- [Python API](#python-api)
- [Where do files go?](#where-do-files-go)
- [Requirements & compatibility](#requirements--compatibility)
- [Publishing a new version to PyPI](#publishing-a-new-version-to-pypi)
- [Project layout](#project-layout)
- [License](#license)

---

## Install from PyPI

```bash
pip install prootbox
```

You now have the `prootbox` CLI and the `prootbox` Python module.

## Install locally from source

If you have this folder on your machine and want to install *your* local copy
(for example, to test your own changes before publishing):

```bash
cd prootbox-pkg
pip install .
```

Or for an **editable / dev install** — changes to `src/prootbox/*.py` are
immediately visible without reinstalling:

```bash
pip install -e .
```

Install into the current user only (no `sudo`, no global site-packages):

```bash
pip install --user .
```

Uninstall:

```bash
pip uninstall prootbox
```

### Install directly from a wheel

If someone hands you a `.whl` file:

```bash
pip install prootbox-0.1.0-py3-none-any.whl
```

## Build the package yourself

You'll need the `build` frontend:

```bash
pip install --user build
```

Then from `prootbox-pkg/`:

```bash
python3 -m build
```

This produces two artifacts in `dist/`:

- `prootbox-0.1.0.tar.gz` — source distribution (sdist)
- `prootbox-0.1.0-py3-none-any.whl` — pre-built wheel

Both are installable with `pip install dist/<file>`.

To check the artifacts are valid before publishing:

```bash
pip install --user twine
twine check dist/*
```

## Use without installing (standalone script)

The single-file version lives at the root of this folder as **`main.py`**.
It has the same features as the package but doesn't need to be installed —
copy it anywhere and run it:

```bash
python3 main.py                       # show help
python3 main.py run                   # ephemeral debian sandbox
python3 main.py run --distro alpine
python3 main.py create mybox
python3 main.py attach mybox
python3 main.py list
python3 main.py delete mybox

python3 main.py session start sess1 mybox
python3 main.py session attach sess1
python3 main.py session stop sess1
```

It's a single file, stdlib only. Good for quick experiments, for servers where
you can't / don't want to pip-install anything, or as a drop-in in one-off
scripts.

## CLI reference

Once installed (`pip install prootbox`) or via `python3 -m prootbox`:

| Command | Description |
|---|---|
| `prootbox` | show help |
| `prootbox run [--distro debian\|alpine]` | ephemeral sandbox (default: debian) |
| `prootbox create <name> [--distro D]` | create a persistent machine |
| `prootbox attach <name>` | open a shell in a persistent machine |
| `prootbox list` | list persistent machines |
| `prootbox delete <name>` | remove a persistent machine |
| `prootbox session start <name> [<machine>]` | start a detached session (machine defaults to name) |
| `prootbox session attach <name>` | open a shell on a session's machine |
| `prootbox session stop <name>` | send SIGHUP to the session |
| `prootbox session list` | list sessions |

All of these work identically as `python3 -m prootbox <command>`.

## Python API

```python
import prootbox as pb

# Ergonomic builder form
pb.create(pb.alpine("my-box"))
pb.create(pb.debian("dev"))
pb.attach("dev")                      # opens interactive shell (blocking)
pb.delete("my-box")

# Ephemeral sandbox
pb.run(pb.ephemeral("alpine"))
pb.run()                              # = ephemeral debian
pb.run("alpine")                      # string shorthand

# Lower-level / string form
pb.create("my-box", distro="alpine")
pb.run_ephemeral(distro="debian")

# Introspection
for m in pb.list_machines():
    print(m["name"], m["distro"], m["arch"])

if pb.exists("dev"):
    pb.attach("dev")

# Sessions (detached, stay alive in background)
pid = pb.session_start("sess1", machine="dev")
pb.session_attach("sess1")
for s in pb.session_list():
    print(s["name"], "running" if s["running"] else "stopped", "->", s["machine"])
pb.session_stop("sess1")
```

All functions raise `prootbox.ProotboxError` on failure.

## Where do files go?

**Everything is stored in the current working directory** at the moment each
call runs. There is no hidden state in `$HOME` or `/tmp`.

```
./proot-x86_64              # static proot binary (downloaded once per arch)
./base-debian/              # base rootfs for debian (downloaded once)
./base-alpine/              # base rootfs for alpine
./machines/<name>/          # persistent machines
./sessions/<name>/          # detached sessions (info, pid, log)
```

If you `cd` into another directory and run `prootbox`, it operates on *that*
directory's state — nothing is shared. This means you can keep separate sets
of sandboxes per project, but you'll re-download proot/rootfs the first time
you use a new directory.

## Requirements & compatibility

- **OS**: Linux (tested on Debian, Ubuntu, Alpine, Arch, Fedora)
- **Arch**: `x86_64` or `arm64` (`aarch64` is mapped to `arm64` automatically)
- **Python**: ≥ 3.6
- **System binaries**: `cp`, `unshare`, `setsid` (present in every mainstream
  distro — `util-linux` and `coreutils`)
- **Network**: needed on first run to download proot + rootfs; offline afterwards
- **User namespaces**: the `hostname` override uses unprivileged user
  namespaces. If disabled (some hardened kernels, unprivileged Docker
  containers), prootbox falls back to setting `$HOSTNAME` and `/etc/hostname`
  only — everything else still works.

Does **not** work inside:

- Unprivileged Docker/LXC containers that already block `unshare(CLONE_NEWUSER)`
  (proot itself won't start)
- Android / Termux (proot works but `unshare` is blocked — you get no fake hostname)
- WSL1 (no real Linux kernel; WSL2 is fine)

## Publishing a new version to PyPI

```bash
# 1. bump version in pyproject.toml AND src/prootbox/__init__.py
# 2. clean old builds
rm -rf dist/ build/ src/*.egg-info

# 3. rebuild
python3 -m build

# 4. upload (needs a PyPI API token)
python3 -m twine upload dist/*
```

If `twine` chokes on system packages, use a clean venv:

```bash
python3 -m venv .venv-upload
.venv-upload/bin/pip install --upgrade pip twine
.venv-upload/bin/twine upload dist/*
```

**Note**: PyPI does not allow overwriting an existing version. Bump the
version number first.

## Project layout

```
prootbox-pkg/
├── pyproject.toml          # package metadata & build config
├── README.md               # this file
├── LICENSE                 # MIT
├── MANIFEST.in             # extra files bundled in the sdist
├── main.py                 # standalone single-file version (no install)
└── src/prootbox/
    ├── __init__.py         # public API + builders (alpine/debian/ephemeral)
    ├── __main__.py         # CLI entry (python3 -m prootbox)
    └── _core.py            # implementation
```

After `python3 -m build`, a `dist/` folder appears with the built artifacts.

## How it works (short version)

On first use in a directory, prootbox:

1. Downloads a static `proot` binary for your architecture
2. Downloads the requested distro's rootfs tarball
3. Extracts it to `base-<distro>/` and applies a few patches (DNS, sudo,
   apt's `_apt` sandbox workaround, shell profile hook)

Creating a machine is then a `cp -alT` (hardlink copy) from the base: it
takes near-zero disk until you start writing in the machine. Ephemeral
sandboxes use the same mechanism in a `tempfile.mkdtemp()` and are wiped on
exit.

Machines are launched with `proot -0` (fake-root UID 0) plus binds for
`/dev`, `/proc`, `/sys`. If user namespaces are available, prootbox wraps
the invocation in `unshare -Uur --uts` so that `gethostname(2)` returns the
machine/session name (affects `fastfetch`, bash's `\h`, `uname -n`, etc.).

## License

Released under the **MIT License** — see [LICENSE](LICENSE) for the full text.

In short: use it, modify it, ship it in closed-source products, sell it —
whatever you want. The only obligation is to keep the copyright notice in
redistributed copies or substantial portions of the code.

No warranty, express or implied.
