//! v0.115.0 Fool changes (GH #2197): held melodies and `MelodyCmd.LoseAll`,
//! the reworked cards and powers, on the real play path. Each test pins the
//! v0.115.0 behaviour and that `V0_114_0` still plays the v0.114.0 decomp.
//! Expected values are read off the v0.115.0 decomp, not off the engine.
#![allow(dead_code)]

use smallvec::SmallVec;
use std::num::NonZeroU32;

use sts2_content::cards::dispatch as content_dispatch;
use sts2_content::cards::v0111::card_pod_for as card_pod_from_id_for;
use sts2_core::cards::{CardId, CardTag};
use sts2_core::fool;
use sts2_core::potions::CharacterId;
use sts2_core::{
    CombatPhase, CombatState, Creature, CreatureUid, GameVersion, IntentHistory, MonsterId,
    MonsterKind, Power, PowerKind, PowerUid,
};

const V114: GameVersion = GameVersion::V0_114_0;
const V115: GameVersion = GameVersion::V0_115_0;

fn add_enemy(state: &mut CombatState, raw: u32, hp: i32) -> CreatureUid {
    let id = NonZeroU32::new(raw).expect("nz");
    state.creatures.push(Creature {
        id,
        current_hp: hp,
        max_hp: hp,
        block: 0,
        powers: SmallVec::new(),
        species: Some(MonsterKind::Nibbit),
        intent: None,
        intent_history: IntentHistory::default(),
        monster_id: MonsterId("Nibbit"),
        ai: None,
    });
    state.enemy_uids.push(CreatureUid(id));
    CreatureUid(id)
}

/// One 100-HP Nibbit; a Fool with 10 energy in the play phase.
fn fresh(version: GameVersion) -> CombatState {
    content_dispatch::ensure_installed();
    sts2_content::relics::dispatch::ensure_installed();
    let mut state = CombatState {
        run_rng: sts2_core::run_rng_set::RunRngSet::new(4242_i32),
        game_version: version,
        ..CombatState::default()
    };
    let _ = add_enemy(&mut state, 1, 100);
    state.player.current_hp = 80;
    state.player.max_hp = 80;
    state.player.energy = 10;
    state.player.max_energy = 3;
    state.player.character = Some(CharacterId::Fool);
    state.round = 1;
    let _ = state.init_player_creature();
    state.phase = CombatPhase::PlayerPlayPhase;
    state
}

fn new_card(state: &mut CombatState, id: CardId, upgraded: bool) -> sts2_core::CardUid {
    let raw = u32::try_from(state.cards.len() + 1).expect("u32");
    let uid = sts2_core::CardUid::new(raw).expect("nz");
    let mut card = card_pod_from_id_for(id, upgraded, state.game_version).expect("spec");
    card.uid = uid;
    state.cards.push(card);
    uid
}

fn push_hand(state: &mut CombatState, id: CardId, upgraded: bool) -> u8 {
    let uid = new_card(state, id, upgraded);
    state.player.hand.push(uid);
    u8::try_from(state.player.hand.len() - 1).expect("u8")
}

fn push_draw(state: &mut CombatState, id: CardId) {
    let uid = new_card(state, id, false);
    state.player.draw.push(uid);
}

fn play(state: &mut CombatState, id: CardId, upgraded: bool, target: Option<u8>) {
    let i = push_hand(state, id, upgraded);
    let _ = sts2_core::combat_loop::play_card(state, i, target);
}

fn enemy_hp(state: &CombatState) -> i32 {
    state.creatures[0].current_hp
}

fn add_player_power(state: &mut CombatState, raw: u32, kind: PowerKind, amount: i32) {
    let pid = NonZeroU32::new(raw).expect("nz");
    state.powers.push(Power::new(pid, kind, amount));
    state.player.powers.push(PowerUid(pid));
}

fn player_power(state: &CombatState, kind: PowerKind) -> i32 {
    state.player_power_amount(kind)
}

