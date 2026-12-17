//! What a relic's icon shows (GH #1922): its status and its counter.
//!
//! C# draws two pieces of state on a relic icon (`RelicModel.cs`):
//!
//! * `Status` (`RelicStatus`): `Normal`, `Active` (the icon pulses: the next
//!   trigger fires, or an effect is pending) or `Disabled` (greyed out: used
//!   up, or melted by Toy Box, `Player.MeltRelicInternal`, Player.cs:524).
//! * a counter, `DisplayAmount`, drawn only while `ShowCounter` is true.
//!
//! `Status` is a plain property each relic writes from its hooks. The engine
//! does not store it: the state each write depends on already lives in
//! `Relic.counter` (in combat), `RunState::relic_counters` (between combats)
//! or a few other run fields, so the status is derived here from that state,
//! the way the relic's own `UpdateDisplay` derives it. [`relic_display`] is
//! that projection. The combat wire reads it (`player.relics[].status`), and
//! so does `RunManager.relic_states()`. `act23_state_parity.py
//! --relic-status` checks it against the C# host's `player.relics[].status`.
//!
//! The rules hold at quiescent points (between player actions), which is all
//! a reader sees. Three C# details follow from that:
//!
//! * The `IsActivating` flag several counter relics raise for the length of a
//!   `Cmd.Wait(1f)` flash is always back down: the headless host's
//!   `Cmd.Wait` returns at once (`NonInteractiveMode`), and the live game
//!   drops it a second later.
//! * `ShowCounter => CombatManager.Instance.IsInProgress` reads false outside
//!   combat, so those counters are `None` on the map. `IsInProgress` is
//!   already false when `Hook.AfterCombatEnd` runs (CombatManager.cs:1309).
//! * A `[SavedProperty]` setter that writes `Status` also runs on a save
//!   load; the rules follow continuous play.
//!
//! # Relics covered
//!
//! The decomp has 50 relic classes that write `Status` on v0.111.0 (53 on
//! v0.113.0 / v0.114.0: Bath Robes, Byrdpip and Wuppy join) and 38 that
//! override `ShowCounter` (40), 60 relics in all. Every one is handled below.
//!
//! Four of them write a status the engine's game rules never needed, so it
//! is kept for the icon alone (GH #1991), on the relic's own counter (which
//! no observation reads for a relic without `ShowCounter`):
//!
//! * Pantograph and Bath Robes: `AfterRoomEntered` writes `Active` while the
//!   current map node is a parent of the boss node
//!   ([`RunState::current_map_point_is_boss_parent`]); Bath Robes is also
//!   `Disabled` from the boss fight that spends it to the next room entry.
//! * Regal Pillow: `Active` from a rest-site entry until the owner's
//!   rest-site heal.
//! * Emotion Chip: `Active` from a hit that cost HP until the owner's next
//!   `AfterPlayerTurnStart`. Its trigger latch is a different fact (a hit
//!   not fully blocked, last turn), which the `armed` wire key (GH #1197)
//!   reports.
//!
//! The room-entry ones are written by an entry only, so a relic obtained
//! inside a room stays `Normal` there, as in C#.
//!
//! Winged Boots, Pael's Tooth and Pael's Wing keep their state on the run
//! ([`RunState`] fields), so combat entry copies the number C# shows on each
//! into its fight counter ([`run_carried_counter`]): the counter the C# view
//! sends and the board import reads back. A fight read without the run
//! (`DisplayCtx::run` empty, as on the combat wire) reads that counter; a
//! read with the run reads the run fields.

use crate::relics::RelicKind;
use crate::runstate::RunState;
use crate::{CombatPhase, CombatState, GameVersion, Relic, Side};

/// C# `RelicStatus`, as the icon draws it.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub enum RelicStatus {
    /// The plain icon.
    #[default]
    Normal,
    /// The icon pulses: the next trigger fires, or an effect is pending.
    Active,
    /// The icon is greyed out: used up, or melted.
    Disabled,
}

impl RelicStatus {
    /// The wire / host spelling (`RelicStatus.ToString().ToLowerInvariant()`).
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Normal => "normal",
            Self::Active => "active",
            Self::Disabled => "disabled",
        }
    }
}

/// A relic's icon: its [`RelicStatus`] and the counter drawn on it
/// (`Some(DisplayAmount)` while `ShowCounter`, else `None`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RelicDisplay {
    pub status: RelicStatus,
    pub counter: Option<i32>,
}

/// What a relic is read against: the live fight, the run, or both (a run in
/// combat).
#[derive(Clone, Copy, Debug, Default)]
pub struct DisplayCtx<'a> {
    /// The fight, when one is being read. A finished one (`is_over`) is not
    /// in progress (C# `CombatManager.Instance.IsInProgress`).
    pub combat: Option<&'a CombatState>,
    /// The run, when one is known.
    pub run: Option<&'a RunState>,
    /// `combat` was lost. C# ends a lost fight without `Hook.AfterCombatEnd`
    /// (`CombatManager.ProcessPendingLoss` only drops `IsInProgress`), so each
    /// icon keeps the status of the fight's last moment while the counters
    /// shown only in combat go.
    pub lost: bool,
}

impl DisplayCtx<'_> {
    fn in_combat(self) -> bool {
        self.combat.is_some_and(|c| !c.is_over)
    }

    fn game_version(self) -> GameVersion {
        self.combat
            .map(|c| c.game_version)
            .or(self.run.map(|rs| rs.game_version))
            .unwrap_or_default()
    }
}

