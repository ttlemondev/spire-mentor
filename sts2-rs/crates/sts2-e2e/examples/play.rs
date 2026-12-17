//! G-play / G-wr: the Rust student plays whole runs on its own (env →
//! tokenizer → net → argmax) and, given a Python panel, checks every run's
//! chosen-class sequence against it.
//!
//! ```text
//! cargo run --release -p sts2-e2e --example play -- WEIGHTS SEED_START N [THREADS] [PY_PANEL.jsonl]
//! ```
//!
//! `STS2_E2E_CHARACTER` (default Ironclad) names the character, as the
//! Python evaluation's env var does (GH #1197). The tokenizer's "chars" fill
//! event follows the net's header (`E2eNet::fills`). `STS2_E2E_RUN_BUILD`
//! (e.g. `v0.114.0`) builds each run on that build while the net's own
//! tables read it, as the mod's Instinct serves a later game with an older
//! net; unset, the runs are on the net's build. `STS2_E2E_GAME_MODE=dread`
//! plays Dread runs (GH #1346; needs a run build of v0.113.0 or newer).
//!
//! `STS2_E2E_SEARCH` turns the play-time combat search on
//! (`sts2_e2e::rsearch`, GH #2150): `1` for its defaults, or its knobs as
//! `k=v,...` (`p_skip=0.9,worlds=8`). The fights' prices come from the net's
//! value half when `<WEIGHTS stem>.value.e2ew` lies beside the weights
//! (`export_wb --value only`), else they are the fixed ones. A searched run
//! is slow: its rollouts run on the run's own thread.
//!
//! `PY_PANEL.jsonl` is `verify_wr.py`'s output (one row per seed with
//! `seed`, `won`, `chosen`). Prints one JSON row per seed to stdout and a
//! summary to stderr: win rate, ms per decision split into env / tokenize /
//! net, and the seeds whose sequences differ from Python's (first differing
//! decision).

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

use sts2_e2e::env::{new_run_for_mode, parse_character_for, CharacterId, E2eEnv, Step, ASCENSION};
use sts2_e2e::net::{E2eNet, PolicyRow};
use sts2_e2e::rsearch::{RunSearch, SearchConfig, SearchStats};
use sts2_e2e::tokens::{encode_for, TokCache};

struct RunOut {
    seed: i64,
    won: bool,
    outcome: &'static str,
    act: u8,
    floor: i32,
    chosen: Vec<usize>,
    env_s: f64,
    tok_s: f64,
    net_s: f64,
    search: Option<SearchStats>,
}

fn play(
    net: &E2eNet,
    seed: i64,
    character: CharacterId,
    run_build: Option<sts2_core::GameVersion>,
    mode: sts2_core::GameMode,
    search: Option<&SearchConfig>,
) -> RunOut {
    let new_env = || E2eEnv::over_run(new_run_for_mode(seed, character, ASCENSION, mode), seed);
    // `STS2_E2E_RUN_BUILD`: build the run on another build than the net's
    // (as the mod's advisor serves a v0.114.0 game with the v0.111.0 net);
    // the net's tables still read every decision.
    let mut env = match run_build {
        Some(gv) => {
            let _run = sts2_e2e::build::Scope::enter(gv);
            new_env()
        }
        None => new_env(),
    };
    let mut cache = TokCache::new();
    let (mut env_s, mut tok_s, mut net_s) = (0.0, 0.0, 0.0);
    let mut chosen = Vec::new();
    let mut searcher = search.map(|c| RunSearch::new(c.clone(), seed));
    let t = Instant::now();
    let mut step = env.reset();
    env_s += t.elapsed().as_secs_f64();
    loop {
        match step {
            Step::Terminal(term) => {
                return RunOut {
                    seed,
                    won: term.won,
                    outcome: term.outcome,
                    act: term.act,
                    floor: term.floor,
                    chosen,
                    env_s,
                    tok_s,
                    net_s,
                    search: searcher.map(|s| s.stats),
                };
            }
            Step::Decision(d) => {
                if let Some(s) = searcher.as_mut() {
                    // The search's own rows and rollouts: all counted as net.
                    let t0 = Instant::now();
                    let c = s
                        .act(net, &env, &d, &mut cache)
                        .unwrap_or_else(|e| panic!("seed {seed}: {e}"));
                    let t1 = Instant::now();
                    chosen.push(c);
                    step = env.step(c);
                    net_s += (t1 - t0).as_secs_f64();
                    env_s += t1.elapsed().as_secs_f64();
                    continue;
                }
                let t0 = Instant::now();
                let row: PolicyRow = encode_for(net, &d, env.rm(), &mut cache)
                    .unwrap_or_else(|e| panic!("seed {seed}: tokenize: {e}"))
                    .into();
                let t1 = Instant::now();
                let c = net.act_greedy(&row);
                let t2 = Instant::now();
                chosen.push(c);
                step = env.step(c);
                let t3 = Instant::now();
                tok_s += (t1 - t0).as_secs_f64();
                net_s += (t2 - t1).as_secs_f64();
                env_s += (t3 - t2).as_secs_f64();
            }
        }
    }
}

