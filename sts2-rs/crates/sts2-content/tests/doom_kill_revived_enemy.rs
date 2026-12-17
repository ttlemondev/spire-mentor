//! GH #2148: C# `DoomPower.DoomKill` fires `Hook.AfterDiedToDoom` after every
//! kill. The Waterfall Giant's death handler raises it to 999999999 HP at
//! once (its steam eruption), and Book Repair Knife still heals for it, as
//! its powers all let the death be fatal. Rust fired the hook only for a
//! victim left at 0 HP.

use sts2_content::monster_dispatch::MonsterSpawnArgs;
use sts2_content::run_bridge::enter_combat_from_roster;
use sts2_content::run_callbacks::new_run_manager_for_character;
use sts2_core::runstate::RoomType;
use sts2_core::{CharacterId, MonsterKind, PowerKind, RelicId};

#[test]
fn book_repair_knife_heals_for_a_doomed_waterfall_giant() {
    sts2_content::relics::dispatch::ensure_installed();
    let mut rm = new_run_manager_for_character(7, CharacterId::Necrobinder);
    rm.run_state.relics.push(RelicId::BookRepairKnife);
    rm.run_state.current_hp = 30;
    let mut state = enter_combat_from_roster(
        &rm.run_state,
        &[(MonsterKind::WaterfallGiant, MonsterSpawnArgs::None, 400)],
        RoomType::Boss,
    );
    let giant = state.enemy_uids[0];
    if let Some(c) = state.creatures.iter_mut().find(|c| c.id == giant.0) {
        c.current_hp = 20;
    }
    sts2_core::card_effects::apply_power_to_enemy(&mut state, giant, PowerKind::SteamEruption, 10);
    sts2_core::card_effects::apply_power_to_enemy(&mut state, giant, PowerKind::Doom, 50);
    let hp = state.player.current_hp;

    state.doom_kill_doomed_enemies();

    let giant_hp = state
        .creatures
        .iter()
        .find(|c| c.id == giant.0)
        .map(|c| c.current_hp);
    assert!(
        giant_hp.is_some_and(|h| h > 0),
        "the giant erupts: {giant_hp:?}"
    );
    assert_eq!(state.player.current_hp, hp + 3, "Book Repair Knife heals 3");
}
