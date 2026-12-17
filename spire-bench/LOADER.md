# Spire Bench: loading an engine state from the view

Draft, with view 0.6. For agents that decide inside their own engine: a
search agent, or a policy that reads its simulator's features. Such an agent
has to turn each observation into a full engine state. This page says what
that loader must do and how to check one.

**The snapshot is the observation.** The referee sends nothing extra to
engine-based agents: a second output would be a second place to leak. What a
loader gets is the view (`PROTOCOL.md`), the list of what the view hides
(`hidden-state.md`), and the suite below.

## What a loader does

Input:

- **the observation** of the decision;
- **a fill seed**, for everything the observation leaves open;
- **a carry**, optional: whatever the loader itself returned at the previous
  decision. It holds what this observation cannot give alone, such as an
  enemy's earlier moves or which relics the run has already shown.

Output: a full state of the loader's engine, and the next carry.

Three rules:

1. **The public projection equals the observation.** Project the loaded
   state back through the view and nothing differs.
2. **Hidden state comes from the fill seed, within the manifest's
   constraints.** The draw pile holds the cards shown, in an order sampled
   from the seed, with the shown positions kept. Every random stream is
   fresh. Nothing hidden is copied from anywhere else.
3. **The carry is the loader's own.** It is built only from observations the
   agent received. A loader sees every observation, including the decisions
   it does not load, so the carry can follow the whole run.

A loader may cover part of the game: combat decisions only, or everything
but the map. It then says which decisions it supports and which fields it
omits (a top-level name such as `map`, or a path under one such as
`player.powered_hits_by_combat_id`), and its results name both.

## The conformance suite

`sts2-pycli/python/spire_bench/conformance.py` checks a loader against a
**recording**: an episode's observations and the action taken at each, one
JSON object per line (`{"observation": ..., "action": {"action": ...,
"args": ...}}`). An agent can write one as it plays. After a season's
reveal, `spire_bench.replay_loader.record_transcript` makes one from any
transcript and its episode key.

A loader is a Python object with six methods (`conformance.Loader`):
`supports`, `watch`, `load`, `project`, `hidden` and `step`. An engine in
another language needs a thin wrapper that calls it. A loaded state must
stay valid until it is stepped, because the suite loads the same observation
again with another fill seed before it steps the first state.

```python
from spire_bench import conformance as cf

report = cf.check(loader, cf.read_recording("episode.jsonl"),
                  schema=cf.load_schema("v0.111.0"))
print(report.passed)      # {"round_trip": ..., "one_step": ..., "resample": ...}
print(report.summary())   # counts, the fields that differ most, the first differences
```

`report.summary()` written as JSON is what the fidelity card's one-step line
reads (`just bench-fidelity-card ... --conformance report.json`,
`ADAPTER-GUIDE.md`, 2.6).

| Check | What it does | It fails when |
|---|---|---|
| **Round trip** | At every supported decision: load, project, compare with the observation. | Any compared field differs, or nothing was loaded. |
| **One step** | Step the loaded state with the recorded action and compare with the next observation (`ADAPTER-GUIDE.md` 2.4). | A step the loader calls deterministic differs in any compared field, or no step was compared. |
| **Resample** | Load the same observation with a second fill seed. | The two projections differ, or the hidden state is the same at every decision. |

What is compared:

