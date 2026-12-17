"""The Spire Bench site: a season's standings, its entries and their fidelity
cards, as static pages.

    just bench-site site/ --commitment season/commitment.json \\
        --gateway http://127.0.0.1:8640 --entries entries.json     # from sts2-pycli/

It writes ``site/<season>/index.html`` (the standings), a page per entry
under ``site/<season>/entries/``, ``site/<season>/board.json`` (the data the
pages show) and ``site/index.html`` (every season under ``site/``). The pages
are plain files with no script and no outside request: copy the folder to
any host, or run the command on a timer for standings that follow the season.

**Where the standings come from.** One of:

- ``--gateway URL``: the gateway's ``GET /v0/info`` and ``GET /v0/scores``,
  both open to anyone. The page says the standings are live and unverified.
- ``--scores FILE``: a saved ``/v0/scores`` reply, for a box that cannot
  reach the gateway.
- ``--leaderboard FILE``: ``leaderboard.json`` of ``just bench-leaderboard``,
  after the reveal. The page says the rows are verified, lists each entry's
  episodes with their fingerprints, and links the reveal and the transcripts
  when they are in the season's folder (build the leaderboard into
  ``site/<season>/`` first).

During a season the site shows nothing the gateway does not already tell
anyone: scores, never transcripts.

**Entries.** ``--entries FILE`` is kept by the operator::

    {"agents": {"<agent id>": {
        "name": "Instinct", "author": "...", "url": "https://...",
        "kind": "adapter",                      (or "direct")
        "about": "...", "compute": "...",       (both as the author declares)
        "cards": [{"character": "Regent", "ascension": 10,
                   "card": "cards/instinct-regent.json"}]}}}

``kind`` is the mark the plan asks for: a ``direct`` entry decides from the
view, an ``adapter`` entry rebuilds the game in its own engine and decides
there. A card is what ``just bench-fidelity-card --json`` wrote, sent in by
the author; the build refuses one whose numbers do not follow from its counts
(``fidelity.check_card``) or whose failure budget is not the season's. The
page marks every card as reported by its author.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from spire_bench import entries, fidelity
from spire_bench.entries import CHARACTERS, EntryError
from spire_bench.protocol import STANDARD
from spire_bench.season import season_id

LIVE, VERIFIED = "live", "verified"
DOCS_URL = "https://github.com/tfriedel/spire-mentor/tree/main/spire-bench"


class SiteError(ValueError):
    """An entries file, a card or a source the site cannot be built from."""


# ── entries ──────────────────────────────────────────────────────────────────
def load_entries(path: Path, budget: float | None = None) -> dict[str, dict[str, Any]]:
    """The entries file, checked: ``{agent id: profile}``, each card read and
    held to ``fidelity.check_card`` and to the season's failure budget."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    agents = raw.get("agents") if isinstance(raw, dict) else None
    if not isinstance(agents, dict):
        raise SiteError('entries: expected {"agents": {"<agent id>": {...}}}')
    out: dict[str, dict[str, Any]] = {}
    for agent, profile in agents.items():
        try:
            entry = entries.check_profile(str(agent), profile)
            entry["cards"] = []
            for ref in profile.get("cards", []):
                if entry["kind"] != "adapter":
                    raise EntryError("only an adapter entry has a fidelity card")
                card_path = path.parent / str(ref["card"])
                try:
                    card = json.loads(card_path.read_text(encoding="utf-8"))
                    entry["cards"].append(entries.check_card(ref, card, budget))
                except (OSError, ValueError) as e:
                    raise EntryError(f"{card_path}: {e}") from e
        except EntryError as e:
            raise SiteError(f"entries: {agent}: {e}") from e
        out[str(agent)] = entry
    return out


