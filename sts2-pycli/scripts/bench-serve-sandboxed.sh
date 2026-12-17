#!/usr/bin/env bash
# bench-serve-sandboxed.sh CONFIG SOCKET_DIR [--check | gateway args...]
#
# The Spire Bench gateway for agents on other machines: in a bubblewrap
# sandbox, listening on a Unix socket and on nothing else
# (../spire-bench/PROTOCOL.md, "A gateway on the open internet").
#
# What the gateway and its game hosts can reach:
#   - no network at all (their own empty network namespace): the only way in
#     is SOCKET_DIR/gateway.sock, which a tunnel or a proxy outside the
#     sandbox connects to; nothing inside can call out;
#   - no home folder: /home is an empty tmpfs with only the folders below;
#   - read-only: /usr, this checkout's python/, its venv and its interpreter,
#     the game host and the game's files of the one build served, the game's
#     text, CONFIG and a season's folder;
#   - writable: the config's state_dir, SOCKET_DIR and a private /tmp;
#   - no capabilities, its own PID namespace, and it dies with this script.
#
# CONFIG holds the season's key (or names its folder), so a break-in reads
# that and the state folder: it can spoil a season, and nothing else on the
# machine. The config must set "edge_secret" (the gateway refuses --uds
# without it): the socket is for a proxy, and the proxy proves itself.
#
# SOCKET_DIR is made 0700: the socket itself is connectable by anyone who can
# reach it, so the folder keeps other users of the machine out.
#
# Memory, CPU and tasks are capped with a systemd scope when a user session
# is there (BENCH_MEMORY_MAX, default 24G; BENCH_CPU_QUOTA, default 800% =
# eight cores; BENCH_TASKS_MAX, default 8192). As a systemd unit's own
# process the script makes no scope: the unit sets the caps itself
# (MemoryMax, MemorySwapMax, CPUQuota, TasksMax). Either way it prints the
# caps the sandbox starts under, and NOT CAPPED when there are none.
#
# `--check` serves nothing. Inside the same sandbox it first tries what must
# fail (the network, the home folder, a write into the checkout), then runs
# the gateway's own check (`spire_bench.selfcheck`): the edge secret, the
# body cap, and a random bot on a real host (BENCH_CHECK_DECISIONS, default
# 30). It exits non-zero if anything is reachable or a check fails.
set -euo pipefail

