//! GH #2135: the Crystal Sphere played a click at a time
//! (`RunState::crystal_sphere_screen`), as the game's screen and the Spire
//! Bench referee offer it.

use sts2_content::events::crystal_sphere::{
    pending_hidden_cells, pending_screen, HEADLESS_SWEEP_CENTERS,
};
use sts2_core::events::EventId;
use sts2_core::potions::CharacterId;
use sts2_core::run_manager::{ActionResult, Phase, RunAction, RunManager};
use sts2_core::GameVersion;

/// A run standing in the Crystal Sphere event with 200 gold.
fn at_sphere(seed: i32, clicks: bool, screen: bool) -> RunManager {
    let mut rm =
        sts2_content::run_callbacks::new_run_manager_for_character(seed, CharacterId::Ironclad);
    rm.run_state.game_version = GameVersion::V0_111_0;
    rm.run_state.gold = 200;
    rm.run_state.crystal_sphere_screen = clicks;
    rm.run_state.reward_screen = screen;
    rm.debug_enter_event(
        EventId::CrystalSphere,
        sts2_core::RunState::enter_event_room,
    );
    rm
}

fn ok(rm: &mut RunManager, a: RunAction) {
    let r = rm.take_action(a);
    assert_eq!(r, ActionResult::Advanced, "{a:?}");
}

/// Option 1 is the Payment Plan: six divinations.
const DEBT: usize = 1;

#[test]
fn taking_an_option_parks_the_divination_and_offers_only_clicks() {
    let mut rm = at_sphere(7, true, false);
    ok(&mut rm, RunAction::EventChoice { idx: DEBT });
    let pending = rm
        .run_state
        .pending_crystal_sphere
        .as_ref()
        .expect("parked");
    assert_eq!(pending.divinations, 6);
    let hidden = pending_hidden_cells(&rm.run_state);
    // 121 cells less the four corner diamonds (6 cells each).
    assert_eq!(hidden.len(), 121 - 24);
    let actions = rm.get_available_actions();
    assert_eq!(actions.len(), 2 * hidden.len());
    assert!(actions
        .iter()
        .all(|a| matches!(a, RunAction::CrystalSphereClick { .. })));
    let screen = pending_screen(&rm.run_state).expect("screen");
    assert_eq!((screen.divinations_left, screen.divinations_total), (6, 6));
    assert!(screen.cells.iter().all(|c| c.2 || c.3.is_none()));
}

#[test]
fn a_clear_or_off_grid_cell_is_refused_and_spends_nothing() {
    let mut rm = at_sphere(7, true, false);
    ok(&mut rm, RunAction::EventChoice { idx: DEBT });
    for (x, y) in [(0, 0), (11, 3), (3, 11)] {
        let r = rm.take_action(RunAction::CrystalSphereClick { x, y, big: true });
        assert_eq!(r, ActionResult::InvalidForPhase, "({x},{y})");
    }
    assert_eq!(pending_screen(&rm.run_state).unwrap().divinations_left, 6);
    ok(
        &mut rm,
        RunAction::CrystalSphereClick {
            x: 5,
            y: 5,
            big: false,
        },
    );
    let screen = pending_screen(&rm.run_state).unwrap();
    assert_eq!(screen.divinations_left, 5);
    // The Small tool clears one cell.
    assert_eq!(pending_hidden_cells(&rm.run_state).len(), 121 - 24 - 1);
}

/// Clicking the parity oracle's sweep by hand leaves the run exactly where
/// the built-in sweep does: the same grid, the same rewards on the same
/// event `Rng`.
#[test]
fn clicking_the_sweep_matches_the_built_in_sweep() {
    for seed in 0..40 {
        let mut auto = at_sphere(seed, false, false);
        ok(&mut auto, RunAction::EventChoice { idx: DEBT });
        let mut by_hand = at_sphere(seed, true, false);
        ok(&mut by_hand, RunAction::EventChoice { idx: DEBT });
        for (i, (x, y)) in HEADLESS_SWEEP_CENTERS.into_iter().enumerate() {
            assert!(by_hand.run_state.current_event.is_some(), "seed {seed}");
            let r = by_hand.take_action(RunAction::CrystalSphereClick {
                x: x as u8,
                y: y as u8,
                big: true,
            });
            assert_eq!(r, ActionResult::Advanced, "seed {seed} click {i}");
        }
        assert!(by_hand.run_state.pending_crystal_sphere.is_none());
        assert!(by_hand.run_state.current_event.is_none(), "seed {seed}");
        assert_eq!(by_hand.phase(), auto.phase(), "seed {seed}");
        // The flag is the one intended difference.
        by_hand.run_state.crystal_sphere_screen = false;
        assert_eq!(by_hand.run_state, auto.run_state, "seed {seed}");
        assert_eq!(
            by_hand.get_available_actions(),
            auto.get_available_actions(),
            "seed {seed}"
        );
    }
}

/// On a reward-screen run the haul waits on the screen: gold first, then
/// potions, the relic and the card rewards, nothing collected yet.
#[test]
fn a_reward_screen_run_offers_the_haul() {
    use sts2_core::runstate::ScreenReward;
    let mut saw_gold = false;
    for seed in 0..40 {
        let mut rm = at_sphere(seed, true, true);
        ok(&mut rm, RunAction::EventChoice { idx: DEBT });
        let gold = rm.run_state.gold;
        for (x, y) in HEADLESS_SWEEP_CENTERS {
            ok(
                &mut rm,
                RunAction::CrystalSphereClick {
                    x: x as u8,
                    y: y as u8,
                    big: true,
                },
            );
        }
        assert_eq!(rm.run_state.gold, gold, "seed {seed}: nothing collected");
        let Some(entries) = rm.reward_screen() else {
            continue;
        };
        assert_eq!(rm.phase(), Phase::Rewards, "seed {seed}");
        let keys: Vec<u8> = entries
            .iter()
            .map(|e| e.reward.rewards_set_index())
            .collect();
        assert!(
            keys.windows(2).all(|w| w[0] <= w[1]),
            "seed {seed}: {keys:?}"
        );
        saw_gold |= entries
            .iter()
            .any(|e| matches!(e.reward, ScreenReward::Gold(_)));
    }
    assert!(saw_gold, "no seed revealed gold");
}
