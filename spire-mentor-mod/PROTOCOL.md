# Spire Mentor wire protocol (v5.4 / language; v5.3 / HUD numbers; v5.2 / brain; v5.1 / coach 2; v5 / coach; v3 = advisor mode; v2 = phase 1b)

Newline-delimited JSON over a single-client TCP socket on `127.0.0.1:<port>`
(default `9002`, see `SpireMentor.conf`). One JSON object per line.

- **Game -> Agent**: state messages (`combat_action`, `map_select`, ...).
  Every state message that expects a reply carries a `request_id`
  (monotonically increasing string) injected by the server; the reply must
  echo it back as `request_id` for the server to accept it.
- **Agent -> Game**: action messages (`play`, `end_turn`, `choose`, ...).
- Only one request is in flight at a time. A reply whose `request_id`
  doesn't match the currently pending one is dropped.
- `game_over` and `run_complete` are **fire-and-forget notifications** --
  no `request_id`, no reply expected/accepted.
- `error` (new, phase 1b) is also a **fire-and-forget notification** -- see
  section 3a. It is always followed by a fresh re-send of the current
  decision message (a normal, request_id-bearing message) on the next
  iteration of whatever loop rejected the action.
- `ping` (`{"action":"ping"}`, case-insensitive, or legacy
  `{"type":"PING"}`) gets an immediate `{"type":"pong"}` reply, bypassing
  the request/reply correlation entirely.

This document supersedes any reference to `sts2-rl-agent/docs/PROTOCOL.md`
(that file does not exist in this repo).

## Phase 1b changes at a glance

- **Potions**: `potion` verb payload extended to `{slot, target_index?, discard?}`
  -- see section 4.
- **Multi-card select**: `card_select` now declares `min_count`/`max_count`
  (aliases of `min_select`/`max_select`) and `cancelable`; accepts
  `{"action":"choose","indices":[...]}` (new spelling, `indexes` also still
  accepted) and `{"action":"cancel"}` -- see section 3 (`card_select`) and 4.
- **Client-driven run start**: new `run_config`/`start_run` handshake, gated
  by the `client_run_config` config flag (default off) -- see section 3
  (`run_config`) and section 4 (`start_run`).
- **Stale-state guard**: every outbound message now carries a `state_id`
  (monotonically increasing integer); inbound actions may optionally echo it
  back -- see section 1 and section 4.
- **Structured errors everywhere**: a new `error` outbound message type --
  see section 3a.

---

## 1. Common envelope

**Every outbound state message** (including `game_over`/`run_complete`, but
not `pong`) carries these top-level fields in addition to its own
message-specific ones:

