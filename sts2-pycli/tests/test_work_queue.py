"""The claim-file work queue the benchmark runners share (``work_queue``)."""

from __future__ import annotations

import multiprocessing as mp
from pathlib import Path

import work_queue


def _drain(claims: str, out: str, n: int) -> None:
    for key in work_queue.jobs(Path(claims), range(n), lambda _k: False):
        with open(Path(out) / f"{key}", "a", encoding="utf-8") as fh:
            fh.write("x")


def test_every_job_is_taken_exactly_once_across_processes(tmp_path):
    claims, out = tmp_path / "claims", tmp_path / "out"
    out.mkdir()
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_drain, args=(str(claims), str(out), 200)) for _ in range(6)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert sorted(int(p.name) for p in out.iterdir()) == list(range(200))
    assert all(p.read_text(encoding="utf-8") == "x" for p in out.iterdir())


def test_finished_jobs_are_skipped_and_stale_claims_released(tmp_path):
    claims = tmp_path / "claims"
    finished = {0, 2}
    assert list(work_queue.jobs(claims, range(4), lambda k: k in finished)) == [1, 3]
    # The worker that took 3 died: its claim stays, the job is unfinished.
    finished.add(1)
    assert work_queue.unfinished(claims, lambda k: int(k) in finished) == ["3"]
    assert work_queue.release(claims, lambda k: int(k) in finished) == 1
    assert list(work_queue.jobs(claims, range(4), lambda k: k in finished)) == [3]
