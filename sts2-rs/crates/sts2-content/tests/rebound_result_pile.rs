//! `ReboundPower` result-pile redirect, driven through the REAL Rebound card
//! (GH #637).
//!
//! This file exists for one assertion that the sts2-core unit tests cannot
//! make: **the Rebound card does not redirect its own play.**
//!
//! C# resolves `(pileType, position)` at the TOP of `CardModel.OnPlayWrapper`
//! (`CardModel.cs:1891`), before `OnPlay` runs. The Rebound card's `OnPlay`
//! grants `Rebound(1)`, so at the moment its own result pile was decided the
//! power did not exist — the card goes to Discard and the stack survives for
//! the NEXT card. Rust resolves the pile late, in `finish_card_play`, so a port
//! reading the LIVE stack there sees the power the card just applied, sends the
//! Rebound card to draw-top and burns the stack immediately.
//!
//! That is not hypothetical: it is what the first cut of GH #637 did, and the
//! C#-oracle coverage sweep caught it as
//! `card:REBOUND -> PILE_COUNT :: discard_count` (C# discard 1 / Rust 0,
//! `draw_ids[0]` REBOUND vs DEFEND_IRONCLAD, `player.powers.len` 2 vs 1). The
//! fix is `CardPlayFinish::rebound_amount_at_play_start`, the same play-start
//! snapshot `echo_form_amount_at_play_start` already uses for the same reason.
//!
//! The card lives in sts2-content, so only a content-side test can play it.

use sts2_content::cards::dispatch as content_dispatch;
use sts2_core::cards::CardId;
use sts2_core::{CardUid, CombatState, MonsterKind, PowerKind};

/// A play-ready Ironclad state with `card_id` as the only card in hand.
fn state_with_card_in_hand(card_id: CardId) -> (CombatState, CardUid) {
    content_dispatch::install_default_registry();
    // `install_default_registry` wires the effect dispatch but not the card
    // POD factory, which lives on its own OnceLock. Idempotent.
    sts2_core::register_card_factory(sts2_content::cards::spec_index::card_pod_from_id);
    let mut state = CombatState {
        run_rng: sts2_core::run_rng_set::RunRngSet::new(4242_i32),
        ..Default::default()
    };
    state.player.character = Some(sts2_core::potions::CharacterId::Ironclad);
    state.player.current_hp = 80;
    state.player.max_hp = 80;
    state.player.energy = 3;
    state.phase = sts2_core::CombatPhase::PlayerPlayPhase;
    // `play_rebound` applies the power through `state.player.creature_uid`, so
    // the mirror Creature must exist or the card's own effect is a no-op.
    state.init_player_creature();

    let enemy = state.spawn_enemy(MonsterKind::Nibbit);
    if let Some(c) = state.creatures.iter_mut().find(|c| c.id == enemy.0) {
        c.max_hp = 200;
        c.current_hp = 200;
    }

    let card = sts2_core::lookup_card_factory()
        .and_then(|f| f(card_id, false))
        .expect("card factory has the card");
    let uid = CardUid::new(u32::try_from(state.cards.len() + 1).expect("fits")).expect("nz");
    let mut card = card;
    card.uid = uid;
    state.cards.push(card);
    state.player.hand.push(uid);
    (state, uid)
}

#[test]
fn the_rebound_card_does_not_redirect_its_own_play() {
    let (mut state, uid) = state_with_card_in_hand(CardId::Rebound);

    let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));

    assert!(
        state.player.discard.contains(&uid),
        "the Rebound card itself goes to DISCARD — its own result pile was \
         decided before its OnPlay granted the power (got draw={:?} discard={:?})",
        state.player.draw,
        state.player.discard
    );
    assert!(
        !state.player.draw.contains(&uid),
        "and specifically NOT to the draw pile"
    );
    assert_eq!(
        state.player_power_amount(PowerKind::Rebound),
        1,
        "the freshly granted stack survives for the NEXT card, unspent"
    );
}

#[test]
fn the_stack_it_granted_redirects_the_following_card() {
    // The other half: the port is not simply inert. The stack the Rebound card
    // left behind must redirect the very next Discard-bound play.
    let (mut state, rebound_uid) = state_with_card_in_hand(CardId::Rebound);
    let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));
    assert_eq!(state.player_power_amount(PowerKind::Rebound), 1);

    let strike = sts2_core::lookup_card_factory()
        .and_then(|f| f(CardId::StrikeIronclad, false))
        .expect("card factory has Strike");
    let uid = CardUid::new(u32::try_from(state.cards.len() + 1).expect("fits")).expect("nz");
    let mut strike = strike;
    strike.uid = uid;
    state.cards.push(strike);
    state.player.hand.push(uid);

    let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));

    assert_eq!(
        state.player.draw.first().copied(),
        Some(uid),
        "the NEXT card lands on top of the draw pile"
    );
    assert!(
        state.player.discard.contains(&rebound_uid),
        "and the Rebound card is still sitting in discard where it landed"
    );
    assert_eq!(
        state.player_power_amount(PowerKind::Rebound),
        0,
        "that redirect spent the stack, removing the power"
    );
}

