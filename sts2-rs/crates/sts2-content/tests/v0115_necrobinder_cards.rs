//! v0.115.0's five changed Necrobinder cards against v0.114.0 (GH #2197),
//! each pinned on `V0_115_0` and checked unchanged on `V0_114_0`. Expected
//! values are read off the decomps (the v0.115.0 tree in `sts2-wiki`), not
//! off the engine.

use sts2_content::cards::v0111::card_pod_for;
use sts2_core::cards::{CardId, CardType};
use sts2_core::{CombatPhase, CombatState, CreatureUid, GameVersion, MonsterKind, PowerKind};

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

fn creature_power(state: &CombatState, uid: CreatureUid, kind: PowerKind) -> i32 {
    state
        .creatures
        .iter()
        .find(|c| c.id == uid.0)
        .map_or(0, |c| {
            c.powers
                .iter()
                .filter_map(|u| state.powers.get_by_id(u.0))
                .filter(|p| p.kind == kind)
                .map(|p| p.amount)
                .sum()
        })
}

fn new_card(state: &mut CombatState, id: CardId, upgraded: bool) -> sts2_core::CardUid {
    let raw = u32::try_from(state.cards.len() + 1).expect("u32");
    let uid = sts2_core::CardUid::new(raw).expect("nz");
    let mut card = card_pod_for(id, upgraded, state.game_version).expect("spec");
    card.uid = uid;
    state.cards.push(card);
    uid
}

// ── The five Necrobinder cards ──────────────────────────────────────────

/// `(cost, type, damage)` of a card's POD.
fn pod(id: CardId, upgraded: bool, v: GameVersion) -> (i8, CardType, i32) {
    sts2_content::cards::dispatch::ensure_installed();
    let c = card_pod_for(id, upgraded, v).expect("spec");
    (c.base_cost(), c.card_type, c.base_damage)
}

/// BlightStrike.cs:21,37, DeathMarch.cs:20,30,44, Fear.cs:15,22, Sow.cs:13,
/// 18,31 (v0.115.0) against the same files of v0.114.0.
#[test]
fn necrobinder_card_values_on_v0115() {
    use CardType::{Attack, Skill};
    for (id, upgraded, v115, v114) in [
        (CardId::BlightStrike, false, (1, Attack, 9), (1, Attack, 8)),
        (CardId::BlightStrike, true, (1, Attack, 11), (1, Attack, 10)),
        (CardId::DeathMarch, false, (0, Attack, 4), (1, Attack, 8)),
        (CardId::DeathMarch, true, (0, Attack, 6), (1, Attack, 9)),
        (CardId::Fear, false, (1, Skill, 0), (1, Attack, 7)),
        (CardId::Fear, true, (1, Skill, 0), (1, Attack, 8)),
        (CardId::Sow, false, (2, Attack, 12), (1, Attack, 8)),
        (CardId::Sow, true, (2, Attack, 16), (1, Attack, 11)),
        // Only the handler's card count changed.
        (
            CardId::SculptingStrike,
            true,
            (1, Attack, 12),
            (1, Attack, 12),
        ),
    ] {
        assert_eq!(
            pod(id, upgraded, V115),
            v115,
            "{id:?} upgraded={upgraded} v0.115.0"
        );
        assert_eq!(
            pod(id, upgraded, V114),
            v114,
            "{id:?} upgraded={upgraded} v0.114.0"
        );
    }
    assert!(sts2_content::cards::v0111::pod_changes_in(
        CardId::Sow,
        V115
    ));
}

/// v0.115.0 Fear (Fear.cs:15-36) deals no damage and applies Vulnerable 2
/// (3 upgraded); v0.114.0 dealt 7 (8) and applied 1 (2).
#[test]
fn fear_only_applies_vulnerable_on_v0115() {
    for (v, upgraded, lost, vuln) in [
        (V115, false, 0, 2),
        (V115, true, 0, 3),
        (V114, false, 7, 1),
        (V114, true, 8, 2),
    ] {
        let (mut s, enemy) = fresh(v, 50);
        let fear = new_card(&mut s, CardId::Fear, upgraded);
        s.player.hand.push(fear);
        let _ = sts2_core::combat_loop::play_card(&mut s, 0, Some(0));
        assert_eq!(50 - hp(&s, enemy), lost, "{v:?} upgraded={upgraded}");
        assert_eq!(
            creature_power(&s, enemy, PowerKind::Vulnerable),
            vuln,
            "{v:?} upgraded={upgraded}"
        );
        assert_eq!(s.player.energy, 4, "{v:?}: costs 1");
    }
}