def checked_entries(
    sent: Any, budget: float | None = None, source: str = "entries"
) -> dict[str, dict[str, Any]]:
    """Entries that arrive with their cards inline (the gateway's
    ``GET /v0/entries``), held to the same checks as the entries file."""
    agents = sent.get("agents") if isinstance(sent, dict) else None
    if not isinstance(agents, dict):
        raise SiteError(f'{source}: expected {{"agents": {{"<agent id>": {{...}}}}}}')
    out: dict[str, dict[str, Any]] = {}
    for agent, entry in agents.items():
        try:
            cards = entry.get("cards", []) if isinstance(entry, dict) else []
            pairs = [(c, c.get("card") if isinstance(c, dict) else None) for c in cards]
            out[str(agent)] = entries.check_entry(str(agent), entry, pairs, budget)
        except EntryError as e:
            raise SiteError(f"{source}: {agent}: {e}") from e
    return out


# ── boards ───────────────────────────────────────────────────────────────────
def _fetch(url: str, token: str = "") -> Any:
    if not url.startswith(("http://", "https://")):
        raise SiteError(f"{url}: not an http(s) address")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as reply:
        return json.loads(reply.read().decode("utf-8"))


def live_scores(gateway: str, commitment: dict[str, Any], token: str = "") -> list[dict[str, Any]]:
    """``/v0/scores`` of the gateway that serves this commitment's season.
    ``token`` is a private gateway's read token."""
    base = gateway.rstrip("/")
    info = _fetch(f"{base}/v0/info", token)
    if info.get("season_id") != season_id(commitment):
        raise SiteError(f"{gateway} serves another season than this commitment's")
    return _fetch(f"{base}/v0/scores", token)["scores"]