fn stats_json(s: &SearchStats) -> serde_json::Value {
    serde_json::json!({
        "decisions": s.decisions,
        "searched": s.searched,
        "challenged": s.challenged,
        "flips": s.flips,
        "rollouts": s.rollouts,
        "failed": s.failed,
    })
}

fn read_panel(path: &str) -> BTreeMap<i64, (bool, Vec<usize>)> {
    let text = std::fs::read_to_string(path).expect("read panel");
    let mut out = BTreeMap::new();
    for line in text.lines().filter(|l| !l.trim().is_empty()) {
        let v: serde_json::Value = serde_json::from_str(line).expect("panel json");
        let seed = v["seed"].as_i64().expect("seed");
        let won = v["won"].as_bool().unwrap_or(false);
        let ch = v["chosen"]
            .as_array()
            .expect("chosen")
            .iter()
            .map(|x| usize::try_from(x.as_u64().expect("class")).expect("usize"))
            .collect();
        out.insert(seed, (won, ch));
    }
    out
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    assert!(
        args.len() >= 4,
        "usage: play WEIGHTS SEED_START N [THREADS] [PY_PANEL.jsonl]"
    );
    let bytes = std::fs::read(&args[1]).expect("read weights");
    let mut net = E2eNet::from_bytes(&bytes).expect("weights");
    let search = std::env::var("STS2_E2E_SEARCH")
        .ok()
        .map(|o| SearchConfig::from_opts(if o == "1" { "" } else { &o }).expect("STS2_E2E_SEARCH"));
    if search.is_some() {
        let side = std::path::Path::new(&args[1]).with_extension("value.e2ew");
        match std::fs::read(&side) {
            Ok(b) => {
                net.attach_value(&b).expect("value half");
                eprintln!("search: prices from the value half {}", side.display());
            }
            Err(_) => eprintln!("search: no {}; fixed prices", side.display()),
        }
    }
    let net = Arc::new(net);
    let search = Arc::new(search);
    let start: i64 = args[2].parse().expect("seed start");
    let n: i64 = args[3].parse().expect("n");
    let threads: usize = args.get(4).map_or(8, |s| s.parse().expect("threads"));
    let panel = args.get(5).map(|p| Arc::new(read_panel(p)));
    // The net's own build: its tables, and the runs it plays (the Fool's
    // net is v0.114.0's).
    let build = net.build().expect("weights build");
    let character = parse_character_for(
        &std::env::var("STS2_E2E_CHARACTER").unwrap_or_else(|_| "Ironclad".into()),
        build,
    )
    .expect("STS2_E2E_CHARACTER");
    let run_build = std::env::var("STS2_E2E_RUN_BUILD")
        .ok()
        .map(|v| sts2_e2e::build::resolve(Some(&v)).expect("STS2_E2E_RUN_BUILD"));
    let mode = std::env::var("STS2_E2E_GAME_MODE").map_or(sts2_core::GameMode::Standard, |v| {
        sts2_core::GameMode::parse(&v).expect("STS2_E2E_GAME_MODE: standard | dread | blitz")
    });

    let next = Arc::new(AtomicI64::new(start));
    let results = Arc::new(Mutex::new(Vec::<RunOut>::new()));
    let wall = Instant::now();
    let handles: Vec<_> = (0..threads)
        .map(|_| {
            let (net, next, results) = (Arc::clone(&net), Arc::clone(&next), Arc::clone(&results));
            let search = Arc::clone(&search);
            std::thread::spawn(move || {
                let _tables = sts2_e2e::build::Scope::enter(build);
                loop {
                    let seed = next.fetch_add(1, Ordering::Relaxed);
                    if seed >= start + n {
                        break;
                    }
                    let r = play(&net, seed, character, run_build, mode, (*search).as_ref());
                    // A searched run takes minutes: show each as it ends.
                    if let Some(st) = &r.search {
                        eprintln!(
                            "seed {seed}: {} floor {} · searched {}/{} · flips {} · rollouts {}",
                            r.outcome, r.floor, st.searched, st.decisions, st.flips, st.rollouts
                        );
                    }
                    results.lock().expect("lock").push(r);
                }
            })
        })
        .collect();
    for h in handles {
        h.join().expect("worker");
    }
    let mut rs = Arc::try_unwrap(results)
        .ok()
        .expect("sole owner")
        .into_inner()
        .expect("lock");
    rs.sort_by_key(|r| r.seed);

    let (mut wins, mut decisions) = (0usize, 0usize);
    let (mut env_s, mut tok_s, mut net_s) = (0.0, 0.0, 0.0);
    let (mut same, mut diff, mut missing, mut py_wins) = (0usize, Vec::new(), 0usize, 0usize);
    let mut searched = SearchStats::default();
    for r in &rs {
        if let Some(st) = &r.search {
            searched.decisions += st.decisions;
            searched.searched += st.searched;
            searched.challenged += st.challenged;
            searched.flips += st.flips;
            searched.rollouts += st.rollouts;
            searched.failed += st.failed;
        }
        wins += usize::from(r.won);
        decisions += r.chosen.len();
        env_s += r.env_s;
        tok_s += r.tok_s;
        net_s += r.net_s;
        println!(
            "{}",
            serde_json::json!({"seed": r.seed, "won": r.won, "outcome": r.outcome, "act": r.act, "floor": r.floor, "decisions": r.chosen.len(), "search": r.search.as_ref().map(stats_json)})
        );
        if let Some(p) = &panel {
            match p.get(&r.seed) {
                None => missing += 1,
                Some((pw, pc)) => {
                    py_wins += usize::from(*pw);
                    if *pc == r.chosen {
                        same += 1;
                    } else {
                        let at = pc
                            .iter()
                            .zip(&r.chosen)
                            .position(|(a, b)| a != b)
                            .unwrap_or(pc.len().min(r.chosen.len()));
                        diff.push((r.seed, at, pc.len(), r.chosen.len()));
                    }
                }
            }
        }
    }
    let nd = decisions.max(1) as f64;
    let summary = serde_json::json!({
        "runs": rs.len(),
        "wins": wins,
        "win_rate": wins as f64 / rs.len().max(1) as f64,
        "decisions": decisions,
        "ms_per_decision": {"env": 1e3 * env_s / nd, "tokenize": 1e3 * tok_s / nd, "net": 1e3 * net_s / nd},
        "wall_s": wall.elapsed().as_secs_f64(),
        "threads": threads,
        "search": search.as_ref().as_ref().map(|_| stats_json(&searched)),
        "panel": panel.as_ref().map(|_| serde_json::json!({
            "identical": same, "differ": diff.len(), "missing": missing, "python_wins": py_wins,
            "first_diffs": diff.iter().take(20).map(|(s, at, lp, lr)| serde_json::json!({"seed": s, "at": at, "py_len": lp, "rs_len": lr})).collect::<Vec<_>>(),
        })),
    });
    eprintln!("{summary}");
}