fn ids(state: &CombatState, pile: &[sts2_core::CardUid]) -> Vec<CardId> {
    pile.iter()
        .map(|u| state.cards[u.get() as usize - 1].card_id)
        .collect()
}

fn hand_ids(state: &CombatState) -> Vec<CardId> {
    ids(state, &state.player.hand)
}

fn block_from(s: &mut CombatState, f: impl FnOnce(&mut CombatState)) -> i32 {
    let b0 = s.player.block;
    f(s);
    s.player.block - b0
}

// ── card metadata ──────────────────────────────────────────────────────

/// Spec-level values that moved in v0.115.0 (`<Name>.cs` constructor,
/// `DamageVar` / `BlockVar`, `OnUpgrade`), and v0.114.0's beside them.
#[test]
fn changed_card_pods_follow_each_build() {
    content_dispatch::ensure_installed();
    // (card, upgraded, build, cost, damage, block)
    for (id, up, v, cost, dmg, block) in [
        (CardId::ArrowStab, false, V114, 2, 13, 0),
        (CardId::ArrowStab, false, V115, 2, 14, 0),
        (CardId::ArrowStab, true, V115, 2, 17, 0),
        (CardId::BlossomShot, false, V114, 2, 11, 0),
        (CardId::BlossomShot, false, V115, 2, 14, 0),
        (CardId::BlossomShot, true, V115, 2, 18, 0),
        (CardId::ChoChorus, false, V114, 3, 0, 14),
        (CardId::ChoChorus, false, V115, 2, 0, 10),
        (CardId::ChoChorus, true, V115, 2, 0, 14),
        (CardId::Coda, false, V114, 6, 40, 0),
        (CardId::Coda, false, V115, 6, 45, 0),
        (CardId::Coda, true, V115, 6, 60, 0),
        (CardId::EpicRetrieval, false, V115, 2, 16, 0),
        (CardId::EpicRetrieval, true, V115, 2, 21, 0),
        (CardId::Growth, false, V115, 1, 0, 9),
        (CardId::Growth, true, V115, 1, 0, 12),
        (CardId::HarmonicShield, false, V115, 1, 0, 5),
        (CardId::HarmonicShield, true, V115, 1, 0, 7),
        (CardId::HobblingShot, false, V114, 1, 13, 0),
        (CardId::HobblingShot, false, V115, 1, 12, 0),
        (CardId::HobblingShot, true, V115, 1, 14, 0),
        (CardId::LockedIn, false, V114, 1, 0, 0),
        (CardId::LockedIn, true, V114, 0, 0, 0),
        (CardId::LockedIn, false, V115, 0, 0, 0),
        (CardId::LockedIn, true, V115, 0, 0, 0),
        (CardId::Nail, false, V115, 2, 25, 0),
        (CardId::Nail, true, V115, 2, 30, 0),
        (CardId::SimpletonCard, false, V114, 2, 0, 0),
        (CardId::SimpletonCard, true, V115, 1, 0, 0),
        (CardId::SteadyCadence, false, V114, 1, 10, 0),
        (CardId::SteadyCadence, false, V115, 0, 0, 0),
        (CardId::SteadyCadence, true, V115, 0, 0, 0),
        (CardId::Timber, false, V115, 3, 22, 0),
        (CardId::Timber, true, V115, 3, 27, 0),
        (CardId::TrickShot, false, V115, 1, 13, 0),
        (CardId::TrickShot, true, V115, 1, 15, 0),
        (CardId::TuneCard, false, V114, 1, 0, 0),
        (CardId::TuneCard, true, V115, 2, 0, 0),
        (CardId::TwinShot, false, V115, 1, 8, 0),
        (CardId::TwinShot, true, V115, 1, 11, 0),
        (CardId::ViolentChordCard, false, V114, 1, 0, 0),
        (CardId::ViolentChordCard, false, V115, 0, 0, 0),
        (CardId::YahCard, true, V114, 1, 0, 0),
        (CardId::YahCard, true, V115, 0, 0, 0),
    ] {
        let c = card_pod_from_id_for(id, up, v).expect("spec");
        assert_eq!(
            (c.cost.base(), c.base_damage, c.base_block),
            (cost, dmg, block),
            "{id:?} upgraded={up} {v:?}"
        );
    }
}

