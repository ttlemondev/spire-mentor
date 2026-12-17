# Writing a Spire Bench adapter

You are connecting an agent that thinks in its own simulator to the Spire
Bench referee. On every decision the referee sends a player-visible
observation (`PROTOCOL.md`). Your adapter turns that observation into your
simulator's state; this is the **rebuild**. Your agent decides on the
rebuilt state, and the adapter maps the decision back to a referee action.

The agent plays well through the referee only if the rebuild matches the
state your simulator would hold had it played the same run itself. Every
difference is a **divergence**. This guide covers how to find divergences
(the test loop), what usually causes them (the traps), and how to recover
what the view hides (inference).

It comes from making one agent, Instinct (a net that makes every decision,
no search), play the real game through the referee as it plays natively. On
300 matched seeds it started at 69.0% real vs 75.0% native (Ironclad A10).
After about fifty rebuild fixes it reached 78.7% vs 79.7% with a stronger
net. Every trap below cost that project at least one seed.

A second project connected a search agent: SuperVakuu, a whole-run
Necrobinder agent with its own simulator and a Gumbel tree search per
decision. On 300 seeds it started at 75.0% through the view vs 87.7%
native (A10). After about a hundred import fixes, 2,500 seeds gave 85.3% vs
86.5% (−1.2 pp, SE 0.8), against +0.1 pp between two native runs with
different search seeds. Fixing the reward and state imports that the
divergence split pointed at (non-combat reward screens, Neow card groups, a
few relic and monster counters) brought it to 86.1% vs 86.5% on the same
2,500 seeds (−0.4 pp, SE 0.8; +0.8 pp paired against the previous view
run). Showing a gap under 1 pp with confidence would take about 10,000
seeds at this variance. Section 6 covers what a search agent adds.

## 1. Choose the rebuild shape

There are two shapes, and most adapters end up as a mix of both:

- **Seedless rebuild.** Build the state from the current observation alone,
  every decision. This is simple and self-healing: one bad rebuild does not
  poison the next.
- **Mirror.** Keep your own simulator state across decisions: apply your
  action, step the simulator, then reconcile against the next observation.
  The mirror can hold what the view never shows (enemy AI logs, counters you
  tracked, cards you saw move).

Rebuild from the observation, and carry forward only the fields the view
cannot give you. For each carried field, know which observation field
proves it is still valid, and drop it when that field disagrees. A carried
value that is never checked against the board is where most of our mirror
bugs lived.

## 2. The test loop

Get this loop running before you fix anything. Without it you are guessing,
and a guessed fix moves the win rate by noise.

### 2.1 Make runs comparable

You need the same run played two ways:

1. **Native:** your agent in your own simulator, from the game seed.
2. **Through the view:** your agent on the real game, seeing only what the
   referee would show, and acting through your adapter.

If your simulator can deal the run the real game deals for a seed string
(same map, encounters, rewards), both sides start identical. Use a
**deterministic** agent (greedy, fixed tie-breaks, no sampling, a fixed
search seed). Then every pair should be the same run with the same result,
and **any pair that differs is a divergence by definition.** That property
makes the whole loop work. If your agent samples, fix its seed per decision
before testing.

If your simulator cannot reproduce the game's seeds, use the one-step check
(2.4) as your main tool.

### 2.2 Compare agent inputs, not outcomes

Win rates find nothing: one divergence on floor 12 changes everything after
it. Instead, log the agent's **input** at every decision on both sides: the
feature tensor, token list, or whatever your agent reads. Then find the
**first differing input** per seed:

1. Align the two decision streams by (act, floor, decision kind, index within
   the floor).
2. Walk both streams in order and stop at the first decision whose inputs
   differ.
3. Report the feature (or section) that differs, both values, and enough
   context (floor, screen, previous action) to reproduce it.

Only the *first* difference is trustworthy. After it the runs may play
different cards and the later differences are consequences, not causes.

Track three numbers per **dump** (one full pass over your seed set):