/// The fight counter of a relic whose state lives on the run: the number C#
/// shows on it (`DisplayAmount`, 0 while `ShowCounter` is off), which is what
/// the C# view sends as its `counter` and the board import reads back.
/// Combat entry seeds it (`sts2-content` `run_bridge`), so a fight read on its
/// own (the combat wire) shows these relics as C# does. `None` for every
/// other relic.
///
/// * Winged Boots: `3 - TimesUsed`, hidden once used up (WingedBoots.cs:22-26).
/// * Pael's Tooth: the cards it holds (PaelsTooth.cs:27-48).
/// * Pael's Wing: `RewardsSacrificed % 2` (PaelsWing.cs:28-40).
#[must_use]
pub fn run_carried_counter(rs: &RunState, kind: RelicKind) -> Option<i32> {
    match kind {
        RelicKind::WingedBoots => {
            let used = i32::try_from(rs.winged_boots_off_path_used).unwrap_or(i32::MAX);
            Some((3 - used).max(0))
        }
        RelicKind::PaelsTooth => {
            Some(i32::try_from(rs.paels_tooth_stored.len()).unwrap_or(i32::MAX))
        }
        RelicKind::PaelsWing => Some(i32::try_from(rs.pael_sacrificed_count() % 2).unwrap_or(0)),
        _ => None,
    }
}

/// The icon of a relic in a fight read on its own (the combat wire).
#[must_use]
pub fn combat_relic_display(state: &CombatState, relic: &Relic) -> RelicDisplay {
    let ctx = DisplayCtx {
        combat: Some(state),
        run: None,
        lost: state.is_over && !state.player_won,
    };
    relic_display(relic.kind, relic.counter, relic.is_melted, ctx)
}

/// The icon of a relic in the fight of run `rs` (live, or just lost).
#[must_use]
pub fn run_combat_relic_display(rs: &RunState, state: &CombatState, relic: &Relic) -> RelicDisplay {
    let ctx = DisplayCtx {
        combat: Some(state),
        run: Some(rs),
        lost: state.is_over && !state.player_won,
    };
    relic_display(relic.kind, relic.counter, relic.is_melted, ctx)
}

/// The icon of an owned run relic between combats: its counter is
/// `rs.relic_counters[id]`, or the relic's [`RelicKind::initial_counter`]
/// when it has not been through a combat yet (as combat entry seeds it,
/// `sts2-content` `run_bridge`).
#[must_use]
pub fn run_relic_display(rs: &RunState, id: crate::RelicId) -> RelicDisplay {
    let Some(kind) = id.to_relic_kind() else {
        return RelicDisplay::default();
    };
    let counter = rs
        .relic_counters
        .get(&id)
        .copied()
        .unwrap_or_else(|| kind.initial_counter());
    let ctx = DisplayCtx {
        combat: None,
        run: Some(rs),
        lost: false,
    };
    relic_display(kind, counter, rs.melted_relics.contains(&id), ctx)
}

/// The icon of relic `kind` whose engine counter is `counter`.
///
/// A melted relic is `Disabled`: `Player.MeltRelicInternal` sets it
/// (Player.cs:524), and no hook of a melted relic runs again to change it.
/// Except that the melt ([`writes_status_after_its_melt`]) runs inside the
/// `AfterCombatEnd` walk, and a relic whose own `AfterCombatEnd` writes its
/// status overwrites the `Disabled`; it keeps that status from then on.
/// Its counter stays: `DisplayAmount` still reads the relic's fields.
#[must_use]
pub fn relic_display(
    kind: RelicKind,
    counter: i32,
    melted: bool,
    ctx: DisplayCtx<'_>,
) -> RelicDisplay {
    let engine_counter = counter;
    let (mut status, counter) = if ctx.lost && ctx.combat.is_some() {
        (
            live_display(kind, engine_counter, ctx, true).0,
            live_display(kind, engine_counter, ctx, false).1,
        )
    } else {
        live_display(kind, engine_counter, ctx, ctx.in_combat())
    };
    if melted {
        status = if writes_status_after_its_melt(kind, ctx.game_version()) {
            // The status its `AfterCombatEnd` wrote: the out-of-combat one,
            // read off the counter and run fields its hooks no longer move.
            live_display(kind, engine_counter, ctx, false).0
        } else {
            RelicStatus::Disabled
        };
    }
    RelicDisplay { status, counter }
}

/// Toy Box melts a wax relic in its own `AfterCombatEnd` (ToyBox.cs:97-113).
/// `Hook.AfterCombatEnd` walks the listeners `IterateHookListeners`
/// collected before the walk (CombatState.cs:115-140; melted relics are
/// left out only when it starts), and every wax relic comes after Toy Box,
/// which offered it. So the relic Toy Box just melted still runs its own
/// `AfterCombatEnd`, and when that writes `Status` (directly, or through an
/// `UpdateDisplay` setter) the `Disabled` from the melt is overwritten
/// (Kusarigama.cs:126-131: random-loadout Necrobinder 5012 @381, v0.114.0:
/// C# normal, Rust disabled). No hook of the melted relic runs afterwards,
/// so the status stays.
///
/// The relics whose `AfterCombatEnd` writes `Status`, directly or through a
/// property setter (Rainbow Ring, Pumpkin Candle), from a scan of each
/// build's decomp: the same in v0.111.0, v0.113.x and v0.114.0; v0.107.1
/// adds Diamond Diadem.
fn writes_status_after_its_melt(kind: RelicKind, v: GameVersion) -> bool {
    matches!(
        kind,
        RelicKind::ArtOfWar
            | RelicKind::BeltBuckle
            | RelicKind::BrilliantScarf
            | RelicKind::BurningSticks
            | RelicKind::EmotionChip
            | RelicKind::FakeHappyFlower
            | RelicKind::HappyFlower
            | RelicKind::Kunai
            | RelicKind::Kusarigama
            | RelicKind::LetterOpener
            | RelicKind::Metronome
            | RelicKind::OrnamentalFan
            | RelicKind::PaelsEye
            | RelicKind::PaelsFlesh
            | RelicKind::PaelsLegion
            | RelicKind::PaelsTooth
            | RelicKind::Pendulum
            | RelicKind::Pocketwatch
            | RelicKind::PollinousCore
            | RelicKind::PumpkinCandle
            | RelicKind::RainbowRing
            | RelicKind::RedSkull
            | RelicKind::RippleBasin
            | RelicKind::Shuriken
            | RelicKind::StoneCalendar
            | RelicKind::ThrowingAxe
            | RelicKind::UnsettlingLamp
            | RelicKind::Vambrace
    ) || (kind == RelicKind::DiamondDiadem && v < GameVersion::V0_111_0)
}

