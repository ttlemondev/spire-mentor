#!/usr/bin/env bash
# gate-select.sh's rules, case by case. `just gate` runs this first.
# Usage: scripts/test-gate-select.sh   (exit 0 = all hold)
set -u
here=$(cd "$(dirname "$0")" && pwd)
fail=0

# check "<want rust> <want py> <want filter>" path...
check() {
  local want=$1 rust=? py=? nextest_filter=?
  shift
  eval "$(printf '%s\n' "$@" | "$here/gate-select.sh")"
  local got="$rust $py $nextest_filter"
  if [ "$got" != "$want" ]; then
    echo "gate-select: $* -> '$got', want '$want'"
    fail=1
  fi
}

# Documents: no lane.
check "0 0 " README.md docs/plans/x.md release/README.md spire-bench/PROTOCOL.md
# pytest reads the mod and docs/experiments.
check "0 1 " spire-mentor-mod/Foo.cs
check "0 1 " docs/experiments/2026-11-03-ironclad-e2e-v111/ops.md
# pytest compares the view schema with the host's allow-list.
check "0 1 " spire-bench/view-schema/v0.111.0.json
check "0 1 " spire-bench/hidden-state.json
check "0 1 " spire-bench/hidden-state.md
# Python that only pytest reads.
check "0 1 " sts2-pycli/python/ppo/env.py sts2-pycli/tests/test_x.py
check "0 1 " sts2-pycli/web/src/App.tsx sts2-pycli/src/Sts2Headless/RunSimulator.cs
# Python-tree files that Rust tests read: everything.
check "1 1 " sts2-pycli/data/ppo/champions.toml
check "1 1 " sts2-pycli/tests/fixtures/coach/grade_turn_cases.json
check "1 1 " sts2-pycli/tests/workbench/golden/a.json
check "1 1 " sts2-pycli/python/workbench/server.py
check "1 1 " sts2-pycli/web/src/api.ts
check "1 1 " sts2-pycli/pyproject.toml
check "1 1 " sts2-pycli/justfile
# A crate: its dependents' tests, and pytest (the wheel changed).
check "1 1 rdeps(sts2-wire)" sts2-rs/crates/sts2-wire/src/lib.rs
check "1 1 rdeps(sts2-e2e) | rdeps(sts2-wire)" \
  sts2-rs/crates/sts2-wire/src/lib.rs sts2-rs/crates/sts2-e2e/tests/a.rs README.md
# Rust outside a crate, or a crate that is gone: every Rust test.
check "1 1 " sts2-rs/Cargo.lock
check "1 1 " sts2-rs/crates/sts2-wire/src/lib.rs sts2-rs/.config/nextest.toml
check "1 1 " sts2-rs/crates/no-such-crate/src/lib.rs
# Anything unrecognised: everything, even next to a narrow change.
check "1 1 " scripts/gate.sh
check "1 1 " justfile
check "1 1 " sts2-wiki/data/a.json
check "1 1 " some-new-dir/file.txt
check "1 1 " Dockerfile
check "1 1 " sts2-rs/crates/sts2-wire/src/lib.rs scripts/land.sh
# No change at all selects nothing; gate.sh treats that as "run everything".
check "0 0 " ""

[ "$fail" -eq 0 ] && echo "gate-select: all cases hold"
exit "$fail"
