//! Instinct's play-time combat search on the live advisor (GH #2150): with
//! the search on, a fight decision the student hesitates at is answered by
//! the search (its rollouts on resampled worlds of the advisor's own fight);
//! off, timed out or on a decision the student is sure of, the answer is the
//! net's alone.
//!
//! The board is a real one (three enemies, a Fire Potion); the student is
//! the deployed all-character net. The public export carries no weights, so
//! each test passes with a `SKIP` line there.

use std::path::PathBuf;

use serde_json::Value;
use sts2_advisor::instinct_advisor::{engine_game_version, WEIGHTS_RELPATH};
use sts2_advisor::instinct_combat::{advise_combat, InstinctCombat};
use sts2_advisor::instinct_search::{SearchOptions, SearchState};
use sts2_advisor::search::RecommendConfig;
use sts2_e2e::env::Driver;
use sts2_e2e::net::E2eNet;
use sts2_e2e::tokens::TokCache;

fn board() -> Value {
    serde_json::from_str(include_str!(
        "fixtures/ironclad_fire_potion_three_enemies.json"
    ))
    .expect("fixture parses")
}

fn weights_path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../sts2-pycli")
        .join(WEIGHTS_RELPATH)
}

/// The deployed net, or `None` (and a `SKIP` line) where it is not shipped.
fn net() -> Option<E2eNet> {
    let path = weights_path();
    let Ok(bytes) = std::fs::read(&path) else {
        eprintln!("SKIP: no weights at {}", path.display());
        return None;
    };
    Some(E2eNet::from_bytes(&bytes).expect("the deployed net loads"))
}

/// The student's answer on the board, with `search` or without.
fn advise(net: &E2eNet, search: Option<&SearchOptions>) -> (InstinctCombat, Vec<String>) {
    advise_from(net, search, SearchState::default())
}

/// [`advise`] with what the run's earlier requests left in `state`.
fn advise_from(
    net: &E2eNet,
    search: Option<&SearchOptions>,
    mut state: SearchState,
) -> (InstinctCombat, Vec<String>) {
    sts2_advisor::serve::install_engine();
    let board = board();
    let _tables = sts2_e2e::build::Scope::enter(net.build().expect("the net's build"));
    let (mut rm, _notes) =
        sts2_advisor::graft::graft_run(&board, engine_game_version(&board)).expect("graft");
    let mut driver = Driver::new(i64::from(rm.seed));
    let cache = TokCache::new();
    let mut log = Vec::new();
    let out = advise_combat(
        net,
        &mut driver,
        &cache,
        &mut rm,
        &board,
        &RecommendConfig::default(),
        None,
        search.map(|o| (o, &mut state)),
        &mut log,
    )
    .expect("Instinct advises");
    (out, log)
}

/// Every decision is searched (`p_skip` above 1), on few worlds.
fn always(threads: usize) -> SearchOptions {
    SearchOptions::from_flags(
        "p_skip=2,p_skip_hard=2,top_m=3,worlds=2,confirm=2",
        f64::INFINITY,
        threads,
    )
    .expect("options parse")
}

fn uint(v: &Value) -> usize {
    usize::try_from(v.as_u64().unwrap_or_else(|| panic!("a count: {v}"))).expect("fits")
}

#[test]
fn a_searched_decision_reports_its_search_and_crowns_what_it_took() {
    let Some(net) = net() else { return };
    let (plain, _) = advise(&net, None);
    assert!(plain.advice.get("search").is_none(), "{}", plain.advice);
    assert!(plain.advice["note"]
        .as_str()
        .expect("note")
        .starts_with("Instinct (e2e net, no search)"));

    let (out, log) = advise(&net, Some(&always(2)));
    let s = &out.advice["search"];
    assert!(s.is_object(), "no search block: {} / {log:?}", out.advice);
    let cands: Vec<usize> = s["candidates"]
        .as_array()
        .expect("candidates")
        .iter()
        .map(uint)
        .collect();
    let (prior, challenger, took) = (uint(&s["prior"]), uint(&s["challenger"]), uint(&s["took"]));
    assert!(cands.len() >= 3, "three classes and maybe a potion: {s}");
    assert!(cands.contains(&prior) && cands.contains(&took), "{s}");
    assert!(took == prior || took == challenger, "{s}");
    // Two worlds per candidate, and two more for the pick and a challenger.
    let confirm = if challenger == prior { 0 } else { 2 * 2 };
    assert_eq!(uint(&s["rollouts"]), cands.len() * 2 + confirm, "{s}");
    assert_eq!(s["flipped"].as_bool(), Some(took != prior), "{s}");
    assert_eq!(s["prices"], "fixed", "no position before the fight: {s}");
    assert!(
        log.iter().any(|l| l.contains("search prices for floor")),
        "{log:?}"
    );
    let note = out.advice["note"].as_str().expect("note");
    assert!(note.starts_with("Instinct (e2e net + search)"), "{note}");
    // The crown is on the class the search took: the same move the plain
    // advice crowns when the net's pick held.
    if took == prior {
        assert_eq!(out.advice["best"], plain.advice["best"]);
    } else {
        assert_ne!(out.advice["best"], plain.advice["best"], "{s}");
    }
    let crowned: Vec<&Value> = out.advice["options"]
        .as_array()
        .expect("options")
        .iter()
        .filter(|o| o["is_best"] == true)
        .collect();
    assert_eq!(crowned.len(), 1, "{}", out.advice);
}