/// Push a fresh `card_id` into the hand and return its uid.
fn add_to_hand(state: &mut CombatState, card_id: CardId) -> CardUid {
    let mut card = sts2_core::lookup_card_factory()
        .and_then(|f| f(card_id, false))
        .expect("card factory has the card");
    let uid = CardUid::new(u32::try_from(state.cards.len() + 1).expect("fits")).expect("nz");
    card.uid = uid;
    state.cards.push(card);
    state.player.hand.push(uid);
    uid
}

#[test]
fn a_select_opening_card_spends_the_stack_before_its_select() {
    // C# `OnPlayWrapper` fires `ReboundPower.AfterModifyingCardPlayResultLocation`
    // (flash + decrement) before `OnPlay` (CardModel.cs:1881-1886, v0.111.0),
    // so Burning Pact's exhaust pick already shows the stack spent (Spire Bench
    // seed 180001292, GH #1907). The card still goes to the draw top.
    let (mut state, _rebound) = state_with_card_in_hand(CardId::Rebound);
    let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));
    assert_eq!(state.player_power_amount(PowerKind::Rebound), 1);
    state.player.energy = 3;

    let pact = add_to_hand(&mut state, CardId::BurningPact);
    // Two cards to pick from: a single option is taken without a select.
    let _fodder = add_to_hand(&mut state, CardId::StrikeIronclad);
    let _fodder2 = add_to_hand(&mut state, CardId::DefendIronclad);
    let _ = sts2_core::combat_loop::play_card(&mut state, 0, None);

    assert!(
        state.pending_choice.is_some(),
        "Burning Pact opens its exhaust pick"
    );
    assert_eq!(
        state.player_power_amount(PowerKind::Rebound),
        0,
        "the stack is spent before the select opens"
    );

    let _ = sts2_core::resolve_choice_atomic_apply(&mut state, &[0]);
    assert!(state.pending_choice.is_none());
    assert!(
        state.player.draw.contains(&pact) && !state.player.discard.contains(&pact),
        "Burning Pact still lands on the draw pile (draw={:?} discard={:?})",
        state.player.draw,
        state.player.discard
    );
    assert_eq!(state.player_power_amount(PowerKind::Rebound), 0);
}

/// Grant the player `amount` stacks of `kind`, in application order.
fn apply_player_power(state: &mut CombatState, kind: PowerKind, amount: i32) {
    let player = state.player.creature_uid.expect("player creature");
    sts2_core::card_effects::apply_power_to_creature(state, player, kind, amount);
}

/// Push a fresh `card_id` onto the BOTTOM of the draw pile.
fn add_to_draw_bottom(state: &mut CombatState, card_id: CardId) -> CardUid {
    let uid = add_to_hand(state, card_id);
    state.player.hand.retain(|u| *u != uid);
    state.player.draw.push(uid);
    uid
}

/// GH #2044: C# `OnPlayWrapper` decides the result location and fires
/// `ReboundPower.AfterModifyingCardPlayResultLocation` (decrement) BEFORE
/// `OnPlay` for an auto-play too (v0.114.0 CardModel.cs:2043-2048, v0.111.0
/// :1881-1887). An auto-played Uproar spends the last stack at its start, so
/// the Attack its `OnPlay` auto-plays sees no Rebound and goes to discard.
#[test]
fn an_auto_played_card_spends_rebound_before_its_nested_auto_play() {
    let (mut state, _hand) = state_with_card_in_hand(CardId::DefendIronclad);
    let uproar = add_to_draw_bottom(&mut state, CardId::Uproar);
    let strike = add_to_draw_bottom(&mut state, CardId::StrikeIronclad);
    apply_player_power(&mut state, PowerKind::Rebound, 1);

    assert!(sts2_core::combat_loop::auto_play_card_from_draw_top(
        &mut state, false
    ));

    assert_eq!(state.player_power_amount(PowerKind::Rebound), 0);
    assert_eq!(
        state.player.draw.first().copied(),
        Some(uproar),
        "Uproar took the stack: draw top (draw={:?} discard={:?})",
        state.player.draw,
        state.player.discard
    );
    assert!(
        state.player.discard.contains(&strike),
        "the nested Strike found no Rebound (draw={:?} discard={:?})",
        state.player.draw,
        state.player.discard
    );
}