- every field of the view schema (`view-schema/<build>.json`), position by
  position in lists. `draw_pile` is the exception: its order says nothing,
  so it is compared as a set of cards (`hidden-state.md`, "Order that says
  nothing");
- not the text fields, not the fields the loader omits, and nothing the
  schema does not define. `legal_actions` is not compared in this draft.

What the one-step check leaves out, and says so in the report:

- **A step onto a new screen.** What a reward, a room or the next fight
  holds is hidden until it opens.
- **A step the loader calls random**, because it used hidden state the
  loader sampled (a card drawn from the sampled order, a rolled enemy move).
  It is compared only where no sample can matter (`hidden-state.md`, "What a
  step can change at random"), and a difference is counted, not failed.
  The report gives both counts, so a loader that calls every step random
  shows as one that was never checked.

Limits to know:

- The hidden-state digest is the loader's own report. The resample check
  catches a loader that ignores the fill seed. It cannot prove a loader
  copied nothing.
- Passing does not mean an agent scores through the loader what it scores
  natively. Sampling hidden state from another distribution than the game's
  still costs; the fidelity card measures that.

## The control loader

`spire_bench.replay_loader.ReplayLoader` shows the suite can tell loaders
apart. It is not a loader to use: it holds the episode key and replays the
recorded actions on a keyed host, so its state is the referee's own.

| Control | Round trip | One step | Resample |
|---|---|---|---|
| The referee's own state | passes | passes | fails: the fill seed changes nothing |
| The same, one public field changed | fails | | |
| The same, draw pile reordered from the fill seed within the shown positions | passes | passes | passes |

`sts2-pycli/tests/test_loader_conformance.py` runs these, and the same
passes and failures on a toy loader that needs no game.

## The reference loader

For an agent whose engine is the game itself. The headless host builds the
state (`load_public_state`, `sts2-pycli/src/Sts2Headless/PublicStateLoader.cs`)
and `spire_bench.reference_loader.ReferenceLoader` wraps it for the suite.

```json
{"cmd": "load_public_state", "observation": {...}, "fill_seed": 7}
```

The host must run with `STS2_KEYED_RNG=1` and hold a run of the
observation's character and ascension (`start_run` first, any seed, any
key). The reply is the decision payload of the loaded state, plus
`load_report`: what the loader had to change in the fresh fight (an enemy
added or removed) and what it could not match. Play on with `action`
commands. A referee refuses the command, as it refuses every command that
is not on its list.

What it does:

- sets what the observation shows field by field: the player, deck, relics
  and potions; the act, its boss and the floor; the enemies under their
  combat ids, with HP, block, powers and next move; which enemy applied a
  power, Dampen's casters and the upgrades it holds; the four piles with
  each card's numbers, enchantment, affliction and cost; energy, stars,
  orbs, Osty; the Fool's arrow slots and the arrows stuck in each enemy;
- writes the fight's history from the counts under `player`: the game keeps
  one entry per card played, drawn or exhausted and per hit, cards and
  powers read them (Lethality: the first Attack each turn), and the loader
  writes entries that add up to what the view counts. This turn's plays
  are the pile cards the view marks as played (view 0.6), one play each,
  the marked last Attack written last. The plays the marks don't cover (a
  Power, which left the piles; a second play of a card; a copy) are cards
  in no pile, and an Attack among them is a copy, so that no unmarked pile
  card was played and History Course finds the marked Attack. A melody
  play is a card with exactly its notes, any other a card with none. A
  marked card with notes takes a melody play of its notes, as a play of its
  own type: the marked last Attack the last one of its notes (played
  twice, it is the last Attack by its second play), every other marked
  card the first one free.
  Osty's attacks, the stars gained, the Doom applied, the
  Lightning channeled and the energy spent are entries too (view 0.5), and
  Void Form's and Hellraiser's count of the turn is set in the power;
- takes everything else from the fill seed: every random stream is keyed
  from it and starts at its first draw, the unknown part of the draw pile is
  shuffled by it, and so is the choice between moves that look alike;
- reads nothing else. It keeps no carry. The same observation and fill seed
  give the same state on a new host and on a used one (tested on the whole
  payload, before and after a step).

It loads `combat_play` decisions of every character. A host that a step
left at a choice or a reward cannot load; `ReferenceLoader` starts a new
one.

### What the suite says of it

Two random-play episodes a character (ascension 0 and 10), every fight
decision loaded. That is ten episodes on v0.111.0 and twelve from v0.113.0
on, where the Fool plays:

| Build | Loads | Round-trip differences | One-step desyncs | Random steps (with a difference) | Resample |
|---|---|---|---|---|---|
| v0.111.0 | 591 | 0 | 0 of 382 | 169 (24) | passes |
| v0.113.0 | 598 | 0 | 0 of 392 | 160 (23) | passes |
| v0.114.0 | 598 | 0 | 0 of 392 | 160 (23) | passes |
| v0.115.0 | 598 | 0 | 0 of 392 | 160 (23) | passes |

The differences on random steps are the next intents, a random target and a
randomly generated card: what the fill seed decides.

