//! v0.115.0's shared (non-Fool) rule changes against v0.114.0 (GH #2197),
//! each pinned on `V0_115_0` and checked unchanged on `V0_114_0`. Expected
//! values are read off the decomps (the v0.115.0 tree in `sts2-wiki`), not
//! off the engine.

use std::num::NonZeroU32;

use sts2_core::hooks::{CreatureRef, TurnSideCtx, ValueProps};
use sts2_core::{
    CombatPhase, CombatState, CreatureUid, GameVersion, MonsterKind, Power, PowerKind, PowerUid,
    Side,
};

const V114: GameVersion = GameVersion::V0_114_0;
const V115: GameVersion = GameVersion::V0_115_0;

/// A 100-HP player in the play phase and one Nibbit (`hp` HP, no block).
fn fresh(version: GameVersion, enemy_hp: i32) -> (CombatState, CreatureUid) {
    sts2_content::cards::dispatch::ensure_installed();
    sts2_content::relics::dispatch::ensure_installed();
    let mut state = CombatState {
        game_version: version,
        ..CombatState::default()
    };
    state.player.current_hp = 100;
    state.player.max_hp = 100;
    state.player.energy = 5;
    state.player.max_energy = 3;
    state.round = 1;
    let _ = state.init_player_creature();
    let enemy = state.spawn_enemy(MonsterKind::Nibbit);
    let c = creature_mut(&mut state, enemy);
    c.current_hp = enemy_hp;
    c.max_hp = enemy_hp;
    c.block = 0;
    c.ai = None;
    state.phase = CombatPhase::PlayerPlayPhase;
    (state, enemy)
}

fn creature_mut(state: &mut CombatState, uid: CreatureUid) -> &mut sts2_core::Creature {
    state
        .creatures
        .iter_mut()
        .find(|c| c.id == uid.0)
        .expect("creature")
}

fn hp(state: &CombatState, uid: CreatureUid) -> i32 {
    state
        .creatures
        .iter()
        .find(|c| c.id == uid.0)
        .expect("creature")
        .current_hp
}

fn next_power_id(state: &CombatState) -> NonZeroU32 {
    let max = state.powers.iter().map(|p| p.id.get()).max().unwrap_or(0);
    NonZeroU32::new(max + 1000).expect("nz")
}

fn add_creature_power(state: &mut CombatState, uid: CreatureUid, kind: PowerKind, amount: i32) {
    let pid = next_power_id(state);
    state.powers.push(Power::new(pid, kind, amount));
    creature_mut(state, uid).powers.push(PowerUid(pid));
}

fn add_player_power(state: &mut CombatState, kind: PowerKind, amount: i32) {
    let pid = next_power_id(state);
    state.powers.push(Power::new(pid, kind, amount));
    state.player.powers.push(PowerUid(pid));
}

fn add_relic(state: &mut CombatState, kind: sts2_core::RelicKind) {
    let id = NonZeroU32::new(u32::try_from(state.relics.len() + 1).expect("u32")).expect("nz");
    state.relics.push(sts2_core::Relic {
        id,
        kind,
        counter: 0,
        is_wax: false,
        is_melted: false,
    });
}

// ── CreatureCmd.Damage: the results are worked out again after Thorns ───

/// v0.115.0 `CreatureCmd.Damage` (CreatureCmd.cs:334-336) calls
/// `GetDamageResults` a second time after `Hook.BeforeDamageReceived` and
/// applies that one. The player has Thorns 5 and Beating Remnant (20 HP a
/// turn); a 3-HP Explosive(15) Nibbit hits for 18. Thorns kills it and the
/// explosion costs the player 15. v0.114.0 capped the hit beforehand,
/// against the full 20 (33 lost); v0.115.0 caps it against the 5 left (20).
#[test]
fn the_hit_is_capped_after_the_thorns_reflect_on_v0115() {
    for (v, lost) in [(V115, 20), (V114, 33)] {
        let (mut s, enemy) = fresh(v, 3);
        add_relic(&mut s, sts2_core::RelicKind::BeatingRemnant);
        add_player_power(&mut s, PowerKind::Thorns, 5);
        add_creature_power(&mut s, enemy, PowerKind::Explosive, 15);
        s.phase = CombatPhase::EnemyTurnExec;
        let _ = sts2_core::combat_loop::apply_damage_to_player(
            &mut s,
            CreatureRef::Enemy(enemy),
            18,
            ValueProps::MOVE,
            None,
        );
        assert_eq!(hp(&s, enemy), 0, "{v:?}: the reflect kills");
        assert_eq!(100 - s.player.current_hp, lost, "{v:?}");
    }
}