/// The player creature's `(current_hp, max_hp)`.
fn player_hp(state: &CombatState) -> (i32, i32) {
    state
        .player
        .creature_uid
        .and_then(|uid| state.creatures.iter().find(|c| c.id == uid.0))
        .map_or((state.player.current_hp, state.player.max_hp), |c| {
            (c.current_hp, c.max_hp)
        })
}

/// In the player's turn, before its end-of-turn hooks.
fn player_turn(state: &CombatState) -> bool {
    state.side == Side::Player
        && matches!(
            state.phase,
            CombatPhase::PlayerTurnStart | CombatPhase::PlayerPlayPhase
        )
}

#[allow(clippy::too_many_lines)]
fn live_display(
    kind: RelicKind,
    c: i32,
    ctx: DisplayCtx<'_>,
    in_combat: bool,
) -> (RelicStatus, Option<i32>) {
    use RelicStatus::{Active, Disabled, Normal};
    let fight = ctx.combat.filter(|_| in_combat);
    let v = ctx.game_version();
    // `Active` when `cond`, else `Normal`.
    let pulse = |cond: bool| if cond { Active } else { Normal };
    // Greyed out when `cond`, else `Normal`.
    let spent = |cond: bool| if cond { Disabled } else { Normal };
    // The `ShowCounter => CombatManager.Instance.IsInProgress` relics.
    let shown_in_combat = |n: i32| in_combat.then_some(n);
    match kind {
        // ---- every-Nth-trigger counters, carried across combats ----
        // `CardsPlayed % 4`, Active at 3 (IronClub.cs:78). Saved, never reset.
        RelicKind::IronClub => (pulse(c.rem_euclid(4) == 3), Some(c.rem_euclid(4))),
        // `AttacksPlayed % 10`, Active at 9 (Nunchaku.cs:83, PenNib.cs:89).
        // The engine counts Nunchaku without the modulo; Pen Nib keeps 0..=9.
        RelicKind::Nunchaku | RelicKind::PenNib => {
            (pulse(c.rem_euclid(10) == 9), Some(c.rem_euclid(10)))
        }
        // `SkillsPlayed` (10 taken off at each trigger), Active at 9
        // (TuningFork.cs:87). The engine counts without the subtraction.
        RelicKind::TuningFork => (pulse(c.rem_euclid(10) == 9), Some(c.rem_euclid(10))),
        // `StarsSpent % 10`, Active at 9, no combat-end reset
        // (GalacticDust.cs:83).
        RelicKind::GalacticDust => (pulse(c.rem_euclid(10) == 9), Some(c.rem_euclid(10))),
        // `TurnsSeen = (TurnsSeen + 1) % 3`, Active at 2 (HappyFlower.cs:84);
        // `AfterCombatEnd` writes Normal (:103) and keeps the count. The engine
        // counts turns without the modulo. v0.114.0 moves the write to
        // `BeforeSideTurnStart`: the same value between actions.
        RelicKind::HappyFlower => (
            pulse(in_combat && c.rem_euclid(3) == 2),
            Some(c.rem_euclid(3)),
        ),
        // The same with `% 5`, Active at 4 (FakeHappyFlower.cs:84, :103).
        RelicKind::FakeHappyFlower => (
            pulse(in_combat && c.rem_euclid(5) == 4),
            Some(c.rem_euclid(5)),
        ),
        // `TurnsSeen` 0..=2, Active at 2 (Pendulum.cs:83), Normal at combat
        // end (:114) with the count kept. The status is written only at the
        // tick, so a combat entered at 2 shows Normal until its first one.
        RelicKind::Pendulum => (
            pulse(c == 2 && fight.is_some_and(|s| s.combat_log.pendulum_ticked_this_combat)),
            Some(c),
        ),
        // `TurnsSeen` 0..=3, Active at 3 (PollinousCore.cs:83), Normal at
        // combat end (:100).
        RelicKind::PollinousCore => (pulse(in_combat && c == 3), Some(c)),
        // `CardsExhausted`, Active at 4 (JossPaper.cs:71); `AfterCombatEnd`
        // leaves the status. v0.113.0 takes the `% 5` before the draw
        // (v0.111.0 after it), which shows only while that draw waits on a
        // choice: the engine keeps 5 until the draw settles.
        RelicKind::JossPaper => {
            let n = if v >= GameVersion::V0_113_0 {
                c.rem_euclid(5)
            } else {
                c
            };
            (pulse(n == 4), Some(n))
        }
        // `SwoopsPlayed` capped at 6, Active at 6 (v0.113.0 Byrdpip.cs); no
        // counter before v0.113.0.
        RelicKind::Byrdpip if v >= GameVersion::V0_113_0 => (pulse(c >= 6), Some(c.min(6))),
        // ---- counters that only count (Status never written) ----
        // `CombatRewardsSeen % 2` (v0.107.1: `CombatsSeen % 2`).
        RelicKind::LastingCandy => (Normal, Some(c.rem_euclid(2))),
        // `CardsAdded % 5`; the engine stores it already reduced.
        RelicKind::BookOfFiveRings => (Normal, Some(c.rem_euclid(5))),
        // `CombatsSeen % 3`.
        RelicKind::FishingRod => (Normal, Some(c.rem_euclid(3))),
        // `TimesLifted`.
        RelicKind::Girya => (Normal, Some(c)),
        // `ElitesDefeated`; the engine counts down from 5.
        RelicKind::SwordOfStone => (Normal, Some(5 - c)),
        // `RewardsSacrificed % 2`, a run field ([`run_carried_counter`]).
        RelicKind::PaelsWing => (Normal, Some(run_carried(ctx, kind, c))),
        // Cards played this turn, in combat only. v0.113.0 counts
        // `History.CardPlaysStarted` this turn.
        RelicKind::VelvetChoker => (
            Normal,
            fight.map(|s| {
                if v >= GameVersion::V0_113_0 {
                    i32::try_from(s.player.card_plays_started_this_turn).unwrap_or(i32::MAX)
                } else {
                    c
                }
            }),
        ),
        // ---- per-turn counters, shown in combat only ----
        // `AttacksPlayedThisTurn % 3`, Active at 2 (Kunai.cs:85,
        // Shuriken.cs:85, OrnamentalFan.cs:85); Normal at combat end.
        RelicKind::Kunai | RelicKind::Shuriken | RelicKind::OrnamentalFan => (
            pulse(in_combat && c.rem_euclid(3) == 2),
            shown_in_combat(c.rem_euclid(3)),
        ),
        // The same rule (Kusarigama.cs:82, LetterOpener.cs:82), but before
        // v0.113.0 `AfterCombatEnd` writes `Status = Normal` and then
        // `IsActivating = false`, whose `UpdateDisplay` puts `Active` back when
        // the last turn's count sat at 2 (Kusarigama.cs:132,
        // LetterOpener.cs:131). It stays until `BeforeCombatStart` resets the
        // count, which the engine also carries until then. v0.113.0 clears
        // the count (Kusarigama) or writes Normal last (LetterOpener).
        RelicKind::Kusarigama | RelicKind::LetterOpener => (
            pulse(c.rem_euclid(3) == 2 && (in_combat || v < GameVersion::V0_113_0)),
            shown_in_combat(c.rem_euclid(3)),
        ),
        // `CardsPlayedThisTurn`, Active one card before the free one, counter
        // hidden from the free one on (BrilliantScarf.cs:20-53).
        RelicKind::BrilliantScarf => {
            let k = crate::hooks::brilliant_scarf_free_after(v);
            (
                pulse(in_combat && c == k),
                (in_combat && c <= k).then_some(c),
            )
        }
        // Cards played this turn (low byte), Active while at most 3
        // (Pocketwatch.cs:96); Normal at combat end.
        RelicKind::Pocketwatch => {
            let t = c & 0xff;
            (pulse(in_combat && t <= 3), shown_in_combat(t))
        }
        // `OrbsChanneled`, capped at 7 by the engine; Active at 6, counter
        // hidden from 7 on (Metronome.cs:26-42, :113); reset at combat end.
        RelicKind::Metronome => (
            pulse(in_combat && c == 6),
            (in_combat && c < 7).then_some(c.min(7)),
        ),
        // `TurnNumber`, shown while Normal; Active from turn 3 on
        // (PaelsFlesh.cs:19-27, :80).
        RelicKind::PaelsFlesh => match fight {
            Some(s) if s.turn_number() >= 3 => (Active, None),
            Some(s) => (Normal, Some(i32::from(s.turn_number()))),
            None => (Normal, None),
        },
        // `TurnNumber` while below 7; Active on turn 7 from its start to its
        // `BeforeSideTurnEnd` (StoneCalendar.cs:24-50, :80-92).
        RelicKind::StoneCalendar => match fight {
            Some(s) => {
                let turn = s.turn_number();
                (
                    pulse(turn == 7 && player_turn(s)),
                    (turn < 7).then_some(i32::from(turn)),
                )
            }
            None => (Normal, None),
        },
        // `Cooldown` turns left (shown while > 0); Active once it is down
        // (PaelsLegion.cs:38-56, :180-195). The engine's `counter < 0` is a
        // latched play still resolving, before the cooldown starts.
        RelicKind::PaelsLegion => (
            pulse(in_combat && c <= 0),
            (in_combat && c > 0).then_some(c),
        ),
        // ---- once-per-combat / per-turn latches (Active while armed) ----
        // Active from each energy reset until an Attack is played while the
        // last turn had none (ArtOfWar.cs:73, :95). `counter` is 0 until an
        // Attack this turn or last turn.
        RelicKind::ArtOfWar => (pulse(in_combat && c == 0), None),
        // Active while the potion belt is empty (BeltBuckle.cs:117-127), as
        // refreshed after each potion gain / discard / use. A potion whose own
        // card-select is open has left the belt, but its `AfterPotionUsed`
        // (`pending_potion_hook_resume`) has not run: the icon still shows the
        // belt that held it.
        RelicKind::BeltBuckle => (
            pulse(fight.is_some_and(|s| {
                s.player.potions.is_empty() && s.pending_potion_hook_resume.is_none()
            })),
            None,
        ),
        // Armed (0) from combat-room entry until the first exhausted Skill
        // (BurningSticks.cs:40-59), the doubled play (ThrowingAxe.cs:34-62),
        // the doubled block (Vambrace.cs:53-120).
        RelicKind::BurningSticks | RelicKind::ThrowingAxe | RelicKind::Vambrace => {
            (pulse(in_combat && c == 0), None)
        }
        // Armed until its card finishes (`counter == 2`)
        // (UnsettlingLamp.cs:68-157).
        RelicKind::UnsettlingLamp => (pulse(in_combat && c != 2), None),
        // Active at each player turn start while unused this combat, Normal
        // from the start of the turn's first hand-played card
        // (`BeforeCardPlayed`, PaelsEye.cs:63-106), through the enemy turn.
        // Bit 0 is "used", bit 1 "a hand play finished this turn", bit 2 "a
        // hand play started this turn" (so a choice inside that first play
        // already reads Normal).
        RelicKind::PaelsEye => (pulse(in_combat && c.trailing_zeros() >= 3), None),
        // ---- statuses written on room entry (GH #1991) ----
        // Active while the room entered last is on a parent of the boss node
        // (Pantograph.cs:16-25); never reset at combat end. Counter 1.
        RelicKind::Pantograph => (pulse(c & 1 != 0), None),
        // The same (BathRobes.cs:35-44), but greyed out from the boss fight
        // that spends it (`WasUsed`, :28-31, :46-54) to the next room entry.
        RelicKind::BathRobes => {
            use crate::relic_effects::v0113_event::{BATH_ROBES_BOSS_PARENT, BATH_ROBES_USED_HERE};
            let status = if c & BATH_ROBES_USED_HERE != 0 {
                Disabled
            } else {
                pulse(c & BATH_ROBES_BOSS_PARENT != 0)
            };
            (status, None)
        }
        // Active from a rest-site entry until the owner's rest-site heal
        // (RegalPillow.cs:28-60). Counter 1.
        RelicKind::RegalPillow => (pulse(c & 1 != 0), None),
        // Active from a hit that cost HP (`UnblockedDamage > 0`) to the
        // owner's next `AfterPlayerTurnStart`; Normal at combat end
        // (EmotionChip.cs:21-63). Its own counter bit, not the trigger latch.
        RelicKind::EmotionChip => (
            pulse(in_combat && crate::relic_effects::emotion_chip::status_active(c)),
            None,
        ),
        // Active from each player turn start until an Attack is played
        // (RippleBasin.cs:36-62); Normal through the enemy turn.
        RelicKind::RippleBasin => (pulse(fight.is_some_and(|s| c == 0 && player_turn(s))), None),
        // Active once it has activated this turn (RainbowRing.cs:90).
        RelicKind::RainbowRing => (
            pulse(in_combat && c & crate::relic_effects::helpers::RAINBOW_RING_MASK_ACTIVATED != 0),
            None,
        ),
        // Active while `StrengthApplied`, the HP-under-half latch
        // (RedSkull.cs:67-83); Normal at combat end.
        RelicKind::RedSkull => (pulse(in_combat && c == 1), None),
        // Active while HP is at or under half (MeatOnTheBone.cs:24, :43), as
        // re-read on each HP change in combat; Normal once the victory heal
        // fires.
        RelicKind::MeatOnTheBone => (
            pulse(fight.is_some_and(|s| {
                let (hp, max) = player_hp(s);
                max > 0 && hp <= max * 50 / 100
            })),
            None,
        ),
        // A pending +2 Energy for the next combat (VenerableTeaSet.cs:36,
        // FakeVenerableTeaSet.cs:38): latched at a rest site, spent at the
        // next fight's first energy reset.
        RelicKind::VenerableTeaSet | RelicKind::FakeVenerableTeaSet => (pulse(c == 1), None),
        // ---- used-up relics ----
        // A latch set once spent: `WasUsed` (LizardTail.cs:33),
        // `HasItemBeenBought` (MawBank.cs:36), `HasTriggered`
        // (LavaRock.cs:61), `IsUsed` (SilkenTress.cs:37).
        RelicKind::LizardTail
        | RelicKind::MawBank
        | RelicKind::LavaRock
        | RelicKind::SilkenTress => (spent(c != 0), None),
        // `CombatsLeft`, greyed out at 0 (BoneTea.cs:45, TeaOfDiscourtesy.cs:51)
        // — Tea of Discourtesy already during its one combat, which takes it
        // to 0 at `BeforeCombatStart`.
        RelicKind::BoneTea | RelicKind::TeaOfDiscourtesy => (spent(c <= 0), None),
        // The same, with `max(0, CombatsLeft)` on the icon (EmberTea.cs:27-52).
        RelicKind::EmberTea => (spent(c <= 0), Some(c.max(0))),
        // `KindleCount`, greyed out at 0 (PumpkinCandle.cs:45).
        RelicKind::PumpkinCandle => (spent(c <= 0), Some(c)),
        // `CurrentHp` of the pet, greyed out at 0 (v0.113.0 Wuppy.cs:65-81).
        // Between combats the run's `wuppy_current_hp` (unset: `MaxHp`).
        RelicKind::Wuppy => {
            let hp = match (in_combat, ctx.run) {
                (false, Some(rs)) => rs.wuppy_current_hp(),
                _ => c,
            };
            (spent(hp == 0), Some(hp))
        }
        // `3 - TimesUsed` uses (shown while any are left), greyed out once
        // spent and a treasure room has been entered (SilverCrucible.cs:34-90).
        // The engine packs `(treasure rooms << 8) | times used`.
        RelicKind::SilverCrucible => {
            let used = c & 0xff;
            let treasure = (c >> 8) & 0xff;
            (
                spent(used >= 3 && treasure > 0),
                (used < 3).then_some(3 - used),
            )
        }
        // `CombatsSeen % 3` until all its relics melted, then greyed out
        // (ToyBox.cs:32-76): 4 relics on v0.107.1, 5 later.
        RelicKind::ToyBox => {
            let relics = if v == GameVersion::V0_107_1 { 4 } else { 5 };
            let n = 3 * relics;
            (spent(c >= n), (c < n).then_some(c.rem_euclid(3)))
        }
        // `5 - CombatsFinished` (shown while positive), greyed out once it gave
        // its relic (WongosMysteryTicket.cs:28-67). The engine's `-1` is the
        // "gave relic" mark.
        RelicKind::WongosMysteryTicket => (spent(c < 0), (0..5).contains(&c).then_some(5 - c)),
        // `3 - TimesUsed` off-path moves, greyed out at 0 (WingedBoots.cs:24-99),
        // a run field ([`run_carried_counter`]).
        RelicKind::WingedBoots => {
            let left = run_carried(ctx, kind, c);
            (spent(left <= 0), (left > 0).then_some(left))
        }
        // The cards it holds (shown while any), greyed out once empty
        // (PaelsTooth.cs:27-118), a run field ([`run_carried_counter`]). The
        // status is written after the stash pick resolves.
        RelicKind::PaelsTooth => match ctx.run {
            Some(rs) if paels_tooth_stash_open(rs) => (Normal, None),
            _ => {
                let n = run_carried(ctx, kind, c);
                (spent(n <= 0), (n > 0).then_some(n))
            }
        },
        _ => (Normal, None),
    }
}

