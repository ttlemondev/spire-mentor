"""The divergence log stops growing at its cap (combat_mirror.LOG_MAX_ENV)."""

from __future__ import annotations

from combat_mirror import LOG_MAX_ENV, _append_jsonl


def test_records_past_the_cap_are_dropped(tmp_path, monkeypatch):
    log = tmp_path / "div.jsonl"
    monkeypatch.setenv(LOG_MAX_ENV, str(1 / 1024))  # 1 KB
    for i in range(100):
        _append_jsonl(log, {"i": i, "pad": "x" * 100})
    lines = log.read_text(encoding="utf-8").splitlines()
    assert 5 <= len(lines) < 100
    assert sum('"capped": true' in line for line in lines) == 1
    assert log.stat().st_size < 1024 + 200


def test_zero_means_no_cap(tmp_path, monkeypatch):
    log = tmp_path / "div.jsonl"
    monkeypatch.setenv(LOG_MAX_ENV, "0")
    for i in range(50):
        _append_jsonl(log, {"i": i, "pad": "x" * 100})
    assert len(log.read_text(encoding="utf-8").splitlines()) == 50