/// The same on an enemy target. A 10-HP Nibbit with Thorns 3 takes a
/// 9-damage hit from a player holding Inferno 6: the reflect costs the
/// player HP on their turn, so Inferno hits the Nibbit for 6 before the hit
/// lands. v0.115.0's result is worked out against the 4 HP left (4 lost,
/// lethal, 5 overkill); v0.114.0's was the dry run against 10.
#[test]
fn an_enemy_hit_reports_the_result_after_the_reflect_on_v0115() {
    for (v, hp_loss, killed, overkill) in [(V115, 4, true, 5), (V114, 9, false, 0)] {
        let (mut s, enemy) = fresh(v, 10);
        add_creature_power(&mut s, enemy, PowerKind::Thorns, 3);
        add_player_power(&mut s, PowerKind::Inferno, 6);
        let out = sts2_core::damage::apply_damage_full(
            &mut s,
            CreatureRef::Player,
            enemy,
            9,
            ValueProps::MOVE,
            None,
        );
        assert_eq!(s.player.current_hp, 97, "{v:?}: Thorns reflected 3");
        assert_eq!(hp(&s, enemy), 0, "{v:?}");
        assert_eq!(out.hp_loss, hp_loss, "{v:?}");
        assert_eq!(out.was_target_killed, killed, "{v:?}");
        assert_eq!(out.overkill, overkill, "{v:?}");
    }
}

// ── TaintedPower leaves at its owner's side's turn start ────────────────

/// v0.115.0 `TaintedPower.BeforeSideTurnStart` (TaintedPower.cs:33-40)
/// replaces `AfterSideTurnEnd(Enemy)`: the player's Tainted outlives the
/// enemies' turn end and goes when the player's side starts its turn.
#[test]
fn tainted_leaves_at_the_owners_turn_start_on_v0115() {
    for v in [V115, V114] {
        let (mut s, _) = fresh(v, 50);
        add_player_power(&mut s, PowerKind::Tainted, 3);
        let has = |s: &CombatState| s.player_power_amount(PowerKind::Tainted) == 3;

        sts2_core::hooks::dispatch_after_turn_end(&mut s, &TurnSideCtx { side: Side::Player });
        assert!(has(&s), "{v:?}: kept through the player's turn end");
        sts2_core::hooks::dispatch_before_side_turn_start(
            &mut s,
            &TurnSideCtx { side: Side::Enemy },
        );
        assert!(has(&s), "{v:?}: kept through the enemies' turn start");

        sts2_core::hooks::dispatch_after_turn_end(&mut s, &TurnSideCtx { side: Side::Enemy });
        assert_eq!(has(&s), v == V115, "{v:?}: the enemies' turn end");

        sts2_core::hooks::dispatch_before_side_turn_start(
            &mut s,
            &TurnSideCtx { side: Side::Player },
        );
        assert!(!has(&s), "{v:?}: gone by the player's turn start");
    }
}

// ── CompostPower counts a death on its own side ─────────────────────────

/// v0.115.0 `CompostPower.AfterDeath` (CompostPower.cs:22-38) only skips a
/// prevented removal, where v0.114.0 skipped every death on the owner's
/// side. The Osty dying to a redirected hit gives Compost 2's energy.
#[test]
fn compost_pays_for_the_ostys_death_on_v0115() {
    for (v, gained) in [(V115, 2), (V114, 0)] {
        let (mut s, enemy) = fresh(v, 100);
        let pet = s.summon_osty(5).expect("Osty summoned");
        add_player_power(&mut s, PowerKind::Compost, 2);
        s.phase = CombatPhase::EnemyTurnExec;
        let before = s.player.energy;
        let _ = sts2_core::combat_loop::apply_damage_to_player(
            &mut s,
            CreatureRef::Enemy(enemy),
            10,
            ValueProps::MOVE,
            None,
        );
        assert_eq!(hp(&s, pet), 0, "{v:?}: the Osty died");
        assert_eq!(s.player.energy - before, gained, "{v:?}");
    }
}

/// The same for a direct kill of the Osty (Sacrifice, Bone Shards).
#[test]
fn compost_pays_for_a_sacrificed_osty_on_v0115() {
    for (v, gained) in [(V115, 2), (V114, 0)] {
        let (mut s, _) = fresh(v, 100);
        let _ = s.summon_osty(5).expect("Osty summoned");
        add_player_power(&mut s, PowerKind::Compost, 2);
        let before = s.player.energy;
        s.kill_osty();
        assert_eq!(s.player.energy - before, gained, "{v:?}");
    }
}