- mean floor of the first differing input (cap the "identical" seeds at the
  run's length);
- seeds identical for the whole run;
- seeds that got *worse* than the previous dump. This should stay zero, and
  a nonzero value is a regression.

Then bucket the first differences by feature and fix the biggest bucket.
After each fix, re-dump and confirm two things: the seeds in that bucket
moved later, and no other seed moved earlier.

A useful size: 40–50 seeds for the dump loop (a few minutes to an hour per
pass), and 300 seeds for the occasional outcome check.

### 2.3 Check outcomes last, paired

When the dump loop slows down, measure win rate on the same seeds both ways.
Report native, through-view, the count of seeds won only natively and the
count won only through the view, and an exact McNemar test on those two
counts. Unpaired win rates on a few hundred seeds have ±5 pp of noise and
will mislead you.

Measure "through the view" against "native", not against a
full-information arm that also goes through your adapter.
Both arms of that comparison share every rebuild bug, so it shows none of
them.

### 2.4 One-step prediction (the mirror check)

The other test needs no seed match. After you act, step your rebuilt state
with that action in your simulator, and compare the result with the next
observation: hand, energy, enemy HP, block and powers, the next intents.
Count **reconciles** (matched) and **desyncs** (did not). A desync is a
divergence found at the exact decision that caused it. This catches most
in-fight bugs. It cannot catch run-level ones (rewards, events, map), which
need 2.2.

`LOADER.md` has this check as a program: give it your loader and a
recording, and it reports the desync rate, the fields that differ most and
the first differences, next to a round-trip and a resample check.

### 2.5 Hygiene that bit us

- **Freeze the build while a dump runs.** Rebuilding the game host or your
  simulator mid-dump mixes two versions into one dump. Throw such a dump
  away.
- **Do not read a batch while it is still running.** Runs that finish first
  are biased (short runs are losses). Wait for the whole set.
- **Check that every episode started.** Our gateway refused episodes beyond
  its worker slots with HTTP 429 before any decision. Those rows looked like
  results until we filtered them out.
- **Keep every dump's diff file.** The history of first-difference floors is
  how you prove a fix helped and nothing else regressed.

### 2.6 The fidelity card

An adapter entry publishes a fidelity card: what playing through the view
costs your agent, measured by you on the same seeds both ways. One script
writes it from a native dump and a through-view dump:

```
just bench-fidelity-card native/ view/ --conformance report.json --title "My agent"
```

from `sts2-pycli/`, or `python -m spire_bench.fidelity` with
`sts2-pycli/python` on the path. It needs the standard library only.

**What you publish** is the card the script writes with `--json card.json`,
and nothing else. Your code, your weights and your dumps stay with you: an
entry may be closed source. The script is public so that every card is
computed the same way, and the leaderboard marks a card as reported by its
author. The card names up to five paths of your agent's input (the
first-difference line); rename them in the dump if a name says more than
you want to publish.

**How you send it.** On a season that takes registrations you send the card
yourself, with your agent's token in `SPIRE_BENCH_TOKEN`:

```
just bench-entry <url> profile.json          # once: {"kind": "adapter", "name": ..., ...}
just bench-entry <url> --card card.json --character Regent --ascension 10
```

(`python -m spire_bench.author entry ...` without `just`.) One card per
character, ascension and game mode; a new one replaces the one before. The
gateway refuses a card whose numbers do not follow from its counts or whose
failure budget is not the season's, and says which. `PROTOCOL.md`,
"Registration and entries", has the calls behind it and how you get the
token. On a season without registration, send both files to the operator.

**The dump format.** A dump is a `.jsonl` file, or a folder of them read in
name order. It holds two kinds of row:

```json
{"seed": "A1B2C3", "won": true}
{"seed": "D4E5F6", "error": "timeout"}
{"seed": "A1B2C3", "act": 1, "floor": 3, "kind": "combat_play", "input": {"hp": 71, "hand": [{"id": "Strike", "cost": 1}]}, "desync": false}
```