| Field | Type | Meaning |
|---|---|---|
| `type` | string | Message type discriminator (see section 3). |
| `seed` | string | `RunState.Rng.StringSeed`, `""` if no active run. |
| `act` | int | 1-based act number (`CurrentActIndex + 1`), `1` if no active run. |
| `floor` | int | `RunState.TotalFloor` (floor across the whole run), `0` if no active run. |
| `current_room` | string, optional | `RunState.CurrentRoom.RoomType` (`Monster`\|`Elite`\|`Boss`\|`Event`\|`Shop`\|`RestSite`\|`Treasure`\|`Map`); absent with no room. The Instinct advisor sets the grafted run's room from it on a deck-card screen (GH #1197). |
| `map_point_type` | string, optional | **New (GH #1917).** `RunState.CurrentMapPoint.PointType` of the map point the player stands on (`Unknown` for a `?`, `Monster`, `Elite`, `Boss`, `Shop`, `RestSite`, `Treasure`, `Ancient`); absent off the map. Unlike `current_room`, a `?` stays `Unknown` whatever room it rolled. |
| `room_count` | int, optional | **New (GH #1917).** `RunState.CurrentRoomCount`: the rooms opened at the current map point, `1` for the point's own room and `2` once an event's button starts a fight (`EnterCombatWithoutExitingEvent`). With `map_point_type`, the advisor adds Planisphere's heal entering a `?` point's first room (`Planisphere.AfterRoomEntered`, `CurrentRoomCount <= 1` from v0.111.0) to the run HP it freezes a fight at. Absent with no run. |
| `mod_version` | string | Spire Mentor mod version (e.g. `"0.1.0"`). |
| `game_version` | string | **New (GH #800).** The running game build, `"v<major>.<minor>.<patch>"` (`"v0.107.1"`, `"v0.111.1"` stable, `"v0.114.0"` beta): the game's own `ReleaseInfoManager.Instance.ReleaseInfo.Version` (its `release_info.json`), lower-case `v`, no leading zeros (`SimGameVersion` / `GameVersionFormat`). Falls back to `"v0.107.1"` when the game has no `release_info.json`; any other shape is sent as read (`v`-prefixed) rather than guessed at. **Absent means `v0.107.1`** -- every mod build before the field -- so a consumer must treat a missing field exactly like `"v0.107.1"`. The advisor builds its engine for this build (`realgame_adapter.envelope_game_version` -> the engine wire's `$.game_version`). A build the engine has no build of is sent as it is and played on the newest supported build that is not above it (`sts2_client.live_game_build`, `GameVersionFormat.EngineBuild`): a hotfix (`"v0.113.1"`) on its base build, a new beta (`"v0.115.0"`) on the newest build until it is ported. The advisor answers a build older than every supported one with an `advice` whose `note` names the build and the supported ones, plus `unsupported_game_version`, and no `best`/`options` (section 5). |
| `player_count` | int | **New (co-op, `docs/plans/2026-10-23-coop-multiplayer.md`).** Players in the run (`RunState.Players.Count`); `1` outside a run. In co-op (`> 1`) everything else in the envelope is still the **local** player's view, and the advice is for the local player only. Teammates' plays move the board between our messages, and the `rng` block is sent **empty** (shared streams are drawn by teammates, per-player streams are seeded by slot), which consumers already read as "this producer does not carry the run's dice". **Absent means `1`** -- every mod build before the field. |
| `run_state` | object | See below. Always present, degrades to defaults/empty collections if no run/player is active. |
| `state_id` | int | **New, phase 1b.** Monotonically increasing id, assigned fresh every time this envelope is built (`SimStateExtractor.ApplyEnvelope`/`SimProtocolHelpers.NextStateId`). See section 4's "stale-state guard" for how inbound actions may reference it. |
| `request_id` | string | Present on every message that expects a reply (everything except `game_over`/`run_complete`/`error`/`pong`); injected by the transport layer, not by the handler. |
| `map` | object | **New, 2026-08-02 run-level dialect audit.** The full act map graph (same object as `map_select`'s `map` field), attached by `ApplyEnvelope` to every **run-level** decision message (`event`/`rest_site`/`shop`/`card_reward`/`reward_screen`/`treasure`/`boss_relic`/`card_select`/`card_bundle`/`crystal_sphere`) while a run is active. Deliberately absent from `combat_action` (sent ~4x/s; the graph walk is per-screen cost) and from `error`/terminal messages. Before this field, every off-map decision (Neow, the act-start Ancient relic offer, pre-first-map screens) was answered map-blind on the live arm while the headless harness seeded the same view via `get_map`. |

### `run_state` object

| Field | Type | Meaning |
|---|---|---|
| `gold` | int | Player's current gold. |
| `hp` / `max_hp` | int | Player creature HP (also duplicated per-message where historically present, e.g. `combat_action.player.hp`). |
| `potions` | array | One entry per potion slot, in slot order, **including empty slots** -- see "Potion object" below. Fixes the old behavior of silently omitting empty slots. |
| `potion_slot_count` | int | Total number of potion slots (`Player.MaxPotionCount`). |
| `relics` | array | Every owned relic -- see "Relic object" below. |
| `master_deck` | array | The player's full deck (`Player.Deck.Cards`), in engine order -- see "Card object" below. |
| `is_last_act` | bool\|null | **New.** `CurrentActIndex` is the run's last act (`Acts.Count - 1`). With `awaiting_second_boss`, tells the advisor a boss fight is the run's LAST one, where the Rust run agent values only winning (`sts2_mcts::boss_win_carry`). `null` when there is no run. |
| `awaiting_second_boss` | bool\|null | **New.** The map has a second boss point (A10 DoubleBoss) and the player stands on the first boss node, so one more boss remains (Rust `RunState::awaiting_second_boss`). `null` when there is no run. |
| `game_mode` | string\|null | **New.** `RunState.GameMode`, lower-cased: `standard`, `daily`, `dread`, `blitz`, ... `null` when there is no run. The advisor rebuilds a Dread fight with the bosses' Dread moves (GH #1346), and a Blitz fight at its fight ascension: in Blitz `ascension` is the Blitz level 0..5 (GH #1347). |
| `dominion` | string\|null | **New.** A Dread run's act dominion as its model id entry (`KAISER_CRAB_DOMINION`), from `RunState.Dominion` (v0.113.0). `null` in any other run, on an older game build, and inside the act's boss room, where the game removes it. |
| `ascension` | int | Ascension level (0-10). |
| `character` | string\|null | Character `Id.Entry` (e.g. `"IRONCLAD"`), null if no active run. |
| `unlocked_epochs` | array\<string\>\|null | **New (GH #374).** The epoch ids this run's save has REVEALED — `RunState.UnlockState.ToSerializable().UnlockedEpochs`, falling back to `Player.UnlockState` when there is no run. C# prunes cards behind *un*revealed epochs out of every card pool (`CardPoolModel.GetUnlockedCards`), so a consumer that models epoch gating must invert this against its own epoch coverage; the raw revealed list is emitted rather than a locked list because C# carries epochs a consumer may not model (`Relic1-5`, `Silent1/3/4/6`, `Underdocks`, `Darv`, ...). **`null` means "could not determine", NOT "nothing revealed"** — an empty array is a legitimate `UnlockState.none`, so a consumer must not conflate them. Read from the RUN's unlock state, not `SaveManager.Instance.Progress`, per `UnlockState`'s own doc-comment: the latter can include epochs unlocked between a save and a load. |

---

## 2. Shared object schemas

### Card object

Used for `hand`, `draw_pile`/`discard_pile`/`exhaust_pile` contents,
`run_state.master_deck`, `card_reward.cards`, `card_select.cards`,
`card_bundle.bundles[].cards`, `shop` card/potion entries' nested `item`,
and `reward_screen` card-reward `reward` details. One shared serializer
(`SimStateExtractor.SerializeCard`) builds all of these, so the schema is
identical everywhere.

| Field | Type | Meaning |
|---|---|---|
| `id` | string | `CardModel.Id.Entry`. |
| `name` | string | Rendered title (includes the `+N` upgrade suffix the game itself shows). |
| `description` | string | Rendered card text for the current context (`GetDescriptionForPile`). |
| `cost` | int | `CardEnergyCost.GetWithModifiers(CostModifiers.All)` -- current cost with local + global (in-combat) modifiers folded in. For non-X cards this equals the headless wire's `cost` (`GetResolved()`), which the decomp defines as `Max(0, GetWithModifiers(All))`; for X-cost cards it is the base (0), NOT the captured X value. |
| `base_cost` | int\|null | The card instance's OWN cost: upgrade-adjusted base with its LOCAL modifiers applied and the global power hooks excluded -- `CardEnergyCost.GetWithModifiers(CostModifiers.Local)` (decomp `MegaCrit.Sts2.Core.Entities.Cards/CardEnergyCost.cs`). This is exactly what the sim engine stores in `Card.cost`, so state reconstruction prefers it and re-derives the globals from the powers on the same wire. `-1` = X-cost sentinel; null when the cost model is unreadable. Same semantics as headless `RunSimulator.BaseEnergyCost` -- NOT the canonical/printed cost. |
| `persistent_cost` | int\|null | What `base_cost` becomes once this turn's cost modifiers wear off -- the local modifiers re-folded from the permanent base (`GetWithModifiers(CostModifiers.None)`) skipping every `LocalCostModifierExpiration.EndOfTurn` one, mirroring the decomp's `CardEnergyCost.EndOfTurnCleanup()`. Null when it cannot differ from `base_cost` (no local modifiers, X-cost, canonical card). Distinguishes Stomp's "1 less per Attack this turn" (springs back at turn start) from Enlightenment's "costs 1 this combat" (doesn't). |
| `played_cost` | int\|null | What `base_cost` becomes the moment the card is PLAYED -- same re-fold skipping `LocalCostModifierExpiration.WhenPlayed`, mirroring `CardEnergyCost.AfterCardPlayedCleanup()`. The game's "costs N this turn" helpers are really `SetThisTurnOrUntilPlayed` (`EndOfTurn \| WhenPlayed`), so a consumer that only expires discounts at the turn boundary keeps a spent discount alive. Null when it cannot differ. |
| `stable_cost` | int\|null | The cost once BOTH transient edges have passed (re-fold skipping `EndOfTurn \| WhenPlayed`) -- tells a consumer whether a `(persistent, played)` pair came from one combined this-turn-or-until-played modifier or two independent ones. Null when it cannot differ. |
| `effective_cost` | int | **Authoritative for "what will be deducted".** `CardEnergyCost.GetAmountToSpend()` -- what the engine will actually deduct (handles X-cost cards, which report their owner's current energy here). |
| `star_cost` | int\|null | The card's current **star** cost (`CardModel.CurrentStarCost`: base star cost with its temporary star costs applied, the global `Hook.ModifyStarCost` effects excluded -- the star twin of `base_cost`). Null for a card with no star cost (`BaseStarCost < 0` -- every card but the Regent star cards) and for X star cost. `SetToFreeThisTurn` (Splash, Discovery, Infernal Blade, the generative potions) zeroes it along with the energy cost, which is what makes a generated Regent star card playable by a star-less character. |
| `persistent_star_cost` | int\|null | What `star_cost` becomes once this turn's temporary star costs wear off (`CardModel.GetStarCostThisCombat()`). 0 means star-free for the rest of the combat (`SetToFreeThisCombat`: Touch of Insanity); `star_cost` 0 with a positive value here is the this-turn rider. Same null cases as `star_cost`. |
| `costs_x` | bool | Whether this is an X-cost card (`CardEnergyCost.CostsX`). |
| `type` | string | `CardType`: `Attack`\|`Skill`\|`Power`\|`Status`\|`Curse`\|`Quest`. |
| `rarity` | string | `CardRarity`: `Basic`\|`Common`\|`Uncommon`\|`Rare`\|`Curse`\|`Status`\|`Event`\|`Quest`\|`Ancient`. |
| `target_type` | string | `TargetType`: `None`\|`Self`\|`AnyEnemy`\|`AllEnemies`\|`RandomEnemy`\|`AnyPlayer`\|`AnyAlly`\|`AllAllies`\|`TargetedNoCreature`\|`Osty`. |
| `upgrade_level` | int | `CurrentUpgradeLevel` (0 = not upgraded). |
| `is_upgradable` | bool | Whether another upgrade is available. |
| `is_removable` | bool | `CardModel.IsRemovable` (`!Keywords.Contains(Eternal)`) -- the game's own verdict on whether the card can appear on a removal screen, which is the ONLY filter `CardSelectCmd.FromDeckForRemoval` applies. Clients building a per-deck-card removal action set must use this rather than reconstructing it from the id plus `enchantment`: the keyword set it reads is not otherwise on the wire (GH #592). |
| `upgraded` | bool | **Only present (as `true`) if upgraded** -- legacy field, kept for backward compatibility; prefer `upgrade_level`. |
| `exhaust` / `innate` / `retain` / `ethereal` | bool | Keyword flags (from `CardModel.Keywords`, which already folds in hook-granted keywords like Hex-applied Ethereal). |
| `will_exhaust` | bool | `ExhaustOnNextPlay` -- a one-off exhaust flag independent of the `exhaust` keyword. |
| `will_retain` | bool | `ShouldRetainThisTurn` -- single-turn retain, independent of the `retain` keyword. |
| `tinker_time_rider` | string, optional | Since spire-mentor#63, Mad Science only: C# `MadScience.TinkerTimeRider` by enum name (`Sapping`, `Curious`, `Improvement`, ...). Without it a rebuilt Mad Science loses its rider effect. Absent from older mods. |
| `is_curse` / `is_status` | bool | `type == Curse` / `type == Status`. |
| `pile` | string\|null | Which pile currently contains this card instance (`PileType`), null if untracked/not in a pile. |
| `stats` | object\|null | The card's `DynamicVars` as lowercased name -> `(int)BaseValue` (e.g. `{"damage": 9, "block": 5}`) -- the instance's CURRENT base stats (post-upgrade, post-enchantment, post-permanent-growth like Rampage). Twin of the headless `RunSimulator.SerializeCombatCard` `stats` block; the client maps `damage`/`block` onto the engine's `base_damage`/`base_block`. Null when the card has no dynamic vars. |
| `enchantment` | string | **Only present when enchanted.** Canonical `EnchantmentModel.Id.Entry` (e.g. `"NIMBLE"`); the engine resolves it via `EnchantmentId::from_wire_name` (case/punctuation-insensitive). |
| `enchantment_amount` | int | **Only present when nonzero.** `EnchantmentModel.Amount` -- the stack size (Nimble/Sharp's whole payload). Absent means one stack. |
| `affliction` | string | **Only present when afflicted.** The C# affliction class name (`"Bound"`, `"Tainted"`, ...). |
| `affliction_stacks` | int | **Only present with `affliction`.** `AfflictionModel.Amount`. |
| `playable` | bool | **Only present when serialized with legality** (currently: `combat_action.hand` only). `CardModel.CanPlay()`. |
| `unplayable_reason` | string\|null | **Legality-only.** Raw `UnplayableReason` flags as text (e.g. `"EnergyCostTooHigh"`, `"BlockedByHook, HasUnplayableKeyword"`), null if playable. |
| `valid_target_indices` | int[] | **Legality-only.** Indices into `enemies[]` that are legal targets for this card, computed via `CardModel.IsValidTarget`. Only populated for `target_type == "AnyEnemy"` (that's the only target type `play`'s `target_index` is used for); empty array otherwise. |

### Relic object

| Field | Type | Meaning |
|---|---|---|
| `id` | string | `RelicModel.Id.Entry`. |
| `name` | string | Rendered title. |
| `description` | string | Rendered dynamic description. |
| `rarity` | string | `RelicRarity`: `None`\|`Starter`\|`Common`\|`Uncommon`\|`Rare`\|`Shop`\|`Event`\|`Ancient`. |
| `counter` | int\|null | The relic's UI counter badge value (`RelicModel.DisplayAmount`), null if this relic doesn't show one (`ShowCounter == false`). Covers every relic with a visible counter (Pen Nib, Nunchaku, Girya, Pumpkin Candle, ...) generically via the same public API the game's own UI badge uses -- not a hardcoded per-relic list. Read as it is once the relic's one-second activation flash ends (`_isActivating` cleared for the read): during it about twenty relics (Joss Paper, Pen Nib, Kunai, ...) show their threshold, not their count. A few counter-less once-per-combat latches are sent here too: Vambrace, Ruined Helmet, Permafrost, Centennial Puzzle and (since GH #1906) Throwing Axe as 1 when spent, Unsettling Lamp as 2 (the engine's "finished"); and the once-per-run Lizard Tail as 1 once used (GH #1906). |
| `stack_count` | int | For stackable relics (e.g. Circlet). |
| `is_wax` | bool | Wax Choker mechanic. |
| `is_melted` | bool | Melt mechanic. |
| `status` | string | **New (GH #1906).** The icon's state, `RelicModel.Status` lowercased: `normal`\|`active`\|`disabled`. Active pulses while an effect is pending (Venerable Tea Set's +2 Energy), disabled greys out a used-up relic. Same key and values as the headless host. **Absent** in mod builds before the field. |
| `max_hp` | int | **New (GH #1522). Only on `WUPPY` (v0.113.0+).** The relic's saved `Wuppy.MaxHp` (30 or 60). Its saved `CurrentHp` is `counter`. The headless host sends the same value as `vars.MaxHp`. **Absent** on every other relic and in mod builds before the field. |

### Potion object (potion slot)

Empty slots are represented explicitly now (not omitted):

| Field | Type | Meaning |
|---|---|---|
| `slot` | int | Slot index. |
| `empty` | bool | `true` if this slot has no potion. |
| `id` | string | *(non-empty only)* `PotionModel.Id.Entry`. |
| `name` | string | *(non-empty only)* Rendered title. |
| `description` | string | *(non-empty only)* Rendered dynamic description. |
| `rarity` | string | *(non-empty only)* `PotionRarity`: `None`\|`Common`\|`Uncommon`\|`Rare`\|`Event`\|`Token`. |
| `usage` | string | *(non-empty only)* `PotionUsage`: `None`\|`CombatOnly`\|`AnyTime`\|`Automatic`. |
| `can_use` | bool | *(non-empty only)* `usage != "Automatic"`. |
| `target_type` | string | *(non-empty only)* Same `TargetType` enum as cards. |
| `requires_target` | bool | *(non-empty only)* `target_type == "AnyEnemy"`. Clients should key off THIS field, not `target_type`: `AnyEnemy` is the only target type for which the `potion` verb's `target_index` is consumed; every other type (`Self`, `AllEnemies`, `RandomEnemy`, `AnyPlayer`, `AnyAlly`, ...) auto-targets and `target_index` is ignored. |

### Power object

Used for `player.powers` and each creature's `powers`.

| Field | Type | Meaning |
|---|---|---|
| `id` | string | `PowerModel.Id.Entry`. |
| `name` | string | Rendered title. |
| `amount` | int | Current stack amount. |
| `display_amount` | int | `PowerModel.DisplayAmount` -- the player-facing (and, for Counter powers like Slow/WitheringPresence, the actually-scaling) value; `amount` is only the stack count for those. |
| `vars` | object\|null | The power's `DynamicVars` as `{name: (int)BaseValue}` (e.g. CrimsonMantle/Inferno `{"SelfDamage": n}`, Thievery `{"Gold": n}`) -- the per-instance accumulators neither `amount` nor `display_amount` describes. Emitted for EVERY creature's powers (player, enemies, pets), same as the headless twin `RunSimulator.PowerVars` since the 2026-08-02 wire-completeness round (enemy powers were player-only there before). Null when the power has no vars. Since GH #989 Skittish also carries `HasGainedBlockThisTurn` (0/1, its once-a-turn latch, from the public getter) and Surrounded `Facing` (0 Right, 1 Left, which crab arm is behind the player), though neither is a DynamicVar. Since GH #1906 Painful Stabs on a Test Subject also carries `ExtraMultiClawCount` (the monster's private `_extraMultiClawCount`, the extra MULTI_CLAW hits grown so far), as the host does. |
| `applier` | string (optional) | Co-op (GH #1004): the `net_id` of the player who applied the power (`PowerModel.Applier.Player`), as the board names players. Absent when no player applied it (a monster, a relic, the game). A teammate's Flanking, Knockdown and Tag Team help every player but the one who applied them. |
| `player_target` | string (optional) | Co-op (GH #992): the `net_id` of the teammate an `ImitationLearningPower` copies (its `PlayerTarget`; v0.111.0). Absent on every other power (the mod checks the type name before reading it). The hint adapter turns it into that power's `applier_seat`. |
| `target` | string (optional) | Co-op (GH #1813): the `net_id` of the player an instanced monster power belongs to (`PowerModel.Target.Player`): each of The Insatiable's per-player `SandpitPower`s, Aeonglass's `WitheringPresencePower`s, Gremlin Merc's `ThieveryPower`. Absent when the power targets no player. The hint adapter turns it into that power's `applier_seat` when no player applied the power. |
| `type` | string | `PowerType`: `Buff`\|`Debuff` (etc). |
| `description` | string | Rendered hover-tip description text. |

### Creature object (enemies / pets)

Used for each entry in `combat_action.enemies` and `combat_action.pets`.

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Monster `Id.Entry`, or character `Id.Entry` if this creature is a player. |
| `name` | string | Rendered display name. |
| `side` | string | `CombatSide`. |
| `is_player` / `is_monster` | bool | |
| `is_alive` | bool | |
| `is_hittable` | bool | |
| `hp` / `max_hp` / `block` | int | |
| `slot_name` | string\|null | Positional slot identifier. |
| `slot` | int\|null | Index of `slot_name` in the encounter's slot order, the order the board is sorted in (GH #1838). |
| `powers` | Power[] | See above. |
| `next_move_id` | string\|null | **Monster only.** The telegraphed move's `MoveState.Id`. |
| `intents` | Intent[] | **Monster only. Full multi-intent** -- every intent in the telegraphed move, not just the first (fixes the old Intents[0]-only truncation). |
| `move_history` | string[] | **Monster only.** Up to the last 5 move IDs this monster has actually performed this combat (from `CombatManager.Instance.History`), oldest first -- lets an agent detect repeated/telegraphed patterns. |
| `fabricator_last_spawned` | string | **Fabricator only, absent until it has spawned.** Reflection export of the private `Fabricator._lastSpawned` (Fabricator.cs:37) as the bot's canonical `MonsterModel.Id.Entry` (`ZAPBOT`\|`STABBOT`\|`GUARDBOT`\|`NOISEBOT`). The next `SpawnBot` pool excludes this kind; without the field a reconstruction can only infer it from the highest-uid living bot, which is unrecoverable once that bot died. Same field on the headless wire (`RunSimulator.AppendMonsterHiddenState`). |
| `curse_of_knowledge_counter` | int | **Knowledge Demon only.** Reflection export of the private `KnowledgeDemon._curseOfKnowledgeCounter` (KnowledgeDemon.cs:66), 0..3 -- indexes the curse card set and the Disintegration damage table (6/7/8) and gates `CURSE_OF_KNOWLEDGE` re-entry at 3. Same field on the headless wire. |

### Intent object

| Field | Type | Meaning |
|---|---|---|
| `kind` | string | Concrete intent class name (e.g. `SingleAttackIntent`, `MultiAttackIntent`, `BuffIntent`, `DebuffIntent`, `DefendIntent`, `HealIntent`, `EscapeIntent`, `SummonIntent`, `StunIntent`, ...). |
| `intent_type` | string | `IntentType`: `Attack`\|`Buff`\|`Debuff`\|`DebuffStrong`\|`Defend`\|`Escape`\|`Heal`\|`Hidden`\|`Summon`\|`Sleep`\|`Stun`\|`StatusCard`\|`CardDebuff`\|`DeathBlow`\|`Unknown`. |
| `title` | string\|null | Rendered intent title (from the game's own hover-tip). |
| `description` | string\|null | Rendered intent description text (magnitude for buffs/debuffs/heals/etc is baked into this text by the game itself, since only attack intents expose a structured numeric field). |
| `damage` | int | **Attack intents only.** Single-hit damage (`AttackIntent.GetSingleDamage`, already includes Strength/hook modifiers). |
| `hits` | int | **Attack intents only.** Repeat count (`AttackIntent.Repeats`, floored at 1). |
| `total_damage` | int | **Attack intents only.** `damage * hits`. |
| `base_damage` | int | **Attack intents only, absent when the move has no `DamageCalc`.** The move's per-hit number before Strength, Weak and other modifiers (`(int)AttackIntent.DamageCalc()`), what the bestiary prints. The shown `damage` floors at 0 under heavy Strength loss and then hides it; a rebuild takes this as the intent's base (`base_amount` on the engine wire). Same field on the headless wire (GH #1708, #1709). |

### Orb object

Used for `combat_action.orbs` (Defect only; empty array otherwise).

| Field | Type | Meaning |
|---|---|---|
| `index` | int | Position in the orb queue. |
| `id` | string | Orb `Id.Entry` (`LightningOrb`\|`FrostOrb`\|`DarkOrb`\|`PlasmaOrb`\|`GlassOrb`). |
| `name` | string | Rendered title. |
| `passive_value` | decimal | Passive-trigger magnitude. |
| `evoke_value` | decimal | Evoke magnitude. |

---

## 3. Outbound message types

All of these carry the common envelope (section 1) in addition to the
fields listed below.

### `combat_action`

Sent once per card-play decision (~4x/s during combat).

| Field | Type | Meaning |
|---|---|---|
| `player.hp` / `max_hp` / `block` / `energy` / `max_energy` | int | |
| `player.powers` | Power[] | |
| `player.unblocked_hits_this_combat` | int | **New (GH #989).** The hits that took our HP this combat (`DamageReceivedEntry` with unblocked damage): Tear Asunder's hit count. |
| `player.powered_hits_this_turn` | `{enemy, hits}`[] | **New (GH #989).** Our powered hits (`IsPoweredAttack`) on each enemy this turn, `enemy` being its place in `enemies`; enemies we did not hit are left out. A teammate's Gang Up counts them. |
| `player.cards_exhausted_this_combat` | int | **New.** The cards we exhausted this combat (`CardExhaustedEntry` with us as the actor). A Midnight entering combat starts cheaper by every player's. |
| `player.cards_exhausted_this_turn` | int | **New (GH #989).** The cards we exhausted this turn: Evil Eye blocks twice and Forgotten Ritual gives energy after one. |
| `player.card_block_gains_this_turn` | int | **New (GH #989).** Block gains from our card plays this turn (`BlockGainedEntry` with a `CardPlay` of ours): Unmovable doubles a card's block only while there are fewer than its amount. |
| `player.discards_this_turn` | int | **New (GH #1906).** The cards we discarded this turn (`CardDiscardedEntry` with us as the actor): Memento Mori's multiplier. |
| `player.cards_drawn_this_combat` | int | **New (GH #1906).** The cards we drew this combat (`CardDrawnEntry` with us as the actor): Murder's multiplier. |
| `player.cards_generated_this_combat` | int | **New (GH #1906).** The cards generated for us this combat (`CardGeneratedEntry` whose `Creator` is us): Supermassive's multiplier. |
| `player.card_plays_finished_this_combat` | int | **New (GH #1907).** Our card plays that finished this combat (`CardPlaysFinished` whose card is ours), auto-plays included: Gold Axe's multiplier. Whispering Earring's turn-1 auto-plays finish before the first screen. |
| `player.extra_turns_taken_this_combat` | int | **New (GH #812).** Extra turns we took this combat (PaelsEye, v0.111.0 Ambergris): `PlayerCombatState.TurnNumber - RoundNumber`, which an extra turn advances only for the players taking it. The turn-number gates (BagOfPreparation, Lantern, the turn-1 Innate floor) read round + this. Usually 0. |
| `player.cards_played_this_turn` | int[5] | Player card plays started this turn, bucketed by card type in the Rust engine's `CardType::index` order (`Attack, Skill, Power, Curse, Status`). Feeds mid-turn ShouldPlay gates (Ringing / Normality / Sloth) in the client's rebuilt search state. |
| `player.shivs_played_this_turn` | int | Since spire-mentor#63: our Shivs finished this turn, counted as C# `PhantomBladesPower` counts them (`CardPlaysFinished` tagged `CardTag.Shiv`). Phantom Blades gives only the turn's first Shiv its bonus, so a rebuilt board without the count pays it again. Absent from older mods. |
| `hand` | Card[] | **With legality** (`playable`/`unplayable_reason`/`valid_target_indices` populated). |
| `draw_pile` / `discard_pile` / `exhaust_pile` | Pile object `{type, count, cards: Card[]}` | Full contents, engine order. **Draw pile index 0 is the next card that will be drawn** (verified against `CardPile`/`CardPileCmd.Draw` in the v0.107.1 decomp). |
| `draw_pile_count` / `discard_pile_count` / `exhaust_pile_count` | int | Legacy count-only fields, kept alongside the full piles above. |
| `enemies` | Creature[] | |
| `orbs` | Orb[] | Defect only, empty otherwise. |
| `orb_capacity` | int | |
| `pets` | Creature[] | Necrobinder's Osty (and any other pet), empty otherwise. |
| `potions` | Potion[] | One entry per slot, including empty slots (see Potion object). |
| `available_actions` | string[] | `["PLAY","END_TURN"]` plus `"POTION"` iff any potion slot has `can_use=true`. |
| `round` | int | `CombatState.RoundNumber`. |
| `room_type` | string | The live `RunState.CurrentRoom.RoomType` (`Monster`\|`Elite`\|`Boss`\|`Event`\|...), same enum string the headless `RunContext` emits as `context.room_type`. The client maps `"Elite"` onto the engine's `is_elite` flag (an eval-net feature). Defaults to `"Combat"` when no room is known. |
| `encounter_id` | string, optional | The fight's `CombatState.Encounter.Id.Entry` (e.g. `"TUNNELER_WEAK"`); absent when the fight has no encounter model. The Instinct advisor names the grafted run's encounter with it (the student reads it, GH #1197); an event fight's id (`PUNCH_OFF_EVENT_ENCOUNTER`) stages that event fight (GH #1477). In-combat screens carry it on their embedded `combat` board. |
| `allies` | object[] | **New (co-op phase 3).** One entry per OTHER player in the run, as this peer simulates them; empty in single-player. Each: `character` (string id), `hp` / `max_hp` / `block` (int), `is_dead` (bool), `energy` / `max_energy` (int), `powers` (Power[]), `hand` (Card[], serialized without legality), `ended_turn` (bool, `CombatManager.IsPlayerReadyToEndTurn`); since the co-op replay fields also `net_id` (string), `draw_pile` / `discard_pile` / `exhaust_pile` / `play_pile` (Pile, as ours), `relics` (Relic[]) and `stars` (int), and `player.net_id` names us; since the teammate-orbs fix also `orbs` (Orb[]) and `orb_capacity` (int), as ours (Chaos channels orbs for any character). Since GH #989 also `unblocked_hits_this_combat`, `powered_hits_this_turn` and `cards_played_this_turn`, as ours (a teammate's Ripple Basin and Juggling count their Attacks), and since Midnight's fix `cards_exhausted_this_combat`, as ours, and since the fresh-recording fixes `cards_exhausted_this_turn` and `card_block_gains_this_turn`, as ours, and since GH #812 `extra_turns_taken_this_combat`, as ours, and since GH #1906 `discards_this_turn`, `cards_drawn_this_combat` and `cards_generated_this_combat`, as ours, and since GH #1907 `card_plays_finished_this_combat`, as ours. Since GH #1017 also `pets` (Creature[], as ours: a Necrobinder teammate's Osty). Every peer runs every player's draws, so the teammate's hand is real data even though the game's UI only shows its size. Monster attacks hit every player (`TargetingAllOpponents`), so `enemies[].intents` damage is already ours. **Absent** in every mod build before the field. A teammate whose entry fails to read is still sent, minimal (`character`, `hp`, `max_hp`, `block`, `is_dead`, `net_id`): an `AnyAlly` play names its teammate by `allies[]` index (GH #1017), so no entry may go missing. |
| `player.stars` | int | **Regent only** (same condition as headless `RunSimulator.CombatPlayState`: `pcs.Stars >= 0` and character `REGENT`). The star economy for star-cost cards; the client hoists it to the headless dialect's top-level `stars`. |

### `map_select`

Sent once per map screen.

| Field | Type | Meaning |
|---|---|---|
| `nodes` | array | `{index, type, row, col}` per **immediately reachable** next node (unchanged addressing -- `choose`'s `index` still refers into this array). |
| `map` | object | **New.** Full act map graph: `{row_count, col_count, current:{col,row}|null, boss:{col,row}|null, visited:[{col,row}], nodes:[{col,row,type,children:[{col,row}]}]}` covering every point in the act (not just the next hop), with `children` as the edge list. Computed once per map screen, never per combat decision. |

### `card_select`

Deck upgrade/transform/enchant/hand-selection prompts (via `ICardSelector`).
This is also how **hand-select** modalities (Armaments upgrade-1,
Burning Pact exhaust-1, Gambler's Brew discard-N, etc) reach the wire: the
game's `CardSelectCmd.FromHand`/`FromHandForDiscard`/`FromHandForUpgrade`
all bypass the in-place `NPlayerHand` UI and call
`SimCardSelector.GetSelectedCards` directly whenever a selector is
installed (which it always is, for the run's lifetime), so there is no
separate "hand_select" message type.

| Field | Type | Meaning |
|---|---|---|
| `cards` | Card[] | Each card object plus `index` (position in this selection's option list). No legality fields. |
| `min_select` / `max_select` | int | |
| `min_count` / `max_count` | int | **New, phase 1b.** Aliases of `min_select`/`max_select`, additive. |
| `cancelable` | bool | **New, phase 1b.** The game's own skip flag for this selection: `CardSelectorPrefs.Cancelable` / the `canSkip` argument, captured by the mod's `CardSelectCmd` prefix (`SimCardSelectContext.Cancelable` in `MainFile.cs`). Only when no entry point was captured does it fall back to `min_select <= 0`. It is NOT implied by `min_select`: `CardSelectCmd.FromChooseACardScreen` always calls the selector with `(cards, 0, 1)`, so Toolbox and Knowledge Demon (which take its default `canSkip: false`) arrive as `min_select:0, cancelable:false` -- a mandatory choice. See "cancel" in section 4 for what a skip on such a screen gets. |
| `pending_enchantment` | string \| null | **New, 2026-11-15 (GH #574).** On a deck-enchant select (`prompt_key: "TO_ENCHANT"`, opened by `CardSelectCmd.FromDeckForEnchantment`), the enchantment the pick will stamp, as the model's `Id.Entry` (UPPER_SNAKE: `"GOOPY"`, `"PERFECT_FIT"`, `"SWIFT"`): the same id the training lanes read from `RunManager.pending_enchantment`. `null` on every other select. Not to be confused with a card's own `enchantment` field, which names an enchantment that card ALREADY carries. The advisor-mode grid reads it off the open `NDeckEnchantSelectScreen`; the autoplay selector and the AI partner from the `FromDeckForEnchantment` call's `enchantment` argument. **Absent** on mod builds before the field, and on the two `card_select` producers that never open an enchant screen: the advisor-mode hand select (`NPlayerHand`) and the Sts2Headless oracle. A client may read absent there as unknown. Such builds still name the enchantment in `source_model` on these screens (with `source_kind: "enchantment"` where that is sent), because the enchantment is the entry point's first model argument. A client may fall back to that, as `realgame_ppo` does. |
| `selected_count` | int | **New, 2026-11-09 (#1206).** Advisor-mode grid screens only (`NCardGridSelectionScreen` describer): how many cards this screen already has selected. `cards` never lists them. Most grids ask only "confirm" once a card is selected. An "up to N" combat pile pick (`screen: "NCombatPileCardSelectScreen"`, e.g. Neow's Fury) asks again after each pick while fewer than `max_select` are taken and cards remain. The advisor then continues its planned picks, or answers `{"action":"skip"}` to confirm what is taken. **Also the in-hand select (`screen: "NPlayerHand"`, GH #1770)** once its confirm is enabled (the minimum is met) while fewer than `max_select` are taken and cards remain in hand: an "any number" or "up to N" hand select (Gambler's Brew, Ashwater, Purity) asks again after each card instead of confirming the first; absent before the minimum is met. An answer to a select whose `max_select` is above 1 names its whole set in `advice.note` ("Replace 2: Defend, Defend"), pick 2+ "pick k of N". |
| `partial_count` | int | Since spire-mentor#64. The in-hand select (`screen: "NPlayerHand"`) while fewer cards than the minimum are taken: how many are. The screen's `cards` then hold only the remaining ones, and the select cannot be confirmed yet, which is why it is not `selected_count` (an older advisor reads that as permission to confirm). The advisor maps its planned set, less what the player took, onto the remaining cards. Absent at 0 and from older mods. |

If the option count is `<= min_select`, the mod auto-resolves without asking (unchanged from v1).

### `card_reward`

Post-combat card picks. Two producers (normal `ICardSelector` path and a
defensive `NCardRewardSelectionScreen` overlay fallback) now share the
same schema:

| Field | Type | Meaning |
|---|---|---|
| `cards` | Card[] | Each card object plus `index`. |
| `can_skip` | bool | Always `true`. |

### `card_bundle`

| Field | Type | Meaning |
|---|---|---|
| `bundles` | array | `{index, action:"pick_card_bundle", cards: Card[], enabled:true}` per bundle. |

### `crystal_sphere`

| Field | Type | Meaning |
|---|---|---|
| `options` | array | `{index, action:"divine_cell", x, y, enabled:true}` per hidden cell, plus a trailing `{index, action:"proceed", enabled:true}` if proceed is available. |
| `divinations_left` | int | The minigame's `DivinationCount`: reveals still to play. |
| `divinations_total` | int | The largest `divinations_left` the mod has seen on this screen: the reveals the screen opened with, unless the player had divined before the mod first looked. |
| `revealed` | array | `{x, y, item}` per cleared cell that shows an item, `item` one of `relic`, `potion`, `card`, `curse`, `gold`. Cleared cells with no item are implied (neither an option nor listed). A hidden cell's item is never sent. |

The last three are sent together, or not at all when the mod cannot reach the
minigame (an agent then falls back to the block order below). They only say
what a player can see on the screen.

A hidden cell that is not offered (not visible or not enabled) reads to the
digger as cleared and empty: safe, since it is never clicked, but it can weaken
the relic guarantee for that click. `revealed` is the game model's view — a
cleared cell whose `Item` is set — the same convention the sim uses.

If there are no hidden cells and no enabled proceed button, no message is sent (the handler waits for game animation instead).

The game enables proceed only once every divination is spent, and the mod
selects the Big tool (the game's default) before every reveal, which also undoes
a player's switch to Small, so a `divine_cell` clears that cell and its eight
neighbours (Big tool only). The reference agent
(`sts2-pycli/python/crystal_sphere_policy.py`) proceeds whenever proceed is
offered and otherwise divines the digger's cell, which reads `revealed` and the
divination counts; without those three fields, or when the digger fails, it
divines the next centre of the fixed column-first block order (GH #872,
`CrystalSpherePick.cs`). The reply is unchanged: a `choose` of one option index.

F7 in Advisor mode asks the same question as `advice_for: "crystal_sphere"`
(this message plus the envelope) of an advisor with
`capabilities.crystal_sphere >= 1`, waits up to 3 s, and divines the cell
`advice.best.index` names. A `hand_back`, no reply, or an index that is not one
of the cells sent, and an advisor without the capability (never asked), all
get `CrystalSpherePick`'s cell instead. Proceed is never asked: the mod clicks
it.

Proceed availability is re-evaluated for every (re-)send. A `choose` of the
proceed index when proceed is not enabled at the time the reply arrives (or
was not offered in the message being answered) gets `error:"invalid_index"`
and a fresh re-send; the disabled button is never clicked.

### `rest_site`

| Field | Type | Meaning |
|---|---|---|
| `options` | array | `{index, option_index, id, action:"rest_option", label, description, enabled}` per option. Only options the game currently allows (`RestSiteOption.IsEnabled`) are offered, so `enabled` is always `true`; advisor mode offers the same set. `index` numbers the offered options (what `choose` answers). **New, 2026-11:** `option_index` is the option's slot in `NRestSiteRoom.Options` (`RestSiteOption.Generate` order, minus options already taken), which a disabled option still occupies — e.g. HEAL 0, a disabled SMITH 1, DIG 2 — and equals the sim engine's `rest_option` idx. Older builds omit it; consumers fall back to the position. |

### `shop`

| Field | Type | Meaning |
|---|---|---|
| `options` | array | Index 0 is always `{index:0, id:"leave_shop", action:"leave_shop", ...}`; remaining entries are `{index, id:<action>, action:<action>, label, description, enabled, price, item?}` where `<action>` is `buy_card`\|`buy_relic`\|`buy_potion`\|`remove_card`\|`buy_item`\|`blitz_choice`. `item` (new, optional) is the full Card/Relic/Potion object for that slot when resolvable. `on_sale` (bool, `buy_card` only, new 2026-11-12) is `MerchantCardEntry.IsOnSale`; `price` is already the discounted one. |
| `stock` | array | **New 2026-11-12 (GH #1287).** Every merchant slot in shopfront order (`NMerchantInventory.GetAllSlots`), sold out or not: `{kind, label, price, stocked, affordable, on_sale?, item?, option?}`. `option` is the `options` index that buys the slot, present only when it can be bought now. The headless host lists the whole stock, so a client mirroring it addresses slots by this list. |
| `player_gold` | int | **New.** Also available via `run_state.gold`, duplicated here for convenience. |
| `purge_cost` | int | **New, optional.** Present iff a card-removal slot is stocked; its current price. |
| `blitz_choices_remaining` | int | **New (v0.113.0 Blitz), optional.** Present iff this is the Blitz merchant: how many more wares the player may take (`MerchantInventory.BlitzChoicesRemaining`). Its wares are `action:"blitz_choice"`, `price` 0, label `blitz:<kind>`, `item` = `{blitz_kind, cursed, rare, title, description}` (`blitz_kind` = the game's `BlitzMerchantEntryType`; `cursed` = the ware also adds a random Curse). Choosing one opens its own follow-up screen (a card reward, a deck pick, a relic). |

### `event`

| Field | Type | Meaning |
|---|---|---|
| `options` | array | `{index, id:"event_choice", action:"event_choice", label, description, enabled, event_id, text_key, relic_id, will_kill_player, is_proceed}` per option. `text_key` is the option's loc-key prefix (`EventOption.TextKey`, e.g. `"NEOW.pages.INITIAL.options.WINGED_BOOTS"`; its tail is the option's enum id). `relic_id` is `EventOption.Relic?.Id.Entry` for relic-granting options, `""` otherwise. `is_proceed` (bool, new 2026-11-12) is `EventOption.IsProceed`: the button that leaves a finished event (absent from older mods). |

A `choose` whose `index` is out of range, or names an option that has become
locked by the time the reply arrives, gets `error:"invalid_index"` and a
fresh re-send (like every other `choose` handler).

**The Fake Merchant (GH #873, #1607).** This event has no option buttons; its
room is a shopfront of six fake relics. It is asked as a `shop` message (see
`shop`), the shape the headless engine and host present: option 0 leaves
(`leave_shop`), options 1..n buy one stocked relic the player can afford
(`buy_relic`, with `price` and `item`), and the message adds `event_name:
"FAKE_MERCHANT"`, `player_gold` and `stock` (every relic slot, sold or not,
each buyable one naming its `option`). There is no removal and no
`purge_cost`; the prices are the rolled ones (no merchant discount applies in
an event room). After a purchase the shop is asked again until the agent
leaves or nothing is left to buy. Throwing a Foul Potion at the merchant is
not an option: no deployed policy plays out-of-combat potions, and a player
can still throw one themselves. Coach mode asks the same message, built by the
same code.

Before 2026-11-20 (mods up to 0.4.x) it was asked as a three-option `event`
(`FAKE_MERCHANT.options.BUY` / `THROW_FOUL` / `LEAVE`).

### `treasure`

| Field | Type | Meaning |
|---|---|---|
| `options` | array | `{index, id, action:"collect", label, description, enabled:true, relic}` per relic choice -- `relic` (new) is the full Relic object. |

### `boss_relic`

Same shape as `treasure`, `action:"pick_relic"`.

### `reward_screen`

| Field | Type | Meaning |
|---|---|---|
| `options` | array | `{index, id, action:"pick_reward", label, description, enabled, reward?}` per reward, plus an optional trailing `{index, id:"proceed", action:"proceed", enabled:true}`. `reward` (new, optional): a Card[] for `CardReward` (one entry per offered card), a Potion object for `PotionReward`, a Relic object for `RelicReward`, or `{amount}` for `GoldReward`. |

**Full-belt potion rewards (GH #1069).** A `PotionReward` that only a full belt blocks (no free slot, but no hook such as Sozu refuses it) is not a `pick_reward`. It comes as a group of `{index, id:"PotionReward", action:"potion_swap", label, description, enabled:true, reward, reward_button, discard_slot}` options, after the claimable rewards and before `proceed`: first `discard_slot: null` (label `"decline"`: leave it on the screen, never offered again on this screen), then one per belt slot `k` (label `"discard <POTION_ID>"`: discard the held potion in slot `k` with `PotionCmd.Discard`, the discard the game's potion popup offers, then claim the reward into the freed slot). `reward_button` numbers the blocked potion rewards, so two groups can be told apart. The group mirrors the engines' `potion_swap` decision (`RunAction::PotionSwap`, headless `potion_swap`): decline first, then slot order. A potion reward a hook refuses stays hidden, because no discard helps.

Proceed availability is re-evaluated for every (re-)send. A `choose` of the
proceed index when proceed is not enabled at the time the reply arrives (or
was not offered in the message being answered) gets `error:"invalid_index"`
and a fresh re-send; the disabled button is never clicked.

`RewardLabel` unchanged: `"gold:{amount}"` for gold, else the reward's C# type name (`CardReward`/`PotionReward`/`RelicReward`).

### `game_over`

Fire-and-forget, no `request_id`.

| Field | Type | Meaning |
|---|---|---|
| `result` | string | `"victory"` \| `"defeat"`. |
| `message` | string | Literal `"Game over"`. |
| `victory` | bool | **New in v5.1.** `result == "victory"`, as a bool (the advisor's run log reads it). |

**Advisor mode (new in v5.1 / coach 2).** The autopilot has always sent
`game_over`. Since v5.1 the mod also sends it in **Advisor mode**, once per
run, when the game-over screen comes up -- only to an advisor that advertised
`capabilities.coach >= 2` (section 5). It triggers the coach's death autopsy.
One latch per run covers both senders, so a mode change on the game-over
screen never sends it twice.

### `combat_ended` -- new in v5.1 / coach 2

Fire-and-forget, no `request_id`, common envelope. Sent in **Advisor mode**
once per combat when the fight ends, only to an advisor that advertised
`capabilities.coach >= 2`. It triggers the coach's fight recap.

| Field | Type | Meaning |
|---|---|---|
| `victory` | bool | The player creature is alive at combat end. `false` = the player died; the `game_over` that follows produces the feedback (the autopsy), not a recap. |
| `round` | int | The ending combat's `RoundNumber`. |
| `hp` / `max_hp` | int | The player's HP at combat end. |
| `room_type` | string | Same as `combat_action.room_type`. |

### `run_complete`

Fire-and-forget, no `request_id`.

| Field | Type | Meaning |
|---|---|---|
| `result` | string | `"victory"` \| `"defeat"` \| `"terminated"`. |

**Attached runs.** `spirementor attach` (README "In-game controls") hands a
run already in progress to Autopilot. The client sees no `run_config`: the
next message is the decision on screen, from whatever floor the run is on.
The run ends like any other, with exactly one `run_complete`. A player
takeover (F8) before the attach sent `run_complete` `"terminated"` for the
same run, so a client that should play on after a handback must keep reading
past that `run_complete` instead of disconnecting.

### `run_config` -- new, phase 1b

Only ever sent when `SpireMentor.conf`'s `client_run_config` is `true`, once
per run (at character-select time, in place of the old auto-selected
character/ascension/seed flow), and the mod **blocks indefinitely** for the
matching `start_run` action (section 4) -- see README "Client-driven run
start".

| Field | Type | Meaning |
|---|---|---|
| `characters` | array | `{id, name}` per available (unlocked) character button on the live character-select screen -- `id` is the exact `CharacterModel.Id.Entry` to echo back in `start_run` (e.g. `"IRONCLAD"`, `"SILENT"`, `"DEFECT"`, `"NECROBINDER"`, `"REGENT"`). |
| `max_ascension` | int | `10` (v0.107.1 decomp-verified: `AscensionManager.maxAscensionAllowed`). |
| `defaults` | object | `{character, ascension, seed}` straight from `SpireMentor.conf` -- purely informational, the client is not required to use them. |

Note: `run_state`/`seed`/`act`/`floor` in the common envelope all degrade to
their no-active-run defaults on this message (`""`/`1`/`0`/empty
collections), since no run exists yet at this point.

### `pong`

Literal `{"type":"pong"}`. No envelope, no `request_id` -- purely a transport-level ping reply.

---

## 3a. `error` -- structured error notifications, new phase 1b

Fire-and-forget, no `request_id` (same as `game_over`/`run_complete`) --
sent whenever an inbound action is rejected for any reason. **The rejecting
handler never silently drops the action, never crashes, and never
substitutes a random/default choice** (never-guess policy). After sending
`error`, the handler's existing retry loop runs again, which re-serializes
and re-sends the current decision message (a fresh `request_id`/`state_id`,
via a new `SimAgentGate.RequestActionAsync` call) -- so an `error` is always
immediately followed by a fresh copy of whatever decision message the
rejected action was replying to.

| Field | Type | Meaning |
|---|---|---|
| `error` | string | Machine-readable error code, see table below. |
| `detail` | string | Human-readable detail (exact reason, offending value(s)). |

`error` messages carry the common envelope of section 1 (`state_id`,
`seed`, `act`, `floor`, `run_state`, ...) whenever a run is active —
`SimProtocolHelpers.SendError` applies `SimStateExtractor.ApplyEnvelope`
with whatever `RunState` the rejecting handler had. Outside a run (or if
the handler had no `RunState`), the envelope fields are simply absent.
Clients must key off field *presence*, not message type.

Error codes in use:

| Code | Meaning |
|---|---|
| `stale_state` | Inbound `state_id` didn't match the state_id of the decision currently being answered. |
| `malformed_action` | Missing/wrong-typed required field (e.g. `play` without `card_index`, `potion` without `slot`, `choose` without `index`). |
| `unknown_action` | The `action` string isn't recognized for this decision point. |
| `invalid_index` | `index`/`card_index`/`indices` value(s) out of range for the current options, or naming an option that is not enabled when the reply arrives (event choice, reward-screen / Crystal Sphere proceed). |
| `invalid_count` | Multi-select `indices`/`indexes` count outside `[min_select, max_select]`. |
| `not_cancelable` | A skip (`{"action":"skip"}` / `{"action":"cancel"}`, or a `choose` that selects nothing) sent for a `card_select` prompt where `cancelable:false`. |
| `unplayable_card` | `play`'s `card_index` resolves to a card that fails `CardModel.CanPlay()`; `detail` includes the raw `UnplayableReason`. |
| `target_required` | A card/potion needs an `AnyEnemy` target and no `target_index` was given (and auto-pick found no hittable enemy). |
| `invalid_target` | An explicit `target_index` was given but doesn't resolve to a legal/hittable target. |
| `empty_potion_slot` | `potion`'s `slot` has no potion. |
| `potion_busy` | `potion` with `discard:true` targeted a potion that is already queued for use (`PotionModel.IsQueued`). |
| `invalid_character` | `start_run`'s `character` isn't one of `run_config`'s `characters`. |
| `invalid_ascension` | `start_run`'s `ascension` outside `[0, max_ascension]`. |
| `internal_error` | Unexpected exception while handling the action; `detail` is the exception message. |

---

## 4. Inbound actions

### `state_id` stale-state guard (phase 1b, applies to every verb below)

Every inbound action **may** carry a top-level `"state_id"` field (an
integer). If present and it doesn't equal the `state_id` on the decision
message currently being answered, the action is **not executed** -- the
handler replies `{"type":"error","error":"stale_state",...}` and re-sends a
fresh copy of the current decision message. If `state_id` is absent, the
action executes exactly as it did before phase 1b (fully backward
compatible). This lets a client assert "the choice I'm sending was computed
against exactly this state" and get a clear rejection instead of the game
silently acting on stale information -- port of HermesBridge's
`expectedRevision`/`expectedScreen`/etc guard idiom (see
phase1-target.md section 2.1/2.2), generalized to one field.

### Combat verbs (`SimCombatHandler.ExecuteAgentAction`, case-insensitive)

| Verb | Payload | Behavior |
|---|---|---|
| `play` | `{action:"play", card_index:int, target_index:int?, ally_index:int?, state_id:int?}` | `card_index` **always** addresses `hand[card_index]` (0-based). **Phase 1a change**: the old `card_index >= 10` -> "treat as potion slot `card_index - 10`" reinterpretation has been removed -- it silently made hand cards at index >= 10 unreachable for hands larger than 10 cards. Use the `potion` verb to use a potion. `target_index` (optional, default -1 = auto-pick first hittable enemy) is only consulted for `AnyEnemy`-targeted cards. `ally_index` (optional, co-op, GH #1017) is only consulted for `AnyAlly` cards: the teammate, an index into the request's `allies[]` (every other player in run order, dead ones included; the mod never leaves one out). Without it (or -1) the play goes to the first living teammate, the only one with two players, as before. A named teammate must be alive, else `error:"invalid_target"`, except that with exactly one living teammate any index goes to them. |
| `end_turn` | `{action:"end_turn", state_id:int?}` | Ends the turn. |
| `potion` | `{action:"potion", slot:int, target_index:int?, ally_index:int?, discard:bool?, state_id:int?}` | **Phase 1b: payload extended.** Uses (or, if `discard:true`, discards via `PotionCmd.Discard`) the potion at `slot` (0-based index into `potions[]`/`run_state.potions[]`). For a use (non-discard) with `TargetType.AnyEnemy`: same auto-pick-first-hittable-if-omitted resolution as `play`'s `target_index`; an explicit-but-invalid index sends `error:"invalid_target"`, an omitted index with no hittable enemy sends `error:"target_required"`. `Self`/`AnyPlayer`/`AnyAlly` potions target the player automatically, no `target_index` needed. `ally_index` (optional, co-op, GH #1017) THROWS an `AnyPlayer` potion at that teammate instead, an index into the request's `allies[]` as `play`'s (C# `PotionModel.CanThrowAtAlly`: more than one player, in combat); a potion that cannot be thrown, or an index naming no living teammate, sends `error:"invalid_target"`. `discard:true` ignores `target_index` entirely; discarding an empty slot sends `error:"empty_potion_slot"`, discarding a potion already mid-use (`PotionModel.IsQueued`) sends `error:"potion_busy"` (the engine's own `PotionCmd.Discard` has no such guard -- verified against the v0.107.1 decomp -- so the mod adds it, mirroring the game's own UI, which disables the Discard button in that state). |

**Phase 1b**: every rejection above (bad `card_index`/`slot`, unplayable
card, missing/invalid target, unknown action, malformed JSON, stale
`state_id`) now sends a structured `error` message (section 3a) before the
existing loop re-serializes and re-asks -- never a silent no-op.

### Transport-level

| Verb | Payload | Behavior |
|---|---|---|
| `ping` (action, case-insensitive) or `PING` (legacy `type`) | | Immediate `{"type":"pong"}`, bypasses request/reply correlation. |

### Generic choice verbs (`choose` / `skip`)

Used by every non-combat handler (rest site, treasure, boss relic, shop,
event, card bundle, crystal sphere, reward screen):

- `{"action":"choose","index":N,"state_id":int?}` -- positional index into
  that message's `options`/`bundles`/`nodes` array.
- `{"action":"skip"}` -- only meaningful for `shop` (treated as "leave
  shop", index 0); anywhere else it's an unrecognized action (`error:
  "unknown_action"`, re-asks).
- The `action` string embedded in each *outbound* option (`rest_option`,
  `buy_card`, `event_choice`, `collect`, `pick_relic`, `pick_reward`,
  `pick_card_bundle`, `divine_cell`, `proceed`, `leave_shop`) is purely
  descriptive -- the client must always reply with the literal verb
  `{"action":"choose","index":N}` regardless of which one is shown.
- **Phase 1b**: an out-of-range `index`, a malformed/unparsable response, or
  an unrecognized `action` now sends a structured `error` message (section
  3a) before the handler's existing loop re-asks -- previously this was
  logged server-side only, with no wire-visible signal.

`map_select` is the one outlier: it reads `index` directly off the
response with no `action` check (unchanged in phase 1b; still gets the
`state_id` guard and structured errors for a missing/malformed/out-of-range
`index`).

### `annotations` -- optional, on any inbound action (new, phase 4, overlay)

**Any inbound action** (every verb below, not just combat's `play`) may
carry an additional top-level `"annotations"` object. It has **zero effect
on how the action itself is executed** -- it is purely a hint for
Spire Mentor's optional in-game HUD (`SimHud.cs`), gated by the
`overlay` config flag (default `true`, see README "Config reference").
In addition to the two legacy fields below, `annotations` may carry any of
the rich `advice`-object fields from section 5 (`p_win`, `options`, `pv`,
`low_confidence`) -- the HUD renders whichever are present.
Malformed, absent, or unparsable `annotations` are silently ignored (logged
server-side only, never surfaced to the client, never rejected via `error`);
a bad annotations payload can **never** cause an action to fail or change
its outcome.

```json
{"action":"play", "card_index":2, "target_index":0,
 "annotations": {"note": "MCTS p_win 0.93, 300 sims",
                  "cards": [{"index":0,"score":0.41,"label":"41%"},
                            {"index":2,"score":0.93,"label":"93%"}]}}
```

| Field | Type | Meaning |
|---|---|---|
| `note` | string | Free-text status line shown in the overlay's persistent corner panel, alongside the mod name and a short summary of the action it rode in on (e.g. `play card_index=2 target_index=0`). Updated in place on every annotated action -- no history, no fade timer. |
| `cards` | array | `{index, score, label}` per hand card the agent wants to annotate with a small on-screen label. `index` uses the **same hand indexing as `play`'s `card_index`** (0-based, Nth card of `PileType.Hand`) -- not a UI holder position. `score` (number, clamped to `[0,1]`) drives a red (0) -> green (1) label color; `label` (string) is the text shown, falling back to `score` formatted as a percentage if omitted. Only rendered while combat is in progress; silently ignored otherwise (e.g. annotations on a `choose` reply to a `rest_site` prompt only affect the status panel, never card labels). |

Annotations are picked off on the same call that parses the action
(`SimProtocolHelpers.TryParse` -- the single choke point every inbound
action's JSON passes through, either directly or via `ReadChoiceIndex`).
No new socket concurrency, no extra round trip. (Since phase 3/HUD v2 the
actual rendering is marshalled through `CallDeferred`, so the thread the
parse happens on no longer matters.)

### Card-selection verbs

`card_select`:
- `{"action":"skip"}` or `{"action":"cancel"}` (**`cancel` new in phase
  1b**, an alias of `skip` -- see the `cancelable` field, section 3) --
  valid only if `cancelable`; otherwise `error:"not_cancelable"`.
- A `choose` that selects nothing is the same skip and gets the same
  answer (#1326): a single-select `index` at or past the end of `cards`, or
  an empty `indices` list, is accepted only if `min_select<=0` AND
  `cancelable`. With `min_select<=0` and `cancelable:false` it is
  `error:"not_cancelable"`; with `min_select>0` it stays
  `error:"invalid_index"` / `error:"invalid_count"`.
- `{"action":"choose","index":N}` (single-select).
- `{"action":"choose","indices":[...]}` (**`indices` new in phase 1b**,
  preferred spelling) or `{"action":"choose","indexes":[...]}` (pre-existing
  spelling, still accepted) -- multi-select, validated against
  `min_select`/`max_select` (`error:"invalid_count"` if out of range,
  `error:"invalid_index"` if any element is out of range).

`card_reward`: `{"action":"skip"}` or `{"action":"choose","index":N}`
(`N >= cards.length` is treated as an implicit skip). Both `card_reward`
producers (selector and overlay fallback) apply the `state_id` guard and
reply to an unusable action with `malformed_action` (no integer `index`),
`unknown_action`, `invalid_index` (negative `index`) or `stale_state`, then
re-send.

### Run negotiation verb -- new, phase 1b

`start_run`, the only valid reply to `run_config` (section 3), only sent/
accepted when `client_run_config` is enabled and no run is active yet:

`{"action":"start_run", "character":"<id>", "ascension":N, "seed":<int|null>}`

| Field | Type | Meaning |
|---|---|---|
| `character` | string | Must match one of `run_config.characters[].id` (case-insensitive exact match preferred, falls back to substring match); otherwise `error:"invalid_character"`. |
| `ascension` | int | `0`-`max_ascension` (10); otherwise `error:"invalid_ascension"`. |
| `seed` | int \| null | If an integer, applied via `NGame.Instance.DebugSeedOverride` (formatted as an invariant-culture decimal string) before the character-select confirm click -- the same verified v0.107.1 mechanism the mod already used for `SpireMentor.conf`'s `seed`. If `null`/omitted, a fresh random seed is generated exactly as the old config-driven flow did. The resolved seed is always echoed back in the envelope's `seed` field once the run actually starts (`run_state`/every subsequent message). |

Rejected `start_run` actions get a structured `error` and a fresh
`run_config` re-send; the mod blocks indefinitely for a valid one
(never-guess policy -- it will not fall back to `SpireMentor.conf`'s
character/ascension/seed once `client_run_config` is on).

---

## 5. Advisor mode (protocol v3) -- advice push, additive only

New in the advisor-mode work (2026-08). **Every v2 verb above is
untouched**; a v2-only client (all `realgame_*` drivers) keeps working
against a v3 mod and vice versa. The advisor lane only activates while the
mod's runtime mode is `Advisor` (a human is playing; see `SimMode.cs`) --
in `Autopilot` mode none of these messages are ever sent.

### Transport: the advice lane

Autopilot correlation uses a single pending slot (one blocking
request/response at a time). Advice requests are **non-blocking and may
overlap**, so they live in a separate pending map keyed by their own
`request_id` namespace: advice request ids look like `"a<N>"` (autopilot
ids stay bare integers). An inbound `{"action":"advice"}` reply is routed
by its `action` field to the advice map **before** the pending-action
delivery runs, so advisor traffic can never consume -- or be consumed by --
an in-flight autopilot request (`BridgeServer.SendAdviceRequest` /
`DeliverAdvice`).

### `advice_request` -- outbound, new

Sent when the human reaches a decision point (a screen opens, a combat
turn starts, the hand changes). Same envelope as every outbound message
(`type`, `seed`, `act`, `floor`, `state_id`, `request_id`, `run_state`,
`map`), plus the full payload the corresponding v2 decision message would
carry, plus:

| Field | Type | Meaning |
|---|---|---|
| `advice_for` | string | The v2 message type this request wraps (`combat_action`, `card_reward`, `map_select`, ...). The payload fields are those of that message type. |
| `capabilities` | object | **New in v5 / coach.** What this mod build understands from the advisor: `{"coach": 1}` = it renders `coach` messages (section 5, "`coach`") and sends the v5 `human_action` kinds; `{"coach": 2}` (v5.1) = also renders `recap` / `autopsy` records and sends `combat_ended` / Advisor-mode `game_over`. Absent on older builds: treat as `{}` (no coach). |
| `brain` | string | **New in v5.2.** The brain asked for: `"instinct"` (the end-to-end net, no search, plays every decision) or `"search"` (MCTS for `combat_action`, the PPO run policy for screens). Always sent, on the player's requests and the AI partners' alike. Players get no choice: the player's requests ask for `"instinct"` wherever `capabilities.instinct` covers the run (and before the advisor has said), `"search"` elsewhere; the AI partners always send `AdvisorBrainRules.PartnerDefault` (`"instinct"`). Only test tooling forces `"search"` (see "Advisor brain (v5.2)" below). The advisor decides per request whether Instinct can answer (character, game build, position) and falls back to the search otherwise. Absent on older mods: treat as `"search"`. |
| `language` | string | **New in v5.4, additive.** `"zh"` when the mod shows Simplified Chinese (`L10n.IsZh`: the game's language, or the `language` override in `SpireMentor.conf`); **absent** otherwise, which means English (an older mod never sends it). The advisor then composes every human-facing string of its reply in Chinese -- `note`, `hand_back`, `instinct_unavailable`, `pv[]`, `options[].label`, `plan[].label`, `best.label` (except a cross-checked `best.label`, see "No raw game ids (v5.3)"), the `wait_for_ally.reason`, `pick.reason` -- with game names from the game's own Chinese tables (`localization_zhs`), and keeps that language for the `coach` records (`label`, `you`, `ai`, `why`, `hand`, `name`, `intent`, `label_kind`, `strength`) it sends until the next `advice_request` (a `human_action`, `combat_ended` or `game_over` carries no `language`). Only the player's requests carry it (`SimAdvisor`); the AI partners' advisors answer in English. Ids, `action` verbs and every other machine field are unchanged. |
| `combat_log` | array | The game's own combat-log entries recorded SINCE THE PREVIOUS request (`SimCombatLog.Drain()`): one row per `CombatHistoryEntry`, in the same shape the Rust engine emits (`sts2_core::event_log`), so the workbench renders a live game through the identical formatter it uses for a simulated one. Display only — the advisor never reads it. Empty outside combat. |

Each `combat_log` row carries `kind` (`damage` / `block` / `power` /
`monster_move` / `card_played` / …, or `other` for an entry kind the workbench
has no renderer for), `round`, `side`, the game's own `text`
(`CombatHistoryEntry.Description`), a `source` naming the card or monster move
that caused it, and the kind's own fields (`dealer` / `receiver` / `unblocked` /
`blocked` / `amount` / …). Creatures are `{kind, id, uid}` with the id C# prints
(`IRONCLAD`, `Nibbit`) — never a display name: localization belongs to the
workbench and it needs a stable key.

Co-op replay fields: a `card_play_started` row also carries `owner` (the
card's player as `net_id`, a string; `null` if unreadable), `target`
(`{kind, id, uid}` or `null`; a player also carries `net_id`, the board's, since GH #1017, so a replay knows which teammate an `AnyAlly` card went to), `target_index` (the target's position in the
combat's enemies, `null` for a player, a pet or no target) and `play_index`
(> 0 for a repeat of the same play — Echo Form, Burst — not a new one). A
`potion` row carries `owner` and `target_index` the same way. Creatures on rows
also carry `combat_id` (C# `Creature.CombatId`), matching `combat_id` on the
board's enemies: a row's `target_index` is computed when the rows are drained,
after C# may have dropped a killed target from its list.

Also for replaying co-op fights: `player.seat_index` is our position in the
run's player order (who sets up and draws first each turn); `coop_rng` (co-op
only) is the `rng` block's shape and content, kept off `rng` because live the
teammates draw from the shared streams between our decisions; a Bolas /
Thrumming Hatchet card carries `combat_vars.return_if_played_round` (the round
it was played this turn or last, from the game's History), the engine's
`VarKey` wire name. Any card may carry `base_replay_count` (C#
`CardModel.BaseReplayCount`, omitted when 0): extra plays the instance gained
this combat, as Soldier's Stew gives every Strike.

A `player_choice` row is a pick a player made mid-combat (a Survivor discard,
a Discovery card, a Toolbox pick), ours or a teammate's, as the game syncs it
between peers (C# `PlayerChoiceSynchronizer.PlayerChoiceReceived`). It is not a
History entry: it sits before the first entry recorded after the pick. Fields:
`owner` (net id), `choice_id` (the per-player sequence number), `choice_type`
(C# `PlayerChoiceType`: `CombatCard`, `CanonicalCard`, `DeckCard`,
`MutableCard`, `Index`, `Player`), `cards` (`[{id, upgraded}]`, in the order
picked; empty for a skip or a non-card choice; a `CombatCard` pick also
carries `enchantment_amount`, 0 without one, since spire-mentor#64, so a
client can tell same-name copies apart), `indexes` (an `Index` choice),
`player` (a `Player` choice's net id) and, on an `Index` pick from a
choose-a-card screen (a Skill Potion, Discovery), `offered` (`[{id, upgraded}]`,
the cards the screen showed, in screen order; C#
`CardSelectCmd.FromChooseACardScreen` runs on every peer, so it is sent for a
teammate's screen too). A teammate's pick lands when it
arrives over the network, which can be a little before the play that asks for
it.

Rows are DRAINED, not resent: each request carries only what happened since the
last one, and the drain resets itself when the history shrinks (the only way
that happens is a new combat). A fight's final rows — the killing blow, the
end-of-combat powers — land on the first non-combat request that follows it,
which is why the screen-advice path drains as well.

The mod does **not** block on an `advice_request`. If the human acts
before the reply arrives, the reply is dropped on `state_id` mismatch
(same stale-state guard as v2, applied HUD-side) or cancelled outright.

Implemented `advice_for` values:

| Value | Payload | Answered by |
|---|---|---|
| `combat_action` | the v2 combat board | MCTS honest search (`compute_combat_advice`) |
| `card_reward` | `cards[]` + `can_skip`, scraped off the live `NCardRewardSelectionScreen` | the PPO run-policy champion (`compute_screen_advice`) |
| `card_select` | `cards[]`, `min/max_select`, `cancelable`, `prompt_key`, `source`, `screen`, `pending_enchantment`, embedded `combat` | same, via `realgame_ppo._build_card_select`'s prompt-keyed surface |
| `map_select` | `nodes[]` (the clickable children) + the full act `map` graph | same; the reply also carries `path[]` (see below) |
| `shop` | `options[]` scraped off `NMerchantRoom` | same |
| `event` | `options[]` scraped off the live `NEventOptionButton`s (Neow included) | same |
| `rest_site` | `options[]` scraped off `NRestSiteButton`s | same |
| `boss_relic` | `options[]` from `NChooseARelicSelection`'s relic holders | same |
| `treasure` | `options[]` from the chest's relic holders, `surface: "treasure"` | the **boss-relic** head — the same question, cheaper; the note says so |
| `card_bundle` | `options[]`, each with its `cards[]`, from `NChooseABundleSelectionScreen` | the **card-pick** head, applied card-by-card; a composition, not a trained surface, and the note says so |
| `potion_swap` | **v5.2.** `options[]`: one full-belt potion reward's swap group off `NRewardsScreen` -- see "Full-belt potion swap (v5.2)" below. Sent only to an advisor with `capabilities.potion_swap >= 1` | the advisor's potion-swap decision |
| `crystal_sphere` | the `crystal_sphere` message (cells only, never `proceed`), from F7's reveal. Sent only to an advisor with `capabilities.crystal_sphere >= 1`; see `crystal_sphere` above | the digger (`crystal_sphere_policy.py`), no net |

`card_reward` also carries `surface: "choose_a_card"` when it comes from the
in-combat generator (`NChooseACardSelectionScreen` — Skill Potion and friends).
Same payload, different meaning: that card is generated INTO the fight and then
gone, so its deck value is the wrong question and the note flags it.

Answered **mod-side**, no round trip, because they are not judgement calls:
the loot screen (`NRewardsScreen`: claim everything, then proceed), the chest's
open/proceed steps, the rest site's proceed, and the crystal sphere's proceed.
The crystal sphere's reveal is also a mod-side decision, but one that consults
an advisor with `capabilities.crystal_sphere >= 1` before it clicks (see
`crystal_sphere` above); without that, the cell is the next one in
`CrystalSpherePick`'s fixed 3x3 block order (GH #872). The game-over screen is
described but never clicked: it only exists so autoplay can stop cleanly.

Every one of these goes through `realgame_ppo._PPO_NONCOMBAT_BUILDERS` — the
driver's own builder table — so a surface the autopilot can decide is a surface
the advisor can explain, with no second dispatch to keep in sync. The one
exception is `crystal_sphere`: no net was trained on it, so both the driver
(`realgame_ppo`) and the advisor (`realgame_advisor._crystal_sphere_advice`)
call `crystal_sphere_policy.choose` directly.

Screen payloads are built from the **live screen nodes** (`SimScreenAdvice.cs`),
not from an `ICardSelector` callback: in advisor mode no selector is installed,
so the human sees the real screen and there is no callback to intercept.
`prompt_key` still comes from `CardSelectContextPatch`, which is peeked rather
than consumed there.

The post-combat loot screen (`NRewardsScreen`) is answered **mod-side** without
a round trip — "claim everything, then proceed" is not a judgement call — so it
never appears as an `advice_request`, except for a potion only a full belt
blocks, which is asked as `potion_swap` (v5.2, below).

### `advice` -- inbound, new; rendered, never executed

```json
{"action":"advice", "request_id":"a77", "state_id":412,
 "advice":{
   "note":"MCTS 3000 sims · beliefdraw",
   "p_win":0.73,
   "low_confidence":false,
   "best":{"stable_idx":2,"target_index":0,"label":"Bash → Cultist"},
   "options":[{"stable_idx":2,"target_index":0,"card_index":2,
               "label":"Bash → Cultist","p_win":0.73,"q":0.31,
               "visits":1420,"visit_share":0.47,
               "wins":900,"losses":420,"ties":100,
               "is_best":true,"low_confidence":false,
               "in_band":true,"pick_rank":0}],
   "pick":{"rule":"band_visits","reason":"the most searched of the equal moves",
           "gap_q":-0.004,"gap_z":-0.6,"gap_hp":-0.8},
   "pv":["Bash → Cultist","Strike → Cultist","end turn"]}}
```

| Field | Type | Meaning |
|---|---|---|
| `request_id` | string | Must echo the `advice_request`'s id; unknown/stale ids are logged and discarded. |
| `state_id` | int | Echo of the request's `state_id`; mismatch with the current state drops the advice instead of rendering it. |
| `advice.note` | string | Status line (search config, sim count). |
| `advice.p_win` | number | Position win probability. Shown as text only: it saturates at ~1.0 for every legal action in a fight the search expects to win, so the HUD's eval bar is driven by the best option's `q` instead (the workbench's Reasoning panel made the same call). |
| `advice.options[]` | array | Ranked candidate actions. `label` is the display text; `card_index` (optional) anchors a per-card label using `play`'s hand indexing; `p_win`/`q`/`visits`/`visit_share`/`wins`/`losses`/`ties` come straight from the MCTS root outcome; `is_best` marks the recommendation (gold highlight); `low_confidence` marks flagged rows. For screen advice there is no per-action Q, so the net's probability rides on `visit_share` (the field the HUD draws as a bar) and `index` names the option to click. |
| `advice.options[].in_band` / `pick_rank` | bool / int | **New (GH #1022), combat only.** `in_band`: the engine cannot tell this move from its pick -- it lies inside the band (`tie_eps`, root Q) its pick rule decided in. `pick_rank`: the engine's own preference order, 0 = its pick; when the advisor has to drop the pick (a card the game refuses), the crown goes to the lowest surviving rank, the engine's next choice, never to the highest `p_win`. The HUD names the in-band moves ("about equal: …") instead of applying a near-tie threshold of its own. Absent on older advisors: `in_band` false. |
| `advice.pick` | object | **New (GH #1022), combat only.** Why the engine took its pick: `rule` (`argmax`, `band_visits`, `block_guard`, `free_play`, `junk_dispose`, `proven_win`, `lost_position`, `illegal_fallback`, and the default-off `free_lasting`, `spend`, `order`, `order_block`, `upgraded`, `keep_potion`), `reason` (the rule's player-facing words, written once in the engine: `sts2_mcts::PickRule::reason`), and the pick's lead over the runner-up (the best-scored other move) as `gap_q` (root Q; negative when the band handed the pick to a lower-scored move), `gap_z` (that lead over its standard error; null without variance) and `gap_hp` (mean final HP; null without resolved playouts). Absent when the advice no longer recommends the engine's pick (a veto moved the crown), on screens, in the fair mode and on older advisors. |
| `advice.best.action` | string | `play` / `end_turn` / `potion` for combat; `choose` (with `index`) or `skip` for screen decisions, which the mod executes by clicking the screen. |
| `advice.best` | object | Convenience copy of the recommended option (`stable_idx`/`target_index` are what phase 7's "AI takes this decision" executes). For a co-op `AnyAlly` card `ally_index` names the teammate, an index into the request's `allies[]` (as `play`'s; GH #1017); the advisor sends one only with two or more living teammates, and `options[]` rows carry it the same way. A `potion` best carries `ally_index` when the advisor recommends throwing it at that teammate, with any number of teammates. |
| `advice.best.label` | string | Also the takeover's **cross-check**: before clicking option `index`, the mod compares this against the option list it can see right now, and re-anchors (or refuses) if the list moved under it. Card screens spell it from `CardModel.Title` on both sides. |
| `advice.options[].col/row` | int | `map_select` only: the option's map-graph coordinate, so the HUD can pin its score to the node on the map instead of printing a coordinate in a panel. |
| `advice.path[]` | array | `map_select` only: the **projected route** through the act — `{col, row, type, hop, hp}`, `hop` 0 being the node being chosen now and `hp` the HP the projection expects to *arrive* at that node with (before its own room resolves). Produced by re-querying the same policy hop by hop with `map_coord` walked along the graph and HP walked forward through the run-AI's expected-cost tables, so the route runs the whole act rather than stopping a few floors out. Deck, gold, relics and potions stay frozen and the HP deltas are flat per-act expectations, so it is a projection, not a plan, and the HUD says so. `hp` is absent when the engine could not supply its cost tables (older wheel) — the route then draws with HP frozen, as it did before. Absent entirely when the net cannot see a route (single-child chains still count). |
| `advice.pv` | array of string | Principal variation, rendered as the "line:" row. |
| `advice.hand_back` | string | **New (GH #874).** Present when the answer is not really the AI deciding: an unranked surface (`best` is the first option, "NOT a recommendation"), a borrowed head (`treasure`, `card_bundle` — GH #379), no run-policy net, an inference failure, an advisor error. The value is a short player-facing reason. Under the mod's `pause_on: "unsupported"` (the default) F7 autoplay stops on it and hands the decision to the player; everything else (HUD, `best`, F6) is unchanged. Absent on a real recommendation and on older advisors. The mod applies the same verdict itself to what it answers without a round trip (the crystal sphere's reveals did, until they got a policy in GH #872). |
| `capabilities` | object | **New in v5 / coach.** Top level of the `advice` message, next to `advice` (not inside it). What this advisor build understands: `{"coach": 1}` = it accepts the v5 `human_action` kinds (`end_turn`, non-combat choices) and grades them; `{"coach": 2}` (v5.1) = also accepts `combat_ended` / Advisor-mode `game_over` and answers them with `recap` / `autopsy` records. Absent on older advisors: treat as `{}`. The mod reads it from every reply (`SimAdvisor.AdvisorCoachCapability`) and also accepts `advice.capabilities`. |
| `capabilities.instinct` | array | **New in v5.2.** Top level, next to `capabilities.coach`: `[{"character": "Ironclad", "game_version": "v0.111.0"}, ...]`, the characters and game builds this advisor's Instinct can play. Absent or empty on older advisors and on an advisor with no Instinct net. The mod reads it from every reply (also from `advice.capabilities`) and uses it only to decide whether the player's requests ask for Instinct (`AdvisorBrainRules.Requested`), matching the run's character case-insensitively and its envelope `game_version` to the entry's build, a hotfix of it, or a line that plays as it (`AdvisorBrainRules.Eligible`). |
| `capabilities.potion_swap` | int | **New in v5.2.** Top level (also accepted in `advice.capabilities`): `1` = this advisor answers `advice_for: "potion_swap"`. Absent / `0` on older advisors: the mod never sends that request and answers the loot screen mod-side exactly as before (`PotionSwapAdvice.CapabilityOf`). |
| `capabilities.crystal_sphere` | int | Top level (also accepted in `advice.capabilities`): `1` = this advisor answers `advice_for: "crystal_sphere"` with its digger (`sts2-pycli/python/crystal_sphere_policy.py`). Absent / `0` on older advisors: F7 never asks and plays `CrystalSpherePick` mod-side (`CrystalSphereWire.Capability`). |
| `advice.brain` | string | **New in v5.2.** `"instinct"` when the end-to-end net answered; `"search"` or absent otherwise. |
| `advice.instinct_unavailable` | string | **New in v5.2.** Present when the request asked for `"instinct"` but the search answered instead: a short player-facing reason (e.g. `"Instinct can't read this event yet"`, another character, another build). The advisor also puts it into `advice.note`. |
| `advice.unsupported_game_version` | string \| any | **New (GH #800).** Present only on a **refusal**: the request's envelope `game_version` (section 1) names a build the advisor has no engine for. The value is that `game_version` as sent; `advice.note` is the player-facing explanation (the build, the supported builds, what to do), and there is no `best` / `options` / `p_win` -- nothing to render or execute. A missing or `"v0.107.1"` `game_version` is never refused. |

An `advice` message is **never executed** -- it only feeds the HUD and the
action log. Phase 7's takeover hotkey executes the recommendation through
the normal game-side paths, not through this message.

### Turn plan, per-option moves and HP, display names (v5.3) -- additive

Every field below is optional; an older advisor sends none of them, and the
HUD draws what is there.

```json
"advice":{
  "best":{"action":"play","card_index":1,"label":"Defend"},
  "options":[
    {"stable_idx":1,"card_index":1,"target_index":null,"action":"play",
     "label":"Defend","p_win":1.0,"q":1.188,"visits":720,"visit_share":0.36,
     "hp_mean":52.7,"mean_final_hp":52.72,"hp_sd":4.59,"hp_n":720, ...},
    {"stable_idx":-100,"card_index":null,"target_index":null,"action":"potion","slot":1,
     "label":"Blood Potion", ...},
    {"stable_idx":-1,"card_index":null,"target_index":null,"action":"end_turn",
     "label":"End turn", ...}],
  "plan":[
    {"action":"play","card_index":1,"label":"Defend"},
    {"action":"play","card_index":0,"target_index":0,"label":"Strike → Fuzzy Wurm Crawler"},
    {"action":"play","card_index":3,"label":"Defend"},
    {"action":"end_turn","label":"End turn"}]}
```

| Field | Type | Meaning |
|---|---|---|
| `advice.options[].action` | string | **New in v5.3, combat only (both brains).** What the row does, in `best.action`'s dialect: `play`, `potion`, `end_turn`; rarely `choose` / `skip` (a pending in-fight choice), `channel` / `evoke`, or `unknown`. Lets the HUD ring the potion slot or the End Turn button, and colour rows by kind, for every row and not only the best. `card_index` / `target_index` / `ally_index` are unchanged. |
| `advice.options[].slot` | int | **New in v5.3, combat only.** On a `potion` row: the bridge belt slot (`potions[].slot`), remapped exactly as `best.slot` is (the engine counts held potions densely). Absent on other rows, and on a potion row whose potion the belt no longer shows. |
| `advice.options[].hp_mean` | number | **New in v5.3, Search combat only.** Expected player HP **at the end of the fight** through this move: the mean final HP of the search's playouts through it that reached the fight's end (a death counts as 0), one decimal. The same number as the older `mean_final_hp` (full precision), which rides with `hp_sd` (its standard deviation) and `hp_n` (how many playouts it averages; small `hp_n` = noisy). Absent when no playout through the move resolved the fight (`hp_n` 0), and always absent for Instinct (a policy has no value). It is a search statistic, not a forecast: the playouts are the search's own and its line is optimistic (the recap's GH #856 note), so it reads best as a comparison between rows. No extra search runs for it. |
| `advice.estimate` | object | **New (GH #1222), Instinct only.** The win probe's read of the position: `{p_run, p_fight, hp_loss, hp_now}`. `p_run` = P(win the run), `p_fight` = P(win this fight) (null outside a fight), `hp_loss` = `{q10, q25, q50, q75, q90}`, quantiles of the HP the fight costs from here, end-of-fight heals included (so it can be negative), clamped to `hp_now` (null outside a fight). Every number means "if Instinct plays every move from here"; it comes from a small net on the student's own state embedding, not from a search. The mod draws it as the advice panel's headline in place of the search's win chance: "Run 34% · Fight 93%", the run as the bar, then "This fight: −9 HP (−2 HP to −20 HP)" (`InstinctEstimateText`, SimHud, and the frame via `FrameLink`); `advice.note` does not repeat it. Absent when the weights carry no probe, and on a forced step. |
| `advice.plan[]` | array | **New in v5.3, combat only (both brains).** This turn's moves in order, to number the cards 1, 2, 3: `{action, card_index?, target_index?, ally_index?, slot?, label}`. `action` is `play` / `potion` / `end_turn`; `card_index` indexes the hand **exactly as this request sent it** (the same indexing as `options[].card_index` and `best.card_index`), and is NOT shifted for the cards played before it: step 3's index is the position that card has in this request's hand now, so the HUD can number the cards it is showing; `slot` is the bridge belt slot (as `best`). Step 1 is always `best`. The plan holds only moves mapped with certainty: it stops **after** a card that draws, generates, discards, upgrades or reorders cards in hand, opens a choice, or ends the fight (that card is still a step, the next one is not), stops **before** a move it cannot map (a choice, an index the current hand does not have, a move the engine refuses), and ends with `end_turn` when the line reaches it. A plan of one step is common (a draw card first, or `End turn`). Absent when there is no executable `best`. **Search:** the principal variation, then -- the honest search's PV is one ply deep, its deeper nodes keep no state to name a move against -- the same search at an eighth of the decision's budget (min 500 sims) from the fight as the plan has left it, one search per further step, within a 0.5 s wall-clock cap (the plan ends where the cap leaves it). **Instinct:** the student's greedy rollout through the turn on the rebuilt run. When `best` is not the line's first move (the mod's unplayable veto moved the crown), the plan is `best` alone. |

`advice.path[]` (map, above) is now also sent by **Instinct** (v5.3): the
student's own MAP choice walked hop by hop -- at every fork a copy of the
rebuilt run is placed on the hop's node with the projected HP, and the student
is asked again -- with the same schema, the same HP projection and the same
`route … floors → N HP` note as the search's. It ends at the act's last row.

**No raw game ids (v5.3).** Every human-facing string the advisor sends --
`note`, `hand_back`, `instinct_unavailable`, `pv[]`, `options[].label`,
`plan[].label`, `best.label`, and in `coach` records every `label`, `you`,
`ai`, `why`, `hand` and `name` -- uses the game's display names
(`Shrug It Off`, not `SHRUG_IT_OFF`): from the payload's names where it has
them (a `shop` option's `item.name`; its `label` is the merchant entry's id),
else from the English localization tables (the game's Chinese ones when the
request says `"language": "zh"`, v5.4), with a final guard at the wire.
One exception, for the takeover's cross-check: on a screen where the mod
checks `best.label` against its own option labels (`card_reward`,
`card_select`, `card_bundle`, `boss_relic`, `treasure`, `rest_site`,
`potion_swap`), a `best.label` that is the mod's own
spelling of an option is sent unchanged. Today that matters only for
`potion_swap`, whose mod labels are `decline` / `discard <POTION_ID>`: its
`options[].label` read `Keep your potions (leave Skill Potion)` /
`Discard Gambler's Brew for Skill Potion`, but `best.label` stays
`discard GAMBLERS_BREW` until the mod spells those labels with the potion's
title (then it is a display name, and passes through as is).

### Advisor brain (v5.2) -- additive

Instinct is the e2e PPO net (since GH #1197 the all-character one: Ironclad, Silent, Defect, Regent and Necrobinder, on v0.111.0 and the v0.113.0 beta) answering
every decision with no search; Search is everything above. Instinct is the
only brain a player gets (0.11.7 and older had a Search / Instinct switch);
Search is its fallback.

- **Mod -> advisor:** every `advice_request` carries `brain`. The player's
  requests ask for `"instinct"` where `capabilities.instinct` names the run's
  character and build, or before any reply has said (`AdvisorBrainRules.Requested`),
  and for `"search"` elsewhere, so a run Instinct does not play gets plain
  search answers without a fallback tag on each. The AI partners send
  `AdvisorBrainRules.PartnerDefault` (`"instinct"`) as it is: their seat's
  character is not the local player's, so the advisor decides.
- **Advisor -> mod:** every reply carries `capabilities.instinct`; an Instinct
  answer sets `advice.brain: "instinct"`; a request for Instinct that the
  search answered sets `advice.instinct_unavailable` (and says the same in
  `advice.note`) -- the fallback is never silent.
- **Instinct's options** carry the net's probability in `visit_share` (and
  also `prob`), and no `p_win` / `q` / `visits` / `wins` / `losses` / `ties`.
  `best` is shaped as for Search, so F6 / F7 / Autobattle execute it
  unchanged. With no `q` / `p_win` the HUD draws no eval bar and bars the rows
  by share, as for screen advice.
- **Stale replies:** the mod stamps each request with its `brain` and drops
  a reply whose request was stamped with the brain a request would no longer
  ask for (the first reply's `capabilities.instinct` says Instinct does not
  play this run), then re-asks (`AdvisorBrainRules.IsStale`); it does not key
  on `advice.brain`, which legitimately differs on a fallback.
- **HUD:** an Instinct answer is tagged "Instinct" (advice panel, status line,
  F5 peek); a fallback is tagged "Search (Instinct: <reason>)". That tag is
  the only place the brain shows: there is no switch (no badge entry,
  hotkey, settings row, or frame `ui.brain` / `toggle_brain`).

Degrade: an older advisor ignores `brain` and answers with the search, sends
no `capabilities.instinct` and no `advice.brain`; an older mod sends no
`brain`, which the advisor reads as `"search"`.

Test tooling alone forces a brain, for every seat of the session (player and
AI partners): `--spire-mentor-brain search|instinct` on the game's command
line, else `"advisor_brain": "search" | "instinct"` in `SpireMentor.conf`
(`SimConfig.AdvisorBrain`; `tools/ascension_climb.py --advisor-brain`). Absent
/ `null` = Instinct with the search as its fallback. The `AdvisorBrain` key an
older version's switch saved in BaseLib's settings file is read by nothing.

### Full-belt potion swap (v5.2) -- additive

The loot screen (`NRewardsScreen`) is still answered mod-side -- claim every
claimable reward, then proceed -- with one exception. Once nothing claimable
is left and a potion reward is still on the screen that only a full belt
blocks (no free slot, but no hook such as Sozu refuses it:
`SimPotionRules.BlockedOnlyByFullBelt`), and the advisor advertised
`capabilities.potion_swap >= 1`, the mod sends:

```json
{"type":"advice_request", "advice_for":"potion_swap", "state_id":..., "request_id":"a91",
 "brain":"search", "capabilities":{"coach":2}, "run_state":{...}, "map":{...},
 "options":[
   {"index":0, "id":"PotionReward", "action":"potion_swap", "label":"decline",
    "description":"...", "enabled":true, "reward":{<Potion object>},
    "reward_button":0, "discard_slot":null},
   {"index":1, "id":"PotionReward", "action":"potion_swap", "label":"discard FIRE_POTION",
    "description":"...", "enabled":true, "reward":{<Potion object>},
    "reward_button":0, "discard_slot":0},
   ...one per belt slot]}
```

The options are the autopilot's `potion_swap` group on `reward_screen` (GH
#1069; section 3), reindexed from 0 and for ONE blocked reward at a time (the
first on screen; `reward_button` is always 0): `discard_slot: null` leaves the
potion on the screen, `discard_slot: k` discards the held potion in belt slot
`k` (`PotionCmd.Discard`, the game's own potion-popup discard) and claims the
reward into the freed slot. The advisor answers as for any screen:
`best: {"action": "choose", "index": i, "label": <the option's label>}`;
`skip` means decline. F6 / F7 execute it (`SimScreenAdvice.ChoosePotionSwap`);
a declined reward is never asked again on that screen, so the next describe
moves on to the next blocked potion or to proceed. A second blocked potion is
a second request, asked once the first is settled. Discarding by hand changes
the belt, which re-describes: the reward is then claimable and the loot
screen claims it mod-side.

**Autobattle stops on it** (it is not local and not in combat:
`Autobattle.IsStop`). Giving up a held potion for another is a run-level
choice like a card reward, not a loot click, so the player makes it.

Not reported as a `human_action` in v5.2 (no grade); the coach's capture
ignores this `decision_type`. Without the capability nothing changes: the
blocked potion is not claimable, so the mod-side loot answer proceeds past it.

### `human_action` -- outbound, new

Sent after the human commits a decision (card played, potion used, screen
choice made), for the advisor's log/review pipeline:

```json
{"type":"human_action", "state_id":412, "decision_type":"combat_action",
 "action":"play", "detail":"Bash → Cultist", "advice_request_id":"a77"}
```

`advice_request_id` links the action to the ranking that was on screen at
the time (or `null` if none), which is what makes phase-9 move review free
-- no second search needed. Fire-and-forget: no reply expected.

A **card play** additionally carries the MACHINE form of the action:

| Field | Type | Meaning |
|---|---|---|
| `card` | object \| null | `{"id": "HEADBUTT", "upgraded": false}` -- the card played. `null` for anything that is not a card play. |
| `potion` | object \| null | `{"id": "ATTACK_POTION"}` -- the potion drunk. `null` for anything that is not a drink. No `upgraded` twin (a potion has none) and no slot: two belt slots holding the same potion are interchangeable, so a client locates it by identity in its OWN belt, exactly as it locates a card in its own hand. The two sides then never have to agree on belt order. |
| `target_index` | int \| null | Index into the full `Enemies` list -- the same frame `SimCombatHandler.ResolveTarget` reads, so a corpse keeps its slot. `null` when the card or potion took no target. For a drink this is advisory: the engine resolves a null potion target to the first alive enemy exactly as C# `RunSimulator.DoUsePotion` does, and no potion that opens a card-select is single-enemy targeted. |
| `card_index` | int, optional | Since spire-mentor#64: the played card's index in the `hand[]` of the last `advice_request` the mod sent, when the card is in that hand. It tells apart copies with the same id (enchantment amounts 8, 9 and 2 on three Defends). A client checks that its own hand holds a card with that id and upgrade at that index before using it, and otherwise follows the first matching card. The same message also fills a missing `target_index` from that request's `enemies[]`, for a target the play killed. Sent for the first card played after each request only; absent otherwise and from older mods. |
| `ally_index` | int, optional | Co-op, GH #1017: a co-op `AnyAlly` card played at a teammate names them, an index into the board's `allies[]` (as `play`'s). Sent only with two or more living teammates, the only case the engine has a play per teammate (`PlayCardAtAlly`); absent otherwise, so two-player card plays are unchanged. A potion thrown at a teammate names them too, with any number of teammates (drinking and throwing are different moves, `DrinkPotionAtAlly`). |

`detail` alone is a display string ("Bash -> Cultist"), which is enough to
LOG an action and not enough to REPLAY one. A client that wants to keep an
engine mirror in step with the fight needs the replay: without it the advisor
could only re-seed from each new board, so it predicted nothing and every
ordinary change read as a divergence -- 2232 desyncs over 540 decisions on
live run `001-ironclad-a8-0824-1939`, 42x the autopilot's rate. With these
fields plus the client-side turn catch-up it is 171 over 714 (0.24), against
the autopilot's 0.10.

Additive: a client that ignores the new fields sees exactly the old message.
A client that uses them must treat **neither `card` nor `potion` being
present** as "not replayable" and drop its mirror rather than assume the board
did not move -- an older mod build sends none of these fields.

`potion` was added because its absence was expensive. A drink used to arrive
with `card` null and nothing else, which a client could only read as an
unfollowable board change: every fight in which anything was drunk lost its
mirror at that moment, and with it every searched decision for the rest of the
fight. The engine models the drink as a first-class action, so the id is all a
client needs to follow it.

**A card that opens a selection screen reports LATE.** The history entry is
`CardPlayFinishedEntry`, and such a play finishes only once the selection is
answered -- so the screen's own `advice_request` arrives BEFORE the
`human_action` for the card that opened it. A client cannot use this message
to park its mirror on that choice; that is what `card_select`'s
`source_model` is for.

### `human_action` -- v5 / coach additions

New in v5 (coach plan 3). Every field below is additive; a v3 client that
ignores them sees the old message.

| Field | Type | Meaning |
|---|---|---|
| `peeked` | bool | The player pressed the peek key (F5, Coach style) for THIS position before acting. Graders keep the grade but mark it "(peeked)". |
| `position_id` | int | The mod's `state_id` of the position the player acted in: the `state_id` of the advice shown for it, else the current `state_id` when the action was reported. |
| `choice` | object | Non-combat decisions only: `{"index": int \| null, "label": str}`. `index` is in the SAME index space as the advice's `options[].index` for that screen; `null` = skip. |

**`advice_request_id` changes meaning.** It now names **the advice rendered
for exactly this position, or `null`**. The mod remembers the request id and
`state_id` of the last accepted advice reply and forgets both the moment the
position changes (a new advice request is scheduled). The old meaning --
"whatever request was in flight" -- let a fast player's second card point at
the FIRST card's advice. A client must treat `null` as "no advice for this
position" and never fall back to an older one.

**New `action` value `"end_turn"`** (`decision_type: "combat_action"`, no
`card`, no `potion`): the human ended their turn. It is sent when the enemy
side actually starts, not when the button is pressed, so an end turn the game
let the player back out of is never reported. End turns taken by the AI
(takeover F6/F7, advisor autoplay, autopilot) are not reported.

**New `decision_type` values** -- the `advice_for` values of the screen
surfaces: `map_select | card_reward | card_bundle | shop | event | rest_site |
boss_relic | treasure | card_select`. For these, `action` is `"choose"` or
`"skip"` and `choice` is set (`index: null` for a skip). The mod sends one
only when it can tell the pick with certainty:

| `decision_type` | How the mod detects the pick |
|---|---|
| `map_select` | the run's visited map coordinates gain the chosen node |
| `card_reward` | deck diff by card id, count-based; nothing added once the screen is gone = skip (closing the reward screen is the game's skip) |
| `card_bundle` | deck diff: the one bundle whose cards all joined (no skip) |
| `boss_relic`, `treasure` | relic diff by id; nothing added once the screen / room is gone = skip |
| `event` | Harmony prefix on `NEventRoom.OptionButtonClicked(EventOption, int)` (same signature in v0.107.1 and v0.111.0); index by identity of the clicked `EventOption` among the unlocked buttons |
| `rest_site` | Harmony prefix on `NRestSiteRoom.AfterSelectingOption(RestSiteOption)` -- only runs once the option succeeded, so a cancelled smith reports nothing |
| `shop` | one message per purchase (card / relic / potion / removal diff); leaving the shop is not a choice |
| `card_select` (out of combat, single-pick screens only) | the offered deck card that was removed or upgraded (by identity), else the offered card id that joined the deck; never a skip (an enchant or a cancel leaves nothing to read) |

Unknown or ambiguous picks send **nothing** -- never a guessed index. Picks the
AI executed (takeover) are not reported as human picks. In-combat card selects
are not reported in v5.

**Versioned degrade (normative):**

- New `human_action` kinds that an old advisor would mis-handle (end turn: its
  mirror DROPS on any card-less combat action) are sent only after the advisor
  advertised `capabilities.coach >= 1`. Non-combat choices are gated the same
  way.
- `coach` messages are sent only to a mod that advertised it
  (`advice_request.capabilities.coach >= 1`).

So a new mod with an old advisor sends no `end_turn` and gets no chip; an old
mod with a new advisor never receives `coach`.

**v5.1 / coach 2 (normative):**

- The mod sends `combat_ended` and the Advisor-mode `game_over` only to an
  advisor with `capabilities.coach >= 2`.
- The advisor sends `recap` / `autopsy` records only to a mod whose
  `advice_request.capabilities.coach >= 2`. `turn` / `choice` / `withdraw`
  stay at `>= 1`.

So a plan-3 (`coach: 1`) mod or advisor keeps working with chips only: no
recap, no autopsy, no `combat_ended`.

### `coach` -- inbound, new in v5; rendered, never executed

After-the-fact feedback the advisor computes from `human_action`s:

```json
{"action":"coach", "request_id":null, "state_id":null,
 "coach":{"kind":"turn", "id":"turn:n42", "node_id":"n42", "turn":3, "floor":5,
          "verdict":"blunder", "you":["Strike → Cultist","end turn"],
          "ai":["Bash → Cultist","Defend","end turn"], "hp_drop":9.2,
          "win_before":0.96, "win_after":0.94, "peeked":false,
          "ungraded_actions":0}}
```

`request_id` and `state_id` are always `null`: a `coach` message answers no
request and is not tied to the current position. The mod routes it by its
`action` BEFORE the pending autopilot slot (like `advice` and the rewind
verbs), so it can never complete -- or be swallowed by -- an autopilot wait
(`BridgeServer.CoachReceived`). A `coach` message whose `coach` field is not
an object is dropped.

`coach` is one of:

| `kind` | Fields |
|---|---|
| `turn` | `id, node_id, turn, floor, verdict` (`best \| tie \| slip \| blunder`), `you: [str]` (the human's turn, ending `"end turn"`), `ai: [str]` (the AI's line from the turn's first position), `why: str \| null` (optional: what one line visibly did on the board that the other did not -- an enemy woken or killed, the fight won -- e.g. `"Your line wakes Lagavulin Matriarch on turn 1"`; render as its own line when present, GH #888), `hp_drop: number \| null` (expected extra HP lost; 0 when the gap is within search noise, GH #888), `win_before, win_after: number` (win chance of best / played at the turn's first graded decision), `peeked: bool`, `ungraded_actions: int` |
| `choice` | `id, node_id, decision` (the `decision_type`), `label_kind` (display name: "Card reward", "Map", ...), `verdict` (`agree \| tossup \| flag`), `strength` (e.g. "strong preference"), `played: {label, prob, rank}`, `top: {label, prob}`, `alternatives: [{label, prob}]`, `peeked: bool`, `path: {"you": [...], "ai": [...]}` (map only, may be absent; each entry like `advice.path[]`, with `hp` when known) |
| `recap` | **v5.1.** `id` (`"recap:<node_id>"`), `node_id`, `log_name`, `log_idx` (the fight's first decision), `floor, room_type, hp_start, hp_end, hp_lost`, `ai_hp_lost: number \| null` (reserved for the HP the AI's own line would lose; current advisors always send `null` -- the opening search's mean final HP overstated it, GH #856. Render `null` as the HP loss alone), `turns, turns_graded, turns_ungraded, unfinished_turns: int`, `costliest: [<turn record>]` (at most 2, `slip`/`blunder` only, by `severity`, each with `context`). Sent after a won fight. |
| `autopsy` | **v5.1.** `id` (`"autopsy:<run key>"`), `log_name, floor, act`, `items: [{"kind": "turn" \| "choice", "record": <turn \| choice record>}]` (at most 3, display order), `turns_ungraded, decisions_graded: int`. Sent on death. `items` may be empty. |
| `withdraw` | `ids: [str]` -- records undone by a rewind; hide them if shown. May name a `recap:` id. |

**v5.1 additive fields on `turn` and `choice`:**

| Field | Type | Meaning |
|---|---|---|
| `log_name` | string \| null | The workbench run-log file name, as the control plane's `GET /log` names it (sanitized `[A-Za-z0-9._-]`). |
| `log_idx` | int \| null | The replay step index of the record's decision in that log ("open in workbench" seeks to it). |
| `severity` | number | `turn` only: `max(win-chance points, HP)` of the turn's counted actions -- the ranking key. |
| `context` | object | `turn` only: the position at the turn's start, `{hand: [str], energy, max_energy, hp, max_hp, block: int, enemies: [{name: str, hp: int, intent: str}]}` (alive enemies only). |

`context.enemies[].intent` is display text: an attack renders `"attack {damage}"`
or `"attack {damage}×{hits}"`, other intents as the lower-cased `intent_type`,
joined by `" + "` for a multi-intent move (e.g. `"attack 6×2 + debuff"`). The
mod renders it verbatim.

`id` is stable: `"turn:<node_id>"` / `"choice:<node_id>"`, where `node_id` is
the advisor's live run-tree node of the turn's first decision (or of the
choice). Non-combat wording is agreement, never cost or win chance: only a
policy distribution exists for those decisions.

Thresholds belong to the advisor; the mod renders what it is sent, except that
`best`/`tie`/`agree`/`tossup` records show only when the player turned on
"show ✓ on good turns" (default off). Unknown `kind`s are ignored.

### `card_select.source_model` coverage

`source_model` names the model that opened the selection, so a client can
replay the opening play and park its own engine on the choice -- with the rest
of the card (Burning Pact's "draw 2", Brand's Strength) still suspended behind
it. It is filled from two places, in this order:

1. The declared `AbstractModel source` argument, where the entry point has one
   (`FromHand`, `FromHandForDiscard`, `FromHandForUpgrade`).
2. Otherwise `PlayerChoiceContext.LastInvolvedModel` -- the game's own model
   stack, pushed by `CardModel.OnPlayWrapper` for a card play and by
   `HookPlayerChoiceContext` for a hook-driven one.

Rung 2 is what covers the **combat pile** screens (`FromCombatPile`:
Headbutt, Dredge, Seance, Secret Technique, Hologram, Charge, Cleanse, ...) and
the **generative** ones (`FromChooseACardScreen`: Toolbox, Discovery, Quasar,
Splash, the four card potions). Neither declares a `source`, so before this
they arrived unattributed and no client could search them.

The two rungs disagree on purpose and rung 1 wins where both apply: the model
stack tracks the INNERMOST model -- a Sly'd Prepared autoplayed by Survivor
pushes Prepared -- while `source` is the card that owns the selection.

Still expect `null`: a screen opened by something with no model stack, and any
older mod build. `null` means "not attributable", not "no source" -- fall back,
do not guess.

### `card_select` source detail: `source_kind`, `source_target_index`, `source_upgraded`

`source_model` is a NAME. These three say what that name IS and which play it
was, so a client never has to reconstruct either from strings or from the
board.

* **`source_kind`** -- `"card"`, `"potion"`, `"relic"`, `"power"`,
  `"affliction"`, `"enchantment"`, or `"model"` for an `AbstractModel` of no
  recognized subtype. Taken from the model's RUNTIME TYPE, which is the same
  taxonomy `HookPlayerChoiceContext` switches on to decide who owns a choice.

  Without it the only test available to a client is absence: look the id up in
  the hand, then in the other piles, and call it "not a card" when neither has
  it. That misfires exactly where it matters -- a real card that has fallen out
  of the client's copy of the fight reports as "not a card", hiding a mirror
  fault behind a category. `TouchOfInsanity` (a POTION, opening a `FromHand`
  select with `source: this`) and a genuinely lost card were indistinguishable.

  `null` means "unknown", never "not a card".

  A `"potion"` source is REPLAYABLE, not a dead end: the engine models the
  drink as a first-class action, and a potion that opens a card-select parks a
  real choice behind it. What the kind selects is which replay a client
  performs, not whether one is possible at all. The kinds that genuinely
  cannot be replayed are the hook-fired ones -- `"relic"`, `"power"`,
  `"affliction"`, `"enchantment"` -- because no player action corresponds to
  them.

* **`source_target_index`** -- the source card's target as an index into the
  FULL `Enemies` list (a corpse keeps its slot, so the index is stable across a
  kill within one board), or `null` for an untargeted card. Read from
  `CardModel.CurrentTarget` while the play is still in flight.

  This is the one fact a client cannot obtain any other way at screen time.
  The play is reported over `human_action` as a `CardPlayFinishedEntry`, and a
  card that opens a selection does not FINISH until the selection is answered
  -- so that message, target and all, arrives AFTER the advice request it would
  have answered. Lacking it, a client must replay the card at every legal
  target and match the resulting board against the world's, which fails
  whenever its damage prediction is off by any amount.

* **`source_upgraded`** -- whether the copy played was upgraded. The other half
  of "which play was it": two copies in hand are interchangeable, but Burning
  Pact and Burning Pact+ draw different amounts and neither shows in a board
  comparison.

All three are additive and all three may be `null` (older mod build, or a
source with no such property). A client that has them should still VERIFY the
named play reproduces the world's board -- but the meaning of a mismatch
changes: unnamed it means "I cannot tell which play it was" (say nothing);
named it means "my copy of the fight is wrong" (drop it and re-seed).

---

## 6. Known remaining gaps

- No structured `PurchaseStatus`/`UnplayableReason`-aware retry protocol on
  the wire -- `unplayable_reason` is a raw flags-enum string, not a fixed
  vocabulary the client can safely pattern-match beyond string equality.
- `move_history` is capped at 5 entries and is per-combat only (cleared
  each combat, matching `CombatManager.Instance.History`'s own lifetime).
- `CardRewardAlternative` selection (`GetSelectedCardReward`'s
  `alternatives` parameter) is still never surfaced or selectable from the
  wire -- `card_reward`'s `CardRewardSelection.alternative` is always
  `null`. Out of scope for phase 1b (no `card_reward` payload changes were
  requested).
- `card_select`'s `min_select` is what the game passed the selector, so a
  mandatory `FromChooseACardScreen` pick (Toolbox, Knowledge Demon) reports
  `min_select:0` with `cancelable:false`, where the headless host reports
  `min_select:1`. Read `cancelable`, not `min_select`, to tell whether a
  selection may be skipped (section 3).
- Deck-select/upgrade/transform/enchant screens registered as a defensive
  `ICardSelector`-bypass fallback (see README "runtime risks") are
  unaffected by phase 1b and still use the game's own random-choice logic
  if that fallback path is ever actually reached (believed unreachable).

## 7. Rewind lane (protocol v4) -- snapshots + in-process restore, additive only

The mod snapshots the `SerializableRun` at the game's own save points
(room entry + post-combat-with-rewards -- see `SimSnapshots.cs`) and can
restore one in-process (`SimRestore.cs`, the FileDropHandler sequence).
Like the advice lane this is additive: a v2/v3 client that never sends the
verbs below sees only the new broadcast messages, which it may ignore.

Transport: **fire-and-forget commands with broadcast replies.** The verbs
are routed in `BridgeServer.ProcessIncomingMessage` BEFORE the pending
autopilot action slot (like `ping`/`advice`), carry no `request_id`
correlation, and are answered by plain outbound messages. The advisor's
control plane (`realgame_control.py`, localhost HTTP for the workbench)
serializes its own calls, so one-at-a-time is enforced client-side.

### Inbound verbs (client -> mod)

| Verb | Fields | Effect |
|---|---|---|
| `list_snapshots` | -- | Answered with a `snapshots` message. |
| `restore_snapshot` | `snapshot_id` | Rewinds the live run to that snapshot in-process. Answered with `snapshot_restored` on success, `error` on failure. |

### Outbound messages (mod -> client)

| Type | Fields | When |
|---|---|---|
| `snapshot_saved` | `snapshot_id, seq, floor, act, post_combat, run_start_time, ts` | Every capture (i.e. every game save). `post_combat=false` is a room-entry save (standing on the node, room not rolled); `true` is the post-combat save with the reward set pending. |
| `snapshots` | `run_start_time, snapshots[{id, seq, ts, floor, act, post_combat, num_reloads}]` | Reply to `list_snapshots`. |
| `snapshot_restored` | `snapshot_id, floor, state_id` | After ANY successful restore -- including ones triggered by the in-game toolbar, so the client always learns of rewinds. `state_id` is fresh: any advice or action referencing an older id is stale. |
| `error` | `error` in `snapshot_not_found` \| `restore_busy` \| `no_active_run` \| `snapshot_corrupt` \| `restore_failed`, plus `detail`, `snapshot_id` | Failed restore. |

### Semantics and caveats

- Restore is **bit-exact** for the run state (RNG counters fast-forward on
  fresh streams), but a different line after the rewind consumes different
  draws, so downstream offers legitimately diverge from the original line.
- `SetUpSavedSingleplayer` bumps `NumReloads` and re-saves
  `current_run.save` with the restored state -- deliberate ("the run
  continues from here"), via the game's own cloud-safe save path.
- Snapshots persist under `%LOCALAPPDATA%\SpireMentor\snapshots\<start_time>\`
  (never cloud-synced, immune to `CleanupStaleCurrentRunSaves`), so a
  same-run rewind still works after a game restart.
- Mid-combat boards cannot be restored (the game never saves combat
  state); a mid-combat restore lands at the room's entry save.
- **Turn undo** (protocol v4.1): the mod replays the game's own
  CombatReplay tape (recorded for every room) on top of the room-entry
  save, so a mid-combat rewind CAN land at the start of the current player
  turn. Inbound verb: | `undo_turn` | `turn?: int, tape_id?: str` | Undo
  to the start of the current player turn (previous turn when nothing was
  played yet). `turn` >= 1 targets that turn's start instead. `tape_id`
  (the id of a post-combat snapshot whose `has_tape` is true) replays a
  PERSISTED past combat's tape: its room-entry save is reloaded first, so
  this lands mid-fight in a room the run already left -- the workbench
  tree's mid-combat nodes chain exactly this. | .
  Advisor-lane combat `advice_request`s carry `turn` (the player's combat
  turn number) so the tree can map decisions to undo targets; post-combat
  `snapshot_saved` / `snapshots` entries carry `has_tape`.
  Success broadcast: `combat_undone` with `floor, turn, tape_id,
  replayed_events, state_id` (fresh id -- older advice is stale). Errors:
  `undo_busy`, `undo_not_in_combat`, `undo_not_player_turn`,
  `undo_no_tape`, `undo_bad_turn`, `undo_failed`. Recorded card choices replay through the game's
  automated-selector hook; choices outside CardSelectCmd (rare mid-combat
  relic selects) may still pop their UI during the fast-forward.
- **Coach withdrawals** (v5): after `snapshot_restored` or `combat_undone`
  the advisor withdraws every `coach` record whose node is no longer on the
  path to the new position, with `{"action":"coach","coach":{"kind":"withdraw","ids":[...]}}`.
  The mod also hides an unpinned chip on its own when the run rewinds; the
  withdrawal is what removes it from the run log.
- Progress stats / metrics for replayed floors double-count (v1: accepted
  and documented; single-player, private).

---

## 8. State copy (clipboard) -- no wire traffic

`SimStateCopy.Copy()` (toolbar **Copy state**, `Ctrl+Shift+C`) puts the
current position on the clipboard and writes the same bytes to
`%LOCALAPPDATA%\SpireMentor\state-<ts>.json`. Nothing is sent to a client:
this is a hand-carried payload for the workbench's **Import state**
(`sts2-pycli`: `workbench/state_import.py` -> `POST /api/live/import-state`).

The payload is a **normal outbound message**, not an export format:

| Situation | Payload |
|---|---|
| A fight is in progress | `SimCombatHandler.BuildCombatState` stamped `type: advice_request`, `advice_for: combat_action` -- byte-identical to what the advisor lane sends for that board |
| A screen is open | `SimScreenAdvice.Describe().State` stamped `type: advice_request` and that screen's `advice_for` |
| (both of the above) | also the player's `brain` (section 5, v5.2), so a pasted state reproduces the request -- Instinct or Search |
| A run with neither | `{"type": "run_snapshot"}` + the section-1 envelope |

Reusing the wire dialect is the point: the consumer has ONE parser, and a
hand-copied state is one the advisor could have sent. The envelope is what
makes the run rebuildable -- `seed`, `act`, `floor`, `run_state`, `map`
(graph + `visited` + `current`) and `rng` (`run_seed` + every stream cursor)
all ride on every message already, so the consumer needs no new field.

`run_snapshot` is the only type in this document that never crosses the wire.
A client that somehow receives one should ignore it: it answers nothing and
expects no reply.