/// LockedIn and SteadyCadence gain Exhaust and lose it upgraded; Optimism
/// loses it for good; SteadyCadence becomes a Skill on Self.
#[test]
fn changed_keywords_and_types_follow_each_build() {
    content_dispatch::ensure_installed();
    let exhausts = |id, up, v| {
        let mut s = fresh(v);
        let uid = new_card(&mut s, id, up);
        sts2_core::card_effects::card_exhausts_inst(&s.cards[uid.get() as usize - 1])
    };
    for (id, up, v, want) in [
        (CardId::LockedIn, false, V114, false),
        (CardId::LockedIn, false, V115, true),
        (CardId::LockedIn, true, V115, false),
        (CardId::SteadyCadence, false, V114, false),
        (CardId::SteadyCadence, false, V115, true),
        (CardId::SteadyCadence, true, V115, false),
        (CardId::Optimism, false, V114, true),
        (CardId::Optimism, false, V115, false),
        (CardId::Optimism, true, V115, false),
    ] {
        assert_eq!(exhausts(id, up, v), want, "{id:?} upgraded={up} {v:?}");
    }
    let c = card_pod_from_id_for(CardId::SteadyCadence, false, V115).expect("spec");
    assert_eq!(c.card_type, sts2_core::cards::CardType::Skill);
    let c = card_pod_from_id_for(CardId::SteadyCadence, false, V114).expect("spec");
    assert_eq!(c.card_type, sts2_core::cards::CardType::Attack);
}

// ── melodies ───────────────────────────────────────────────────────────

/// v0.115.0 `MelodyCmd.LoseAll`: Steady Cadence draws a card per melody
/// held, then the player holds none and the next Wah regains it.
#[test]
fn steady_cadence_draws_per_melody_then_loses_them() {
    let mut s = fresh(V115);
    for _ in 0..5 {
        push_draw(&mut s, CardId::StrikeFool);
    }
    play(&mut s, CardId::WahBlast, false, Some(0));
    play(&mut s, CardId::ChoFirm, false, None);
    assert_eq!(fool::melodies_this_turn(&s), 2);
    let hand = s.player.hand.len();
    play(&mut s, CardId::SteadyCadence, false, None);
    assert_eq!(s.player.hand.len(), hand + 2);
    assert_eq!(fool::melodies_this_turn(&s), 0);
    assert!(!fool::played_this_turn(&s, CardTag::Wah));
    play(&mut s, CardId::WahBlast, false, Some(0));
    assert!(fool::played_this_turn(&s, CardTag::Wah));
    assert_eq!(fool::melodies_this_turn(&s), 1);
    // The turn's counters are not reset by `LoseAll`.
    assert_eq!(fool::started_this_turn(&s, CardTag::Wah), 2);
}

/// Song Path pays when a play GAINS the Cho melody: once per turn on
/// v0.114.0, again after a `LoseAll` on v0.115.0.
#[test]
fn song_path_pays_again_after_melodies_are_lost() {
    let mut s = fresh(V115);
    add_player_power(&mut s, 90, PowerKind::SongPath, 5);
    let mut control = fresh(V115);
    let base = block_from(&mut control, |s| play(s, CardId::ChoFirm, false, None));
    let first = block_from(&mut s, |s| play(s, CardId::ChoFirm, false, None));
    assert_eq!(first, base + 5);
    let second = block_from(&mut s, |s| play(s, CardId::ChoFirm, false, None));
    assert_eq!(second, base, "the melody is already held");
    play(&mut s, CardId::SteadyCadence, true, None);
    let third = block_from(&mut s, |s| play(s, CardId::ChoFirm, false, None));
    assert_eq!(third, base + 5, "regained after LoseAll");
}

