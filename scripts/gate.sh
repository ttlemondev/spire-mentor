#!/usr/bin/env bash
# gate.sh — the per-PR gate (`just gate`).
#
#   scripts/gate.sh             the lanes this checkout's change needs
#   scripts/gate.sh --all       every lane, whatever changed
#   scripts/gate.sh --static    the static checks only (fmt, clippy, ruff, ty,
#                               champions, check-public): seconds to
#                               a minute warm, what `just land` runs before
#                               it queues a PR
#   scripts/gate.sh --base REF  compare against REF (default $GATE_BASE,
#                               else origin/main)
#   scripts/gate.sh --plan      print which test lanes the change needs
#                               ("rust=0 py=0": none) and run nothing
#
# Lanes, side by side, each with its own log in $GATE_LOG_DIR (default: a
# fresh temp dir, printed at the start):
#   rust          fmt, clippy, nextest, doctests, fuzz and wasm checks
#   python        static checks (which build the `sts2_rs` wheel), pytest
#   perf          scripts/perf-gate.sh: W1 instructions per action against
#                 sts2-rs/perf/w1-instructions.json (own target dir)
#   check-public  the public-export manifest
#
# Which lanes run follows from the paths changed against the merge base with
# origin/main, plus uncommitted and untracked files (scripts/gate-select.sh
# holds the rules and why they are safe). A Python-only change skips the Rust
# and perf lanes; a document skips both test lanes; a crate change runs the
# Rust tests of the crates that depend on it. Anything the rules don't name
# runs everything, and so does a checkout with no change at all (main).
#
# The first lane to fail stops the others: of 33 red gates in Nov 20-28,
# 15 were a formatter, lint, type or clippy error that the gate reported only
# after every lane had finished, 5-12 minutes later.
#
# The gate runs at low CPU and IO priority (GATE_NICE, default 10; 0 = off)
# so a training or benchmark on the same box keeps its cores.
#
# When the Rust and the Python test lanes both run, they share the cores:
# nextest gets 3/8 of them and pytest's `-n auto` half (12 and 16 of 32).
# Each on every core, the tests that start game hosts starved: three of them
# ran past pytest's 600 s `timeout` (64 s alone), twice in a row, and the
# longest Rust test ran over 480 s of nextest's 600 (GH #2194). With the
# shares both lanes also finished sooner. NEXTEST_TEST_THREADS and
# PYTEST_XDIST_AUTO_NUM_WORKERS override them; one lane alone keeps every core.
#
# The tests see a GPU only when one is idle (scripts/gate-gpu.sh; nine
# tenths of its memory free, or GATE_GPU_MIN_FREE_MB where a box sets it): on
# a box whose cards run other jobs the CUDA tests failed instead of skipping
# (GH #2183). When none is idle they skip, and the gate says so at the start
# and at the end.
set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

nice_level="${GATE_NICE:-10}"
if [ -z "${GATE_NICED:-}" ] && [ "$nice_level" != 0 ] && command -v nice >/dev/null; then
  export GATE_NICED=1
  if command -v ionice >/dev/null; then
    exec nice -n "$nice_level" ionice -c 3 "$0" "$@"
  fi
  exec nice -n "$nice_level" "$0" "$@"
fi

all=0 static=0 plan_only=0 base="${GATE_BASE:-origin/main}"
while [ "$#" -gt 0 ]; do
  case $1 in
    --all) all=1 ;;
    --static) static=1 ;;
    --plan) plan_only=1 ;;
    --base) base=${2:?--base needs a ref}; shift ;;
    *) echo "usage: gate.sh [--all] [--static] [--plan] [--base REF]" >&2; exit 2 ;;
  esac
  shift
done

scripts/test-gate-select.sh >/dev/null || { scripts/test-gate-select.sh; exit 1; }

rust=1 py=1 nextest_filter=
if [ "$all" = 0 ]; then
  if mb=$(git merge-base "$base" HEAD 2>/dev/null); then
    changed=$({ git diff --name-only "$mb"; git ls-files --others --exclude-standard; } | sort -u)
    if [ -n "$changed" ]; then
      eval "$(scripts/gate-select.sh <<<"$changed")"
      echo "gate: $(wc -l <<<"$changed") path(s) changed against $base"
    else
      echo "gate: no change against $base: running every lane"
    fi
  else
    echo "gate: no merge base with $base: running every lane"
  fi
fi

if [ "$plan_only" = 1 ]; then
  echo "rust=$rust py=$py"
  exit 0
fi