[ $# -ge 2 ] || { echo "usage: $0 CONFIG SOCKET_DIR [--check | gateway args...]" >&2; exit 2; }
config=$(realpath "$1")
sock_dir=$(realpath -m "$2")
shift 2
[ -f "$config" ] || { echo "bench-sandbox: no config at $config" >&2; exit 2; }
command -v bwrap >/dev/null || { echo "bench-sandbox: bubblewrap (bwrap) is not installed" >&2; exit 1; }

root="${BENCH_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}" # sts2-pycli
ver="${STS2_GAME_VERSION:-v0.111.0}"
venv_py="$root/.venv/bin/python"
[ -x "$venv_py" ] || { echo "bench-sandbox: no venv at $root/.venv (run: uv sync)" >&2; exit 1; }
host_bin="$root/src/Sts2Headless/bin/$ver"
[ -d "$host_bin" ] || { echo "bench-sandbox: no game host for $ver (run: just build-cs $ver)" >&2; exit 1; }
[ -d "$root/lib/$ver" ] || { echo "bench-sandbox: no game files for $ver in $root/lib" >&2; exit 1; }

# The venv's interpreter is a chain of symlinks into uv's Python store: bind
# the real install, and recreate every link of the chain that lies outside
# the venv.
binds=()
link="$venv_py"
while [ -L "$link" ]; do
  target=$(readlink "$link")
  case "$target" in /*) ;; *) target="$(dirname "$link")/$target" ;; esac
  # A link whose parent folder is itself a symlink (uv's cpython-3.13 -> cpython-3.13.N).
  parent=$(dirname "$(dirname "$target")")
  if [ -L "$parent" ]; then
    binds+=(--symlink "$(realpath "$parent")" "$parent")
  fi
  link="$target"
done
py_home=$(dirname "$(dirname "$(realpath "$venv_py")")")
case "$py_home" in /usr | /usr/*) ;; *) binds+=(--ro-bind "$py_home" "$py_home") ;; esac

# The config's folders, relative to the folder the gateway starts in: the
# config's own.
config_path() { # KEY... -> the absolute path the config names there, or nothing
  "$venv_py" - "$config" "$@" <<'PY'
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    node = json.load(fh)
for key in sys.argv[2:-1]:
    node = node.get(key) or {}
value = node.get(sys.argv[-1])
if value is None and sys.argv[2:] == ["state_dir"]:
    value = "bench-state"
if value:
    print(os.path.normpath(os.path.join(os.path.dirname(sys.argv[1]), value)))
PY
}
state_dir=$(config_path state_dir)
season_dir=$(config_path season dir)
[ -z "$season_dir" ] || binds+=(--ro-bind "$season_dir" "$season_dir")

for d in "$root"/localization_eng*; do
  [ -d "$d" ] && binds+=(--ro-bind "$d" "$d")
done

# The game host is a .NET program: DOTNET_ROOT, or the install `dotnet` on
# the PATH belongs to, or one of the usual places.
dotnet_root="${DOTNET_ROOT:-}"
if [ -n "$dotnet_root" ] && [ ! -x "$dotnet_root/dotnet" ]; then
  echo "bench-sandbox: DOTNET_ROOT=$dotnet_root holds no dotnet: looking elsewhere" >&2
  dotnet_root=
fi
if [ -z "$dotnet_root" ]; then
  on_path=$(command -v dotnet 2>/dev/null || true)
  [ -z "$on_path" ] || on_path=$(dirname "$(realpath "$on_path")")
  for cand in "$on_path" "$HOME/.dotnet" /usr/share/dotnet /usr/lib/dotnet /usr/lib64/dotnet; do
    if [ -n "$cand" ] && [ -x "$cand/dotnet" ]; then
      dotnet_root=$cand
      break
    fi
  done
fi
[ -x "$dotnet_root/dotnet" ] || { echo "bench-sandbox: no .NET install found (set DOTNET_ROOT)" >&2; exit 1; }
case "$dotnet_root" in /usr/*) ;; *) binds+=(--ro-bind "$dotnet_root" "$dotnet_root") ;; esac

# /lib, /lib64, /bin and /sbin as this machine has them: links into /usr on
# a merged-/usr system (where /lib64 points differs by distribution), real
# folders on others.
layout=()
for p in /lib /lib64 /bin /sbin; do
  if [ -L "$p" ]; then
    layout+=(--symlink "$(readlink "$p")" "$p")
  elif [ -d "$p" ]; then
    layout+=(--ro-bind "$p" "$p")
  fi
done

check=0
if [ "${1:-}" = "--check" ]; then
  check=1
  shift
  [ $# -eq 0 ] || { echo "bench-sandbox: --check takes no further arguments" >&2; exit 2; }
else
  # The check writes nothing of the season: it needs neither folder.
  mkdir -p "$state_dir" "$sock_dir"
  chmod 700 "$sock_dir"
  binds+=(--bind "$state_dir" "$state_dir" --bind "$sock_dir" "$sock_dir")
fi

scope=()
if [ "${SYSTEMD_EXEC_PID:-}" = "$$" ]; then
  : # This script is a systemd unit's own process: the unit sets the caps (a scope would leave its cgroup).
elif command -v systemd-run >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  scope=(systemd-run --user --scope --quiet --collect
    -p "MemoryMax=${BENCH_MEMORY_MAX:-24G}" -p MemorySwapMax=0
    -p "CPUQuota=${BENCH_CPU_QUOTA:-800%}"
    -p "TasksMax=${BENCH_TASKS_MAX:-8192}" --)
fi

# Say what caps the sandbox starts under, read from its own cgroup and the
# ones above it (cgroup v2): a cap that was asked for and not applied, or a
# unit without one, shows here and not only in the journal.
# shellcheck disable=SC2016  # expanded by the inner shell, in the cgroup the sandbox gets
caps='
own=$(sed -n "s/^0:://p" /proc/self/cgroup 2>/dev/null)
limit() {
  local d="/sys/fs/cgroup$own" v
  while [ -n "$own" ] && [ "$d" != /sys/fs/cgroup ] && [ "$d" != / ]; do
    v=$(cat "$d/$1" 2>/dev/null || echo max)
    case "$v" in max | "max "*) d=$(dirname "$d") ;; *) echo "$v"; return ;; esac
  done
  echo none
}
memory=$(limit memory.max) cpu=$(limit cpu.max) tasks=$(limit pids.max)
echo "bench-sandbox: caps: memory.max=$memory cpu.max=$cpu pids.max=$tasks" >&2
if [ "$memory" = none ] || [ "$cpu" = none ]; then
  echo "bench-sandbox: NOT CAPPED: no memory or CPU limit applies to the sandbox (no systemd user session, or a unit without MemoryMax and CPUQuota)" >&2
fi
exec "$@"'

sandbox=("${scope[@]}" bash -c "$caps" bench-sandbox bwrap
  --unshare-all --die-with-parent --new-session --cap-drop ALL --clearenv
  --ro-bind /usr /usr
  "${layout[@]}"
  --ro-bind-try /etc/ld.so.cache /etc/ld.so.cache
  --proc /proc --dev /dev --tmpfs /tmp --tmpfs /home --tmpfs /run
  "${binds[@]}"
  --ro-bind "$root/.venv" "$root/.venv"
  --ro-bind "$root/python" "$root/python"
  --ro-bind "$host_bin" "$host_bin"
  --ro-bind "$root/lib/$ver" "$root/lib/$ver"
  --ro-bind "$config" "$config"
  --setenv HOME /tmp --setenv PATH /usr/bin --setenv LANG C.UTF-8
  --setenv DOTNET_ROOT "$dotnet_root" --setenv DOTNET_CLI_TELEMETRY_OPTOUT 1 --setenv DOTNET_NOLOGO 1
  --setenv PYTHONPATH "$root/python" --setenv PYTHONDONTWRITEBYTECODE 1 --setenv PYTHONUNBUFFERED 1
  --setenv STS2_GAME_VERSION "$ver"
  --chdir "$(dirname "$config")")

if [ "$check" = 1 ]; then
  "${sandbox[@]}" "$venv_py" - "$root" "$HOME" <<'PY'
import os, socket, sys

root, real_home = sys.argv[1], sys.argv[2]
reachable = []
for base in {real_home, os.path.expanduser("~")}:
    for name in (".ssh", ".config", ".gnupg", ".aws", ".claude", ".cloudflared", ".bash_history"):
        if os.path.exists(os.path.join(base, name)):
            reachable.append(os.path.join(base, name))
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3).close()
    reachable.append("the network (1.1.1.1:443 answered)")
except OSError:
    pass
try:
    socket.create_connection(("127.0.0.1", 22), timeout=3).close()
    reachable.append("this machine's own ports (127.0.0.1:22 answered)")
except OSError:
    pass
for folder in (os.path.join(root, "python"), os.path.join(root, ".venv"), "/usr/bin"):
    try:
        open(os.path.join(folder, "bench-sandbox-probe.tmp"), "w").close()
        reachable.append(f"a write into {folder}")
    except OSError:
        pass
# What is bound below /home: the checkout's folders and the interpreter.
for base in sorted(os.listdir("/home")) if os.path.isdir("/home") else []:
    print(f"bench-sandbox: /home/{base} holds", sorted(os.listdir(os.path.join("/home", base))))
print("bench-sandbox: network interfaces:", sorted(name for _, name in socket.if_nameindex()))
if reachable:
    print("bench-sandbox: REACHABLE:", *reachable, sep="\n  ")
    sys.exit(1)
print("bench-sandbox: no network, no home folder, the checkout is read-only")
PY
  exec "${sandbox[@]}" "$venv_py" -m spire_bench.selfcheck --config "$config" \
    --decisions "${BENCH_CHECK_DECISIONS:-30}"
fi

exec "${sandbox[@]}" "$venv_py" -m spire_bench.gateway --config "$config" \
  --uds "$sock_dir/gateway.sock" "$@"