/// Lullaby pays once per completion of all three melodies: a second
/// completion in the same turn (after a `LoseAll`) pays again on v0.115.0.
#[test]
fn lullaby_pays_once_per_completion() {
    let mut s = fresh(V115);
    add_player_power(&mut s, 90, PowerKind::Lullaby, 5);
    let notes = |s: &mut CombatState| {
        s.player.energy = 10;
        block_from(s, |s| {
            play(s, CardId::WahBlast, false, Some(0));
            play(s, CardId::ChoFirm, false, None);
            play(s, CardId::KiHop, false, Some(0));
        })
    };
    let mut control = fresh(V115);
    let base = notes(&mut control);
    assert_eq!(notes(&mut s), base + 5);
    let again = block_from(&mut s, |s| play(s, CardId::WahBlast, false, Some(0)));
    assert_eq!(again, 0, "the same completion pays once");
    play(&mut s, CardId::SteadyCadence, true, None);
    assert_eq!(notes(&mut s), base + 5, "a second completion pays again");
}

/// Conductor's Baton fires once per completion, not once per turn.
#[test]
fn conductors_baton_fires_once_per_completion() {
    let mut s = fresh(V115);
    s.relics.push(sts2_core::Relic {
        id: NonZeroU32::new(1).expect("nz"),
        kind: sts2_core::RelicKind::ConductorsBaton,
        counter: 0,
        is_wax: false,
        is_melted: false,
    });
    let notes = |s: &mut CombatState| {
        s.player.energy = 10;
        play(s, CardId::WahBlast, false, Some(0));
        play(s, CardId::ChoFirm, false, None);
        play(s, CardId::KiHop, false, Some(0));
    };
    notes(&mut s);
    assert_eq!(player_power(&s, PowerKind::ConductorsBaton), 1);
    play(&mut s, CardId::WahBlast, false, Some(0));
    assert_eq!(player_power(&s, PowerKind::ConductorsBaton), 1);
    play(&mut s, CardId::SteadyCadence, true, None);
    notes(&mut s);
    assert_eq!(player_power(&s, PowerKind::ConductorsBaton), 2);
}

/// Harmonic Shield gains its Block once, plus once per melody held.
#[test]
fn harmonic_shield_gains_block_per_melody() {
    for (v, want) in [(V114, 4 + 4), (V115, 5 * 2)] {
        let mut s = fresh(v);
        play(&mut s, CardId::WahBlast, false, Some(0));
        let got = block_from(&mut s, |s| play(s, CardId::HarmonicShield, false, None));
        assert_eq!(got, want, "{v:?}");
    }
}

// ── powers ─────────────────────────────────────────────────────────────

/// Tune: the play that gains the Ki melody gives Aim (8) on v0.115.0; on
/// v0.114.0 it upgrades hand cards.
#[test]
fn tune_gives_aim_on_the_first_ki() {
    for (v, want) in [(V114, 0), (V115, 8)] {
        let mut s = fresh(v);
        play(&mut s, CardId::TuneCard, false, None);
        play(&mut s, CardId::KiHop, false, Some(0));
        assert_eq!(player_power(&s, PowerKind::Aim), want, "{v:?}");
        play(&mut s, CardId::KiHop, false, Some(0));
        assert_eq!(player_power(&s, PowerKind::Aim), want, "{v:?}");
    }
}

/// Violent Chord hits one random hittable enemy on v0.115.0, every one on
/// v0.114.0.
#[test]
fn violent_chord_hits_one_random_enemy() {
    for (v, hit) in [(V114, 2), (V115, 1)] {
        let mut s = fresh(v);
        let _ = add_enemy(&mut s, 3, 100);
        add_player_power(&mut s, 90, PowerKind::ViolentChord, 7);
        let mut control = fresh(v);
        let _ = add_enemy(&mut control, 3, 100);
        play(&mut control, CardId::WahBlast, false, Some(0));
        play(&mut s, CardId::WahBlast, false, Some(0));
        let lost = |a: &CombatState, b: &CombatState, i: usize| {
            a.creatures[i].current_hp - b.creatures[i].current_hp
        };
        let extra = [lost(&control, &s, 0), lost(&control, &s, 2)];
        assert_eq!(
            extra.iter().filter(|d| **d == 7).count(),
            hit,
            "{v:?} {extra:?}"
        );
        assert_eq!(
            extra.iter().sum::<i32>(),
            7 * i32::try_from(hit).expect("i32"),
            "{v:?}"
        );
    }
}