def live_entries(
    gateway: str, budget: float | None = None, token: str = ""
) -> dict[str, dict[str, Any]]:
    """The entries authors sent to the gateway (``GET /v0/entries``), checked
    again here: the page is built from what this function returns. A gateway
    from before the endpoint has none."""
    try:
        sent = _fetch(f"{gateway.rstrip('/')}/v0/entries", token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        raise
    return checked_entries(sent, budget, source=f"{gateway}/v0/entries")


def _order(row: dict[str, Any]) -> tuple[Any, ...]:
    character = row["character"]
    place = CHARACTERS.index(character) if character in CHARACTERS else len(CHARACTERS)
    rate = row["win_rate"]
    return (
        place,
        character,
        -int(row["ascension"]),
        row.get("game_mode") or STANDARD,
        rate is None,
        -(rate or 0.0),
        row["agent_id"],
    )


def make_board(
    commitment: dict[str, Any],
    scores: list[dict[str, Any]],
    status: str,
    *,
    entries: dict[str, dict[str, Any]] | None = None,
    not_scored: dict[str, list[str]] | None = None,
    episodes: list[dict[str, Any]] | None = None,
    updated: str | None = None,
) -> dict[str, Any]:
    """Everything a season's pages show, as data (``board.json``)."""
    return {
        "season": str(commitment["season"]),
        "season_id": season_id(commitment),
        "status": status,
        "updated": updated or dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "commitment": commitment,
        "rows": sorted(
            ({**r, "game_mode": r.get("game_mode") or STANDARD} for r in scores), key=_order
        ),
        "entries": entries or {},
        "not_scored": not_scored or {},
        "episodes": episodes or [],
        # What lies next to the pages (``write_season`` looks): "reveal", and
        # the id of every episode whose transcript is there.
        "published": [],
    }


# ── pages ────────────────────────────────────────────────────────────────────
CSS = """
:root { --paper:#f3f5f8; --surface:#fff; --ink:#16202b; --soft:#4a5767; --rule:#d3d9e2;
  --mark:#1f4e8c; --band:#1f4e8c47; --live:#7a4d00; --live-bg:#f8ecd0;
  --ok:#17603f; --ok-bg:#dff1e7; --bad:#9b2219; }
@media (prefers-color-scheme: dark) { :root { color-scheme:dark; --paper:#11161d;
  --surface:#19212b; --ink:#e6ebf1; --soft:#a7b3c1; --rule:#2c3644; --mark:#8ab4f0;
  --band:#8ab4f052; --live:#e9c06a; --live-bg:#3a2e12; --ok:#7fd3a6; --ok-bg:#173326;
  --bad:#f0958b; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink);
  font:16px/1.5 "Segoe UI Variable Text","Segoe UI",system-ui,-apple-system,sans-serif; }
a { color:var(--mark); text-underline-offset:.15em; }
a:focus-visible { outline:2px solid var(--mark); outline-offset:2px; }
header.top { border-bottom:1px solid var(--rule); background:var(--surface); }
header.top div, main { max-width:68rem; margin:0 auto; padding:0 1.25rem; }
header.top div { display:flex; gap:1.5rem; align-items:baseline; padding-block:.8rem; }
header.top .name { font-weight:700; letter-spacing:-.01em; color:var(--ink);
  text-decoration:none; }
main { padding-block:2.5rem 4rem; }
h1 { font-size:2.4rem; line-height:1.1; letter-spacing:-.025em; margin:0 0 .5rem; }
h2 { font-size:1.35rem; letter-spacing:-.01em; margin:3rem 0 .25rem; }
h3 { font-size:1rem; margin:2rem 0 .25rem; }
p, li { max-width:44rem; } .lede { color:var(--soft); margin:0 0 1.25rem; }
.state { display:flex; gap:.6rem; align-items:baseline; padding:.7rem .9rem; border-radius:6px;
  margin:1.25rem 0 0; max-width:44rem; }
.state b { white-space:nowrap; }
.state.live { background:var(--live-bg); color:var(--live); }
.state.verified { background:var(--ok-bg); color:var(--ok); }
.wrap { overflow-x:auto; background:var(--surface); border:1px solid var(--rule);
  border-radius:6px; margin:.75rem 0 0; }
table { border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; }
th, td { padding:.55rem .8rem; text-align:left; vertical-align:middle;
  border-bottom:1px solid var(--rule); }
tr:last-child td, tr:last-child th { border-bottom:0; }
th[scope=row] { white-space:normal; width:17rem; vertical-align:top; }
th { font-weight:600; font-size:.85rem; color:var(--soft); white-space:nowrap; }
td.n, th.n { text-align:right; white-space:nowrap; }
td.rate { font-weight:700; font-size:1.05rem; }
td small, .soft { color:var(--soft); font-size:.85rem; }
td small { display:block; }
/* One set of widths, so every group's rail starts and ends at the same place. */
table.board { table-layout:fixed; min-width:46rem; }
table.board th:nth-child(1) { width:17%; } table.board th:nth-child(2) { width:15%; }
table.board th:nth-child(3) { width:12%; } table.board th:nth-child(4) { width:8%; }
table.board th:nth-child(6) { width:13%; }
th.rail, td.rail { padding-inline:.6rem 1.2rem; }
.axis { display:flex; justify-content:space-between; font-weight:400; }
svg.rail { display:block; width:100%; height:22px; overflow:visible; }
svg.rail line { stroke:var(--rule); stroke-width:1; }
svg.rail rect { fill:var(--band); }
svg.rail circle { fill:var(--mark); stroke:var(--surface); stroke-width:1.5; }
code { font:.85em ui-monospace,"Cascadia Mono",Menlo,monospace; word-break:break-all; }
dl { display:grid; grid-template-columns:max-content 1fr; gap:.3rem 1.25rem; max-width:44rem; }
dt { color:var(--soft); } dd { margin:0; }
.flag { color:var(--bad); }
footer { color:var(--soft); font-size:.85rem; margin-top:4rem; }
/* A phone: each row is a block, with its rail across the full width. */
@media (max-width:46rem) { h1 { font-size:1.8rem; }
  table.board { min-width:0; display:block; } table.board tbody { display:block; }
  table.board tr { display:grid; grid-template-columns:1fr auto; gap:.15rem 1rem;
    padding:.7rem .8rem; border-bottom:1px solid var(--rule); }
  table.board tr:first-child { display:none; } table.board tr:last-child { border:0; }
  table.board td { border:0; padding:0; }
  table.board td:nth-child(1) { grid-area:1 / 1; } table.board td.rate { grid-area:1 / 2; }
  table.board td:nth-child(2) { grid-area:2 / 1; }
  table.board td:nth-child(3) { grid-area:2 / 2; }
  table.board td.rail, table.board td.played { grid-column:1 / -1; text-align:left; }
  table.board td.played small { display:inline; margin-left:.5rem; }
  table.board td.played::before { content:"Played "; color:var(--soft); }
  th[scope=row] { width:9rem; } }
"""


def _e(x: Any) -> str:
    return html.escape(str(x))


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{100 * x:.1f}%"


def _signed(x: float) -> str:
    return f"{x:+.1f}".replace("-", "−")


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", text).strip(".") or "_"


def slugs(names: list[str]) -> dict[str, str]:
    """A file name per name, distinct even when two names clean up alike."""
    out: dict[str, str] = {}
    taken: set[str] = set()
    for name in sorted(names):
        slug, k = _slug(name), 1
        while slug.lower() in taken:
            k += 1
            slug = f"{_slug(name)}-{k}"
        taken.add(slug.lower())
        out[name] = slug
    return out


def _group_name(row: dict[str, Any]) -> str:
    mode = "" if row["game_mode"] == STANDARD else f", {row['game_mode'].title()}"
    return f"{row['character']}, ascension {row['ascension']}{mode}"


def _page(title: str, body: str, root: str, updated: str = "") -> str:
    stamp = f"Built {_e(updated)}. " if updated else ""
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title>
<style>{CSS}</style>
<header class="top"><div><a class="name" href="{root}index.html">Spire Bench</a>
<a href="{root}index.html">Seasons</a></div></header>
<main>
{body}
<footer>{stamp}Spire Bench runs the real game with secret dice and shows an agent
only what a player sees.</footer>
</main></html>
"""


def _rail(row: dict[str, Any]) -> str:
    """The win rate and its 95% interval on the 0 to 100% axis every row shares."""
    grid = "".join(f'<line x1="{x}%" x2="{x}%" y1="0" y2="22"/>' for x in (0, 25, 50, 75, 100))
    if not row["finished"]:
        return f'<svg class="rail" role="img" aria-label="no finished episode">{grid}</svg>'
    lo, hi = row["wilson_95"]
    label = (
        f"{_pct(row['win_rate'])}, 95% interval {_pct(lo)} to {_pct(hi)}, "
        f"{row['won']:,} of {row['finished']:,}"
    )
    return (
        f'<svg class="rail" role="img" aria-label="{_e(label)}"><title>{_e(label)}</title>{grid}'
        f'<rect x="{100 * lo:.2f}%" width="{max(100 * (hi - lo), 0.4):.2f}%" y="4" height="14" rx="3"/>'
        f'<circle cx="{100 * row["win_rate"]:.2f}%" cy="11" r="3.5"/></svg>'
    )


def _card_for(board: dict[str, Any], row: dict[str, Any]) -> dict[str, Any] | None:
    entry = board["entries"].get(row["agent_id"])
    for ref in entry["cards"] if entry else []:
        if (ref["character"], ref["ascension"], ref["game_mode"]) == (
            row["character"],
            int(row["ascension"]),
            row["game_mode"],
        ):
            return ref["card"]
    return None


def _kind(board: dict[str, Any], row: dict[str, Any], link: str) -> str:
    entry = board["entries"].get(row["agent_id"])
    if entry is None:
        return '<span class="soft">Not declared</span>'
    if entry["kind"] == "direct":
        return "Direct"
    card = _card_for(board, row)
    if card is None:
        return "Adapter<small>no fidelity card</small>"
    gap = card["through_view"]["gap_points"]
    if not card["complete"]:
        note = '<span class="flag">card incomplete</span>'
    elif gap is None:
        note = "card without pairs"
    else:
        note = f"{_signed(gap)} points on its card"
    return f'Adapter<small><a href="{link}#card-{_e(_slug(_group_name(row)))}">{note}</a></small>'


def _played(board: dict[str, Any], row: dict[str, Any]) -> str:
    started = row["finished"] + row["running"] + row["void"]
    fixed = board["commitment"].get("episodes")
    text = f"{started:,} of {int(fixed):,}" if fixed else f"{started:,}"
    notes = [f"{row[k]:,} {k}" for k in ("running", "void") if row[k]]
    return text + (f"<small>{', '.join(notes)}</small>" if notes else "")


def _standings(board: dict[str, Any], rows: list[dict[str, Any]], pages: dict[str, str]) -> str:
    """One table per character, ascension and game mode: only those rows compare."""
    out, group = [], None
    for row in rows:
        name = _group_name(row)
        if name != group:
            if group is not None:
                out.append("</table></div>")
            group = name
            out.append(
                f"<h3>{_e(name)}</h3><div class=wrap><table class=board><tr><th>Agent</th><th>Kind</th>"
                "<th class=n>Won</th><th class=n>Win rate</th>"
                "<th class=rail><span class=axis><span>0%</span><span>25</span><span>50</span>"
                "<span>75</span><span>100%</span></span></th><th class=n>Played</th></tr>"
            )
        entry = board["entries"].get(row["agent_id"])
        link = pages[row["agent_id"]]
        shown = entry["name"] if entry else row["agent_id"]
        out.append(
            f'<tr><td><a href="{link}">{_e(shown)}</a></td><td>{_kind(board, row, link)}</td>'
            f"<td class=n>{row['won']:,} of {row['finished']:,}</td>"
            f"<td class='n rate'>{_pct(row['win_rate'])}</td>"
            f"<td class=rail>{_rail(row)}</td><td class='n played'>{_played(board, row)}</td></tr>"
        )
    return "".join(out) + ("</table></div>" if group is not None else "")


def _state(board: dict[str, Any]) -> str:
    if board["status"] == VERIFIED:
        return (
            '<p class="state verified"><b>&#10003; Verified.</b> <span>The season is over. Every '
            "row was replayed from its transcript under the revealed season key.</span></p>"
        )
    return (
        '<p class="state live"><b>&#9679; Live, not verified.</b> <span>These are the '
        "referee's running counts. They become final when the season key is revealed and "
        "every transcript replays.</span></p>"
    )


def _agents(board: dict[str, Any]) -> list[str]:
    return sorted({r["agent_id"] for r in board["rows"]} | set(board["entries"]))


def render_season(board: dict[str, Any], docs_url: str = DOCS_URL, contact: str = "") -> str:
    c = board["commitment"]
    pages = {a: f"entries/{s}.html" for a, s in slugs(_agents(board)).items()}
    fixed = c.get("episodes")
    lede = f"Slay the Spire 2 {_e(c['game_version'])}" + (
        f", {int(fixed):,} episodes for each entry." if fixed else "."
    )
    entries = "".join(
        f'<tr><td><a href="{pages[a]}">{_e(board["entries"][a]["name"])}</a></td>'
        f"<td>{_e(board['entries'][a]['author']) or '<span class=soft>not given</span>'}</td>"
        f"<td>{board['entries'][a]['kind'].title()}</td>"
        f"<td>{_e(_plays(board, a)) or '<span class=soft>no episode yet</span>'}</td></tr>"
        for a in board["entries"]
    )
    flagged = "".join(
        f"<li><b>{_e(a)}</b>: {_e('; '.join(ws))}</li>" for a, ws in board["not_scored"].items()
    )
    if board["status"] != VERIFIED:
        reveal = " The season key and the transcripts are published when the season ends."
    elif "reveal" in board["published"]:
        reveal = (
            ' The <a href="reveal.json">reveal</a> gives the season key, and each entry\'s page '
            "links its transcripts."
        )
    else:
        reveal = " The operator publishes the reveal and the transcripts with the leaderboard."
    token = (
        f" {_e(contact)}"
        if contact
        else " The season's operator hands out invites, or tokens where a season takes no "
        "registrations: with an invite you register your agent and send its entry yourself."
    )
    body = f"""<h1>Season {_e(board["season"])}</h1>
<p class=lede>{lede}</p>
{_state(board)}
<h2>Standings</h2>
<p class=lede>Win rate over every episode an entry started, with its 95% interval. Two rows
whose bands overlap are not told apart by this season.</p>
{_standings(board, board["rows"], pages) or "<p>No entry has played an episode yet.</p>"}
{f"<h2>Not scored</h2><ul>{flagged}</ul>" if flagged else ""}
<h2>Entries</h2>
<p class=lede>A direct entry decides from what the referee shows. An adapter entry rebuilds
the game in its own engine and decides there; its fidelity card says what that costs.</p>
{f"<div class=wrap><table><tr><th>Entry</th><th>Author</th><th>Kind</th><th>Plays</th></tr>{entries}</table></div>" if entries else "<p>No entry has registered a profile.</p>"}
<h2>Check it yourself</h2>
<p>The operator published the <a href="commitment.json">commitment</a> before drand round
{_e(c["drand"]["round"])}, so nobody could choose the dice.{reveal} Season id
<code>{_e(board["season_id"])}</code>. The numbers on this page are in
<a href="board.json">board.json</a>.</p>
<h2>Take part</h2>
<p>An agent plays over HTTP and needs no source code on our side: it may stay closed.{token}
The <a href="{_e(docs_url)}">protocol and the adapter guide</a> say how to connect, what the
view holds and how to write a fidelity card.</p>"""
    return _page(f"Spire Bench, season {board['season']}", body, "../", board["updated"])


def _plays(board: dict[str, Any], agent: str) -> str:
    return "; ".join(_group_name(r) for r in board["rows"] if r["agent_id"] == agent)


def _card_table(card: dict[str, Any]) -> str:
    """The card's seven lines and the sentences under them. ``load_entries``
    has held the card to ``fidelity.check_card``, so its notes are the ones
    its counts give and its texts are short single lines."""
    rows = "".join(
        f"<tr><th scope=row>{_e(name)}</th><td>{_inline(value)}</td></tr>"
        for name, value in fidelity.lines(card)
    )
    notes = "".join(f"<li>{_e(note)}</li>" for note in fidelity.remarks(card))
    return f"<div class=wrap><table>{rows}</table></div>" + (f"<ul>{notes}</ul>" if notes else "")


def _inline(markdown: str) -> str:
    # A minus sign before a number, not the hyphen of a name.
    signed = re.sub(r"(?<![\w.])-(?=\d)", "−", _e(markdown))
    return re.sub(r"`([^`]*)`", r"<code>\1</code>", signed)


def render_entry(board: dict[str, Any], agent: str) -> str:
    entry = board["entries"].get(agent)
    name = entry["name"] if entry else agent
    rows = [r for r in board["rows"] if r["agent_id"] == agent]
    facts = [("Agent id", f"<code>{_e(agent)}</code>")]
    if entry:
        kind = (
            "Direct: it decides from what the referee shows."
            if entry["kind"] == "direct"
            else "Adapter: it rebuilds the game in its own engine and decides there."
        )
        link = f'<a href="{_e(entry["url"])}" rel="nofollow noopener">{_e(entry["url"])}</a>'
        facts += [
            ("Author", _e(entry["author"])),
            ("Kind", kind),
            ("Compute, as declared", _e(entry["compute"])),
            ("More", link if entry["url"] else ""),
        ]
    else:
        facts.append(("Profile", "This agent has registered no profile."))
    details = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts if v)
    cards = ""
    for ref in entry["cards"] if entry else []:
        group = _group_name(ref)
        card = ref["card"]
        verdict = "Complete." if card["complete"] else '<span class="flag">Incomplete.</span>'
        dice = "the vanilla seed" if card["rng"] == "vanilla" else f"{_e(card['rng'])} dice"
        cards += (
            f'<h2 id="card-{_e(_slug(group))}">Fidelity card: {_e(group)}</h2>'
            f"<p class=lede>Reported by the author, who ran both arms: {card['seeds']:,} seeds on "
            f"{dice}, failure budget {100 * card['budget']:g}%. {verdict} Spire Bench checked "
            "that the numbers follow from the counts. It did not see the runs.</p>"
            + _card_table(card)
        )
    # On its own page the name is no link, and the card is an anchor.
    pages = dict.fromkeys(_agents(board), "")
    episodes = [ep for ep in board["episodes"] if _owner(str(ep.get("episode_id") or "")) == agent]
    listing = ""
    if episodes:
        listing = (
            "<h2>Episodes</h2><p class=lede>Each fingerprint is the receipt the gateway gave the "
            "agent for that episode, as the replay reproduced it.</p><div class=wrap><table>"
            "<tr><th>Episode</th><th>Outcome</th><th>Fingerprint</th></tr>"
            + "".join(
                f"<tr><td>{_episode(board, str(ep['episode_id']))}</td>"
                f"<td>{_e(ep.get('status') or '')}"
                f"{'' if ep.get('ok') else ' <span class=flag>did not verify</span>'}"
                f"<small>{_e(ep.get('reason') or '')}</small></td>"
                f"<td><code>{_e(ep.get('fingerprint') or '')}</code></td></tr>"
                for ep in episodes
            )
            + "</table></div>"
        )
    body = f"""<p class=soft><a href="../index.html">Season {_e(board["season"])}</a></p>
<h1>{_e(name)}</h1>
<p class=lede>{_e(entry["about"]) if entry else ""}</p>
<dl>{details}</dl>
<h2>Results</h2>
{_standings(board, rows, pages).replace('<a href="">', "<a>") or "<p>No episode yet.</p>"}
{cards}{listing}"""
    return _page(f"{name}, Spire Bench season {board['season']}", body, "../../", board["updated"])


def _episode(board: dict[str, Any], episode_id: str) -> str:
    """The episode's id, linked to its transcript when that is published."""
    if episode_id not in board["published"]:
        return _e(episode_id)
    return f'<a href="../transcripts/{_e(episode_id)}.jsonl">{_e(episode_id)}</a>'


def _owner(episode_id: str) -> str:
    """The agent of ``SB-<agent>-<episode number>``."""
    return episode_id.removeprefix("SB-").rsplit("-", 1)[0]


def render_index(boards: dict[str, dict[str, Any]], docs_url: str = DOCS_URL) -> str:
    """Every season under the site, newest build first; ``boards`` by folder."""
    rows = "".join(
        f'<tr><td><a href="{_e(folder)}/index.html">{_e(b["season"])}</a></td>'
        f"<td>{_e(b['commitment']['game_version'])}</td>"
        f"<td>{'Verified' if b['status'] == VERIFIED else 'Live, not verified'}</td>"
        f"<td class=n>{len({r['agent_id'] for r in b['rows']})}</td>"
        f"<td class=n>{sum(r['finished'] for r in b['rows']):,}</td></tr>"
        for folder, b in sorted(boards.items(), key=lambda kv: kv[1]["updated"], reverse=True)
    )
    body = f"""<h1>Spire Bench</h1>
<p class=lede>A referee for Slay the Spire 2 agents. It runs the real game with dice nobody
can predict, shows an agent only what a player sees, and takes one action per decision. Win
rates measured here compare, whatever simulator an agent was trained in.</p>
<h2>Seasons</h2>
<div class=wrap><table><tr><th>Season</th><th>Game</th><th>State</th><th class=n>Entries</th>
<th class=n>Episodes finished</th></tr>{rows}</table></div>
<h2>How a season works</h2>
<ol><li>The operator commits to a secret and to a future round of a public randomness
beacon. The season's dice come from both, so neither side can choose them.</li>
<li>Agents play. Every episode an agent starts counts, and each gets a receipt.</li>
<li>The operator reveals the secret and publishes every transcript. Anyone can replay
them and check the standings.</li></ol>
<p>The <a href="{_e(docs_url)}">protocol and the adapter guide</a> have the details.</p>"""
    return _page("Spire Bench", body, "")


# ── build ────────────────────────────────────────────────────────────────────
def write_season(out: Path, board: dict[str, Any], **page: str) -> Path:
    """Write one season's folder under ``out`` and refresh ``out/index.html``."""
    folder = out / _slug(board["season"])
    published = ["reveal"] if (folder / "reveal.json").is_file() else []
    if board["status"] == VERIFIED:
        published += sorted(
            p.name.removesuffix(".jsonl") for p in folder.glob("transcripts/*.jsonl")
        )
    board = {**board, "published": published}
    # Every page is rendered before a file is touched: a board that cannot be
    # rendered leaves the site as it was.
    entries = {
        f"{slug}.html": render_entry(board, agent) for agent, slug in slugs(_agents(board)).items()
    }
    season = render_season(board, **page)
    (folder / "entries").mkdir(parents=True, exist_ok=True)
    for old in (folder / "entries").glob("*.html"):
        old.unlink()
    for name, text in entries.items():
        (folder / "entries" / name).write_text(text, encoding="utf-8")
    (folder / "commitment.json").write_text(
        json.dumps(board["commitment"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (folder / "board.json").write_text(json.dumps(board, indent=2) + "\n", encoding="utf-8")
    (folder / "index.html").write_text(season, encoding="utf-8")
    boards = {
        p.parent.name: json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(out.glob("*/board.json"))
    }
    docs = {k: v for k, v in page.items() if k == "docs_url"}
    (out / "index.html").write_text(render_index(boards, **docs), encoding="utf-8")
    return folder


def main() -> int:
    ap = argparse.ArgumentParser(description="Build the Spire Bench site for one season.")
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--commitment", type=Path, help="the season's commitment.json")
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument("--gateway", help="the gateway's address, for live standings")
    source.add_argument("--scores", type=Path, help="a saved GET /v0/scores reply")
    source.add_argument("--leaderboard", type=Path, help="leaderboard.json, after the reveal")
    ap.add_argument(
        "--entries",
        type=Path,
        help="the operator's entries file; with --gateway it adds to the entries "
        "authors sent there, and wins where both name an agent",
    )
    ap.add_argument(
        "--token",
        default=os.environ.get("SPIRE_BENCH_READ_TOKEN", ""),
        help="a private gateway's read token (default: $SPIRE_BENCH_READ_TOKEN)",
    )
    ap.add_argument("--docs-url", default=DOCS_URL)
    ap.add_argument("--contact", default="", help="a sentence on how to get a token")
    args = ap.parse_args()
    try:
        not_scored: dict[str, list[str]] = {}
        episodes: list[dict[str, Any]] = []
        if args.leaderboard:
            verified = json.loads(args.leaderboard.read_text(encoding="utf-8"))
            commitment, scores, status = verified["commitment"], verified["scores"], VERIFIED
            not_scored, episodes = verified["not_scored"], verified["episodes"]
            # A verified row counts finished episodes only.
            scores = [{"running": 0, **r} for r in scores]
        else:
            if args.commitment is None:
                ap.error("--gateway and --scores need --commitment")
            commitment = json.loads(args.commitment.read_text(encoding="utf-8"))
            status = LIVE
            if args.gateway:
                scores = live_scores(args.gateway, commitment, args.token)
            else:
                scores = json.loads(args.scores.read_text(encoding="utf-8"))["scores"]
        budget = commitment.get("failure_budget", fidelity.DEFAULT_BUDGET)
        shown = live_entries(args.gateway, budget, args.token) if args.gateway else {}
        if args.entries:
            shown.update(load_entries(args.entries, budget))
        board = make_board(
            commitment, scores, status, entries=shown, not_scored=not_scored, episodes=episodes
        )
        folder = write_season(args.out_dir, board, docs_url=args.docs_url, contact=args.contact)
    except (SiteError, OSError, KeyError, ValueError) as e:
        raise SystemExit(f"bench-site: {e}") from e
    print(f"{folder}: {len(board['rows'])} rows, {len(board['entries'])} entries, {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
