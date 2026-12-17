# Spire Bench referee protocol (draft 0)

Writing an adapter from this view to your own simulator? Read `ADAPTER-GUIDE.md`: how to test it, the common traps, and how to infer hidden state. `hidden-state.md` lists what the view withholds, and `LOADER.md` says what a loader must do and how to check one.

Status: draft for review. Covers what one referee worker (the headless host in
referee mode) exchanges with whoever drives it, and the gateway (milestone 2,
protocol 0.3) that puts a pool of workers behind HTTP without changing the
observation or action shapes.

Plan: `docs/plans/2026-11-11-spire-bench.md`.
Code: `sts2-pycli/src/Sts2Headless/RefereeRng.cs`, `RefereeView.cs`; the
gateway, verifier and SDK in `sts2-pycli/python/spire_bench/`.

## Worker lifecycle

One process plays one episode. Newline-delimited JSON on stdin and stdout.

1. Start the host with `STS2_REFEREE=1`. It prints
   `{"type":"ready","referee":true,"game_version":"v0.111.0","view_version":"0.6"}`.
2. Send `start_run`. The reply is the first decision.
3. Send one `action` per decision until the reply is `decision: "game_over"`.
4. Send `quit`.

```json
{"cmd":"start_run","character":"Ironclad","ascension":10,"seed":"EP-000123","rng_key":"<64 hex chars>"}
{"cmd":"action","action":"play_card","args":{"card_index":2,"target_index":0}}
```

- `seed` is a public label. It decides nothing by itself; all randomness is
  keyed by `rng_key`, which never reaches the client.
- Act 1 is rolled like the real lobby does. A potion reward on a full belt is
  a `potion_swap` decision, never a silent drop.
- After a combat and in a treasure room every reward is the player's to take
  or skip, in any order, on a `rewards` decision. A reward index keeps its
  value while other rewards are taken. The chest's gold is paid when the
  chest opens, as in the game; its relic is on the `rewards` screen.
- Events and relics open the same `rewards` screen outside a fight (Neow's
  Kaleidoscope cards, an event's potion, Toy Box's wax relics, a rest site's
  potion). Its rewards are just as optional; a potion there on a full belt
  is a `potion_swap` too. `context.room_type` says which room you are in.
- Every other command (`get_state`, `get_map`, `set_draw_order`, `rng_probe`,
  `load_save`, `dump_*`, ...) is refused in referee mode.

## Replies

| `type` | Meaning |
|---|---|
| `decision` | The observation for the next decision (below). |
| `error` | The action was not applied; `message` says why. Send another action for the same decision. |
| `referee_fault` | A draw bypassed the keyed generator. The process exits; the episode is void, not a loss. |

## Observations

An observation holds only what the game screen shows the player. The host
builds it by projecting its internal payload onto an allow-list
(`RefereeView.cs`); a field that is on neither the allow-list nor the deny-list
is dropped and reported to the operator, so a new field cannot leak by default.

Common to every decision: `decision`, `context` (act, floor, room type, act
boss, and the run's `ascension`), `player` (hp, gold, deck, relics,
potions), and `map`: the whole act
as the map screen shows it (`rows[][]` with `type`, `children`, `visited`,
`current`, and `quests` on a node that shows a quest icon, such as Fur
Coat's marked fights; `boss`; `current_coord`), since the player can open
the map at any time. `game_over` carries only the outcome.

| `decision` | Main fields |
|---|---|
| `map_select` | `choices[]` (reachable nodes), `map` |
| `combat_play` | `hand[]`, `draw_pile[]`, `discard_pile[]`, `exhaust_pile[]`, `play_pile[]`, `enemies[]`, `player_powers[]`, `energy`, `round`, `orbs[]`, `osty`, `stars`, `arrows[]` |
| `card_reward` | `cards[]`, `can_skip`, `gold_earned` |
| `card_select` | `cards[]`, `min_select`, `max_select`, `cancelable`, `source`, `combat` (the combat observation, when mid-combat) |
| `bundle_select` | `bundles[]` |
| `event_choice` | `event_name`, `description`, `options[]` (each with `title_vars`, `description_vars`: the values its texts substitute, as data) |
| `rest_site` | `options[]`, `can_leave` |
| `shop` | `cards[]`, `relics[]`, `potions[]`, `card_removal_cost` |
| `rewards` | `rewards[]`: `index`, `type` (`gold`, `relic`, `potion`, `card`, `special_card`, `card_removal`, `other`), `amount` (gold), `id`, `name`, `description` |
| `potion_swap` | `potion`, `options[]` |
| `crystal_sphere` | `divinations_left`, `divinations_total`, `grid`, `cells[]` |
| `game_over` | `victory`, `act`, `floor` |

An enemy's `index` is its position among the living enemies (what
`target_index` takes), so it shifts when an enemy before it dies. Its
`combat_id` is the creature's id in the fight, in creation order, and does
not change: track an enemy across turns by `combat_id`.
`slot` is its position in the encounter's slot order, the order the board
is sorted in. A summon takes the first free slot, which can be one an enemy
that died left behind.

