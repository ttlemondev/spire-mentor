#!/usr/bin/env bash
# test-gate-gpu.sh: scripts/gate-gpu.sh against a fake nvidia-smi (under a
# second). `scripts/gate.sh` runs it when the change touches scripts/.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmp=$(mktemp -d "${TMPDIR:-/tmp}/test-gate-gpu.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
fails=0

# case_ NAME ROWS WANT [VAR=VALUE ...]: run gate_pick_gpu in a fresh shell
# whose nvidia-smi prints ROWS ("uuid, free MiB, total MiB" a card; "fail": it
# exits 9; "none": there is no nvidia-smi), and compare
# "<CUDA_VISIBLE_DEVICES or 'unset'>|<was the skip line set>".
case_() {
  local name=$1 rows=$2 want=$3 got
  shift 3
  rm -rf "$tmp/bin"
  mkdir -p "$tmp/bin"
  if [ "$rows" = fail ]; then
    printf '#!/bin/sh\nexit 9\n' >"$tmp/bin/nvidia-smi"
  elif [ "$rows" != none ]; then
    printf '#!/bin/sh\ncat <<EOF\n%s\nEOF\n' "$rows" >"$tmp/bin/nvidia-smi"
  fi
  [ ! -e "$tmp/bin/nvidia-smi" ] || chmod +x "$tmp/bin/nvidia-smi"
  got=$(
    unset CUDA_VISIBLE_DEVICES GATE_GPU_MIN_FREE_MB
    for kv in "$@"; do export "${kv?}"; done
    # "none" must not find the box's real nvidia-smi: the fake dir alone.
    if [ "$rows" = none ]; then PATH="$tmp/bin"; else PATH="$tmp/bin:$PATH"; fi
    # shellcheck source=scripts/gate-gpu.sh
    . "$here/gate-gpu.sh"
    gate_pick_gpu >/dev/null
    echo "${CUDA_VISIBLE_DEVICES-unset}|$([ -n "$GATE_GPU_SKIPPED" ] && echo skipped || echo -)"
  )
  if [ "$got" = "$want" ]; then
    echo "ok   $name"
  else
    echo "FAIL $name: got '$got', want '$want'"
    fails=$((fails + 1))
  fi
}

case_ "an idle card is the one the tests see" "GPU-aaa, 12000, 12282" "GPU-aaa|-"
case_ "a taken card is hidden and the gate says so" "GPU-aaa, 300, 16376" "|skipped"
case_ "a card in use is hidden, though the tests would fit" "GPU-aaa, 9000, 16376" "|skipped"
case_ "exactly nine tenths free is idle" "GPU-aaa, 9000, 10000" "GPU-aaa|-"
case_ "a little under nine tenths is not" "GPU-aaa, 8999, 10000" "|skipped"
case_ "the freest idle card wins, not device 0" \
  "GPU-aaa, 120, 16376
GPU-bbb, 15000, 16376
GPU-ccc, 16000, 16376
GPU-ddd, 40, 16376" "GPU-ccc|-"
case_ "every card in use hides them all" \
  "GPU-aaa, 120, 16376
GPU-bbb, 9000, 16376" "|skipped"
case_ "an idle small card beats a big one in use" \
  "GPU-aaa, 12000, 24564
GPU-bbb, 5900, 6144" "GPU-bbb|-"
case_ "the setting admits a card in use with that much free" \
  "GPU-aaa, 9000, 16376" "GPU-aaa|-" GATE_GPU_MIN_FREE_MB=8192
case_ "the setting still hides a fuller card" "GPU-aaa, 8191, 16376" "|skipped" GATE_GPU_MIN_FREE_MB=8192
case_ "the setting does not turn an idle small card away" "GPU-aaa, 5900, 6144" "GPU-aaa|-" GATE_GPU_MIN_FREE_MB=8192
case_ "a setting that is no number is ignored" "GPU-aaa, 9000, 16376" "|skipped" GATE_GPU_MIN_FREE_MB=lots
case_ "0 switches the check off" "GPU-aaa, 10, 16376" "unset|-" GATE_GPU_MIN_FREE_MB=0
case_ "a set CUDA_VISIBLE_DEVICES is kept" "GPU-aaa, 10, 16376" "1|-" CUDA_VISIBLE_DEVICES=1
case_ "an empty CUDA_VISIBLE_DEVICES is kept, with no skip line" "GPU-aaa, 16000, 16376" "|-" CUDA_VISIBLE_DEVICES=
case_ "no nvidia-smi: nothing changes" none "unset|-"
case_ "a failing nvidia-smi: nothing changes" fail "unset|-"
case_ "rows that are not cards: nothing changes" "No devices were found" "unset|-"
case_ "a card with no reading is passed over" \
  "GPU-aaa, [N/A], [N/A]
GPU-bbb, 16000, 16376" "GPU-bbb|-"

if [ "$fails" -gt 0 ]; then
  echo "test-gate-gpu: $fails case(s) failed"
  exit 1
fi
echo "test-gate-gpu: all cases passed"
