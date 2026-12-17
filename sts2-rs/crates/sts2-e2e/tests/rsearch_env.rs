//! The combat search on the Rust env (GH #2150): the shadow prices read off
//! a real run, and the search as a run's policy ([`RunSearch`]).
//!
//! No weights are needed for the prices (the value estimate is a closure);
//! the policy tests play a shipped net, and pass with a `SKIP` line where
//! none is (the public export).

use sts2_e2e::env::{E2eEnv, Step};
use sts2_e2e::net::E2eNet;
use sts2_e2e::rsearch::{compute_shadow_prices, RunSearch, SearchConfig, ShadowPrices};
use sts2_e2e::tokens::{TokCache, TokRow};

const SEED: i64 = 160_000_007;

/// A fresh run at its first decision (out of combat), holding `potions`.
fn run_with(potions: &[&str]) -> sts2_core::run_manager::RunManager {
    let mut env = E2eEnv::new(SEED);
    assert!(
        matches!(env.reset(), Step::Decision(d) if !d.is_combat()),
        "a run opens out of combat"
    );
    let mut rm = env.into_run_manager();
    let names: Vec<String> = potions.iter().map(|p| (*p).to_string()).collect();
    sts2_wire::graft::set_potion_state(&mut rm, &names, &[]).expect("potions");
    rm
}

#[test]
fn prices_are_the_value_differences_of_the_position_before_the_fight() {
    let rm = run_with(&["FIRE_POTION", "BLOCK_POTION"]);
    let mut rows: Vec<TokRow> = Vec::new();
    let mut value = |r: &[TokRow]| -> Result<Vec<f64>, String> {
        rows.extend(r.iter().cloned());
        // The position, 15 HP lower, without potion 0, without potion 1.
        Ok(vec![0.80, 0.74, 0.77, 0.81])
    };
    let held = ["FirePotion".to_string(), "BlockPotion".to_string()];
    let sp = compute_shadow_prices(
        &mut value,
        Some(&rm),
        &TokCache::new(),
        SEED,
        1,
        "monster",
        2,
        50,
        80,
        &held,
    )
    .expect("prices");
    assert_eq!(
        rows.len(),
        4,
        "the position, an HP step, one row per potion"
    );
    let dbg: Vec<String> = rows.iter().map(|r| format!("{r:?}")).collect();
    for k in 1..4 {
        assert_ne!(dbg[0], dbg[k], "row {k} is the position unchanged");
    }
    assert_ne!(dbg[2], dbg[3], "the two potions' rows are one row");
    assert!((sp.v0 - 0.80).abs() < 1e-12);
    assert!((sp.alpha_hp - 0.06 / 15.0).abs() < 1e-12, "{}", sp.alpha_hp);
    // A potion whose loss raises the value costs nothing.
    assert!((sp.alpha_pots[0] - 0.03).abs() < 1e-12 && sp.alpha_pots[1] == 0.0);
    assert_eq!(sp.pots0, vec!["FIRE_POTION", "BLOCK_POTION"]);
    assert_eq!((sp.hp0, sp.max_hp, sp.is_final_boss), (50, 80, false));
}

#[test]
fn the_last_fight_and_a_run_without_a_position_get_the_fixed_prices() {
    let rm = run_with(&[]);
    let mut asked = 0;
    let mut value = |r: &[TokRow]| -> Result<Vec<f64>, String> {
        asked += 1;
        Ok(vec![0.5; r.len()])
    };
    let cache = TokCache::new();
    let last = compute_shadow_prices(
        &mut value,
        Some(&rm),
        &cache,
        SEED,
        3,
        "boss",
        48,
        40,
        70,
        &["FirePotion".to_string()],
    )
    .expect("prices");
    assert_eq!(
        last,
        ShadowPrices::fallback(&["FirePotion".to_string()], 40, 70, true)
    );
    assert!(last.is_final_boss && last.alpha_hp == 0.0 && (last.v0 - 1.0).abs() < 1e-12);
    let none = compute_shadow_prices(&mut value, None, &cache, SEED, 1, "elite", 9, 40, 70, &[])
        .expect("prices");
    assert_eq!(none, ShadowPrices::fallback(&[], 40, 70, false));
    assert_eq!(asked, 0, "neither asks the value");
}

/// The shipped student the crate's other tests play (`driver_host.rs`), or
/// `None` where it is not shipped.
fn deployed() -> Option<E2eNet> {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../sts2-pycli/data/e2e/allchar_e2e_d4500_ema0999.e2ew");
    let Ok(bytes) = std::fs::read(&path) else {
        eprintln!("SKIP: no weights at {}", path.display());
        return None;
    };
    Some(E2eNet::from_bytes(&bytes).expect("the shipped net loads"))
}

