#!/usr/bin/env bash
# gate-select.sh — which lanes of `just gate` a change needs.
#
# Reads the changed paths (repo-relative, one per line) on stdin and prints
# three shell assignments:
#
#   rust=0|1            run the Rust lane (fmt, clippy, nextest, doctests,
#                       fuzz and wasm checks) and the perf lane
#   py=0|1              run the Python lane (static checks, pytest)
#   nextest_filter=...  a nextest filterset limiting the Rust tests to the
#                       crates that depend on a changed crate; empty = all
#
# The rules only ever SKIP a lane for a path listed here as safe to skip it
# for. Any other path selects everything, so a new directory or a file nobody
# thought of costs a full gate, never a blind pass. `gate-full` on each new
# main (the idle timer) still runs everything and catches a rule that is
# wrong.
#
# Why each rule holds (checked 2026-11-28):
# - A Rust change always runs pytest: the tests run on the `sts2_rs` wheel.
# - Rust tests read these parts of sts2-pycli, so they select everything:
#   data/ (nets, champions.toml, e2e fixtures), tests/fixtures/,
#   tests/workbench/ (goldens), python/workbench/, web/src/api.ts,
#   localization_*/. The rest of python/, tests/, web/, scripts/, src/ (the
#   C# oracle) is read by pytest only.
# - pytest reads spire-mentor-mod/ (the mod's Python tools and twins),
#   docs/experiments/ (the e2e ops rules), spire-bench/view-schema/ (the
#   view contract, compared with the host's allow-list) and
#   spire-bench/hidden-state.* (the hidden-state manifest, compared with the
#   schema); no Rust test does.
# - Nothing reads the other docs, release/ or the rest of spire-bench/: check-public,
#   which every gate runs, covers what they export.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

rust=0 py=0 all_rust=0
declare -A crates=()

everything() { rust=1 py=1 all_rust=1; }

while IFS= read -r p; do
  [ -n "$p" ] || continue
  case $p in
    sts2-rs/crates/*/*)
      rust=1 py=1
      dir=${p#sts2-rs/crates/}
      dir=${dir%%/*}
      # The package name, for rdeps(). A crate the change deleted has no
      # manifest left: run every Rust test.
      name=$(sed -n 's/^name *= *"\(.*\)"/\1/p' "$root/sts2-rs/crates/$dir/Cargo.toml" 2>/dev/null | head -n 1 || true)
      if [ -n "$name" ]; then crates[$name]=1; else all_rust=1; fi
      ;;
    sts2-pycli/python/workbench/* | sts2-pycli/tests/fixtures/* | sts2-pycli/tests/workbench/* | sts2-pycli/web/src/api.ts)
      everything ;;
    sts2-pycli/python/* | sts2-pycli/tests/* | sts2-pycli/web/* | sts2-pycli/scripts/* | sts2-pycli/src/* | sts2-pycli/docs/*)
      py=1 ;;
    spire-mentor-mod/* | docs/experiments/* | spire-bench/view-schema/* | spire-bench/hidden-state.*)
      py=1 ;;
    docs/* | release/* | spire-bench/*)
      ;;
    */*)
      everything ;;
    *.md)
      ;; # a root-level document
    *)
      everything ;;
  esac
done

filter=
if [ "$rust" = 1 ] && [ "$all_rust" = 0 ]; then
  for c in $(printf '%s\n' "${!crates[@]}" | sort); do
    filter+="${filter:+ | }rdeps($c)"
  done
fi

echo "rust=$rust"
echo "py=$py"
printf 'nextest_filter=%q\n' "$filter"