- An **episode row** per seed: `won`, or `error` with the reason the episode
  did not finish. One row per seed; a rerun replaces the row, it does not
  add one.
- A **decision row** per decision, in the order played: `act`, `floor`,
  `kind` and `input`, what your agent read (2.2). Make `input` an object
  keyed by feature or section. The card names a first difference by its path
  with list positions left out (`hand[].cost`), so a bare tensor gives one
  bucket and tells you nothing. Inputs are compared exactly, so round floats
  the same way on both sides; `1`, `1.0` and `true` count as one value.
- `desync` on a through-view decision row says whether your one-step
  prediction for that decision failed (2.4). Leave it out where you did not
  check.

An agent that reads a tensor has to name its columns to get a useful
first-difference line. `bench_agents/rows_to_fidelity_dump.py`
(`sts2-pycli/python/`) does it for our own agent, and shows the three things
a converter has to settle: what order means nothing to the net (it sorts the
tokens of a section), which rows no decision used (it drops them), and which
difference is known and accepted (it leaves that column out).

Decision rows are optional. A line of the card with nothing behind it reads
"not measured". The dump loop of 2.2 wants them for 40 to 50 seeds; the card
wants results for at least 1,600.

**What the card says.**

| Line | From |
|---|---|
| Native win rate | the native dump's results, Wilson 95% |
| Through-view win rate, same seeds | seeds both arms finished: seeds won only through the view, only natively, the gap and an exact McNemar test (2.3) |
| Identical runs | seeds whose decision rows match the native run's at every decision (2.2) |
| First difference | the feature of the first differing input per seed, the five most frequent |
| One-step desync rate | per 1,000 decisions: from conformance reports (`--conformance`, the JSON of `Report.summary()`, `LOADER.md`), else from the `desync` marks |
| Failure rate | through-view episodes without a result, by reason |
| Bounds | the through-view win rate with failures counted as losses, and as wins |

**The seed set is the denominator.** A seed with no result in the
through-view dump is a failure ("never started", or "no result" when it has
decision rows), not a pair to leave out. Pass `--seeds <file>` (one seed a
line) when a seed may be missing from both dumps.

**The failure budget.** A season commits to the largest share of episodes an
adapter may fail (`failure_budget` in the commitment; 1% when you name
none). The two bounds are exactly the failure rate apart, so above the
budget they say nothing: the card is marked incomplete and the script exits
with status 1. Pass `--commitment commitment.json` to use the season's
budget.

Use the vanilla seed for a card: both arms then play the run the game deals
for the seed string, and fewer pairs split for a reason that is not your
adapter's (18% of our pairs ended differently, against 39% on keyed dice).
The same gap needs about twice the seeds on keyed dice (`--rng keyed` marks
such a card).

## 3. Traps

Grouped by where they hit. Each trap describes the general mistake, with
the game case that showed it in brackets.

### Identity and indexing

- **Enemy `index` is a position among the living.** It shifts when an enemy
  before it dies. Key everything you carry (move history, inferred AI state,
  stolen cards) by `combat_id`. If you key by index or by slot, a kill or a
  re-sort hands one enemy's history to another.
- **Corpses.** The game removes an ordinary corpse from the enemy list. A
  reviver's corpse stays and arrives in `dead_enemies`. Your simulator may
  keep every corpse, or none. Decide which, and make sure the slot order of
  the living enemies matches your simulator's spawn order either way. A
  corpse keeps the intent it died with on the game's board.
- **Potion slots.** Use the belt slot the game reports, not the position
  among filled slots. They differ as soon as a slot is empty.
- **Duplicate keys.** Event buttons, event pages and cards can share an id or
  text key. Match by key *and* position (the n-th button with that key),
  never with a dict keyed by id.
- **Option caps.** If your simulator stores choice indices in a small integer
  type, check it against the largest screen (a combat card select can offer
  more than 255 options).