The game takes an enemy that died off the board. `removed_enemies[]` lists
those, in creation order, with `id`, `name`, `combat_id`, `max_hp` and the
intent they died with: you watched each of them die, also one killed before
your first decision (a relic's start-of-combat damage). `dead_enemies[]` are
the corpses that stay on the board because they come back.

A card's `description` is its text as the game draws it. A counted value
shows the live count in a combat pile, as on the card face: Pull from
Below's "(Hits N times)" is the Ethereal plays finished this combat.

### What is hidden

| Hidden | What the client gets instead |
|---|---|
| Draw pile order | `draw_pile[]` sorted by content, without positions. Its contents and size are public, as in the game's draw pile view. |
| RNG seed, stream counters, episode key | Nothing. |
| Enemy AI state: move log, forced next move, current move id | `enemies[].intents[]` (type, damage, hits, base_damage, card_count) and visible powers. |
| Future rooms, rewards, shop stock, event outcomes | Each appears only on the screen that shows it. |

### What is shown that the game's UI does not print

The view may carry a value the game's screen does not show as a number,
when a player could work it out from public information: the bestiary, the
card and relic texts, and what the run has shown so far. It never carries
anything a player could not know (the hidden column above).

A value joins the table below only when all three hold:

1. **Exact, not likely.** A player who took perfect notes could compute it
   with certainty. A value that is right in most cases fails: the cases
   where it is uncertain are the ones where sending it leaks. Enemy move ids
   fail this (two moves can show the same intent), so they stay hidden.
2. **A fact, not analysis.** The view carries game state, never a
   conclusion drawn from it: no draw odds, lethal checks or expected
   damage. Working those out is what the benchmark measures.
3. **The game reads it.** Some card, relic or power text refers to it, and a
   client could only rebuild it by tracking earlier observations.

Anything on a screen the player can open (the deck, a relic's counter, the
draw pile's contents, the map) needs none of this: it is in the view as
shown. The table stays a short closed list, because the referee has to
compute each entry correctly for good. A field is added when two
independent adapters would otherwise write the same exact tracker.

| Field | What it is |
|---|---|
| `enemies[].intents[].base_damage` | An attack's own damage per hit, before the attacker's Strength, Weak and the like and before your Vulnerable: the bestiary number for the move at this ascension. `damage` is the number the game shows; it floors at 0, which hides the base when Strength loss outweighs it. |
| `draw_pile_top[]`, `draw_pile_bottom[]` | Draw-pile cards whose position you saw: put on top (Headbutt) or at the bottom, and not drawn or moved since. Top first and bottom first. A shuffle clears both, and so does a card shuffled in at a random spot, since you cannot tell where it landed. `draw_pile[]` itself stays sorted. |
| `player.hp_lost_this_turn`, `player.unblocked_hits_this_combat`, `player.cards_exhausted_this_combat`, `player.cards_exhausted_this_turn`, `player.card_block_gains_this_turn`, `player.powered_hits_this_turn[]`, `player.powered_hits_by_combat_id[]`, `player.extra_turns_taken_this_combat`, `player.cards_drawn_this_combat`, `player.cards_generated_this_combat`, `player.card_plays_finished_this_combat`, `player.discards_this_turn`, `player.bound_card_played_this_turn` | Counts of things that happened in front of you this turn or this combat, which cards and powers read (Spite, Tear Asunder, Midnight, Evil Eye, Unmovable, Gang Up, extra-turn relics, Murder, Supermassive, Gold Axe, Memento Mori). `powered_hits_this_turn[]` indexes the enemies on the board; `powered_hits_by_combat_id[]` gives the same hits by `combat_id` and keeps a creature the hit took off the board (its killing blow). |
| `player.osty_attacks_this_turn`, `player.stars_gained_this_turn`, `player.doom_applied_this_turn`, `player.lightning_channeled_this_combat`, `player.energy_spent_this_turn` | Five more such counts, since view 0.5: the times Osty attacked this turn (Rattle hits once more for each; a Flatten that enters the fight after one costs 0 this turn), the stars you gained this turn (Radiate hits once for each), whether you applied Doom this turn (Death's Door repeats its Block), the Lightning orbs you channeled this combat (Voltaic channels one for each) and the energy you spent this turn (Helix Drill hits once for each). Each is left out while it is 0 or false. |
| `player_powers[]` Void Form `vars.CardsPlayedThisTurn`, Hellraiser `vars.InfiniteAutoPlaysThisTurn` | Since view 0.5, a power's own count of the turn: the cards Void Form has counted this turn (the next one is free while the count is below the power's amount), and the Strikes Hellraiser has auto-played this turn against enemies of infinite HP (it stops at nine). |
| `played_this_turn`, `last_attack_played_this_turn` on a card in `hand[]`, `draw_pile[]`, `discard_pile[]`, `exhaust_pile[]`, `play_pile[]` | Since view 0.6, which of the cards in your piles this turn's plays were. `played_this_turn`: a play of this card finished this turn. Fetch draws a card unless this Fetch was already played this turn; Bolas, Thrumming Hatchet and Bounce come back to your hand at the start of your next turn if they were played this turn. `last_attack_played_this_turn`: this card is the last Attack you played this turn that is not a copy; History Course plays a copy of it at the start of your next turn. Both are on every card they hold for, not only on a card that asks, and are left out while false. A played card that is in no pile any more (a Power, a copy) has no mark. |
| `encounter_id` | The fight's encounter, exact from the starting roster (each roster belongs to one encounter). Event fights carry the event's encounter. |
| `enemies[].powers[]` Painful Stabs `vars.ExtraMultiClawCount` | Test Subject's extra Multi Claw hits: one more for each Multi Claw you watched it use in its second form. |

Anything else a bot has seen stays its own to remember; the referee tracks
only the fields listed above.

### The view contract

**No fact only in text.** Every value the game substitutes into a title or
description is also in the view as data. The text fields (`name`, `title`,
`description`) stay, for people and for language-model agents, but no client
needs to read them: text may change wording within a contract version, data
may not.

| Kind of value | In the view as |
|---|---|
| A game object (card, relic, potion, power, enchantment) | its model id |
| A game enum (card type, rarity, target type, intent type) | the member's name, never the localized word |
| A number | a JSON number with its full value (`1.5`, not `1`) |
| A flag | a JSON boolean |

A name is never the only way to tell what something is. Next to
`event_name` is `event_id`, next to `act_name` is `act_id`, next to a card's
`enchantment` and `affliction` are `enchantment_id` and `affliction_id`, and
`player.character` is the character's id (`player.name` is its title).

A card's variables are its `stats`; a relic's, potion's and power's are its
`vars`. An event option carries them per text, because one option can use a
name twice with two meanings (The Future of Potions prints the potion's
rarity in the title and the card's in the description):

```json
{
  "index": 0,
  "text_key": "THE_FUTURE_OF_POTIONS.pages.INITIAL.options.POTION",
  "title": "...", "description": "...",
  "title_vars":       {"Rarity": {"enum": "PotionRarity", "value": "Rare"}},
  "description_vars": {"Potion": {"model": "POTION.FIRE_POTION"},
                       "Rarity": {"enum": "CardRarity", "value": "Rare"},
                       "Type":   {"enum": "CardType", "value": "Power"}}
}
```

A variable's value is a number, a boolean, `{"model": "<KIND>.<ID>"}`,
`{"enum": "<name>", "value": "<member>"}`, or `{"text": "..."}` for the short
list of variables that hold no game fact (an icon's markup). The option's
`vars` map (the event's own variables, shared by its options) stays as it
was, with full numbers.

Three tests hold the rule (`sts2-pycli/tests/test_view_contract.py`):

- every variable a card, relic, potion, power or enchantment template reads
  is one of the model's own variables or has a named field that carries it
  (`TextVars.Twins`);
- every option of every event page the sweep reaches resolves each variable
  to data. One the host cannot resolve is sent as `{"unresolved": true}` and
  fails the test;
- a new game build that adds a templated value fails one of the two instead
  of leaving a fact in text only.

**The schema.** `spire-bench/view-schema/<game version>.json` is the
contract in machine-readable form, generated from the allow-list in
`RefereeView.cs` (`just bench-view-schema [version]`): every path, its type,
whether it may be absent while its parent is present, the enums with their
members, the fields each decision always has, and the hidden paths. A test
fails when the generated schema differs from the checked-in file, so a view
change is always a visible diff. The host also checks every observation
against it (types, enum members, always-present fields) and reports
violations to the operator. The view never carries a JSON null: an absent
value is left out.

**The version.** `view_version` is major.minor. It is in the worker's
`ready` line, `GET /v0/info`, every transcript header (and so in every
receipt) and the season commitment.

- Minor: a field is added. An agent written for 1.2 still plays on 1.3.
- Major: a field is removed, renamed, retyped, or changes meaning.
- Below 1.0 the contract is a draft: any change may come between seasons.
  Version 1.0 needs the tests above green and two adapters from different
  engines playing a full seed set without reading a text field.
- The version is 0.6. 0.2 added `context.ascension` to 0.1. 0.3 added the
  Fool's fields, from v0.113.0 on: `arrows[]` (the player's arrow slots in
  the order they were gained, each `Retrieved` or `Away`, on v0.113.0
  `Destroyed` too; the last slot
  that holds an arrow is shot next), `enemies[].arrows[]` (the slots whose
  arrows are stuck in the enemy; the first one comes out first),
  `player.melody_plays_this_turn[]` (this turn's plays of a melody card,
  each by its notes, such as `WahKi`) and Yah's `TriggeredThisTurn` under
  the power's `vars`. 0.4 added the source of a power: `applied_by` on a
  power in `player_powers[]` and `enemies[].powers[]` (the `combat_id` of
  the enemy that applied it, while that enemy is alive and on the board;
  not on a power an enemy gave itself), `casters[]` on Dampen (the enemies
  it leaves with when the last of them dies) and `dampened` on a pile card
  (the upgrade levels Dampen took from it and gives back when it leaves).
  Hex, Constrict, Shrink and Magic Bomb leave when the enemy in
  `applied_by` dies. 0.5 added five counts of the fight's history under
  `player` (`osty_attacks_this_turn`, `stars_gained_this_turn`,
  `doom_applied_this_turn`, `lightning_channeled_this_combat`,
  `energy_spent_this_turn`) and two powers' own counts of the turn under
  their `vars` (Void Form's `CardsPlayedThisTurn`, Hellraiser's
  `InfiniteAutoPlaysThisTurn`); the table above says what reads each. 0.6
  added two marks on a pile card, `played_this_turn` and
  `last_attack_played_this_turn`, for the cards and the relic that ask
  which card was played.

**Frozen per season.** The season commitment names the view version, next
to the engine hash. Reply hashes feed the fingerprint chain, so a view
change during a season would break verification; a field found missing
during a season goes into the next one. An addition still has to pass the
three criteria above.

## Actions

| `action` | `args` | Legal when |
|---|---|---|
| `select_map_node` | `col`, `row` | the node is in `choices[]` |
| `play_card` | `card_index`, `target_index` (if `target_type` is `AnyEnemy`) | `hand[i].can_play` |
| `end_turn` | | `combat_play` |
| `use_potion` | `potion_index`, `target_index` (if it targets) | in combat: the slot holds a usable potion; outside combat: an `AnyTime` potion (Fruit Juice, Blood Potion, ...) on `map_select`, `event_choice`, `rest_site`, `shop` or `rewards` |
| `discard_potion` | `potion_index` | the slot holds a potion, in combat or on one of the screens above |
| `choose_option` | `option_index` | the option is not locked / is enabled |
| `select_card_reward` | `card_index` | `card_reward` |
| `skip_card_reward` | | `can_skip`. A card reward opened from the `rewards` screen goes back on it under the same `index` and can be taken again, with the same cards, as in the game. |
| `select_bundle` | `bundle_index` | `bundle_select` |
| `select_cards` | `indices` (comma-separated string) | between `min_select` and `max_select` cards |
| `skip_select` | | `cancelable`, or `min_select` is 0 |
| `buy_card` / `buy_relic` / `buy_potion` | `card_index` / `relic_index` / `potion_index` | stocked and affordable |
| `remove_card` | | `shop`, affordable |
| `take_reward` | `reward_index` | the reward is still on the `rewards` screen. A `card` reward opens `card_reward`, a `card_removal` opens `card_select`, a potion on a full belt opens `potion_swap`. |
| `skip_reward` | `reward_index` | the reward is still on the `rewards` screen |
| `potion_swap` | `discard_slot` (omit to decline) | `potion_swap` |
| `crystal_sphere_click` | `x`, `y`, `tool` (`big` or `small`; default `big`) | `crystal_sphere`, and the cell is still fogged |
| `leave_room` | | `shop`, or `rest_site` with `can_leave` |
| `proceed` | | `rewards` (leaves every reward still listed), or a screen with nothing left to choose |

Indices refer to the `index` field of the listed item in the current
observation.

### The Crystal Sphere minigame

The client plays it, one click per divination, as the player does. The
referee offers every click the game takes: either tool on any fogged cell,
including clicks no sensible policy would make.

- `cells[]` is the whole grid: `x`, `y`, `hidden`. A cleared cell that shows
  part of an item also has `item`: `kind` (the texture the screen draws, such
  as `crystal_sphere_relic` or `crystal_sphere_rare_potion`), the item's
  `width` and `height`, and `part_x`, `part_y`, the cell's place inside it. A
  fogged cell says nothing about what is under it.
- `big` clears the clicked cell and its eight neighbours. `small` clears the
  clicked cell only. Each costs one divination.
- An item pays out only when every cell it covers is clear. The rewards are
  handed out after the last divination; a card among them opens `card_reward`.
- The game offers no way to leave with divinations unspent, so neither does
  the referee.

## Gateway (protocol 0.3)

`just bench-serve bench.json` (from `sts2-pycli/`) serves HTTP/JSON. Every
request except `GET /v0/info`, `GET /v0/scores`, `GET /v0/entries` and
`POST /v0/register` carries `Authorization: Bearer <token>`. A token is an
agent's: one the operator wrote into the config, or one an author got by
registering ("Registration and entries" below). Both play alike.

| Request | Body | Reply |
|---|---|---|
| `GET /v0/info` | | protocol, game version, engine hash, `view_version`, limits, `game_modes` |
| `POST /v0/episodes` | `character`, `ascension`, `count`, `game_mode` (optional) | `episodes[]`: one episode state each |
| `POST /v0/step` | `actions[]`: `episode_id`, `seq`, `action`, `args` | `results[]`, in the same order |
| `GET /v0/episodes/{id}` | | the episode state |
| `GET /v0/scores` | | per agent, character, ascension and `game_mode`: finished, won, `win_rate`, `wilson_95`, running, void |
| `POST /v0/register` | `invite`, `agent_id` | `agent_id`, `token` (shown this once) |
| `GET /v0/entry` | | `agent_id`, `entry` (the agent's own, or null) |
| `PUT /v0/entry` | the profile: `name`, `author`, `url`, `kind`, `about`, `compute` | `agent_id`, `entry` |
| `PUT /v0/entry/card` | `character`, `ascension`, `game_mode` (optional), `card` | `agent_id`, `entry` |
| `GET /v0/entries` | | `agents`: every entry authors sent, by agent id |

**Game mode.** `game_mode` is `standard` (the default) or `dread`. Dread
exists from game v0.113.0, so a season on an older build offers only
`standard`; `GET /v0/info` lists the modes a season offers. A Dread run is
always ascension 10, as the game's lobby starts it, so a `dread` request at
another ascension is refused (400) rather than changed. Dread and standard
scores are separate rows and never pool.

An **episode state** is `episode_id`, `seq`, `status` (`running`, `won`,
`lost`, `void`), `fingerprint`, `observation` (the worker's decision, above),
`outcome` (`status`, `reason`) once it is over, and `error` (`code`) when the
action was not applied.

`fingerprint` is the agent's **receipt**: the head of the episode's reply
chain so far. Keep the last one. After the season key is revealed, `verify`
prints the replayed fingerprint of every published transcript; if it differs
from your receipt, the transcript of your episode was cut short or changed.

- **Batching.** One `step` carries actions for many episodes; they run in
  parallel, each on its own worker. An episode may appear once per batch
  (`duplicate_in_batch`).
- **Sequence numbers.** An action names the `seq` of the observation it
  answers. Resending the last applied action returns the same reply, so a
  client can retry a step whose reply was lost. Any other `seq` is refused
  (`stale_seq`). There is no rewind.
- **Refused actions** (`error.code` from the worker) leave the decision and
  `seq` as they were. `max_invalid` refusals in a row lose the episode
  (`invalid_actions`).
- **Deadlines.** No action within `decision_deadline` seconds, or no finish
  within `run_deadline`, loses the episode (`decision_deadline`,
  `run_deadline`). An abandoned episode is a loss.
- **Round cap.** A fight that reaches round `max_rounds + 1` (default 100,
  so 100 full rounds are played) loses the episode (`stalemate`). The game
  has no round limit, and a deck that can only block against an enemy it
  cannot kill never ends. The cap is in the header's limits and in a
  season's commitment; `GET /v0/info` reports it. A season committed without it
  has no cap.
- **Void.** A worker that fails to start, or a gateway restart, voids the
  episode: the referee failed and the agent could not have caused it. Void
  episodes are reported but not scored.
- **Referee failure during an action.** A `referee_fault` or a worker that
  dies while applying the agent's action loses the episode
  (`referee_fault_during_action`, `worker_error_during_action`), with the
  triggering command in the transcript's `end` row for operator review.
  Voiding it would let an agent that found a crashing action wipe a run it is
  losing.
- **Capacity.** At most `max_workers` episodes run at once; a start beyond
  that is refused with HTTP 429. A server may also cap one agent's running
  episodes (`max_running_per_agent` in the config and in `GET /v0/info`), so
  that one agent cannot hold every slot; a start beyond it is a 429 too, and
  nothing started. Another agent's episode is `unknown_episode` (HTTP 404 on
  `GET`).
- **A fixed count.** A season's commitment may fix `episodes`, the size of
  one entry: an agent's runs of one character at one ascension and game
  mode, which is one leaderboard row. The gateway then starts no more of
  that entry (409), and the leaderboard scores an entry only once it
  started them all: an agent that may stop when it likes can stop when it is
  ahead. An agent's other entries are scored on their own. 3,000 episodes
  separate win rates 3 points apart (80% power, two-sided 5%, near 75%);
  entries closer than that share a rank.
- **Scores** pool every episode an agent ever started. It cannot drop an
  episode it is losing: abandoning it is a loss.
- **A failure budget.** A season's commitment may set `failure_budget`, the
  largest share of its episodes an adapter may fail to finish on its
  fidelity card (`ADAPTER-GUIDE.md`, 2.6). The referee enforces nothing with
  it: here an unfinished episode is already a loss. It is committed so that
  every card of a season is held to the same number.

### Registration and entries

A submission is two things, and neither is the agent: the **episodes** the
agent plays from its author's machine, and its **entry**, which is what the
author declares about it. So an agent may stay closed. Both used to pass
through the operator's hands (a token written into the config, an entry
written into `entries.json`); a server with `"registration": true` lets the
author do both.

```
just bench-invite bench.json alice                 # the operator: prints an invite code, once
just bench-register <url> <invite> my-agent        # the author: prints the agent's token, once
export SPIRE_BENCH_TOKEN=<token>
just bench-entry <url> profile.json                # the profile
just bench-entry <url> --card card.json --character Regent --ascension 10
```

- **An invite** is a code the operator mints for an account: a label the
  operator picks for an author, not an address. The registry
  (`<state_dir>/registry.jsonl`) holds no address and no secret: an invite
  and a token are stored as their sha256, and each is shown once.
- **One invite, one agent**, unless the operator mints it for more
  (`--agents N`). A season's episode count is per agent, character and
  ascension, so every further agent is a further set of tries. The registry
  records which account an agent belongs to.
- **The agent id** is the author's choice: 2 to 32 lowercase letters,
  digits and hyphens, starting and ending with a letter or a digit. It is
  in every episode's id, its transcript's name and its key, so it is unique,
  it never changes, and it is never free again: a revoked agent keeps it,
  and so does an id that has episodes in this season's index, whoever
  played them.
- **A lost or leaked token**: `just bench-token bench.json <agent>` prints a
  new one, and the old one stops working. `just bench-revoke bench.json
  <agent>` takes the token away; the agent's episodes and its entry stay.
  `just bench-registry bench.json list` shows the accounts and their agents.
  A running gateway takes these in within a second.
- **A registration whose reply never arrived** may have registered the
  agent: the SDK does not send it again, and a second try is refused as
  taken (409). The token went with the lost reply, so ask the operator for a
  new one (`just bench-token`).
- **The entry** is the profile and, for an `adapter`, its fidelity cards
  ("Site" below says what the fields mean). `PUT /v0/entry` replaces the
  profile and keeps the cards. `PUT /v0/entry/card` adds a card, in place of
  the one for the same character, ascension and game mode. The author can
  change both at any time. They go through the checks the operator's file
  goes through: a card whose numbers do not follow from its counts, or whose
  failure budget is not the season's, is refused (400) with the reason. So
  is a card of more than 100,000 seeds. A body over 256 KiB is refused (413).
- **A private server** (`"private": true`) answers `GET /v0/info`,
  `GET /v0/scores` and `GET /v0/entries` only to a token: an agent's, or the
  config's `read_token`, which reads those three and plays nothing (the site
  builder's). `POST /v0/register` still needs only the invite.
- The operator's `agents` map and `entries.json` keep working. The file's
  cards are now held to what an author's are: the ascension is a whole
  number from 0 to 10, and the game mode is one the protocol has.
- **A registry the gateway cannot read** (a line that is no registry row)
  stops registration and the operator's commands with a message that names
  the line (503). The tokens it read before keep working, and so do the
  episodes: fix the file, and the gateway reads it again. A gateway does
  not start on such a file.

### A gateway on the open internet

A gateway plays the game on its operator's machine, so one that agents on
other machines reach should be able to harm nothing there. Three things, and
none changes what an agent sends or gets:

- **A sandbox.** `just bench-serve-sandboxed bench.json <socket dir>` (from
  `sts2-pycli/`; Linux, bubblewrap) runs the gateway and its game hosts with
  no network at all, no home folder, a read-only checkout and capped memory
  and CPU. It listens on `<socket dir>/gateway.sock` (the gateway's `--uds`)
  and on no port; a tunnel or a proxy on the same machine connects to the
  socket. A break-in reads the config and the state folder and can spoil a
  season, and nothing else on the machine.
  `just bench-serve-sandboxed bench.json <socket dir> --check` serves
  nothing: inside the same sandbox it tries the network, the home folder and
  a write into the checkout, which must all fail, and then checks the two
  points below and plays a random bot's first decisions on a real host.
- **An edge secret.** With `"edge_secret": "<secret>"` in the config, the
  gateway answers only a request that carries it in `x-spire-bench-edge`,
  which the proxy adds; any other request gets a 403 before a route sees it.
  So only the proxy's address works, and the gateway's own may stay
  unpublished. `--uds` refuses to start without it. Every reply of the
  gateway carries `x-spire-bench`, so that the proxy can tell it from an
  error page of something between them, and the gateway redirects nothing.
- **A body cap.** No request body may exceed 1 MiB (HTTP 413), on any route
  and before it is parsed. A full `step` batch is under 100 KB. A proxy may
  ask for `Content-Length` on a request with a body (HTTP 411 without); the
  SDK always sends it.

An agent still needs its token for everything a token was needed for. The
secret proves the proxy to the gateway, and nothing about the agent.

### Throughput and remote agents

Every decision is one `step` round trip, about 800 to 1,000 per episode. An
observation is about 28 KB of JSON. The gateway gzips it (level 1, about
5 KB) for a client that sends `Accept-Encoding: gzip`, as the SDK does, and
forwards the host's reply line without re-encoding it. The SDK keeps its
connection open (the gateway keeps an idle one for 120 s), so a decision
costs one network round trip and nothing more.

Measured with netem on loopback (real TCP, MTU 1500; 16 Regent A10
Instinct agents; per agent, per decision; bytes both ways):

| Round trip | 0.2 client (new connection per request, no gzip) | 0.3, gzip | 0.3, `--gzip-level 0` |
|---|---|---|---|
| 0 ms | 44 ms, 24.8 KB | 43 ms, 5.4 KB | 43 ms, 24.2 KB |
| 90 ms (US East to Europe) | 291 ms | 120 ms | 120 ms |
| 150 ms (US West to Europe) | 453 ms | 180 ms | 180 ms |

The 0.2 client paid a TCP handshake and slow start on every decision. gzip
cuts bandwidth, not time. An episode (about 900 decisions) takes about
110 s at 90 ms and 160 s at 150 ms, against 40 s next to the server, so an
agent mostly waits: run several agent processes per client core.

Each running episode holds one host on the server: about 170 MB, and 12 to
14 ms of its CPU per decision. The gateway adds about 1.3 ms per decision,
so one gateway process tops out near 750 decisions/s (64 agents at 90 ms:
472 decisions/s, the gateway at 58% of a core; 128 agents: 605, at 81%).
That is about 90 agents at 90 ms, 4 MB/s of replies, and 15 GB for their
hosts. Past it a dev server runs `--shards K`: K processes on ports
`--port`..`--port + K - 1`, each with its own state dir
(`<state_dir>/shard<k>`) and `max_workers / K` slots. Shard k numbers an
agent's episodes k, k + K, k + 2K, so every episode keeps the key, and the
dice, it has on one process. Point each agent process at one shard
(`search_agent.py --url` takes a comma-separated list). A season server
runs one process: its scores pool one index.

Nobody has to size this in advance. `search_agent.py --procs auto` starts
4 agents and doubles them while throughput grows in proportion, stops at
the first doubling that does not pay (the server, the gateway or its own
CPU is saturated, or the gateway answers 429), holds the best count it
saw, and probes 25% higher every ten measurements, or 25% lower when
throughput at the held count drops (`python/concurrency.py`). Agents join
at once and leave only between episodes. On the server, `"max_workers":
"auto"` sizes the slots by free memory (a waiting host costs memory, not
CPU), and a start that would leave less than 1 GB free is refused with 429
whatever the slot count.

Receipts hash the host's reply bytes. The host serializes with
System.Text.Json's default encoder, which escapes every non-ASCII
character, and `verify` strips the line break, so the bytes depend on the
host build (the engine hash) and the .NET runtime. The start command's row
records the runtime (`host_runtime`), and a reply that replays differently
on another runtime says so.

The gateway binds `127.0.0.1` and speaks plain HTTP. To serve agents on
other machines, put it behind a TLS proxy or a private network (an SSH
tunnel, Tailscale) rather than binding a public address: the bearer token
travels in every request.

`search_agent.py --procs N --out <file>` runs N agent processes that take
episode indices from a shared queue (`python/work_queue.py`), and
`--procs 0` runs 1.5 per CPU (each waits on its gateway half the time). With `wait_for_slot`, a start refused with 429
waits for a slot instead of failing, so the processes need not count the
gateway's slots. A start whose reply was lost is never resent: it may have
begun an episode, and an abandoned episode is a loss.

### Keys and transcripts

The episode key is `HMAC-SHA256(season_key, "<agent_id>:<episode_no>")`, and
the public label is `SB-<agent_id>-<episode_no>`. Keys are per agent, so a
second account cannot scout another's dice.

Each episode writes an append-only transcript (`<state_dir>/transcripts/
<episode_id>.jsonl`):

- a `header`: protocol, agent, episode number, character, ascension, label,
  game version, `engine_hash` (sha256 over `sts2.dll` and the host assembly),
  `view_version`, limits, `season_id` (below), and `game_mode` on a Dread
  run only;
- one `command` row per command sent to the worker, refused ones included,
  with the sha256 of its reply: of the reply line exactly as the host sent
  it, without its line break (protocol 0.3). The engine hash pins the host,
  and a replay sends the same bytes. Protocol 0.2 hashed the reply's
  canonical JSON (`json.dumps(reply, sort_keys=True)`) instead; `verify`
  replays a transcript of either, by its header's `protocol`;
- an `end` row: status, reason, act, floor, and the `fingerprint`. A loss by a
  host failure during an action also has `trigger` (the action) and `failure`
  (`exited` or `timeout`).

The fingerprint is a sha256 chain (`spire_bench/chain.py`) seeded with the
header's identity (protocol, episode, agent, character, ascension, label,
game version, engine hash, limits, season id, and `game_mode` and
`view_version` when the header has them), then every reply's sha256, then the
trigger of a host failure. So the agent's receipt covers the header and the
blamed action as well as the replies. A standard run's header and
`start_run` name no mode, so a transcript written before Dread keeps its
fingerprint, and so does one written before the view had a version.

No key is written. After the season key is revealed,
`just bench-verify <season key> [--max-invalid <season limit>] <transcript>...` replays each
transcript on a local host built from the same engine and checks that:

- the header's label and episode id are `SB-<agent_id>-<episode_no>`, and the
  first command, the only `start_run`, plays that header's character,
  ascension, label and game mode;
- every reply replays bit for bit under the episode key, and the reply chain
  gives the `end` row's fingerprint;
- the claimed outcome follows from the replay:

  | Outcome | Checked by replay |
  |---|---|
  | `won`, or `lost` by `game_over` | the last reply is the game's victory or defeat |
  | `lost` by `invalid_actions` | the transcript ends with exactly the header's `max_invalid` refused commands |
  | `lost` by `referee_fault_during_action` / `unexpected_reply_during_action` | the `end` row's trigger is the last command, and its reply fails again |
  | `lost` by `worker_error_during_action` | the trigger is a plain action (`cmd`, `action`, `args` only), and resending it after the replay fails the host the same way (`exited` or `timeout`) |
  | `lost` by `stalemate` | the last reply, and no earlier one, is a `combat_play` turn past the header's `max_rounds` |
  | `lost` by `decision_deadline` / `run_deadline` | only that the game was still going; timing does not replay, so the receipt is the check |
  | `void` by `worker_error` | no command was played |
  | `void` by `referee_fault` / `unexpected_reply` | only `start_run` was played, and it fails again |
  | `void` by `server_restart` / `server_shutdown` | the game was still going; the receipt is the check |
- each episode number has one transcript (a second would let a publisher show
  the better of two runs).

A void with nothing to replay (the worker never started, or the gateway
restarted) is reported as such, not replayed.

### Seasons (commit-reveal)

Where the season key comes from (`spire_bench/season.py`):

1. **Before the season** the operator runs
   `just bench-season-commit <season> <drand chain hash> <round> season/` and
   publishes `season/commitment.json`: `sha256(K)` of a fresh secret 32-byte
   `K` (kept in `season/K.secret`), a [drand](https://drand.love) round still
   in the future, the game version, engine hash, view version and limits.
2. **When the round is out** the season key is
   `HMAC-SHA256(K, randomness of that round)`. The operator cannot steer it
   (`K` was fixed before the beacon value existed) and nobody else can compute
   it (`K` is secret). The gateway's `bench.json` names the season instead of
   a key: `"season": {"dir": "season/", "drand_randomness": "<hex>"}`. It
   takes its limits from the commitment, and refuses to start when `K` does
   not match it or the engine is not the committed one.
3. `season_id` = sha256 of the commitment. `GET /v0/info` reports it, every
   transcript header carries it, and it is in every receipt.
4. **After the season** the operator runs
   `just bench-season-reveal season/ --state <gateway state_dir>` (it fetches
   the round's randomness from drand's relay, checking it is sha256 of the
   signature) and publishes `reveal.json` (the commitment, `K`, the
   randomness, and `episodes`: how many episodes each agent started, from the
   gateway's index) with every transcript. Each agent checks its count against
   the number of episodes it started.

Readers check the reveal with `python -m spire_bench.season check reveal.json
--fetch`; the BLS signature of the round is drand's own tooling.
`just bench-verify-season reveal.json <transcript>...` checks `K` against the
commitment, derives the key and replays every transcript, holding each to the
`season_id` and to the committed game version, engine hash, view version
and limits.

### Leaderboard

`just bench-leaderboard reveal.json site/ <transcript>...` replays every
transcript and writes a static site: `index.html`, `leaderboard.json`, the
commitment, the reveal and a copy of each transcript. An agent is scored
(pooled Wilson interval per character and ascension, every episode started
counts, voids reported but not scored) only when **all** of its transcripts
verify and they are exactly episodes 0..n-1, n being the reveal's count for
that agent: a missing transcript, the last one included, could be a lost run
left out. Agents failing either check, or missing from the reveal's counts,
are listed with the reasons instead. `leaderboard.json` lists every episode's
replayed fingerprint, for the agents to compare with their receipts.

### Site

`just bench-site site/ ...` writes the pages people read: a season's
standings, its entries and their fidelity cards. The pages are plain files
with no script and no outside request, so any static host serves them.

```
just bench-site site/ --commitment season/commitment.json --gateway http://127.0.0.1:8640
just bench-leaderboard reveal.json site/<season>/ transcripts/*.jsonl
just bench-site site/ --leaderboard site/<season>/leaderboard.json --entries entries.json
```

- **During a season** the standings are the gateway's `GET /v0/scores`, and
  the page says they are live and not verified. Run the command on a timer.
  The site shows nothing the gateway does not already tell anyone: scores,
  never transcripts. `--scores <file>` takes a saved reply instead.
- **After the reveal** the standings are the verified leaderboard's. Each
  entry's page lists its episodes with their replayed fingerprints and links
  the transcripts.
- **One table per character, ascension and game mode**, ordered by win rate.
  Every row draws its 95% interval on one 0 to 100% axis. Rows are not
  numbered: two rows whose intervals overlap are not told apart.
- **Entries.** With `--gateway` the entries are the ones authors sent
  there (`GET /v0/entries`), checked again by the build. `--entries
  entries.json` is the operator's own file, the only source without a
  gateway; with one it adds to the gateway's entries and wins where both
  name an agent. `--token` (or `SPIRE_BENCH_READ_TOKEN`) is a private
  gateway's read token. An entry is, for an agent id, a
  `name`, `author`, `url`, `about`, `compute` (as the author declares it),
  and `kind`.
  - `kind` is `direct` for an agent that decides from the view, and
    `adapter` for one that rebuilds the game in its own engine and decides
    there (`ADAPTER-GUIDE.md`). An agent with no entry reads "not declared".
  - `cards` lists an adapter entry's fidelity cards, one per character and
    ascension: the JSON that `just bench-fidelity-card --json` wrote, as the
    author sent it. The build refuses a card whose rates, gap, p-value,
    bounds or verdict do not follow from its counts, or whose failure
    budget is not the season's. That checks the arithmetic and nothing
    else, so the page marks every card as reported by its author.
- An entry needs no source code on the operator's side. The author sends a
  profile and, for an adapter, a card.
- `site/<season>/board.json` holds the numbers the pages show, and
  `site/index.html` lists every season under `site/`.

**Behind a sign-in.** The pages are files, so whatever the host puts in
front of them gates the site. The site and the gateway are gated apart: a
reader signs in to the site, an agent reaches the gateway with its token,
and a private gateway ("Registration and entries") shows nothing without
one.

### SDK

`spire_bench.client` uses the standard library only: `SpireBench` (the HTTP
calls, with safe retries of `step`), `VecEnv` (n episodes stepped in one
request) and `random_action` (a random legal action).
`just bench-random-bot <token>` runs the random bot. `SpireBench.register`,
`entry`, `put_entry`, `put_card` and `entries` are the calls of
"Registration and entries"; `spire_bench.author` is their command line
(`just bench-register`, `just bench-entry`).

## Open questions for review

1. ~~**Enemy move ids.**~~ Settled: hidden. A player can usually infer the
   move from the intent, but two moves can show the same intent, and then
   the id says more than the screen does. A client infers it
   (`ADAPTER-GUIDE.md`, section 4).
2. ~~**Second boss at high ascension.**~~ Settled: the game shows it from act
   entry (top-bar icon and map node), so `map.second_boss` is sent from then
   (GH #1662).
3. ~~**Explicit legal-action lists.**~~ Built: every observation carries
   `legal_actions[]`.
4. ~~**Error text.**~~ Built: errors carry a fixed `code`.
5. **Headless modelling choices** that differ from the real game and need a
   decision each. Both settled: the Crystal Sphere minigame is the client's
   (see above) and `Trial.DoubleDown` abandons the run, as in the game.
6. ~~**Intent-hiding effects.**~~ Settled: on v0.111.0 and v0.113 no
   power, relic, card, affliction, enchantment or modifier hides or alters an
   enemy's intent; the screen always draws the monster's next move
   (`NCreature.UpdateIntent` reads `Monster.NextMove.Intents`). The view sends
   what the screen draws: the type, for an attack the number shown
   (`AttackIntent.GetSingleDamage`) and the hit count, for a status intent
   the card count. `UnknownIntent` (the "?" icon) is never used. The one
   intent the screen hides, `HiddenIntent` (no icon, number or tooltip; only
   the Architect and test monsters), is dropped from the view, so it reads
   like a move with no intents. A later build that adds an intent-hiding
   effect reopens this.
7. ~~**Relic status.**~~ Built: `player.relics[].status` is the icon's
   state (`RelicModel.Status`): `normal`, `active` (pulsing while an effect
   is pending, as Venerable Tea Set after a rest site) or `disabled` (greyed
   out once used up), beside the `counter` the icon draws (GH #1882).
8. ~~**Encounter id.**~~ Built: `encounter_id` (combat decisions) is sent as a
   derived value. Every starting roster belongs to one encounter (checked on
   v0.111.0 and v0.113), so the id is exact and tells a bot nothing the
   screen does not; sending it saves every adapter the roster lookup.