# The land-runner's own test (a throwaway origin, a fake gh; ~5 s), when the
# change could have touched it. The runner takes its lock with flock(1), so it
# and its test run only where flock exists (Linux, the runner's box). Git Bash on
# Windows has none: there the test is skipped, and the runner's own gate of the
# batch still runs it.
if [ "$all" = 1 ] || grep -q '^scripts/' <<<"${changed:-scripts/}"; then
  scripts/test-gate-gpu.sh >/dev/null || { scripts/test-gate-gpu.sh; exit 1; }
  if command -v flock >/dev/null 2>&1; then
    scripts/test-land-runner.sh || exit 1
  else
    echo "gate: skipping scripts/test-land-runner.sh: no flock here (the runner's gate runs it)"
  fi
fi

# A GPU for the tests only when one is idle (see the header).
# shellcheck source=scripts/gate-gpu.sh
. scripts/gate-gpu.sh
[ "$static" = 1 ] || gate_pick_gpu

# Both test lanes at once: share the cores (see the header).
if [ "$static" = 0 ] && [ "$rust" = 1 ] && [ "$py" = 1 ]; then
  cores=$(nproc 2>/dev/null || echo "${NUMBER_OF_PROCESSORS:-0}")
  if [ "$cores" -ge 4 ] 2>/dev/null; then
    export NEXTEST_TEST_THREADS="${NEXTEST_TEST_THREADS:-$((cores * 3 / 8))}"
    export PYTEST_XDIST_AUTO_NUM_WORKERS="${PYTEST_XDIST_AUTO_NUM_WORKERS:-$((cores / 2))}"
    echo "gate: both test lanes on $cores cores: nextest on $NEXTEST_TEST_THREADS threads, pytest on $PYTEST_XDIST_AUTO_NUM_WORKERS workers"
  fi
fi

logs="${GATE_LOG_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/gate.XXXXXX")}"
mkdir -p "$logs"
echo "gate: logs in $logs"

rust_lane() {
  set -e
  scripts/cargo-fmt-check.sh
  cd sts2-rs
  cargo clippy --workspace --all-targets -- -D warnings
  [ "$static" = 0 ] || return 0
  if [ -n "$nextest_filter" ]; then
    cargo nextest run --workspace -E "$nextest_filter"
  else
    cargo nextest run --workspace
  fi
  cargo test --workspace --doc
  cargo check --manifest-path fuzz/Cargo.toml
  cd ../sts2-pycli
  just wasm-check
}

python_lane() {
  set -e
  cd sts2-pycli
  just format-check lint typecheck check-champions
  [ "$static" = 0 ] || return 0
  just test-gate
}

# Job control gives each lane its own process group, so a failed gate can
# stop the other lanes' whole trees (cargo, rustc, the pytest workers).
set -m
declare -A lane_of=()
start_lane() {
  local name=$1
  shift
  ("$@") >"$logs/$name.log" 2>&1 &
  lane_of[$!]=$name
}
stop_lanes() {
  local pid
  for pid in "${!lane_of[@]}"; do kill -TERM -- "-$pid" 2>/dev/null; done
}
trap 'stop_lanes; exit 130' INT TERM

start=$SECONDS
plan=check-public
start_lane check-public just check-public
if [ "$rust" = 1 ]; then
  start_lane rust rust_lane
  plan+=" rust${nextest_filter:+[$nextest_filter]}"
  if [ "$static" = 0 ]; then
    start_lane perf scripts/perf-gate.sh
    plan+=" perf"
  fi
fi
if [ "$py" = 1 ]; then
  start_lane python python_lane
  plan+=" python"
fi
[ "$static" = 0 ] || plan+=" (static checks only)"
echo "gate: lanes: $plan"

fail=0
while [ "${#lane_of[@]}" -gt 0 ]; do
  wait -n -p done_pid "${!lane_of[@]}"
  status=$?
  name=${lane_of[$done_pid]}
  unset "lane_of[$done_pid]"
  if [ "$status" -eq 0 ]; then
    echo "gate: $name lane passed ($((SECONDS - start)) s)"
    [ "$name" != perf ] || tail -n 1 "$logs/perf.log"
    continue
  fi
  fail=1
  echo "gate: $name lane FAILED ($((SECONDS - start)) s); last 60 lines of $logs/$name.log:"
  tail -n 60 "$logs/$name.log"
  if [ "${#lane_of[@]}" -gt 0 ]; then
    echo "gate: stopping the other lanes: ${lane_of[*]}"
    stop_lanes
    wait
  fi
  break
done
[ "$fail" -eq 0 ] || exit 1

# The e2e parity tests pass by skipping on a host without their fixtures
# (#1945 broke main that way); say so where it can't be missed.
scripts/e2e-fixtures.sh gate-warn "$base"
[ -z "$GATE_GPU_SKIPPED" ] || echo "$GATE_GPU_SKIPPED"

if [ "$static" = 1 ]; then
  echo "gate: static checks passed in $((SECONDS - start)) s"
else
  # A pass against another base says nothing about this tree on main.
  [ "$base" != origin/main ] || scripts/land.sh record gate
  echo "gate: passed in $((SECONDS - start)) s"
fi