/// v0.115.0 DeathMarch (DeathMarch.cs:18-46): 0 energy, 4 + 4 a card-effect
/// draw (6 + 6 upgraded); v0.114.0: 1 energy, 8 + 4 (9 + 6).
#[test]
fn death_march_costs_nothing_and_starts_lower_on_v0115() {
    for (v, upgraded, lost, energy) in [
        (V115, false, 12, 5),
        (V115, true, 18, 5),
        (V114, false, 16, 4),
        (V114, true, 21, 4),
    ] {
        let (mut s, enemy) = fresh(v, 50);
        s.combat_log.cards_drawn_by_effect_this_turn = 2;
        let card = new_card(&mut s, CardId::DeathMarch, upgraded);
        s.player.hand.push(card);
        let _ = sts2_core::combat_loop::play_card(&mut s, 0, Some(0));
        assert_eq!(50 - hp(&s, enemy), lost, "{v:?} upgraded={upgraded}");
        assert_eq!(s.player.energy, energy, "{v:?} upgraded={upgraded}");
    }
}

/// Sow and BlightStrike played: the damage and the energy of each build.
#[test]
fn sow_and_blight_strike_hit_for_their_v0115_values() {
    for (v, id, lost, energy) in [
        (V115, CardId::Sow, 12, 3),
        (V114, CardId::Sow, 8, 4),
        (V115, CardId::BlightStrike, 9, 4),
        (V114, CardId::BlightStrike, 8, 4),
    ] {
        let (mut s, enemy) = fresh(v, 50);
        let card = new_card(&mut s, id, false);
        s.player.hand.push(card);
        let _ = sts2_core::combat_loop::play_card(&mut s, 0, Some(0));
        assert_eq!(50 - hp(&s, enemy), lost, "{v:?} {id:?}");
        assert_eq!(s.player.energy, energy, "{v:?} {id:?}");
    }
}

/// A hand of SculptingStrike(+) and `others` Defends; plays the strike.
fn sculpting_strike(v: GameVersion, upgraded: bool, others: usize) -> CombatState {
    let (mut s, _) = fresh(v, 50);
    let ss = new_card(&mut s, CardId::SculptingStrike, upgraded);
    s.player.hand.push(ss);
    for _ in 0..others {
        let d = new_card(&mut s, CardId::DefendNecrobinder, false);
        s.player.hand.push(d);
    }
    let _ = sts2_core::combat_loop::play_card(&mut s, 0, Some(0));
    s
}

fn ethereal_in_hand(s: &CombatState) -> usize {
    s.player
        .hand
        .iter()
        .filter(|u| sts2_core::card_effects::card_ethereal_inst(&s.cards[u.0.get() as usize - 1]))
        .count()
}

/// v0.115.0 SculptingStrike+ picks two cards (`CardsVar(1)`,
/// `Cards.UpgradeValueBy(1m)`, SculptingStrike.cs:20-47); the base card and
/// every v0.114.0 one pick one.
#[test]
fn sculpting_strike_plus_picks_two_cards_on_v0115() {
    for (v, upgraded, picks) in [(V115, true, 2), (V115, false, 1), (V114, true, 1)] {
        let mut s = sculpting_strike(v, upgraded, 3);
        let pc = s.pending_choice.as_ref().expect("the Ethereal pick opens");
        assert_eq!(pc.options.len(), 3, "{v:?} upgraded={upgraded}");
        assert_eq!(
            (usize::from(pc.min_select), usize::from(pc.max_select)),
            (picks, picks),
            "{v:?} upgraded={upgraded}"
        );
        let selection: Vec<u8> = (0..picks as u8).collect();
        let _ = sts2_core::resolve_choice_atomic_apply(&mut s, &selection);
        assert_eq!(ethereal_in_hand(&s), picks, "{v:?} upgraded={upgraded}");
    }
}

/// With no more candidates than picks, `CardSelectCmd.FromHand` takes them
/// all without a screen: two cards on v0.115.0's upgrade, one elsewhere
/// opens the pick.
#[test]
fn sculpting_strike_plus_takes_two_candidates_without_a_screen_on_v0115() {
    let s = sculpting_strike(V115, true, 2);
    assert!(s.pending_choice.is_none());
    assert_eq!(ethereal_in_hand(&s), 2);

    let s = sculpting_strike(V114, true, 2);
    assert!(s.pending_choice.is_some(), "v0.114.0 picks one of two");
    assert_eq!(ethereal_in_hand(&s), 0);
}
