//! GH #2148: an event's first page is built on entry, before
//! `AfterRoomEntered` (C# `EventRoom.EnterInternal` → `BeginEvent`, then the
//! hook). A Maw Bank's 12 gold paid by the hook does not unlock Wongo's
//! 300-gold Mystery Box at 296 gold, and the first choice drops the snapshot.

use sts2_content::events::dispatch::{begin_event_in_entered_room, present};
use sts2_core::events::EventId;
use sts2_core::runstate::RunState;

fn mystery_enabled(rs: &RunState) -> bool {
    present(rs)
        .expect("event bound")
        .iter()
        .find(|o| o.option_id == "mystery")
        .expect("mystery option")
        .enabled
}

#[test]
fn wongos_options_are_the_entry_states() {
    sts2_content::relics::dispatch::ensure_installed();
    let mut rs = RunState::new();
    rs.gold = 296;
    begin_event_in_entered_room(&mut rs, EventId::WelcomeToWongos);
    rs.gold += 12; // Maw Bank, after the event began
    assert!(!mystery_enabled(&rs), "locked at entry gold 296");
    // A bind with no snapshot builds from the live state.
    rs.event_state.entry_options = None;
    assert!(mystery_enabled(&rs), "308 gold opens it");
}

fn trudge_gold_var(rs: &RunState) -> sts2_core::events::EventVar {
    let opts = present(rs).expect("event bound");
    let trudge = opts
        .iter()
        .find(|o| o.option_id == "trudge_on")
        .expect("trudge on");
    trudge
        .vars
        .iter()
        .find(|(name, _)| *name == "Gold")
        .map(|(_, v)| v.clone())
        .expect("Gold var")
}

/// A host that swaps the run's RNG after entry (`reseed_run`) refreshes the
/// snapshot's rolled values: Dense Vegetation's handler rolls its gold off
/// the live RNG, so the shown `Gold` must follow it (e2e contract
/// `test_live_walk_maps_every_decision`).
#[test]
fn a_reseed_refreshes_the_snapshots_rolled_values() {
    use sts2_content::events::dispatch::{preview_option_effect, refresh_entry_option_values};
    sts2_content::relics::dispatch::ensure_installed();
    let mut rs = RunState::new();
    begin_event_in_entered_room(&mut rs, EventId::DenseVegetation);
    let idx = present(&rs)
        .expect("event bound")
        .iter()
        .position(|o| o.option_id == "trudge_on")
        .expect("trudge on");
    let shown = |rs: &RunState| match trudge_gold_var(rs) {
        sts2_core::events::EventVar::Int(g) => g,
        sts2_core::events::EventVar::Text(t) => panic!("Gold is text {t:?}"),
    };
    let paid =
        |rs: &RunState| i64::from(preview_option_effect(rs, idx).expect("preview").gold_delta);
    assert_eq!(shown(&rs), paid(&rs));

    let before = shown(&rs);
    let mut seed = 600_000_000;
    while paid(&rs) == before {
        rs.rng = sts2_core::RunRngSet::new_for(rs.game_version, seed);
        seed += 1;
    }
    assert_eq!(shown(&rs), before, "the snapshot froze the entry roll");
    refresh_entry_option_values(&mut rs);
    assert_eq!(
        shown(&rs),
        paid(&rs),
        "the refresh shows what the option pays"
    );
}