/// GH #2045: `Hook.ModifyCardPlayResultLocation` folds the listeners in power
/// order and every one that changed the location gets its After hook
/// (v0.114.0 Hook.cs:1601-1615). Feral ignores the incoming pile
/// (FeralPower.cs:37-60), so with Rebound applied first both change it: the
/// 0-cost Attack goes to the hand and the Rebound stack is still spent.
#[test]
fn rebound_before_feral_is_spent_on_a_feral_returned_attack() {
    let (mut state, claw) = state_with_card_in_hand(CardId::Claw);
    apply_player_power(&mut state, PowerKind::Rebound, 1);
    apply_player_power(&mut state, PowerKind::Feral, 1);

    let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));

    assert!(state.player.hand.contains(&claw), "Feral returns Claw");
    assert_eq!(state.player_power_amount(PowerKind::Rebound), 0);
}

/// GH #2045, the other order: Feral first sends Claw to the hand, Rebound then
/// sees a non-Discard location and keeps its stack.
#[test]
fn feral_before_rebound_keeps_the_stack() {
    let (mut state, claw) = state_with_card_in_hand(CardId::Claw);
    apply_player_power(&mut state, PowerKind::Feral, 1);
    apply_player_power(&mut state, PowerKind::Rebound, 1);

    let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));

    assert!(state.player.hand.contains(&claw), "Feral returns Claw");
    assert_eq!(state.player_power_amount(PowerKind::Rebound), 1);
}

/// GH #2045 for Corruption (CorruptionPower.cs:28-40: any owner Skill to
/// Exhaust, whatever the incoming pile): with Rebound applied first, a Skill
/// still exhausts and the stack is spent.
#[test]
fn rebound_before_corruption_is_spent_on_an_exhausted_skill() {
    let (mut state, defend) = state_with_card_in_hand(CardId::DefendIronclad);
    apply_player_power(&mut state, PowerKind::Rebound, 1);
    apply_player_power(&mut state, PowerKind::Corruption, 1);

    let _ = sts2_core::combat_loop::play_card(&mut state, 0, None);

    assert!(
        state.player.exhaust.contains(&defend),
        "Corruption exhausts it"
    );
    assert_eq!(state.player_power_amount(PowerKind::Rebound), 0);
}

/// GH #2148: from v0.111.0 Shining Strike's own result location is the draw
/// top (`ShiningStrike.GetResultLocationForCardPlay`), so Rebound changes
/// nothing and keeps its stack. On v0.107.1 the card's result is Discard
/// (its `OnPlay` moves it itself), and Rebound spends a stack.
#[test]
fn shining_strike_spends_rebound_only_on_v0107() {
    for (version, left) in [
        (sts2_core::GameVersion::V0_107_1, 0),
        (sts2_core::GameVersion::V0_111_0, 1),
        (sts2_core::GameVersion::V0_114_0, 1),
    ] {
        let (mut state, strike) = state_with_card_in_hand(CardId::ShiningStrike);
        state.game_version = version;
        apply_player_power(&mut state, PowerKind::Rebound, 1);

        let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));

        assert_eq!(state.player.draw.first(), Some(&strike), "{version:?}");
        assert_eq!(
            state.player_power_amount(PowerKind::Rebound),
            left,
            "{version:?}"
        );
    }
}

/// GH #2148: `FeralPower.AfterApplied` seeds its tally from this turn's
/// `CardPlayStartedEntry` rows, one per play iteration. A 0-cost Claw doubled
/// by Echo Form counts twice, so Feral(2) applied afterwards has no returns
/// left and the next 0-cost Claw goes to discard.
#[test]
fn feral_counts_an_echoed_zero_cost_attack_twice() {
    let (mut state, _) = state_with_card_in_hand(CardId::Claw);
    let second = add_to_hand(&mut state, CardId::Claw);
    apply_player_power(&mut state, PowerKind::EchoForm, 1);

    let _ = sts2_core::combat_loop::play_card(&mut state, 0, Some(0));
    apply_player_power(&mut state, PowerKind::Feral, 2);
    let idx = u8::try_from(
        state
            .player
            .hand
            .iter()
            .position(|u| *u == second)
            .expect("second Claw in hand"),
    )
    .expect("fits");
    let _ = sts2_core::combat_loop::play_card(&mut state, idx, Some(0));

    assert!(
        !state.player.hand.contains(&second),
        "Feral has no returns left"
    );
    assert!(state.player.discard.contains(&second));
}