### Numbers the screen shows differently from your simulator

- **Floored intents.** The shown attack `damage` floors at 0. When Strength
  loss outweighs the base, use `base_damage` (the bestiary number, which the
  view carries) to rebuild the move, never the shown 0.
- **Grown cards.** A card whose damage grows during combat or the run
  (Rampage, a Wither grown by FakeUpgrade) shows the grown number. Your
  simulator may keep the base fixed and the growth in a separate counter.
  Split them the same way, or the growth is counted twice.
- **Non-attack damage vars.** A status's "Damage" (Infection's end-of-turn
  hit) is not attack damage. Read card vars by meaning, not by name.
- **Runtime-written amounts.** Some enemies telegraph a buff whose amount the
  game writes at runtime (Axebot, Entomancer). Rebuild the amount from the
  shown intent, not from the move's default.
- **Intent kinds.** Map every intent type the game sends to your simulator's
  vocabulary, and test the rare ones (a card-debuff intent landed as
  "Unknown" for us).
- **Keywords that belong to a power.** A card shown as Ethereal because of
  Hex is not a card with the Ethereal keyword. Rebuild the power and let it
  apply, rather than granting the keyword to each card.
- **Max energy.** Relics change max energy at different moments (Paels Flesh
  counts in the game's max but maybe not in yours; Pyre changes next turn's).
  A rebuild in the middle of a turn must keep this turn's value.

### Timing and snapshots

- **Run HP vs fight HP.** If your simulator records the run's HP at fight
  start, take it from the first observation of the fight. Do not take it
  from the current HP, and do not take it after a turn-1 heal (Blood Vial).
- **Act entrance.** At the start of an act the game has no current map node.
  Do not invent one: your simulator was trained (or tuned) on the act
  entrance, not on standing on the first node.
- **Boss relic timing.** Ask the boss relic where your simulator asks it (the
  end of the act), even when an Ancient's event page comes first.
- **Reward order.** Take a room's rewards in the order your simulator offers
  them (relics before the potion; an event fight's extra potion after the
  card pick). Order changes which belt slot a potion lands in, and with it
  later decisions.
