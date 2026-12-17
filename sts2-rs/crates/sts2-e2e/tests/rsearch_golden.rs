//! G-rsearch (GH #2150): the Rust confirmed-flip combat search reproduces the
//! Python reference (`ppo.e2e.rsearch.CombatSearchPolicy._search` with
//! `ppo.e2e.fgz`'s helpers) on `tests/data/rsearch_golden.json`.
//!
//! The file is recorded by `sts2-pycli/scripts/e2e_rsearch_golden.py` from
//! the reference itself, driven on a fake fight whose rollouts return
//! scripted outcomes: no engine and no net, so it pins exactly what the
//! search adds on top of the rollout core. Per search: the candidate set and
//! the world seeds of both rollout batches (asserted when the search asks for
//! them), the net's pick, the challenger, the class taken, and the
//! challenger's mean advantage and standard error.

use serde_json::Value;
use sts2_e2e::rollout::Outcome;
use sts2_e2e::rsearch::{
    h, rollout_t_pi, search, terminal_utility, world_seed, Roller, Root, SearchConfig, ShadowPrices,
};

const GOLDEN: &str = include_str!("data/rsearch_golden.json");

fn golden() -> Value {
    serde_json::from_str(GOLDEN).expect("rsearch_golden.json parses")
}

fn f64s(v: &Value) -> Vec<f64> {
    v.as_array()
        .expect("an array")
        .iter()
        .map(|x| x.as_f64().expect("a number"))
        .collect()
}

fn usizes(v: &Value) -> Vec<usize> {
    v.as_array()
        .expect("an array")
        .iter()
        .map(|x| usize::try_from(x.as_u64().expect("an index")).expect("fits"))
        .collect()
}

fn strings(v: &Value) -> Vec<String> {
    v.as_array()
        .expect("an array")
        .iter()
        .map(|x| x.as_str().expect("a string").to_owned())
        .collect()
}

fn prices(v: &Value) -> ShadowPrices {
    ShadowPrices {
        v0: v["v0"].as_f64().expect("v0"),
        alpha_hp: v["alpha_hp"].as_f64().expect("alpha_hp"),
        alpha_pots: f64s(&v["alpha_pots"]),
        pots0: strings(&v["pots0"]),
        hp0: v["hp0"].as_i64().expect("hp0"),
        max_hp: v["max_hp"].as_i64().expect("max_hp"),
        is_final_boss: v["is_final_boss"].as_bool().expect("is_final_boss"),
    }
}

fn outcome(v: &Value) -> Outcome {
    Outcome {
        won: v[0].as_bool().expect("won"),
        hp: v[1].as_i64().expect("hp"),
        max_hp: 0,
        potions: strings(&v[2]),
    }
}

fn close(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-12 * (1.0 + a.abs().max(b.abs()))
}

#[test]
fn world_seeds_are_the_references() {
    let g = golden();
    let cases = g["h"].as_array().expect("h");
    assert!(cases.len() >= 5);
    for c in cases {
        let a = &c["args"];
        let (tag, seed, row) = (
            a[0].as_str().expect("tag"),
            a[1].as_i64().expect("seed"),
            a[2].as_i64().expect("row"),
        );
        let j = usize::try_from(a[3].as_u64().expect("j")).expect("fits");
        assert_eq!(h(tag, seed, row, j), c["h"].as_u64().expect("h"), "{a}");
        assert_eq!(
            world_seed(tag, seed, row, j),
            c["world"].as_u64().expect("world"),
            "{a}"
        );
    }
}

#[test]
fn the_improved_policy_is_the_references() {
    let g = golden();
    let cases = g["t_pi"].as_array().expect("t_pi");
    assert!(cases.len() >= 40);
    for (i, c) in cases.iter().enumerate() {
        let (pi, qs) = rollout_t_pi(
            &f64s(&c["raw_logp"]),
            &usizes(&c["cands"]),
            &f64s(&c["q"]),
            c["cap"].as_f64().expect("cap"),
            c["q_floor"].as_f64().expect("q_floor"),
        );
        for (name, got, want) in [("pi", pi, f64s(&c["pi"])), ("q", qs, f64s(&c["q_scaled"]))] {
            assert_eq!(got.len(), want.len(), "t_pi {i}: {name} length");
            for (a, b) in got.iter().zip(&want) {
                assert!(close(*a, *b), "t_pi {i}: {name} {a} != {b}");
            }
        }
    }
}

