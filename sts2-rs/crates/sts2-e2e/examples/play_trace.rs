//! Instinct plays runs natively from GAME SEED STRINGS (the run the real game
//! deals for that string) and logs the run state at each new floor, so a run
//! can be compared floor by floor with the same seed played through the real
//! game (spire-bench #1636 diagnosis).
//!
//! ```text
//! cargo run --release -p sts2-e2e --example play_trace -- WEIGHTS SEED_START N [THREADS]
//! ```
//! Seed strings are the decimal integers SEED_START..SEED_START+N; A10.
//! `STS2_E2E_CHARACTER` (default Ironclad) names the character, as in `play`.
use serde_json::{json, Value};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use sts2_e2e::env::{new_run_from_game_seed_for, parse_character_for, CharacterId, E2eEnv, Step};
use sts2_e2e::net::{E2eNet, PolicyRow};
use sts2_e2e::tokens::{encode_for, TokCache};

fn play(net: &E2eNet, seed: i64, character: CharacterId) -> Value {
    let rm = new_run_from_game_seed_for(&seed.to_string(), character, 10).expect("seed");
    let mut env = E2eEnv::over_run(rm, seed);
    let mut cache = TokCache::new();
    let mut floors: Vec<Value> = Vec::new();
    let mut choices: Vec<Value> = Vec::new();
    let mut combat: Vec<Value> = Vec::new();
    let trace_combat = std::env::var("TRACE_COMBAT").is_ok();
    let mut last_floor = -1;
    let (mut act, mut floor) = (0u8, 0i32);
    let mut step = env.reset();
    loop {
        match step {
            Step::Terminal(t) => {
                return json!({"seed": seed, "won": t.won, "outcome": t.outcome, "act": act, "floor": floor,
                              "floors": floors, "choices": choices, "combat": combat});
            }
            Step::Decision(d) => {
                act = d.act;
                floor = d.floor;
                if let Some(o) = &d.ooc {
                    let f = o.run_obs["total_floor"].as_i64().unwrap_or(-1) as i32;
                    if f != last_floor {
                        last_floor = f;
                        floors.push(json!({
                            "floor": f, "hp": o.run_obs["hp"], "max_hp": o.run_obs["max_hp"],
                            "gold": o.run_obs["gold"], "deck": o.run_obs["deck"], "relics": o.run_obs["relics"],
                            "potions": o.run_obs["potions"],
                        }));
                    }
                }
                let row: PolicyRow = encode_for(net, &d, env.rm(), &mut cache)
                    .expect("tokenize")
                    .into();
                let c = net.act_greedy(&row);
                if let (true, Some(cv)) = (trace_combat, &d.combat) {
                    combat.push(json!({"floor": d.floor, "turn": cv.turn, "fight": cv.fight,
                                       "snap": cv.snap, "action": d.obs_actions[d.members[c][0]]}));
                }
                if let Some(ooc) = &d.ooc {
                    choices.push(json!({"floor": d.floor, "surface": ooc.surface,
                                        "action": d.actions[d.members[c][0]]}));
                }
                step = env.step(c);
            }
        }
    }
}

fn main() {
    let a: Vec<String> = std::env::args().collect();
    let net = Arc::new(E2eNet::from_bytes(&std::fs::read(&a[1]).expect("weights")).expect("net"));
    let start: i64 = a[2].parse().unwrap();
    let n: i64 = a[3].parse().unwrap();
    let threads: usize = a.get(4).map_or(8, |s| s.parse().unwrap());
    let character = parse_character_for(
        &std::env::var("STS2_E2E_CHARACTER").unwrap_or_else(|_| "Ironclad".into()),
        net.build().expect("weights build"),
    )
    .expect("STS2_E2E_CHARACTER");
    let next = Arc::new(AtomicI64::new(start));
    let out = Arc::new(Mutex::new(()));
    let hs: Vec<_> = (0..threads)
        .map(|_| {
            let (net, next, out) = (Arc::clone(&net), Arc::clone(&next), Arc::clone(&out));
            std::thread::spawn(move || loop {
                let s = next.fetch_add(1, Ordering::Relaxed);
                if s >= start + n {
                    break;
                }
                let r = play(&net, s, character);
                let _g = out.lock().unwrap();
                println!("{r}");
            })
        })
        .collect();
    for h in hs {
        h.join().unwrap();
    }
}