The v0.113.0, v0.114.0 and v0.115.0 rows are the same twelve episodes:
the characters play these seeds the same on all three builds, so the rows
test three hosts, not three times the states. The rigged fights below were
measured on v0.113.0 and v0.114.0; their tests run on v0.115.0 too.

Random play with the Fool's starter deck shoots its one arrow and gets it
back, and nothing else: 94 loads, 5 steps that move an arrow. So three
fights on v0.114.0 were played with a rigged deck (Quiver, Shoot cards,
the cards that pull arrows out, melody cards of one to three notes, Yah,
Motif, Encore, Quietus) against the Knights, the Kin and the Queen: 247
loads, 0 round-trip differences, 0 desyncs in 144 steps. They pass through
one to three slots, two arrows in one enemy (32 loads), an arrow that
comes back from a live enemy (18 steps) and from a dead one (1), and 25
different lists of melody plays. On v0.113.0, where a Quietus arrow is
destroyed, one such fight against the Queen held a destroyed arrow in 9 of
its 47 loads: 0 differences, 0 desyncs in 24 steps.
`tests/test_loader_fool.py` keeps one rigged fight in the suite, on
v0.113.0 and v0.114.0.

With view 0.3 the Knights fight had 2 desyncs: a knight died, and the
Dampen and the Hex it had cast stayed on the player in the loaded state,
because the view didn't say which knight had cast them (GH #2185). View
0.4 says it. In the random episodes a player power names its enemy in 126
of the 591 loads on v0.111.0 (Weak, Frail, Shrink), 11 of them with several
enemies on the board, and nothing there ever left with its caster. So one
more rigged fight, an Ironclad with an upgraded deck against the Knights:
Hex leaves as the Spectral Knight dies, Dampen leaves as the Magi Knight
dies and the cards get their upgrades back, with 0 differences and 0
desyncs on v0.111.0 (41 loads, 30 steps), v0.113.0 and v0.114.0 (47 loads,
33 steps each). `tests/test_loader_power_source.py` keeps it in the suite.

