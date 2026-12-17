//! The `e2e` brain over `Workbench::call`: the net is host-loaded on demand
//! (424 until then), `start-faithful {e2e: true}` forces the student's run,
//! every run-mode step is the student's, `POST /api/e2e/selfplay` matches a
//! native `E2eEnv` run, and a save restores into a session that keeps going.
#![cfg(feature = "e2e")]

use serde_json::{json, Value};
use sts2_core::GameVersion;
use sts2_e2e::env::{E2eEnv, Step};
use sts2_e2e::net::E2eNet;
use sts2_e2e::tokens::{encode_for, TokCache};
use sts2_workbench::api::{Config, Workbench};

fn new_wb() -> Workbench {
    Workbench::new(Config {
        assets_base: "https://assets.test".to_string(),
        ..Config::default()
    })
}

fn weights() -> Option<Vec<u8>> {
    let p = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../sts2-pycli/data/e2e")
        .join(Workbench::e2e_file());
    std::fs::read(p).ok()
}

fn call(wb: &mut Workbench, method: &str, route: &str, body: Value) -> Value {
    match wb.call(method, route, &body) {
        Ok(v) => v,
        Err(e) => panic!("{method} {route} -> {} {}", e.status, e.detail),
    }
}

#[test]
fn without_weights_the_brain_answers_424_and_capabilities_say_e2e() {
    let mut wb = new_wb();
    let caps = call(&mut wb, "GET", "/api/capabilities", Value::Null);
    assert_eq!(caps["features"]["e2e"], json!(true));
    assert!(!wb.has_e2e());
    let err = wb
        .call("POST", "/api/e2e/selfplay", &json!({"seed": 1}))
        .expect_err("no net");
    assert_eq!(err.status, 424);
    assert!(wb.load_e2e(b"garbage").is_err());

    // The run starts without the net (it is the student's run: the asked
    // character, forced v0.111.0, A10); the first step asks for the weights.
    let start = call(
        &mut wb,
        "POST",
        "/api/live/start-faithful",
        json!({"e2e": true, "character": "Silent", "seed": "run_3", "game_version": "v0.107.1"}),
    );
    assert!(start["error"].is_null());
    let rm = wb
        .session()
        .and_then(|s| s.game())
        .and_then(|g| g.native_run())
        .unwrap();
    assert_eq!(rm.game_version, GameVersion::V0_111_0);
    assert_eq!(rm.ascension_level, 10);
    assert_eq!(
        format!("{:?}", rm.character_id),
        "Silent",
        "the asked character plays"
    );
    let err = wb
        .call("POST", "/api/live/run-mode-step", &json!({}))
        .expect_err("no net yet");
    assert_eq!(err.status, 424);
    wb.set_e2e_error("fetch failed: 404");
    let err = wb
        .call("POST", "/api/live/run-mode-step", &json!({}))
        .expect_err("still no net");
    assert!(err.detail.contains("fetch failed"), "{}", err.detail);

    // The Fool plays on its own net and build (GH #1535): a v0.115.0 run,
    // and its 424 names the Fool's file, so the worker fetches that one.
    let s = call(
        &mut wb,
        "POST",
        "/api/live/start-faithful",
        json!({"e2e": true, "character": "Fool", "seed": "run_3"}),
    );
    assert_eq!(s["state"]["game_version"], json!("v0.115.0"));
    let err = wb
        .call("POST", "/api/live/run-mode-step", &json!({}))
        .expect_err("no Fool net yet");
    assert_eq!(err.status, 424);
    assert!(
        err.detail.contains(sts2_workbench::e2e::E2E_FOOL_FILE),
        "{}",
        err.detail
    );

    // A character no student plays is refused, not swapped.
    let err = wb
        .call(
            "POST",
            "/api/live/start-faithful",
            &json!({"e2e": true, "character": "Watcher", "seed": "run_3"}),
        )
        .expect_err("no student plays the Watcher");
    assert_eq!(err.status, 400, "{}", err.detail);
}

#[test]
fn run_mode_validates_the_brain_name() {
    let mut wb = new_wb();
    call(
        &mut wb,
        "POST",
        "/api/live/start-faithful",
        json!({"seed": "run_1"}),
    );
    let cfg = call(
        &mut wb,
        "POST",
        "/api/live/run-mode",
        json!({"off_combat_brain": "e2e"}),
    );
    assert_eq!(cfg["off_combat_brain"], json!("e2e"));
    let err = wb
        .call(
            "POST",
            "/api/live/run-mode",
            &json!({"off_combat_brain": "nope"}),
        )
        .expect_err("bad brain");
    assert_eq!(err.status, 400);
    assert!(err.detail.contains("e2e"), "{}", err.detail);
}

