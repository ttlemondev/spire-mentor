# Spire Bench: what the view hides

The referee shows what a player at the screen sees (`PROTOCOL.md`, "The view
contract"). This page lists what it withholds, and for each thing what the
observation still says about it. An agent that rebuilds an engine state from
the view (`LOADER.md`) fills exactly these, and must not contradict the
constraints.

`hidden-state.json` is the same list for programs. A test fails when a path
the view hides (the `hidden` list of `view-schema/<build>.json`) has no entry
here, or when an entry names a field the view does not have.

## The list

**How to fill** is one of:

- **fresh**: the observation says nothing. Make a new one from the fill seed.
- **sample**: the observation gives the contents or the bounds. Sample within
  them from the fill seed.
- **infer**: earlier observations decide it, wholly or in part. Carry what
  they showed forward; sample only what they left open.

| Id | Hidden | Paths the view withholds | What the observation fixes | Fill | Needs earlier observations |
|---|---|---|---|---|---|
| `rng` | Every random stream: its seed and how many draws it made | `rng` | Nothing. | fresh | no |
| `draw_order` | The order of the draw pile | `draw_pile[].index` | The pile's cards (`draw_pile[]`, sent sorted by content) and its size. `draw_pile_top[]` and `draw_pile_bottom[]` are positions the player was shown: keep them. | sample | no |
| `enemy_moves` | An enemy's move log, its forced next move and the id of its current move | `enemies[].ai`, `enemies[].move_state`, `dead_enemies[].ai`, `dead_enemies[].move_state`, `removed_enemies[].ai`, `removed_enemies[].move_state` | The move it will make next shows as `enemies[].intents[]`. The moves before it showed as intents in earlier observations of the fight. | infer | yes |
| `enemy_private` | Counters a monster keeps to itself: the bot the Fabricator built last, the Knowledge Demon's curse count | `enemies[].fabricator_last_spawned`, `enemies[].curse_of_knowledge_counter`, `dead_enemies[].fabricator_last_spawned`, `dead_enemies[].curse_of_knowledge_counter`, `removed_enemies[].fabricator_last_spawned`, `removed_enemies[].curse_of_knowledge_counter` | Each is the count or the result of moves the monster made in view: the bot appeared on the board, the curse arrived in a pile. | infer | yes |
| `future` | What has not been shown yet: room contents, rewards, shop stock, event outcomes, the next act | none (never sent) | The map's room types and the act's boss. Nothing else. | sample | no |
| `pools` | The relics, cards and potions the run can still give, and the odds counters that move with each reward | none (never sent) | Everything the run has shown as owned or offered: the deck, the relics, the belt, each reward and shop screen. | infer | yes |

Two more paths are left out of the view without hiding anything: `map.type`
and `map.context` repeat top-level fields.

## Text

A loader's engine need not hold the game's English. The fields named `name`,
`description`, `title`, `label`, `act_name`, `event_name`, `text`,
`enchantment` and `affliction` are for people and language models; no check
compares them, and every fact in them is in the view as data (an
enchantment is `enchantment_id`).

## Order that says nothing

`draw_pile` is sent in an order that carries no information: the positions
the player was shown first and last (`draw_pile_top`, `draw_pile_bottom`),
the rest sorted by each card's whole JSON text. Another engine cannot
reproduce that sort, so the checks compare `draw_pile` as a set of cards
and `draw_pile_top` and `draw_pile_bottom` position by position.

## What a step can change at random

The one-step check (`LOADER.md`) steps a loaded state and compares it with
the next observation. A step that used hidden state the loader sampled can
differ from the real game without a loader bug. For such a step:

- `hand`, `draw_pile`, `discard_pile`, `exhaust_pile` and `play_pile` are
  compared by size, and together by content: a card may be in another pile
  than in the real game, but none may be lost, added or changed.
- `draw_pile_top` and `draw_pile_bottom` are not compared.
- Everything else is compared as it is. A difference there is reported
  apart and does not fail the check, because a drawn card can act when it is
  drawn.

A step onto a new screen is never compared: a reward, a room or the next
fight is `future` until it opens.

## Open

- Whether the observation plus the loader's own carry is always enough for
  `enemy_private` and `pools` is untested by a real loader. The reference
  loader (`LOADER.md`) loads fights without a carry and takes an enemy's
  move from its shown intents; it has not met the Fabricator or the
  Knowledge Demon, and it loads no reward or shop screen.

What the reference loader found the view leaves open. None of these is in
the list above yet, because each is public in the game and only missing or
ambiguous in the view:

- **The fight's past.** The game keeps a history of the fight (cards played,
  drawn, exhausted, hits taken) and about 45 cards, powers and relics read
  it. The view shows counts of it under `player` (`cards_played_this_turn`,
  `cards_drawn_this_combat` and twelve more), and the reference loader
  writes history entries that add up to them. Since view 0.5 five more
  counts are there, for the six cards that had none: Osty's attacks this
  turn (Flatten, Rattle), stars gained this turn (Radiate), Doom applied
  this turn (Death's Door), Lightning channeled this fight (Voltaic) and
  energy spent this turn (Helix Drill). The counts do not say which card
  an entry was. Five readers ask that: Fetch (was this Fetch played this
  turn?), and four that ask at the start of a turn about the turn before,
  so at a decision the turn they will ask about is the one being played:
  Bolas, Thrumming Hatchet and Bounce (was this card played?) and History
  Course (which Attack was played last?). Since view 0.6 a pile card says
  so itself (`played_this_turn`, `last_attack_played_this_turn`). A played
  card that left the piles has no mark, and of the turns before this one
  the view still shows totals only. Emotion Chip asks the same way
  whether HP was lost, which `player.hp_lost_this_turn` shows; no fight
  with Emotion Chip was loaded, so that one is read from the game's code
  and untested.
- **A power's own count.** 40 powers keep private data. Most of it lives
  only while a card is played, and most of the rest shows as the power's
  counter. Since view 0.5 Void Form's count of the cards played this turn
  and Hellraiser's of its auto-plays this turn show under the power's
  `vars`. Dampen's casters and the upgrades it took from cards show since
  view 0.4 (`casters`, `dampened`).
- **Who applied a power**, when that enemy has left the board. 15 powers
  read it (Constrict ends when the enemy that applied it dies). Since view
  0.4 a power names the live enemy that applied it (`applied_by`). An
  applier that is dead or gone is not named.
- **Moves that look alike.** Two moves of one monster can show the same
  intents (the Cubex Construct). Which one it is falls under `enemy_moves`.
- **How long a cost change of nothing lasts.** A card shows that its cost
  was changed (`stable_cost` and its neighbours) even when the change adds
  up to nothing; the four costs then say nothing of when it ends.
