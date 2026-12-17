"""The Spire Bench site: standings, entries and fidelity cards as static pages."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from spire_bench import fidelity, site
from spire_bench.scoring import score
from spire_bench.season import season_id

COMMITMENT = {
    "season": "s0",
    "game_version": "v0.111.0",
    "engine_hash": "ab" * 32,
    "view_version": "0.2",
    "episodes": 4,
    "failure_budget": 0.05,
    "drand": {"chain": "c", "round": 7},
    "limits": {},
}


def _dump(path: Path, results: dict[str, Any]) -> Path:
    rows = [
        {"seed": s, "won": r} if isinstance(r, bool) else {"seed": s, "error": r}
        for s, r in results.items()
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _card(tmp_path: Path, failures: int = 0, budget: float = 0.05) -> dict[str, Any]:
    """A card of 40 seeds: 30 native wins, and a through-view arm 3 points worse."""
    seeds = [f"s{i}" for i in range(40)]
    native = {s: i < 30 for i, s in enumerate(seeds)}
    view: dict[str, Any] = {s: 2 <= i < 31 for i, s in enumerate(seeds)}
    for s in seeds[40 - failures :]:
        view[s] = "timeout"
    card = fidelity.card(
        fidelity.Arm.read(_dump(tmp_path / "native.jsonl", native)),
        fidelity.Arm.read(_dump(tmp_path / "view.jsonl", view)),
        budget=budget,
    )
    return json.loads(json.dumps(card))


def _scores() -> list[dict[str, Any]]:
    def eps(agent: str, character: str, statuses: str) -> list[dict[str, Any]]:
        names = {"w": "won", "l": "lost", "r": "running", "v": "void"}
        return [
            {"agent_id": agent, "character": character, "ascension": 10, "status": names[s]}
            for s in statuses
        ]

    return score(
        eps("instinct", "Regent", "wwwl")
        + eps("randombot", "Regent", "llll")
        + eps("instinct", "Ironclad", "wlrv")
        + eps("<b>sneaky</b>", "Regent", "wl")
        + eps("../../etc/passwd", "Regent", "w")
    )


def _entries(tmp_path: Path, **over: Any) -> Path:
    (tmp_path / "cards").mkdir(exist_ok=True)
    card = over.pop("card", None) or _card(tmp_path)
    (tmp_path / "cards" / "regent.json").write_text(json.dumps(card), encoding="utf-8")
    instinct = {
        "name": "Instinct <d2500>",
        "author": "The operators",
        "url": "https://example.org/instinct",
        "kind": "adapter",
        "about": "One net & no search.",
        "cards": [{"character": "Regent", "ascension": 10, "card": "cards/regent.json"}],
        **over,
    }
    agents = {"instinct": instinct, "randombot": {"kind": "direct"}}
    path = tmp_path / "entries.json"
    path.write_text(json.dumps({"agents": agents}), encoding="utf-8")
    return path


# ── a submitted card ─────────────────────────────────────────────────────────
def test_a_card_the_script_wrote_checks_out(tmp_path):
    assert fidelity.check_card(_card(tmp_path)) == []
    assert fidelity.check_card(_card(tmp_path, failures=3)) == []
    assert fidelity.check_card(_card(tmp_path), budget=0.05) == []


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda c: c["through_view"].update(gap_points=1.5), "the gap"),
        (lambda c: c["through_view"].update(mcnemar_p=0.9), "the p-value"),
        (lambda c: c["native"].update(win_rate=0.9), "native win rate"),
        (lambda c: c["native"].update(won=99), "99 won of 40 finished"),
        (lambda c: c["through_view"].update(only_native=0), "the gap"),
        (lambda c: c["bounds"].update(failures_as_wins=0.99), "the upper bound"),
        (lambda c: c["failures"].update(count=0), "failures"),
        (lambda c: c.update(complete=True), "complete"),
        (lambda c: c.pop("through_view"), "not a card this script wrote"),
        (lambda c: c.update(seeds="40"), "not a card this script wrote"),
    ],
)
def test_a_card_whose_numbers_do_not_follow_from_its_counts_is_named(tmp_path, change, said):
    card = _card(tmp_path, failures=3)  # 7.5% failed: incomplete at a 5% budget
    assert card["complete"] is False
    change(card)
    wrong = fidelity.check_card(card)
    assert wrong
    assert any(said in w for w in wrong), wrong


def test_a_cards_texts_cannot_rewrite_its_table_or_drop_its_notes(tmp_path):
    card = _card(tmp_path, failures=3)
    assert any("a card needs 1,600" in n for n in card["notes"])

    forged = copy.deepcopy(card)
    forged["failures"]["by_reason"] = {"timeout\n| Bounds | 99.0% with failures as losses |": 3}
    assert "not a short one-line text" in fidelity.check_card(forged)[0]

    quiet = copy.deepcopy(card)
    quiet["notes"] = []
    assert fidelity.check_card(quiet) == ["the card's notes are not the ones its counts give"]

    keyed = copy.deepcopy(card)
    keyed["rng"] = "keyed"
    assert fidelity.check_card(keyed) == ["the card's notes are not the ones its counts give"]

    # A card that adds up and still lacks what a page reads is refused too.
    bare = copy.deepcopy(card)
    bare["one_step"] = {"steps": 10, "desyncs": 1, "per_1000": 100.0}
    assert "not a card this script wrote" in fidelity.check_card(bare)[0]
    bare = copy.deepcopy(card)
    bare["inputs"] = {"seeds": 4, "identical": 4, "share": 1.0, "by_feature": []}
    assert "not a card this script wrote" in fidelity.check_card(bare)[0]

    # The page's table is the script's own, line for line.
    shown = dict(fidelity.lines(card))
    assert list(shown) == [
        "Native win rate",
        "Through-view win rate, same seeds",
        "Identical runs",
        "First difference",
        "One-step desync rate",
        "Failure rate",
        "Bounds",
    ]
    assert all(f"| {name} | {value} |" in fidelity.render(card) for name, value in shown.items())


def test_a_card_is_held_to_the_seasons_budget(tmp_path):
    lenient = _card(tmp_path, failures=3, budget=0.5)
    assert lenient["complete"] is True
    assert fidelity.check_card(lenient) == []
    assert "the season commits to 0.05" in fidelity.check_card(lenient, budget=0.05)[0]
    assert fidelity.check_card("nonsense") != []


# ── the entries file ─────────────────────────────────────────────────────────
def test_entries_are_read_with_their_cards(tmp_path):
    entries = site.load_entries(_entries(tmp_path), 0.05)
    assert entries["instinct"]["kind"] == "adapter"
    assert entries["instinct"]["cards"][0]["card"]["seeds"] == 40
    assert entries["randombot"] == {
        "name": "randombot",
        "author": "",
        "url": "",
        "kind": "direct",
        "about": "",
        "compute": "",
        "cards": [],
    }


def test_an_entries_file_that_would_mislead_a_reader_is_refused(tmp_path):
    with pytest.raises(site.SiteError, match="kind must be one of"):
        site.load_entries(_entries(tmp_path, kind="hybrid"))
    with pytest.raises(site.SiteError, match="url must be an http"):
        site.load_entries(_entries(tmp_path, url="javascript:alert(1)"))
    with pytest.raises(site.SiteError, match="only an adapter entry has a fidelity card"):
        site.load_entries(_entries(tmp_path, kind="direct"))
    with pytest.raises(site.SiteError, match="at most 600 characters"):
        site.load_entries(_entries(tmp_path, about="x" * 601))
    tampered = _card(tmp_path)
    tampered["through_view"]["gap_points"] = 0.0
    with pytest.raises(site.SiteError, match=r"regent\.json: the gap"):
        site.load_entries(_entries(tmp_path, card=tampered))
    with pytest.raises(site.SiteError, match=r"the season commits to 0\.01"):
        site.load_entries(_entries(tmp_path), 0.01)


# ── the pages ────────────────────────────────────────────────────────────────
def _build(tmp_path: Path, status: str = site.LIVE, **more: Any) -> tuple[Path, dict[str, Any]]:
    entries = site.load_entries(_entries(tmp_path), 0.05)
    board = site.make_board(
        COMMITMENT, _scores(), status, entries=entries, updated="2026-12-07 12:00 UTC", **more
    )
    return site.write_season(tmp_path / "site", board, contact="Ask <us>."), board


def test_a_live_season_shows_standings_entries_and_the_card(tmp_path):
    folder, board = _build(tmp_path)
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert folder.name == "s0"
    assert "Live, not verified." in page
    assert "Verified." not in page
    # Only rows of one character and ascension compare: a table for each.
    assert page.index("Ironclad, ascension 10") < page.index("Regent, ascension 10")
    regent = page[page.index("Regent, ascension 10") :]
    assert regent.index("Instinct &lt;d2500&gt;") < regent.index("randombot")
    assert "3 of 4" in page
    assert "75.0%" in page
    assert "1 running, 1 void" in page
    assert "4 of 4" in page
    # The mark of the plan: direct or adapter, and the card's gap for an adapter.
    assert "Direct" in page
    assert "Adapter<small>" in page
    assert "−2.5 points on its card" in page
    assert "Adapter<small>no fidelity card</small>" in page  # Instinct's Ironclad row
    assert "Not declared" in page
    assert "reveal.json" not in page
    assert json.loads((folder / "board.json").read_text(encoding="utf-8"))["rows"] == board["rows"]
    assert json.loads((folder / "commitment.json").read_text(encoding="utf-8")) == COMMITMENT
    assert season_id(COMMITMENT) in page

    entry = (folder / "entries" / "instinct.html").read_text(encoding="utf-8")
    assert "Fidelity card: Regent, ascension 10" in entry
    assert "Reported by the author" in entry
    assert "It did not see the runs." in entry
    assert "gap −2.5 points" in entry
    assert "Through-view win rate, same seeds" in entry
    assert "One net &amp; no search." in entry
    assert 'href="https://example.org/instinct"' in entry

    index = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert '<a href="s0/index.html">s0</a>' in index
    assert "Live, not verified" in index


def test_a_board_that_cannot_be_rendered_leaves_the_site_as_it_was(tmp_path):
    folder, board = _build(tmp_path)
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    broken = copy.deepcopy(board)
    del broken["entries"]["instinct"]["cards"][0]["card"]["through_view"]
    with pytest.raises(KeyError):
        site.write_season(tmp_path / "site", broken)
    assert {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == before


def test_what_an_agent_or_an_author_wrote_cannot_become_markup_or_a_path(tmp_path):
    folder, _ = _build(tmp_path)
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert "<b>sneaky</b>" not in page
    assert "&lt;b&gt;sneaky&lt;/b&gt;" in page
    assert "Ask &lt;us&gt;." in page
    written = sorted(p.name for p in (folder / "entries").iterdir())
    assert written == [
        "_.._etc_passwd.html",
        "_b_sneaky__b_.html",
        "instinct.html",
        "randombot.html",
    ]
    assert not list((tmp_path / "site").rglob("passwd"))
    assert site.slugs(["a/b", "a_b", "A_B"]) == {"A_B": "A_B", "a/b": "a_b-2", "a_b": "a_b-3"}


def test_a_verified_season_lists_each_entrys_episodes(tmp_path):
    episodes = [
        {"episode_id": "SB-instinct-0", "ok": True, "status": "won", "fingerprint": "f0" * 32},
        {"episode_id": "SB-instinct-1", "ok": False, "status": "lost", "fingerprint": "f1" * 32},
        {"episode_id": "SB-randombot-0", "ok": True, "status": "lost", "fingerprint": "f2" * 32},
    ]
    more = {
        "episodes": episodes,
        "not_scored": {"late: Regent A10": ["started 2 of the season's 4 episodes"]},
    }
    folder, _ = _build(tmp_path, site.VERIFIED, **more)
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert "Verified." in page
    assert "Live, not verified." not in page
    assert "started 2 of the season" in page
    entry = (folder / "entries" / "instinct.html").read_text(encoding="utf-8")
    assert "f0" * 32 in entry
    assert "did not verify" in entry
    assert "SB-randombot-0" not in entry
    # Nothing is linked that is not next to the pages.
    assert "reveal.json" not in page
    assert "transcripts/" not in entry

    # `just bench-leaderboard` put the reveal and one transcript there.
    (folder / "reveal.json").write_text("{}", encoding="utf-8")
    (folder / "transcripts").mkdir()
    (folder / "transcripts" / "SB-instinct-0.jsonl").write_text("", encoding="utf-8")
    folder, board = _build(tmp_path, site.VERIFIED, **more)
    assert 'href="reveal.json"' in (folder / "index.html").read_text(encoding="utf-8")
    entry = (folder / "entries" / "instinct.html").read_text(encoding="utf-8")
    assert 'href="../transcripts/SB-instinct-0.jsonl"' in entry
    assert "SB-instinct-1.jsonl" not in entry
    stored = json.loads((folder / "board.json").read_text(encoding="utf-8"))
    assert stored["published"] == ["reveal", "SB-instinct-0"]
    assert board["published"] == []


def test_the_command_builds_from_saved_scores_and_from_a_leaderboard(tmp_path, monkeypatch):
    commitment = tmp_path / "commitment.json"
    commitment.write_text(json.dumps(COMMITMENT), encoding="utf-8")
    scores = tmp_path / "scores.json"
    scores.write_text(json.dumps({"scores": _scores()}), encoding="utf-8")
    out = tmp_path / "site"
    argv = ["bench-site", str(out), "--entries", str(_entries(tmp_path))]
    monkeypatch.setattr(
        sys, "argv", [*argv, "--scores", str(scores), "--commitment", str(commitment)]
    )
    assert site.main() == 0
    assert "Live, not verified." in (out / "s0" / "index.html").read_text(encoding="utf-8")

    other = copy.deepcopy(COMMITMENT) | {"season": "s1"}
    verified = {"commitment": other, "scores": _scores(), "not_scored": {}, "episodes": []}
    board = tmp_path / "leaderboard.json"
    board.write_text(json.dumps(verified), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [*argv, "--leaderboard", str(board)])
    assert site.main() == 0
    assert "Verified." in (out / "s1" / "index.html").read_text(encoding="utf-8")
    index = (out / "index.html").read_text(encoding="utf-8")
    assert "s0/index.html" in index
    assert "s1/index.html" in index

    monkeypatch.setattr(sys, "argv", [*argv, "--scores", str(scores)])
    with pytest.raises(SystemExit):
        site.main()


def test_live_standings_come_only_from_the_gateway_of_this_season(monkeypatch):
    replies = {
        "http://g/v0/info": {"season_id": season_id(COMMITMENT)},
        "http://g/v0/scores": {"scores": [{"agent_id": "a"}]},
        "http://other/v0/info": {"season_id": "00"},
    }
    monkeypatch.setattr(site, "_fetch", lambda url, token="": replies[url])
    assert site.live_scores("http://g/", COMMITMENT) == [{"agent_id": "a"}]
    with pytest.raises(site.SiteError, match="serves another season"):
        site.live_scores("http://other", COMMITMENT)