#[test]
fn selfplay_matches_the_native_env() {
    let Some(bytes) = weights() else {
        eprintln!("skipped: no shipped e2e weights");
        return;
    };
    let mut wb = new_wb();
    let loaded = wb.load_e2e(&bytes).expect("load");
    assert_eq!(loaded["header"]["game_version"], json!("v0.111.0"));
    let out = call(
        &mut wb,
        "POST",
        "/api/e2e/selfplay",
        json!({"seed": 170_000_002}),
    );

    let net = E2eNet::from_bytes(&bytes).unwrap();
    let mut env = E2eEnv::new(170_000_002);
    let mut cache = TokCache::new();
    let mut chosen = Vec::new();
    let mut s = env.reset();
    let won = loop {
        match s {
            Step::Terminal(t) => break t.won,
            Step::Decision(d) => {
                let c = net.act_greedy(&encode_for(&net, &d, env.rm(), &mut cache).unwrap().into());
                chosen.push(c);
                s = env.step(c);
            }
        }
    };
    assert_eq!(out["chosen"], json!(chosen));
    assert_eq!(out["won"], json!(won));
    assert_eq!(out["decisions"], json!(chosen.len()));
    assert!(out["ms_per_decision"].as_f64().unwrap() > 0.0);

    let capped = call(
        &mut wb,
        "POST",
        "/api/e2e/selfplay",
        json!({"seed": 170_000_002, "max_decisions": 10}),
    );
    assert_eq!(capped["decisions"], json!(10));
    assert_eq!(capped["outcome"], json!("stopped"));
}

#[test]
fn an_e2e_run_saves_and_restores() {
    let Some(bytes) = weights() else {
        return;
    };
    let mut wb = new_wb();
    wb.load_e2e(&bytes).unwrap();
    call(
        &mut wb,
        "POST",
        "/api/live/start-faithful",
        json!({"e2e": true, "seed": "170000000", "ascension": 10}),
    );
    let mut fights = 0;
    for _ in 0..60 {
        let out = call(&mut wb, "POST", "/api/live/run-mode-step", json!({}));
        assert!(out["error"].is_null(), "{}", out["error"]);
        assert_eq!(out["debug"]["brain"], json!("e2e"));
        if out["debug"]["is_combat"] == json!(true) {
            fights += 1;
        }
    }
    assert!(fights > 0);
    let payload = wb.build_save("e2e", "2026-11-06T00:00:00Z").expect("save");
    assert_eq!(payload["e2e_setup"], json!(true));
    let before = call(&mut wb, "GET", "/api/live/state", Value::Null);
    let next = call(&mut wb, "POST", "/api/live/run-mode-step", json!({}));

    let mut fresh = new_wb();
    fresh.load_e2e(&bytes).unwrap();
    let restored = fresh
        .restore_save(&payload, sts2_workbench::runlog::DEFAULT_NOW_ISO)
        .expect("restore");
    assert_eq!(restored["decision"], before["decision"]);
    let again = call(&mut fresh, "POST", "/api/live/run-mode-step", json!({}));
    assert_eq!(again["debug"]["action"], next["debug"]["action"]);
    assert_eq!(again["search"]["scores"], next["search"]["scores"]);
}

fn dread_weights() -> Option<Vec<u8>> {
    let p = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../sts2-pycli/data/e2e")
        .join(Workbench::e2e_dread_file());
    std::fs::read(p).ok()
}

/// Ironclad's Dread run has a student of its own: `e2e` + `game_mode:
/// "dread"` starts a v0.114.0 Dread run at ascension 10 whose 424 names the
/// Dread file. No student plays another character's Dread run or a Blitz run.
#[test]
fn a_dread_e2e_run_is_ironclads_own_student() {
    let mut wb = new_wb();
    let s = call(
        &mut wb,
        "POST",
        "/api/live/start-faithful",
        json!({"e2e": true, "character": "Ironclad", "seed": "run_3", "game_mode": "dread",
               "ascension": 3}),
    );
    assert_eq!(s["state"]["game_version"], json!("v0.114.0"));
    assert_eq!(s["state"]["game_mode"], json!("dread"));
    let rm = wb
        .session()
        .and_then(|s| s.game())
        .and_then(|g| g.native_run())
        .unwrap();
    assert_eq!(rm.game_version, GameVersion::V0_114_0);
    assert_eq!(rm.run_state.game_mode, sts2_core::GameMode::Dread);
    assert_eq!(rm.ascension_level, 10, "Dread is always ascension 10");
    let err = wb
        .call("POST", "/api/live/run-mode-step", &json!({}))
        .expect_err("no Dread net yet");
    assert_eq!(err.status, 424);
    assert!(
        err.detail.contains(sts2_workbench::e2e::E2E_DREAD_FILE),
        "{}",
        err.detail
    );
    wb.set_e2e_dread_error("fetch failed: 404");
    let err = wb
        .call("POST", "/api/live/run-mode-step", &json!({}))
        .expect_err("still no net");
    assert!(err.detail.contains("fetch failed"), "{}", err.detail);

    for (who, mode) in [("Silent", "dread"), ("Ironclad", "blitz")] {
        let err = wb
            .call(
                "POST",
                "/api/live/start-faithful",
                &json!({"e2e": true, "character": who, "seed": "run_3", "game_mode": mode}),
            )
            .expect_err("no student plays this run");
        assert_eq!(err.status, 400, "{who} {mode}: {}", err.detail);
    }
}

