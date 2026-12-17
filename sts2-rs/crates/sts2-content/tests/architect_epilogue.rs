//! GH #2140: on an `architect_epilogue` run the final boss's kill plays The
//! Architect's dialogue, one choice per line, before the run is won.

use sts2_content::events::act3_glory::the_architect_lines;
use sts2_core::events::EventId;
use sts2_core::potions::CharacterId;
use sts2_core::run_manager::{ActionResult, Phase, RunAction};

#[test]
fn the_epilogue_offers_one_choice_per_line_then_wins() {
    for character in [
        CharacterId::Ironclad,
        CharacterId::Silent,
        CharacterId::Defect,
        CharacterId::Regent,
        CharacterId::Necrobinder,
    ] {
        let mut rm = sts2_content::run_callbacks::new_run_manager_for_character(7, character);
        rm.run_state.architect_epilogue = true;
        rm.debug_win_run();
        let mut choices = 0;
        while !rm.is_over() {
            assert_eq!(rm.phase(), Phase::Event, "{character:?}");
            assert_eq!(rm.run_state.current_event, Some(EventId::TheArchitect));
            assert_eq!(
                rm.get_available_actions(),
                [RunAction::EventChoice { idx: 0 }],
                "{character:?}"
            );
            assert_eq!(
                rm.take_action(RunAction::EventChoice { idx: 0 }),
                ActionResult::Advanced
            );
            choices += 1;
            assert!(choices <= 3, "{character:?}");
        }
        assert_eq!(choices, the_architect_lines(character), "{character:?}");
        assert!(rm.run_state.player_won);
    }
}

#[test]
fn off_the_run_is_won_at_once() {
    let mut rm = sts2_content::run_callbacks::new_run_manager_for_character(7, CharacterId::Regent);
    rm.debug_win_run();
    assert!(rm.is_over() && rm.run_state.player_won);
}
