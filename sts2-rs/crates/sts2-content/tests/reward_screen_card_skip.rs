//! GH #2139: a card reward taken off the reward screen and then skipped
//! stays on the screen, as in the game (`CardReward.OnSelect` returns
//! `false`), on a `card_reward_skip_returns` run.

use sts2_core::cards::CardId;
use sts2_core::potions::CharacterId;
use sts2_core::run_manager::{ActionResult, Phase, RunAction, RunManager};
use sts2_core::runstate::{CardReward, ScreenReward};

fn screen(skip_returns: bool) -> RunManager {
    let mut rm =
        sts2_content::run_callbacks::new_run_manager_for_character(7, CharacterId::Ironclad);
    rm.run_state.reward_screen = true;
    rm.run_state.card_reward_skip_returns = skip_returns;
    rm.debug_clear_pending_choices();
    let mut cards = CardReward::empty();
    cards.options = vec![CardId::Anger, CardId::Bash, CardId::Clash];
    rm.debug_open_reward_screen(vec![ScreenReward::Gold(10), ScreenReward::Card(cards)]);
    rm
}

fn ok(rm: &mut RunManager, a: RunAction) {
    assert_eq!(rm.take_action(a), ActionResult::Advanced, "{a:?}");
}

fn card_options(rm: &RunManager) -> Option<Vec<CardId>> {
    rm.reward_screen()?.iter().find_map(|e| match &e.reward {
        ScreenReward::Card(r) => Some(r.options.clone()),
        _ => None,
    })
}

#[test]
fn a_skipped_card_reward_stays_on_the_screen() {
    let mut rm = screen(true);
    ok(&mut rm, RunAction::TakeReward { idx: 1 });
    assert_eq!(rm.phase(), Phase::CardReward);
    ok(&mut rm, RunAction::PickCardReward { idx: None });
    assert_eq!(rm.phase(), Phase::Rewards);
    assert_eq!(
        card_options(&rm),
        Some(vec![CardId::Anger, CardId::Bash, CardId::Clash])
    );
    let indices: Vec<usize> = rm
        .reward_screen()
        .unwrap()
        .iter()
        .map(|e| e.index)
        .collect();
    assert_eq!(indices, [0, 1]);
    // Taken again and picked, it is gone.
    let deck = rm.run_state.master_deck.len();
    ok(&mut rm, RunAction::TakeReward { idx: 1 });
    ok(&mut rm, RunAction::PickCardReward { idx: Some(0) });
    assert_eq!(rm.run_state.master_deck.len(), deck + 1);
    assert_eq!(card_options(&rm), None);
}

/// The last reward on the screen comes back too, and the screen is left
/// only by a skip or proceed.
#[test]
fn the_last_reward_comes_back_after_a_skip() {
    let mut rm = screen(true);
    ok(&mut rm, RunAction::TakeReward { idx: 0 });
    ok(&mut rm, RunAction::TakeReward { idx: 1 });
    ok(&mut rm, RunAction::PickCardReward { idx: None });
    assert_eq!(rm.phase(), Phase::Rewards);
    assert!(card_options(&rm).is_some());
    ok(&mut rm, RunAction::SkipReward { idx: 1 });
    assert_ne!(rm.phase(), Phase::Rewards);
}

/// Off (every other host), a skip uses the reward up, as before.
#[test]
fn off_a_skip_uses_the_reward_up() {
    let mut rm = screen(false);
    ok(&mut rm, RunAction::TakeReward { idx: 1 });
    ok(&mut rm, RunAction::PickCardReward { idx: None });
    assert_eq!(card_options(&rm), None);
}