With view 0.4 six cards read history the view had no count for, and Void
Form kept its count of the turn to itself (GH #2176). View 0.5 shows them.
Three more rigged fights against the Kin, each with a deck of the readers
and of the cards that feed their counts: a Necrobinder (Rattle, Death's
Door), a Regent (Radiate, Void Form) and a Defect (Voltaic, Helix Drill).
Each plays every one of these at a decision that shows its count, and all
pass with 0 round-trip differences and 0 desyncs:

| Build | Necrobinder | Regent | Defect |
|---|---|---|---|
| v0.111.0 | 52 loads, 19 steps | 60 loads, 23 steps | 42 loads, 10 steps |
| v0.113.0, v0.114.0 | 55 loads, 34 steps | 67 loads, 36 steps | 26 loads, 9 steps |

Without the new fields the same fights fail the one-step check: Death's
Door gives too little Block (6 for 18 on v0.111.0), Radiate and Helix
Drill hit too few times, and on v0.114.0 a card that Void Form no longer
makes free shows cost 0. Two of the readers are weaker evidence. Voltaic's
plays and, on v0.111.0, Rattle's move the RNG, so the suite reports those
steps apart and what it holds there is that the count loads back as
shown. And a Flatten in a pile has
its cost on the card: only a Flatten that enters the fight after Osty
attacked reads the history, and no fight here made one, so that path is
untested. Hellraiser's count moves only against enemies of infinite HP,
which no fight had: a test sets it by hand and reads it back.
`tests/test_loader_history_counts.py` keeps shorter cuts of the three
fights in the suite.

With view 0.5 five readers asked which card a play was (GH #2176). Fetch
draws a card unless this Fetch was played this turn. Bolas, Thrumming
Hatchet and Bounce come back to the hand if they were played last turn.
History Course plays a copy of last turn's last Attack. The view showed
how many cards of each type were played, and the loader wrote each play
for the first pile card of the type: an all-Fetch fight had 9 desyncs on
v0.111.0, because a Fetch that was not played loaded as played and did not
draw. View 0.6 marks the cards. Four more rigged fights of up to 50 decisions,
History Course against Vantom and the others against the Kin, all with 0
round-trip differences and 0 desyncs:

| Build | Fetch | Bolas, Thrumming Hatchet | History Course | Bounce |
|---|---|---|---|---|
| v0.111.0 | 51 loads, 17 steps | 51 loads, 41 steps | 38 loads, 27 steps | the Fool's, from v0.113.0 |
| v0.113.0, v0.114.0 | 51 loads, 18 steps | 51 loads, 41 steps | 49 loads, 34 steps | 51 loads, 38 steps |

Most of what these fights hold is weaker evidence than a step that
matches. A card that comes back, History Course's copy and a Fetch that
draws all happen on a step that draws cards, which the suite reports apart
and never fails (9 to 33 such steps a fight). What the suite holds there
is what differs on them. With the marks it is the next intents and Weak
for Frail, which the fill seed decides, and nothing at all in the History
Course fight. With the marks taken out of the same recordings the pile
sizes differ: the hand on 3 steps of the Fetch fight, on 8 or 9 of the
Bolas fight and on 8 of the Bounce fight. In the History Course fight
enemy HP and the count of plays differ on 9 steps (v0.111.0) or 10.
`tests/test_loader_played_cards.py` keeps shorter cuts of the four fights
in the suite and asserts both lists.

A card with notes is one of the turn's melody plays, and the first loader
of view 0.6 gave a marked one the wrong play in two cases, which the three
rigged Fool fights above caught on v0.114.0 (2 round-trip differences):
a card played twice in a turn with another melody Attack between, and an
Attack and a Skill that share a note. The numbers above are from the
loader that reserves the marked cards' plays first. One more Fool fight
against the Kin passes through both cases and is in the suite, on
v0.113.0 and v0.114.0.

Its limits:

- **The fight's history is counts, not events.** Of this turn the loader
  knows how many cards were played, of which type, and which pile cards
  they were (view 0.6). Of the turns before it knows totals only, and
  writes each of their plays for the first card of the type that is still
  in a pile, with a turn count no turn has, so nothing before this turn
  is last turn's. Every reader that asks about the turn before has asked
  by the time the player decides, except at a choice that opens between
  the start of a turn and its hand draw, which the loader doesn't load.
  A played card that left the piles has no mark: if the turn's last
  Attack is such a card, History Course plays nothing in the loaded
  fight. The play pile is not loaded. An entry the loader writes from a count of view 0.5 holds the
  count and no more: an Osty attack has no target and no damage, the stars
  and the energy are one entry each, the Doom is one stack, and every
  Lightning is the turn's. On the three builds only the six cards read
  these five kinds of entry, and none reads more of one than its count.
  GH #2190 lists the cases and the readers the view has no count for.
- **Three fields are omitted from the comparison** (`reference_loader.PAST`):
  `dead_enemies`, `removed_enemies` and `player.powered_hits_by_combat_id`.
  The loader builds the enemies that are on the board.
- **A power's own count is loaded where the view shows it**: as the power's
  counter, as one of the counts above (Juggling's Attacks this turn), or
  under the power's `vars` (Void Form's cards this turn and Hellraiser's
  auto-plays this turn, since view 0.5). Hellraiser's set of the cards it
  is auto-playing lives only while a card is drawn, and whether it has said
  that its cap is reached changes no number. The other powers with private
  data were not swept one by one.
- **Who applied a power is loaded where the view names an enemy**
  (`applied_by`, Dampen's `casters`): one that is alive and on the board.
  Without one, a buff is its owner's, what sits on an enemy is the
  player's, and a debuff on the player is nobody's. An applier that is dead
  is not named, and the loader builds no dead enemy (the bullet above). So
  one case is not loaded: Hex and Dampen stay when their caster dies and
  its removal is prevented, and a corpse that comes back to life is still
  their caster in the game and nobody in the loaded fight. No fight with
  one was played. Shrink's text names its applier; texts are not compared.
  No enemy's power named another enemy in any fight played, so that path
  is untested.
- **A melody play is a card with its notes, not the card that was
  played.** Motif, Lost Lute and the melody cards read only the notes.
- **The episodes are random play that dies in act 1.** Afflictions, a known
  top of the draw pile, star costs, stuns, most enchantments, elites past
  the first and every boss never came up. No difference there means
  nothing was tried, not that it works.

`hidden-state.md`, "Open", lists what the view itself leaves open.

## Not built yet

- **Loads of anything but a fight**: the map, events, rewards, shops. Reward
  pools are where a carry is most likely needed.