#[test]
fn a_search_plays_the_same_worlds_whatever_the_threads() {
    let Some(net) = net() else { return };
    let strip = |mut v: Value| {
        v.as_object_mut().expect("search block").remove("ms");
        v
    };
    let (one, _) = advise(&net, Some(&always(1)));
    let (three, _) = advise(&net, Some(&always(3)));
    assert!(one.advice["search"].is_object(), "{}", one.advice);
    assert_eq!(
        strip(one.advice["search"].clone()),
        strip(three.advice["search"].clone())
    );
    assert_eq!(one.advice["best"], three.advice["best"]);
}

#[test]
fn a_search_out_of_time_leaves_the_nets_pick() {
    let Some(net) = net() else { return };
    let (plain, _) = advise(&net, None);
    let mut opts = always(2);
    opts.budget = std::time::Duration::from_nanos(1);
    let (out, log) = advise(&net, Some(&opts));
    assert!(out.advice.get("search").is_none(), "{}", out.advice);
    assert_eq!(out.advice["best"], plain.advice["best"]);
    assert_eq!(out.advice["options"], plain.advice["options"]);
    assert!(
        log.iter()
            .any(|l| l.contains("search left the net's pick (out of time)")),
        "{log:?}"
    );
}

#[test]
fn a_decision_the_student_is_sure_of_is_not_searched() {
    let Some(net) = net() else { return };
    // Nothing is below a threshold of 0.
    let opts = SearchOptions::from_flags("p_skip=0,p_skip_hard=0", 1.0, 1).expect("options");
    let (out, log) = advise(&net, Some(&opts));
    assert!(out.advice.get("search").is_none(), "{}", out.advice);
    // The fight is priced at its first decision all the same.
    let about_search: Vec<&String> = log.iter().filter(|l| l.contains("search")).collect();
    assert_eq!(about_search.len(), 1, "{log:?}");
    assert!(
        about_search[0].contains("search prices for floor"),
        "{log:?}"
    );
}

/// The rollouts start from the position the student answered: the root's
/// row gives the student's own probabilities. A root that read another HP,
/// intent history or encounter would search a different decision.
#[test]
fn the_rollout_root_is_the_row_the_student_answered() {
    use sts2_advisor::instinct_combat::{combat_fight, enter_live_combat, room_kind};
    sts2_advisor::serve::install_engine();
    let Some(net) = net() else { return };
    let board = board();
    let _tables = sts2_e2e::build::Scope::enter(net.build().expect("the net's build"));
    let (mut rm, _notes) =
        sts2_advisor::graft::graft_run(&board, engine_game_version(&board)).expect("graft");
    let (fight, _wire) =
        combat_fight(&board, &RecommendConfig::default(), None).expect("the fight builds");
    let _ = enter_live_combat(&mut rm, fight, &board, room_kind(&board));
    let mut driver = Driver::new(i64::from(rm.seed));
    let cache = TokCache::new();
    let expect = ["COMBAT_TURN".to_string()];
    let ev = sts2_advisor::instinct::evaluate(&net, &mut driver, &cache, &mut rm, &expect)
        .expect("the student answers");

    let mut root = sts2_advisor::instinct_search::fight_at(&net, &driver, &cache, &rm, "monster")
        .expect("the rollout root");
    let row = root.encode(false).expect("the root's row");
    let probs = sts2_e2e::net::softmax(&net.try_logits(&row.into()).expect("logits"));
    assert_eq!(probs.len(), ev.pick.probs.len());
    for (c, (a, b)) in probs.iter().zip(&ev.pick.probs).enumerate() {
        assert!((a - b).abs() < 1e-9, "class {c}: root {a}, student {b}");
    }
}

/// With the net's value half and the position before the fight, the critic
/// prices the fight: HP and each held potion in run value.
#[test]
fn the_critic_prices_a_fight_that_follows_a_position_it_read() {
    sts2_advisor::serve::install_engine();
    let Some(mut net) = net() else { return };
    let side = sts2_advisor::instinct_advisor::value_path(&weights_path());
    let Ok(value) = std::fs::read(&side) else {
        eprintln!("SKIP: no value half at {}", side.display());
        return;
    };
    net.attach_value(&value).expect("the value half attaches");
    // The run before the fight was entered: the grafted run, out of combat.
    let board = board();
    let (pre, _notes) =
        sts2_advisor::graft::graft_run(&board, engine_game_version(&board)).expect("graft");
    assert!(pre.combat.is_none());
    let state = SearchState::after(pre);
    let (out, log) = advise_from(&net, Some(&always(2)), state);
    let line = log
        .iter()
        .find(|l| l.contains("search prices for floor"))
        .unwrap_or_else(|| panic!("no prices line: {log:?}"));
    assert!(line.contains("(critic)"), "{line}");
    assert_eq!(out.advice["search"]["prices"], "critic", "{}", out.advice);
}

/// A panic on the search's own thread (the engine, the tokenizer) is a
/// failed search, which `advise_combat` answers with the net's pick.
#[test]
fn a_search_that_panics_is_a_search_that_failed() {
    use sts2_advisor::instinct_search::guarded;
    let card = "CLAW";
    let literal: Result<(), String> = guarded(|| panic!("no such card"));
    let formatted: Result<(), String> = guarded(|| panic!("no such card {card}"));
    assert_eq!(
        literal,
        Err("the search panicked: no such card".to_string())
    );
    assert_eq!(
        formatted,
        Err("the search panicked: no such card CLAW".to_string())
    );
    assert_eq!(guarded(|| Ok(7)), Ok(7));
    assert_eq!(
        guarded(|| Err::<(), _>("late".to_string())),
        Err("late".to_string())
    );
}
