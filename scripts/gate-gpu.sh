# gate-gpu.sh: which GPU the gate's tests may use. Sourced by scripts/gate.sh
# and scripts/gate-full.sh; `gate_pick_gpu` runs before a test stage starts.
#
# Fourteen tests of the gate's pytest suite run on CUDA when torch finds a
# card, and each xdist worker that runs one opens a CUDA context it keeps to
# its end: the nine test files that use CUDA took 6.2 GiB at their peak on 16
# workers (about 390 MiB a worker; RTX 4080 Laptop, 2026-12-08). With the
# card hidden those fourteen skip and the rest pass. On a box whose cards are
# taken by other jobs the tests don't skip: they fail, a different handful
# each run. That is how the land-runner's box turned every gate red from
# 2026-12-07 (GH #2183): seven or eight CUDA tests failed there and nothing
# else did. And a card another job is using is not the gate's to fill, even
# where the tests would fit beside it.
#
# So, when CUDA_VISIBLE_DEVICES is unset and nvidia-smi answers:
#   - an idle card (nine tenths of its memory free) is the one the tests
#     see, by UUID: torch otherwise takes device 0, which may be the busy
#     one, and CUDA does not number the cards the way nvidia-smi does. Of
#     several, the one with the most free memory wins;
#   - with no idle card the tests see none, the CUDA tests skip, and the gate
#     says so in capitals at the start and again at the end.
# GATE_GPU_MIN_FREE_MB, set on a box, also admits a card with that much memory
# free (a desktop whose screen takes a tenth of the card; a box where the
# gate may share): 8192 is the measured peak and a third more. 0 switches the
# check off. A CUDA_VISIBLE_DEVICES that is already set (an empty one too) is
# left as it is, and so is a box with no nvidia-smi or one whose nvidia-smi
# fails.
#
# The price: on a box with busy cards a green gate has not run the CUDA
# tests. `GATE_GPU_SKIPPED` holds the line the gate printed, for its summary.

GATE_GPU_SKIPPED=

gate_pick_gpu() {
  local need="${GATE_GPU_MIN_FREE_MB-}" rows uuid free total
  local best_uuid= best_free=-1 most_free=-1 most_total=0
  [ "$need" != 0 ] || return 0
  [[ "$need" =~ ^[0-9]*$ ]] || { echo "gate: GATE_GPU_MIN_FREE_MB='$need' is not a number of MiB: ignored"; need=; }
  [ -z "${CUDA_VISIBLE_DEVICES+set}" ] || return 0
  command -v nvidia-smi >/dev/null 2>&1 || return 0
  rows=$(nvidia-smi --query-gpu=uuid,memory.free,memory.total \
    --format=csv,noheader,nounits 2>/dev/null) || return 0
  while IFS=', ' read -r uuid free total; do
    [[ "$uuid" == GPU-* && "$free" =~ ^[0-9]+$ && "$total" =~ ^[0-9]+$ ]] || continue
    if [ "$free" -gt "$most_free" ]; then
      most_free=$free most_total=$total
    fi
    [ $((free * 10)) -ge $((total * 9)) ] || { [ -n "$need" ] && [ "$free" -ge "$need" ]; } || continue
    if [ "$free" -gt "$best_free" ]; then
      best_free=$free best_uuid=$uuid
    fi
  done <<<"$rows"
  [ "$most_free" -ge 0 ] || return 0
  if [ -n "$best_uuid" ]; then
    export CUDA_VISIBLE_DEVICES="$best_uuid"
    echo "gate: the CUDA tests run on $best_uuid ($best_free MiB free)"
  else
    export CUDA_VISIBLE_DEVICES=
    GATE_GPU_SKIPPED="gate: NO GPU IS IDLE (the freest has $most_free of $most_total MiB free): THE CUDA TESTS ARE SKIPPED. For a change to torch code, gate on a box with an idle card (GH #2183)."
    echo "$GATE_GPU_SKIPPED"
  fi
}