/// Ki Verse outlives the turn on v0.115.0 (`KiVersePower.cs` has no
/// `AfterSideTurnEnd`).
#[test]
fn ki_verse_stays_over_the_turn_end() {
    for (v, want) in [(V114, 0), (V115, 2)] {
        let mut s = fresh(v);
        add_player_power(&mut s, 90, PowerKind::KiVerse, 2);
        let _ = sts2_core::combat_loop::end_turn_dispatch(&mut s);
        assert_eq!(player_power(&s, PowerKind::KiVerse), want, "{v:?}");
    }
}

/// Show Off pays only when the first arrow attack after it kills; a miss
/// removes it unpaid, and a later kill no longer counts.
#[test]
fn show_off_pays_for_the_first_shot_only() {
    // The first shot kills: paid on both builds.
    for v in [V114, V115] {
        let mut s = fresh(v);
        s.creatures[0].current_hp = 3;
        let _ = add_enemy(&mut s, 3, 100);
        fool::gain_arrow_slot(&mut s);
        fool::gain_arrow_slot(&mut s);
        play(&mut s, CardId::ShowOffCard, false, None);
        assert!(player_power(&s, PowerKind::ShowOff) > 0);
        play(&mut s, CardId::QuickShot, false, Some(0));
        assert_eq!(player_power(&s, PowerKind::ShowOff), 0, "{v:?}");
    }
    // The first shot does not kill: v0.115.0 removes the power there.
    for (v, left) in [(V114, true), (V115, false)] {
        let mut s = fresh(v);
        fool::gain_arrow_slot(&mut s);
        play(&mut s, CardId::ShowOffCard, false, None);
        play(&mut s, CardId::QuickShot, false, Some(0));
        assert_eq!(player_power(&s, PowerKind::ShowOff) > 0, left, "{v:?}");
    }
}

/// Dislike You leaves after the first arrow attack on its owner on
/// v0.115.0, and no longer at the end of the player's turn.
#[test]
fn dislike_you_leaves_after_an_arrow_attack() {
    let enemy_has = |s: &CombatState| {
        s.creatures[0].powers.iter().any(|pu| {
            s.powers
                .get_by_id(pu.0)
                .is_some_and(|p| p.kind == PowerKind::DislikeYou)
        })
    };
    for (v, after_shot, after_turn) in [(V114, true, false), (V115, false, true)] {
        let mut s = fresh(v);
        fool::gain_arrow_slot(&mut s);
        play(&mut s, CardId::DislikeYouCard, false, Some(0));
        assert!(enemy_has(&s));
        play(&mut s, CardId::QuickShot, false, Some(0));
        assert_eq!(enemy_has(&s), after_shot, "{v:?} after the shot");

        let mut s = fresh(v);
        play(&mut s, CardId::DislikeYouCard, false, Some(0));
        let _ = sts2_core::combat_loop::end_turn_dispatch(&mut s);
        assert_eq!(enemy_has(&s), after_turn, "{v:?} after the turn");
    }
}

/// Optimism draws `Cards` (1, 2 upgraded) per Sadness exhausted.
#[test]
fn optimism_draws_cards_per_sadness() {
    for (v, up, want) in [(V114, false, 2), (V115, false, 2), (V115, true, 4)] {
        let mut s = fresh(v);
        for _ in 0..6 {
            push_draw(&mut s, CardId::StrikeFool);
        }
        let _ = push_hand(&mut s, CardId::Sadness, false);
        let _ = push_hand(&mut s, CardId::Sadness, false);
        play(&mut s, CardId::Optimism, up, None);
        let strikes = hand_ids(&s)
            .iter()
            .filter(|c| **c == CardId::StrikeFool)
            .count();
        assert_eq!(strikes, want, "{v:?} upgraded={up}");
    }
}