- **Screens that open inside a turn.** A relic or card can open a card
  select at turn start (Toasty Mittens' exhaust) or in the middle of a play.
  Route it to the same decision head your agent uses natively, not to a
  default.
- **A fight that opens on a screen.** Derive the fight's identity and
  starting HP from this fight, not from the last one.

### Multi-pick and select screens

- **Pick-N as single picks.** If your simulator asks N picks one at a time,
  replay the earlier picks into the rebuilt state before asking the next.
  The earlier picks must leave the offer, and the "picked so far" count must
  be right.
- **Minimums and skips.** Copy `min_select` / `max_select` / `cancelable`
  exactly. A skippable choose-a-card is "pick one, with a skip", not "pick
  none".
- **Amounts on the screen.** An enchant screen applies an amount
  (`enchantment_amount`). Read it from the observation, never a default of 1.
- **Card grants vs card rewards.** Some relics offer a choose-a-card that
  plays like a card reward (Lead Paperweight). Use whichever decision your
  agent expects there.

### Events

- **Rolled amounts.** Gold, HP and damage that an event rolled are in the
  option's `title_vars` and `description_vars`, as numbers; a rolled relic,
  card or potion is there by model id and a rolled type or rarity by enum
  member (`PROTOCOL.md`, "The view contract"). Read them there, never from
  the sentence, and never let your simulator roll its own (Jungle Maze's
  gold).
- **Replayed pages.** If you rebuild a multi-page event by replaying earlier
  pages, the replay must hold the screen's deck, HP and gold at each page.
- **Fight-starting events.** The fight's `encounter_id` names the event's
  encounter (section 4).
- **Event-specific special cases.** Some events change the run in a way your
  simulator models with a special rule (Wood Carvings only transforms Basic
  cards). Check each event your simulator special-cases.

### Encounters and enemy state

- **Spawn-rolled rosters.** Some encounters roll their roster at spawn, so a
  lookup from the encounter's fixed list misses them. Infer the encounter from
  the set of monsters you see. Prefer the most specific match.
- **Enemies with internal counters.** A sleep counter, ramping damage (the
  Waterfall Giant's gun), or a "woken by damage" flag (the Lagavulin
  Matriarch) is not in the view. Infer it (section 4) and carry it, keyed by
  `combat_id`.
- **A stun replaces the telegraph.** A stun sets the enemy's next move on the
  spot, and the game does not log the move it replaced. Keep the
  telegraphed move in your move log and read the stun intent as a stun, not
  as the catalog move that happens to render the same.
- **Hits a summon absorbed.** Damage that Osty takes for you is not a hit
  you blocked, even when a turn-start summon heals or revives Osty before
  you look again (Emotion Chip reads it). Compare HP against max HP gained,
  not HP alone.
- **Stolen cards.** A thief shows the card it holds (`stolen_cards`). That
  card is out of your deck until the thief dies. Count it out once, not once
  per rebuild.

### Run state

- **Ascension.** Pass the ascension into every rebuild. A rebuild defaulting
  to A0 plays wrong numbers everywhere.
- **Enchantments.** Deck cards carry enchantments. Rebuild them on the card,
  in the run deck as well as in combat piles.
- **Relic counters.** Rebuild counters the way your simulator counts them
  (Sword of Stone counts down in one, up in the other).
- **Second boss.** At A10 the act-3 second boss is shown from act entry
  (`map.second_boss`). Read it there.
- **Run odds your simulator keeps.** The card-rarity offset and the potion
  drop chance are not in the view, but every reward screen you saw moves
  them by a fixed rule. Track them from the rewards you were offered, and
  apply the game's exceptions (White Beast Statue forces a potion without
  moving the odds; an event fight's extra potion is not the rolled one).
- **Counters on cards and relics.** A quest card's progress (Dowsing,
  Guilty) and a relic's hidden tally (Toy Box) show as text or a counter.
  Rebuild your simulator's field from what is shown, not from zero.
- **Saved card properties.** A few cards carry state for the whole run (Mad
  Science's chosen variant, The Scythe's growth). The view shows the
  result in the card's text and numbers. Rebuild it; a card rebuilt from its
  id alone is a different card.
- **Reward screens outside a fight.** Events, relics and rest sites open the
  same `rewards` screen as a fight (`PROTOCOL.md`). Give your agent its run
  state there too. If you hand it a bare list of choices, it cannot see
  that the belt is full and that discarding a potion for the new one is
  open.
- **Statuses your simulator does not have.** The game marks some relics
  `active` where your simulator never does (Pantograph before a boss). Map
  the status to what your simulator would hold at that point.

## 4. Inferring what the view hides