/// The Dread net loads into its own slot (its header says `game_mode:
/// "dread"`, which picks its slot), drives a Dread run, and the
/// run saves and restores as a Dread run that keeps going the same way.
#[test]
fn the_dread_student_plays_saves_and_restores() {
    let Some(bytes) = dread_weights() else {
        eprintln!("skipped: no shipped Dread e2e weights");
        return;
    };
    let mut wb = new_wb();
    let loaded = wb.load_e2e(&bytes).expect("load");
    assert_eq!(loaded["header"]["game_version"], json!("v0.114.0"));
    assert!(wb.has_e2e_dread() && !wb.has_e2e_fool() && !wb.has_e2e());
    call(
        &mut wb,
        "POST",
        "/api/live/start-faithful",
        json!({"e2e": true, "seed": "170000000", "game_mode": "dread"}),
    );
    let mut fights = 0;
    for _ in 0..80 {
        let out = call(&mut wb, "POST", "/api/live/run-mode-step", json!({}));
        assert!(out["error"].is_null(), "{}", out["error"]);
        assert_eq!(out["debug"]["brain"], json!("e2e"));
        if out["debug"]["is_combat"] == json!(true) {
            fights += 1;
        }
    }
    assert!(fights > 0);
    let payload = wb
        .build_save("dread", "2026-12-05T00:00:00Z")
        .expect("save");
    assert_eq!(payload["e2e_setup"], json!(true));
    assert_eq!(payload["game_mode"], json!("dread"));
    let before = call(&mut wb, "GET", "/api/live/state", Value::Null);
    let next = call(&mut wb, "POST", "/api/live/run-mode-step", json!({}));

    let mut fresh = new_wb();
    fresh.load_e2e(&bytes).unwrap();
    let restored = fresh
        .restore_save(&payload, sts2_workbench::runlog::DEFAULT_NOW_ISO)
        .expect("restore");
    assert_eq!(restored["decision"], before["decision"]);
    assert_eq!(restored["state"]["game_mode"], json!("dread"));
    let again = call(&mut fresh, "POST", "/api/live/run-mode-step", json!({}));
    assert_eq!(again["debug"]["action"], next["debug"]["action"]);
    assert_eq!(again["search"]["scores"], next["search"]["scores"]);
}

/// The shipped Fool net (GH #2197) is stamped v0.115.0, loads into the
/// Fool's slot, and drives a Fool run on v0.115.0 through its fights.
#[test]
fn the_fool_student_plays_a_v0115_run() {
    let p = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../sts2-pycli/data/e2e")
        .join(Workbench::e2e_fool_file());
    let Ok(bytes) = std::fs::read(&p) else {
        eprintln!("skipped: no shipped Fool e2e weights at {}", p.display());
        return;
    };
    let mut wb = new_wb();
    let loaded = wb.load_e2e(&bytes).expect("load");
    assert_eq!(loaded["header"]["game_version"], json!("v0.115.0"));
    assert_eq!(loaded["file"], json!(Workbench::e2e_fool_file()));
    assert!(wb.has_e2e_fool() && !wb.has_e2e_dread() && !wb.has_e2e());
    let s = call(
        &mut wb,
        "POST",
        "/api/live/start-faithful",
        json!({"e2e": true, "character": "Fool", "seed": "170000000"}),
    );
    assert_eq!(s["state"]["game_version"], json!("v0.115.0"));
    let mut fights = 0;
    for _ in 0..80 {
        let out = call(&mut wb, "POST", "/api/live/run-mode-step", json!({}));
        assert!(out["error"].is_null(), "{}", out["error"]);
        assert_eq!(out["debug"]["brain"], json!("e2e"));
        if out["debug"]["is_combat"] == json!(true) {
            fights += 1;
        }
    }
    assert!(fights > 0);
}