/// A run-carried relic's shown number ([`run_carried_counter`]): off the run
/// when it is known, else the fight counter combat entry seeded with it.
fn run_carried(ctx: DisplayCtx<'_>, kind: RelicKind, counter: i32) -> i32 {
    ctx.run
        .and_then(|rs| run_carried_counter(rs, kind))
        .unwrap_or(counter)
}

/// Pael's Tooth's `AfterObtained` pick is open: the stash choice, or the
/// removal batch the interactive removal driver runs it as
/// (`listener_paels_tooth_after_obtained`).
fn paels_tooth_stash_open(rs: &RunState) -> bool {
    rs.pending_removal_paels_tooth
        || rs
            .pending_choice
            .as_ref()
            .is_some_and(|pc| pc.kind == crate::ChoiceKind::PaelsToothStash)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::RelicId;

    fn display(kind: RelicKind, counter: i32, ctx: DisplayCtx<'_>) -> RelicDisplay {
        relic_display(kind, counter, false, ctx)
    }

    fn combat() -> CombatState {
        CombatState {
            phase: CombatPhase::PlayerPlayPhase,
            side: Side::Player,
            round: 1,
            ..Default::default()
        }
    }

    fn fight(s: &CombatState) -> DisplayCtx<'_> {
        DisplayCtx {
            combat: Some(s),
            ..Default::default()
        }
    }

    fn run(rs: &RunState) -> DisplayCtx<'_> {
        DisplayCtx {
            run: Some(rs),
            ..Default::default()
        }
    }

    const ACTIVE: RelicStatus = RelicStatus::Active;
    const NORMAL: RelicStatus = RelicStatus::Normal;
    const DISABLED: RelicStatus = RelicStatus::Disabled;

    #[test]
    fn venerable_tea_set_pulses_while_its_energy_is_pending() {
        let rs = RunState::default();
        assert_eq!(
            display(RelicKind::VenerableTeaSet, 1, run(&rs)).status,
            ACTIVE
        );
        assert_eq!(
            display(RelicKind::VenerableTeaSet, 0, run(&rs)).status,
            NORMAL
        );
        assert_eq!(
            display(RelicKind::VenerableTeaSet, 1, run(&rs)).counter,
            None
        );
    }

    /// C# writes Pendulum's status only where `TurnsSeen` ticks
    /// (`BeforeHandDraw`, Pendulum.cs:76-89) and resets it at combat end, while
    /// `TurnsSeen` carries over. A combat entered at `TurnsSeen == 2` shows
    /// Normal until the first tick: a Toolbox pick earlier in the same
    /// `BeforeHandDraw` walk is made under a Normal Pendulum (loadout Silent
    /// v0.114.0 5086).
    #[test]
    fn pendulum_lights_only_once_it_has_ticked_this_combat() {
        let mut s = combat();
        let d = display(RelicKind::Pendulum, 2, fight(&s));
        assert_eq!((d.status, d.counter), (NORMAL, Some(2)));
        s.combat_log.pendulum_ticked_this_combat = true;
        let d = display(RelicKind::Pendulum, 2, fight(&s));
        assert_eq!((d.status, d.counter), (ACTIVE, Some(2)));
        assert_eq!(display(RelicKind::Pendulum, 1, fight(&s)).status, NORMAL);
    }

    #[test]
    fn kunai_counts_attacks_this_turn_mod_three_in_combat_only() {
        let s = combat();
        let d = display(RelicKind::Kunai, 5, fight(&s));
        assert_eq!((d.status, d.counter), (ACTIVE, Some(2)));
        let d = display(RelicKind::Kunai, 3, fight(&s));
        assert_eq!((d.status, d.counter), (NORMAL, Some(0)));
        let rs = RunState::default();
        assert_eq!(
            display(RelicKind::Kunai, 2, run(&rs)),
            RelicDisplay::default()
        );
    }

    #[test]
    fn kusarigama_stays_active_out_of_combat_before_v0_113() {
        let mut rs = RunState {
            game_version: GameVersion::V0_111_0,
            ..Default::default()
        };
        assert_eq!(display(RelicKind::Kusarigama, 2, run(&rs)).status, ACTIVE);
        rs.game_version = GameVersion::V0_113_0;
        assert_eq!(display(RelicKind::Kusarigama, 2, run(&rs)).status, NORMAL);
    }

    #[test]
    fn nunchaku_and_pen_nib_pulse_before_the_tenth_attack_and_carry_over() {
        let rs = RunState::default();
        let d = display(RelicKind::Nunchaku, 19, run(&rs));
        assert_eq!((d.status, d.counter), (ACTIVE, Some(9)));
        let d = display(RelicKind::PenNib, 4, run(&rs));
        assert_eq!((d.status, d.counter), (NORMAL, Some(4)));
    }

    #[test]
    fn used_up_relics_grey_out() {
        let rs = RunState::default();
        assert_eq!(display(RelicKind::LizardTail, 1, run(&rs)).status, DISABLED);
        assert_eq!(display(RelicKind::LizardTail, 0, run(&rs)).status, NORMAL);
        let d = display(RelicKind::EmberTea, 0, run(&rs));
        assert_eq!((d.status, d.counter), (DISABLED, Some(0)));
        let d = display(RelicKind::WongosMysteryTicket, 2, run(&rs));
        assert_eq!((d.status, d.counter), (NORMAL, Some(3)));
        let d = display(RelicKind::WongosMysteryTicket, -1, run(&rs));
        assert_eq!((d.status, d.counter), (DISABLED, None));
    }

    #[test]
    fn a_melted_relic_is_disabled() {
        let s = combat();
        let d = relic_display(RelicKind::Anchor, 0, true, fight(&s));
        assert_eq!(d.status, DISABLED);
    }

    /// Toy Box melts the relic inside `Hook.AfterCombatEnd`, whose listeners
    /// were collected first; the melted relic's own `AfterCombatEnd` runs
    /// after and writes `Status = Normal` over the `Disabled` (Kunai.cs:123-129,
    /// Kusarigama.cs:126-131). Random-loadout Necrobinder 5012 @381, v0.114.0:
    /// C# normal, Rust disabled.
    #[test]
    fn a_relic_whose_combat_end_writes_its_status_overwrites_the_melt() {
        let s = combat();
        let d = relic_display(RelicKind::Kunai, 2, true, fight(&s));
        assert_eq!((d.status, d.counter), (NORMAL, Some(2)), "counter stays");
        let mut rs = RunState {
            game_version: GameVersion::V0_114_0,
            ..Default::default()
        };
        assert_eq!(
            relic_display(RelicKind::Kusarigama, 0, true, run(&rs)).status,
            NORMAL
        );
        // v0.111.0's `AfterCombatEnd` leaves an Active Kusarigama at 2.
        rs.game_version = GameVersion::V0_111_0;
        assert_eq!(
            relic_display(RelicKind::Kusarigama, 2, true, run(&rs)).status,
            ACTIVE
        );
    }

    /// Rainbow Ring's and Pumpkin Candle's `AfterCombatEnd` write `Status`
    /// through a property setter (RainbowRing.cs `ActivationCountThisTurn`,
    /// PumpkinCandle.cs `KindleCount`), so a melt is overwritten there too.
    /// Round-3 loadout Necrobinder v0.114.0 5206 @647: C# normal, Rust
    /// disabled.
    #[test]
    fn setter_written_combat_end_statuses_overwrite_the_melt() {
        let rs = RunState {
            game_version: GameVersion::V0_114_0,
            ..Default::default()
        };
        assert_eq!(
            relic_display(RelicKind::RainbowRing, 0, true, run(&rs)).status,
            NORMAL
        );
        assert_eq!(
            relic_display(RelicKind::PumpkinCandle, 2, true, run(&rs)).status,
            NORMAL
        );
        assert_eq!(
            relic_display(RelicKind::PumpkinCandle, 0, true, run(&rs)).status,
            DISABLED
        );
    }

    #[test]
    fn stone_calendar_pulses_on_turn_seven_only_in_the_player_turn() {
        let mut s = combat();
        s.round = 7;
        assert_eq!(
            display(RelicKind::StoneCalendar, 0, fight(&s)),
            RelicDisplay {
                status: ACTIVE,
                counter: None
            }
        );
        s.phase = CombatPhase::EnemyTurnExec;
        s.side = Side::Enemy;
        assert_eq!(
            display(RelicKind::StoneCalendar, 0, fight(&s)).status,
            NORMAL
        );
        s.round = 4;
        assert_eq!(
            display(RelicKind::StoneCalendar, 0, fight(&s)).counter,
            Some(4)
        );
    }

    #[test]
    fn a_finished_fight_is_not_in_progress() {
        let mut s = combat();
        s.is_over = true;
        s.player_won = true;
        assert_eq!(
            display(RelicKind::Kunai, 2, fight(&s)),
            RelicDisplay::default()
        );
    }

    /// A lost fight skips `AfterCombatEnd`: Kunai keeps pulsing, but its
    /// combat-only counter goes with `IsInProgress`. A won one resets.
    #[test]
    fn a_lost_fight_keeps_its_statuses() {
        let mut s = combat();
        s.is_over = true;
        s.player_won = false;
        let r = Relic {
            id: std::num::NonZeroU32::new(1).expect("non-zero"),
            kind: RelicKind::Kunai,
            counter: 2,
            is_wax: false,
            is_melted: false,
        };
        let d = combat_relic_display(&s, &r);
        assert_eq!((d.status, d.counter), (ACTIVE, None));
        s.player_won = true;
        assert_eq!(combat_relic_display(&s, &r), RelicDisplay::default());
    }

    /// Belt Buckle pulses on an empty belt, but not while the potion that
    /// emptied it still has its card-select open (no `AfterPotionUsed` yet).
    #[test]
    fn belt_buckle_waits_for_the_last_potion_to_finish() {
        let mut s = combat();
        assert_eq!(display(RelicKind::BeltBuckle, 0, fight(&s)).status, ACTIVE);
        s.pending_potion_hook_resume = Some(crate::PendingPotionHookResume {
            kind: crate::potions::PotionKind::AttackPotion,
            target: None,
        });
        assert_eq!(display(RelicKind::BeltBuckle, 0, fight(&s)).status, NORMAL);
    }

    #[test]
    fn run_only_relics_need_the_run() {
        let mut rs = RunState {
            winged_boots_off_path_used: 3,
            ..Default::default()
        };
        let d = display(RelicKind::WingedBoots, 0, run(&rs));
        assert_eq!((d.status, d.counter), (DISABLED, None));
        rs.winged_boots_off_path_used = 1;
        assert_eq!(
            display(RelicKind::WingedBoots, 0, run(&rs)).counter,
            Some(2)
        );
    }

    /// GH #2004: a fight read without its run (the combat wire) reads the
    /// number combat entry copied into the counter, as C# shows it.
    #[test]
    fn run_carried_relics_read_the_fight_counter_without_the_run() {
        let s = combat();
        let d = display(RelicKind::WingedBoots, 2, fight(&s));
        assert_eq!((d.status, d.counter), (NORMAL, Some(2)));
        let d = display(RelicKind::WingedBoots, 0, fight(&s));
        assert_eq!((d.status, d.counter), (DISABLED, None));
        let d = display(RelicKind::PaelsTooth, 3, fight(&s));
        assert_eq!((d.status, d.counter), (NORMAL, Some(3)));
        let d = display(RelicKind::PaelsTooth, 0, fight(&s));
        assert_eq!((d.status, d.counter), (DISABLED, None));
        let d = display(RelicKind::PaelsWing, 1, fight(&s));
        assert_eq!((d.status, d.counter), (NORMAL, Some(1)));
    }

    /// The seeded counter is the number the run read shows.
    #[test]
    fn run_carried_counter_is_the_run_display_counter() {
        let mut rs = RunState {
            winged_boots_off_path_used: 1,
            ..Default::default()
        };
        assert_eq!(run_carried_counter(&rs, RelicKind::WingedBoots), Some(2));
        rs.winged_boots_off_path_used = 4;
        assert_eq!(run_carried_counter(&rs, RelicKind::WingedBoots), Some(0));
        assert_eq!(run_carried_counter(&rs, RelicKind::PaelsTooth), Some(0));
        assert_eq!(run_carried_counter(&rs, RelicKind::PaelsWing), Some(0));
        assert_eq!(run_carried_counter(&rs, RelicKind::Anchor), None);
    }

    /// `PaelsTooth.UpdateCardList` writes the status only once its
    /// `AfterObtained` select returns (PaelsTooth.cs:27-118), so the icon
    /// stays plain while the pick is open. The interactive removal driver
    /// runs that pick as a removal batch, not as the stash choice: the
    /// sweep greyed the icon there (random-loadout Silent 5007 @311 and
    /// five more seeds across Defect, Regent, Necrobinder, v0.114.0: C#
    /// normal, Rust disabled).
    #[test]
    fn paels_tooth_stays_plain_while_its_removal_pick_is_open() {
        let mut rs = RunState::default();
        assert_eq!(display(RelicKind::PaelsTooth, 0, run(&rs)).status, DISABLED);
        rs.pending_removal_paels_tooth = true;
        rs.pending_deck_removals = 5;
        assert_eq!(
            display(RelicKind::PaelsTooth, 0, run(&rs)),
            RelicDisplay::default()
        );
    }

    /// GH #1991: the room-entry statuses, read off the relic's counter, in
    /// a fight and out of one alike (no combat-end reset).
    #[test]
    fn room_entry_statuses_read_the_relic_counter() {
        use crate::relic_effects::v0113_event::{
            BATH_ROBES_BOSS_PARENT, BATH_ROBES_USED, BATH_ROBES_USED_HERE,
        };
        let rs = RunState::default();
        let s = combat();
        for ctx in [run(&rs), fight(&s)] {
            for kind in [RelicKind::Pantograph, RelicKind::RegalPillow] {
                assert_eq!(display(kind, 1, ctx).status, ACTIVE, "{kind:?}");
                assert_eq!(display(kind, 0, ctx).status, NORMAL, "{kind:?}");
            }
            let robes = |c| display(RelicKind::BathRobes, c, ctx).status;
            assert_eq!(robes(0), NORMAL);
            assert_eq!(robes(BATH_ROBES_BOSS_PARENT), ACTIVE);
            assert_eq!(robes(BATH_ROBES_USED | BATH_ROBES_USED_HERE), DISABLED);
            // A later act's boss parent pulses again, used up or not.
            assert_eq!(robes(BATH_ROBES_USED), NORMAL);
            assert_eq!(robes(BATH_ROBES_USED | BATH_ROBES_BOSS_PARENT), ACTIVE);
        }
    }

    /// GH #1991: Emotion Chip's icon is its own bit (0b100), not the trigger
    /// latch (0b01 / 0b10), and it is plain once the fight is won.
    #[test]
    fn emotion_chip_status_is_not_its_trigger_latch() {
        let s = combat();
        let chip = |c| display(RelicKind::EmotionChip, c, fight(&s)).status;
        assert_eq!(chip(0b011), NORMAL, "latched, but no HP lost");
        assert_eq!(chip(0b100), ACTIVE);
        assert_eq!(chip(0b110), ACTIVE);
        let mut won = combat();
        won.is_over = true;
        won.player_won = true;
        assert_eq!(
            display(RelicKind::EmotionChip, 0b100, fight(&won)).status,
            NORMAL
        );
    }

    /// GH #1991: Pael's Eye goes plain when the turn's first hand play
    /// starts (bit 2), not only once it finishes (bit 1).
    #[test]
    fn paels_eye_goes_plain_at_the_start_of_the_first_hand_play() {
        let s = combat();
        let eye = |c| display(RelicKind::PaelsEye, c, fight(&s)).status;
        assert_eq!(eye(0), ACTIVE);
        assert_eq!(eye(crate::combat_loop::PAELS_EYE_HAND_PLAY_STARTED), NORMAL);
        assert_eq!(eye(0b10), NORMAL);
        assert_eq!(eye(0b01), NORMAL);
    }

    #[test]
    fn run_relic_display_reads_the_run_counter_or_the_initial_one() {
        let mut rs = RunState::default();
        rs.relics.push(RelicId::EmberTea);
        assert_eq!(run_relic_display(&rs, RelicId::EmberTea).counter, Some(5));
        rs.relic_counters.insert(RelicId::EmberTea, 0);
        assert_eq!(run_relic_display(&rs, RelicId::EmberTea).status, DISABLED);
        rs.relics.push(RelicId::VenerableTeaSet);
        rs.relic_counters.insert(RelicId::VenerableTeaSet, 1);
        assert_eq!(
            run_relic_display(&rs, RelicId::VenerableTeaSet).status,
            ACTIVE
        );
    }
}