/// An enemy's death pays on both builds.
#[test]
fn compost_still_pays_for_an_enemy_death() {
    for v in [V115, V114] {
        let (mut s, enemy) = fresh(v, 5);
        // A second enemy, so the kill does not end the combat.
        let _ = s.spawn_enemy(MonsterKind::Nibbit);
        add_player_power(&mut s, PowerKind::Compost, 2);
        let before = s.player.energy;
        let _ = sts2_core::damage::apply_damage_full(
            &mut s,
            CreatureRef::Player,
            enemy,
            50,
            ValueProps::MOVE,
            None,
        );
        assert_eq!(s.player.energy - before, 2, "{v:?}");
    }
}

/// The Osty dying on the creature path (Thorns 20 reflected onto its own
/// attack) pays once on v0.115.0, through the `AfterDeath` walk or the
/// inline rider but not both.
#[test]
fn compost_pays_once_for_an_osty_killed_by_thorns_on_v0115() {
    for (v, gained) in [(V115, 2), (V114, 0)] {
        let (mut s, enemy) = fresh(v, 100);
        let pet = s.summon_osty(5).expect("Osty summoned");
        add_player_power(&mut s, PowerKind::Compost, 2);
        add_creature_power(&mut s, enemy, PowerKind::Thorns, 20);
        let before = s.player.energy;
        let _ = sts2_core::damage::apply_damage_full(
            &mut s,
            CreatureRef::Enemy(pet),
            enemy,
            6,
            ValueProps::MOVE,
            None,
        );
        assert_eq!(hp(&s, pet), 0, "{v:?}: the Osty died");
        assert_eq!(s.player.energy - before, gained, "{v:?}");
    }
}

// ── The v0.114.0 result model itself is unchanged ───────────────────────

/// `DamageResults.AllResults()` still yields the original target's result
/// before the Osty's unblocked redirect (see
/// `v0114_damage_results::the_players_result_hooks_run_before_the_ostys_on_v0114`):
/// the dealer's Buffer 1 eats the player's Flame Barrier 4, and Necro
/// Mastery's 5 lands, on both builds.
#[test]
fn the_players_result_hooks_still_run_before_the_ostys() {
    for v in [V115, V114] {
        let (mut s, enemy) = fresh(v, 100);
        let pet = s.summon_osty(5).expect("Osty summoned");
        add_player_power(&mut s, PowerKind::NecroMastery, 1);
        add_player_power(&mut s, PowerKind::FlameBarrier, 4);
        add_creature_power(&mut s, enemy, PowerKind::Buffer, 1);
        s.phase = CombatPhase::EnemyTurnExec;
        let _ = sts2_core::combat_loop::apply_damage_to_player(
            &mut s,
            CreatureRef::Enemy(enemy),
            10,
            ValueProps::MOVE,
            None,
        );
        assert_eq!(hp(&s, pet), 0, "{v:?}: the Osty soaks 5");
        assert_eq!(s.player.current_hp, 95, "{v:?}");
        assert_eq!(100 - hp(&s, enemy), 5, "{v:?}");
    }
}

/// A pet's owner still gets its block-only `DamageResult`: Thorns 5 onto
/// the attacking 10-HP Osty with 3 player block arms Emotion Chip on both
/// builds.
#[test]
fn a_pets_owner_still_records_a_block_only_result() {
    for v in [V115, V114] {
        let (mut s, enemy) = fresh(v, 100);
        let pet = s.summon_osty(10).expect("Osty summoned");
        add_relic(&mut s, sts2_core::RelicKind::EmotionChip);
        add_creature_power(&mut s, enemy, PowerKind::Thorns, 5);
        s.player.block = 3;
        s.sync_creature_block_from_player();
        let _ = sts2_core::damage::apply_damage_full(
            &mut s,
            CreatureRef::Enemy(pet),
            enemy,
            6,
            ValueProps::MOVE,
            None,
        );
        assert_eq!((s.player.block, hp(&s, pet)), (0, 8), "{v:?}");
        let chip = s
            .relics
            .iter()
            .find(|r| r.kind == sts2_core::RelicKind::EmotionChip)
            .expect("relic")
            .counter;
        assert_ne!(chip, 0, "{v:?}: the chip armed");
    }
}