/// Plays `seed` with `cfg` until `fights` fights are over (or the run is):
/// the classes chosen, and the search's counters.
fn play(
    net: &E2eNet,
    cfg: &SearchConfig,
    seed: i64,
    fights: usize,
) -> (Vec<usize>, sts2_e2e::rsearch::SearchStats) {
    let _tables = sts2_e2e::build::Scope::enter(net.build().expect("build"));
    let mut env = E2eEnv::new(seed);
    let mut cache = TokCache::new();
    let mut search = RunSearch::new(cfg.clone(), seed);
    let mut chosen = Vec::new();
    let (mut seen, mut in_fight) = (0, false);
    let mut step = env.reset();
    while let Step::Decision(d) = step {
        if in_fight && !d.is_combat() {
            seen += 1;
            if seen == fights {
                break;
            }
        }
        in_fight = d.is_combat();
        let c = search.act(net, &env, &d, &mut cache).expect("a class");
        assert!(c < d.members.len(), "class {c} of {}", d.members.len());
        chosen.push(c);
        step = env.step(c);
    }
    (chosen, search.stats)
}

#[test]
fn a_search_that_never_hesitates_plays_the_greedy_run() {
    let Some(net) = deployed() else { return };
    let never = SearchConfig::from_opts("p_skip=0,p_skip_hard=0").expect("options");
    let (searched, stats) = play(&net, &never, SEED, 2);
    assert_eq!((stats.searched, stats.rollouts, stats.failed), (0, 0, 0));
    assert!(stats.decisions > 0, "two fights have decisions");

    // Greedy play, by hand.
    let _tables = sts2_e2e::build::Scope::enter(net.build().expect("build"));
    let mut env = E2eEnv::new(SEED);
    let mut cache = TokCache::new();
    let mut step = env.reset();
    for (i, &want) in searched.iter().enumerate() {
        let Step::Decision(d) = step else {
            panic!("the greedy run ends at decision {i}");
        };
        let row = sts2_e2e::tokens::encode_for(&net, &d, env.rm(), &mut cache).expect("row");
        assert_eq!(net.act_greedy(&row.into()), want, "decision {i}");
        step = env.step(want);
    }
}

#[test]
fn a_searched_run_is_reproducible_and_searches_its_fights() {
    let Some(net) = deployed() else { return };
    let cfg = SearchConfig::from_opts("p_skip=0.9,p_skip_hard=0.99,worlds=2,confirm=2,top_m=3")
        .expect("options");
    let (a, sa) = play(&net, &cfg, SEED, 2);
    let (b, sb) = play(&net, &cfg, SEED, 2);
    assert_eq!((a, sa), (b, sb), "the same seed plays the same searches");
    assert_eq!(sa.failed, 0, "{sa:?}");
    assert!(sa.searched > 0 && sa.rollouts >= sa.searched * 4, "{sa:?}");
    assert!(sa.flips <= sa.challenged && sa.challenged <= sa.searched);
}

/// The deployed net's value half (`<stem>.value.e2ew`, GH #2150) attaches
/// to its policy file and prices a real position: the critic the advisor's
/// search reads. The public export fetches only the policy weights, so the
/// test passes without the file there.
#[test]
fn the_deployed_value_half_prices_a_position() {
    let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../sts2-pycli/data/e2e");
    let policy = dir.join("allchar_e2e_d11000_ema0999.e2ew");
    let value = policy.with_extension("value.e2ew");
    let (Ok(policy), Ok(value)) = (std::fs::read(&policy), std::fs::read(&value)) else {
        eprintln!("SKIP: no weights at {}", value.display());
        return;
    };
    let mut net = E2eNet::from_bytes(&policy).expect("the deployed net loads");
    assert!(!net.has_value());
    net.attach_value(&value).expect("its value half attaches");
    assert!(net.has_value());

    let _tables = sts2_e2e::build::Scope::enter(net.build().expect("build"));
    let rm = run_with(&["FIRE_POTION"]);
    let mut seen = Vec::new();
    let mut value = |rows: &[TokRow]| -> Result<Vec<f64>, String> {
        let v: Result<Vec<f64>, String> = rows
            .iter()
            .map(|r| net.values(&r.clone().into()).map(|v| f64::from(v.v_run)))
            .collect();
        seen.clone_from(v.as_ref().expect("values"));
        v
    };
    let mut cache = TokCache::new();
    cache.set_chars(net.fills("chars"));
    let held = ["FirePotion".to_string()];
    let sp = compute_shadow_prices(
        &mut value,
        Some(&rm),
        &cache,
        SEED,
        1,
        "monster",
        2,
        60,
        80,
        &held,
    )
    .expect("prices");
    assert_eq!(seen.len(), 3, "the position, an HP step, the potion");
    // A run value is a win probability, give or take the regression's
    // overshoot (this seed reads 1.03: the critic sees the run's hidden
    // state, and the run is a good one).
    for v in &seen {
        assert!(v.is_finite() && (-0.25..1.25).contains(v), "{seen:?}");
    }
    // 15 HP and a Fire Potion are both worth something here, in the range
    // of the fixed prices (0.004 per HP, 0.04 per potion).
    assert!(seen[1] < seen[0] && seen[2] < seen[0], "{seen:?}");
    assert!(sp.alpha_hp > 1e-4 && sp.alpha_hp < 0.05, "{sp:?}");
    assert!(sp.alpha_pots[0] > 0.0 && sp.alpha_pots[0] < 0.5, "{sp:?}");
}