#[test]
fn the_terminal_utility_is_the_references() {
    let g = golden();
    let cases = g["utility"].as_array().expect("utility");
    assert!(cases.len() >= 60);
    let mut priced = 0;
    for (i, c) in cases.iter().enumerate() {
        let o = Outcome {
            won: c["won"].as_bool().expect("won"),
            hp: c["hp"].as_i64().expect("hp"),
            max_hp: 0,
            potions: strings(&c["pots"]),
        };
        let want = c["u"].as_f64().expect("u");
        let got = terminal_utility(&prices(&c["sp"]), &o);
        assert!(close(got, want), "utility {i}: {got} != {want}");
        priced += usize::from(want > 0.0 && want < 1.0);
    }
    assert!(priced >= 20, "only {priced} cases price HP and potions");
}

/// The fixture's scripted rollouts: call `k` must ask for the reference's
/// candidates and worlds, and gets its outcomes.
struct Scripted<'a> {
    case: usize,
    calls: &'a [Value],
    next: usize,
}

impl Roller for Scripted<'_> {
    fn rollouts(&mut self, cands: &[usize], seeds: &[u64]) -> Result<Vec<Vec<Outcome>>, String> {
        let call = self
            .calls
            .get(self.next)
            .unwrap_or_else(|| panic!("search {}: an unexpected rollout batch", self.case));
        self.next += 1;
        assert_eq!(
            cands,
            usizes(&call["cands"]),
            "search {}: candidates",
            self.case
        );
        let want: Vec<u64> = call["seeds"]
            .as_array()
            .expect("seeds")
            .iter()
            .map(|s| s.as_u64().expect("a seed"))
            .collect();
        assert_eq!(seeds, want, "search {}: world seeds", self.case);
        let table = call["table"].as_array().expect("table");
        Ok(cands
            .iter()
            .map(|&c| table.iter().map(|world| outcome(&world[c])).collect())
            .collect())
    }
}

#[test]
fn searches_pick_what_the_reference_picks() {
    let g = golden();
    let cases = g["search"].as_array().expect("search");
    assert!(cases.len() >= 100);
    let (mut flips, mut confirmations) = (0, 0);
    for c in cases {
        let case = usize::try_from(c["case"].as_u64().expect("case")).expect("fits");
        let o = &c["opts"];
        let opts = [
            "top_m",
            "top_m_hard",
            "worlds",
            "confirm",
            "z",
            "potion",
            "pure_q",
            "cap",
            "hp_floor",
        ]
        .iter()
        .map(|k| format!("{k}={}", o[*k].as_str().expect("an option")))
        .collect::<Vec<_>>()
        .join(",");
        let cfg = SearchConfig::from_opts(&opts).expect("options parse");
        let probs = f64s(&c["p"]);
        let potion: Vec<bool> = c["potion"]
            .as_array()
            .expect("potion")
            .iter()
            .map(|b| b.as_bool().expect("a flag"))
            .collect();
        let calls = c["calls"].as_array().expect("calls");
        let mut roller = Scripted {
            case,
            calls,
            next: 0,
        };
        let root = Root {
            probs: &probs,
            potion: &potion,
            hard: sts2_e2e::rsearch::is_hard(c["room"].as_str().expect("room")),
            seed: c["seed"].as_i64().expect("seed"),
            row: c["row"].as_i64().expect("row"),
        };
        let f = search(&cfg, &prices(&c["sp"]), root, &mut roller)
            .unwrap_or_else(|e| panic!("search {case}: {e}"));
        assert_eq!(roller.next, calls.len(), "search {case}: rollout batches");
        let e = &c["expect"];
        let idx = |k: &str| usize::try_from(e[k].as_u64().expect("a class")).expect("fits");
        assert_eq!(
            (f.prior, f.c_star, f.took),
            (idx("prior"), idx("c_star"), idx("took")),
            "search {case}: prior, challenger, taken"
        );
        for (name, got) in [("p_top", f.p_top), ("diff", f.diff), ("se", f.se)] {
            let want = e[name].as_f64().expect("a number");
            assert!(close(got, want), "search {case}: {name} {got} != {want}");
        }
        flips += usize::from(f.took != f.prior);
        confirmations += usize::from(calls.len() == 2);
    }
    // The file must exercise both ways a confirmation ends.
    assert!(flips >= 20, "only {flips} flips");
    assert!(
        confirmations - flips >= 10,
        "only {} rejections",
        confirmations - flips
    );
}