The view hides only what a player could not know: draw order, RNG, and
enemy AI state. Everything else is either in the view or can be derived
from what you have seen. `PROTOCOL.md` lists the derived values the referee
already computes for you ("What is shown that the game's UI does not
print"). Use those before deriving your own.

Who keeps which state:

| State | Where it lives |
|---|---|
| Exact values the game reads (the `player.*` counts, seen draw-pile positions) | The view. The referee computes them. |
| Guesses about hidden state (enemy moves, enemy counters) | Your adapter. `bench_agents/move_infer.py` is ours; its output is a best guess, not ground truth. |
| What earlier screens showed, and your own plans | Your agent's memory. |

- **Enemy moves.** The view shows intents, not move ids. Keep a per-enemy
  move log keyed by `combat_id`. On each new telegraph, ask your simulator
  which moves can follow the last one, render each candidate's intents, and
  keep the one that matches what the view shows. Match an enemy's first move
  among its opening moves. When two candidates render identically, take the
  most likely and mark it ambiguous; the next telegraph usually tells them
  apart. (`sts2-pycli/python/bench_agents/move_infer.py` does this.)
- **Draw order.** `draw_pile[]` is sorted and tells you nothing about order.
  `draw_pile_top[]` and `draw_pile_bottom[]` give the cards whose position
  you saw (put on top, put at the bottom). Pin those and treat the middle as
  unknown. A search agent should sample the middle (determinize), not read
  the sorted order as the draw order.
- **Combat history.** Cards and powers that read "this turn" / "this combat"
  counts (Spite, Tear Asunder, Unmovable, Gang Up, extra turns) get them from
  `player.*` counters in the view. Anything else you need (cards played this
  turn, discard order), record yourself from the stream of observations.
- **Encounter id.** The view sends it (`encounter_id` on combat decisions),
  derived from the starting roster, event fights included. No lookup needed.
- **Bestiary numbers.** An attack's base damage per hit is in
  `intents[].base_damage`. Strength, Weak and Vulnerable are visible powers,
  so you can check the shown damage against base and modifiers. A mismatch
  means a modifier is missing from your rebuild.
- **Your own memory is legal.** Anything you saw on an earlier screen (a shop's
  stock, an event's outcome, the cards a thief took) is yours to remember.
  The referee does not track it for you.

## 5. Order of work that paid off

1. Run 2.4 (one-step prediction) on a few dozen fights. Fix desyncs until
   they are rare, because fight bugs are the most common.
2. Set up 2.1 and 2.2, dump 40–50 seeds, and bucket the first differences.
3. For each bucket: write a test that rebuilds the failing observation and
   asserts the field. Fix it, re-dump, and check that no seed got worse.
4. Every ten or so fixes, run the paired outcome check (2.3) on 300 seeds.
5. Stop when the remaining buckets are inherent to the view: the seeds that
   still differ do so only in hidden information. That is the price of the
   view, and it shows up as the difference between native and through-view.

## 6. Search agents

A search agent rebuilds a state and then explores from it, so a rebuild
error also reaches every simulated future. What the SuperVakuu project
added to the loop above:

- **Three arms, not two.** Run the agent natively twice, with two search
  seeds, beside the run through the view. The two native arms give the
  noise floor: how often runs end differently, and how far win rates move,
  from search noise alone. Judge the view arm against that floor, not
  against zero. A GPU search can also depend on which runs share a batch:
  SuperVakuu's native runs repeat exactly only when the same seeds run
  together, so rerun a native subset as the same batch before you call a
  difference a change.
- **Classify every first divergence.** For each seed, find the first
  decision where the view arm and the native arm differ and say why: the
  search chose differently on an identical input (noise), the input
  differed only in hidden information (a copy's identity, the draw order),
  or the input differed in something the view shows (an adapter bug).
  Then split the win gap by class. In our case 11% of the seeds carried
  over half the gap, all in non-search classes.
- **Hidden-only differences are not bugs.** When your rebuilt state differs
  from the native one only in what the view hides, search from your
  simulator's own prediction of that state rather than from the rebuild,
  so the search starts where it would have started natively.
- **Test fights in isolation.** Transplant a fight start onto the game host
  (a non-referee host's `set_player`; send each card's saved properties),
  rebuild its first view, and play the same start K times in each world.
  Paired host-minus-native HP and deaths per act and room type, weighted by
  how often each occurs in a run, say whether the gap is in fights at all.
- **Test run decisions inside your own runs.** To check non-combat imports,
  compare your rebuild with the native state at each run decision of a run
  your adapter played itself, up to the first divergence. Driving the host
  from the native agent's recorded actions instead looks easier, but your
  adapter then never sees its own reward screens, so the odds and counters
  it tracks from them go stale. Every such difference is the harness, not
  the adapter.
- **Size the run to the gap you want to see.** A paired run over 2,500
  seeds has an SE of about 0.8 pp. Showing a gap below 1 pp needs about four
  times as many seeds, or a test (the two above) that removes most of the
  variance.
