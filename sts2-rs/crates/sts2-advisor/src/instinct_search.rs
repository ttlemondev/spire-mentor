//! Instinct's play-time combat search (GH #2150): `sts2_e2e::rsearch` on
//! the advisor's fight.
//!
//! Off unless the advisor was built with [`SearchOptions`]. At a fight
//! decision where the student hesitates, its likeliest classes each play
//! greedy full-fight rollouts on resampled worlds of the advisor's own fight
//! (the mirror's carried state: the draw order and the enemies' rolls are
//! redrawn, never read from the game), and a class that beats the net's pick
//! is taken only after it is confirmed on more worlds. The rollouts run on
//! this machine's cores, one branch per task, each row a forward of the
//! student. A search that fails or runs past its budget leaves the net's
//! pick standing.
//!
//! The fight's outcomes are scored in run value by shadow prices
//! ([`ShadowPrices`]): the critic's read of the last out-of-combat position
//! the student saw before the fight, when the weights carry the value half
//! ([`E2eNet::has_value`]); fixed prices otherwise.

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use sts2_core::run_manager::RunManager;
use sts2_e2e::env::Driver;
use sts2_e2e::net::E2eNet;
use sts2_e2e::rollout::{Fight, FightBase, Outcome};
use sts2_e2e::rsearch::{self, Found, Roller, Root, SearchConfig, ShadowPrices};
use sts2_e2e::tokens::{TokCache, TokRow};

use crate::i18n::{is_zh, tr_dyn, trf};
use crate::instinct::Pick;
use crate::py;

/// The seconds a decision's search may take by default.
pub const BUDGET_S: f64 = 3.0;

/// How the advisor searches.
#[derive(Clone, Debug, PartialEq)]
pub struct SearchOptions {
    /// The search's knobs.
    pub cfg: SearchConfig,
    /// Wall clock one decision's search may take; past it the net's pick
    /// stands.
    pub budget: Duration,
    /// Rollout threads; 0 is one per core.
    pub threads: usize,
}

impl Default for SearchOptions {
    fn default() -> Self {
        Self {
            cfg: SearchConfig::default(),
            budget: Duration::from_secs_f64(BUDGET_S),
            threads: 0,
        }
    }
}

impl SearchOptions {
    /// The options from the advisor's flags: `opts` as
    /// [`SearchConfig::from_opts`] reads it, `budget_s` seconds.
    ///
    /// # Errors
    ///
    /// Options that do not parse, a budget that is not a positive number
    /// (`inf`: no cap, which a replay that compares replies wants).
    pub fn from_flags(opts: &str, budget_s: f64, threads: usize) -> Result<Self, String> {
        if budget_s.is_nan() || budget_s <= 0.0 {
            return Err(format!("search budget {budget_s} s is not positive"));
        }
        Ok(Self {
            cfg: SearchConfig::from_opts(opts)?,
            budget: Duration::try_from_secs_f64(budget_s).unwrap_or(Duration::MAX),
            threads,
        })
    }

    fn n_threads(&self) -> usize {
        if self.threads > 0 {
            self.threads
        } else {
            std::thread::available_parallelism().map_or(1, std::num::NonZero::get)
        }
    }
}

/// What a run's searches carry from one request to the next.
#[derive(Debug, Default)]
pub struct SearchState {
    /// The run at the last out-of-combat decision the student read: the
    /// position the next fight's prices are read at.
    pub pre_fight: Option<RunManager>,
    /// This request's first out-of-combat decision, until the request ends.
    pub request_ooc: Option<RunManager>,
    /// Whether this request has asked the student anything yet.
    pub request_seen: bool,
    /// The current fight's `(act, floor)` and prices, and whether the critic
    /// set them.
    prices: Option<((u8, i32), ShadowPrices, bool)>,
}

impl SearchState {
    /// The state after a request that read the out-of-combat position `rm`.
    #[must_use]
    pub fn after(rm: RunManager) -> Self {
        Self {
            pre_fight: Some(rm),
            ..Self::default()
        }
    }

    /// A new request: nothing asked yet.
    pub fn begin_request(&mut self) {
        self.request_ooc = None;
        self.request_seen = false;
    }

    /// The request is answered: its out-of-combat position, if it had one,
    /// is the one the next fight follows.
    pub fn end_request(&mut self) {
        if let Some(rm) = self.request_ooc.take() {
            self.pre_fight = Some(rm);
        }
    }

    /// The student read `rm` (`forced`: a position with one move, which is
    /// no decision). The first position of a request is the screen's own;
    /// later ones are look-aheads.
    pub fn on_evaluate(&mut self, rm: &RunManager, forced: bool) {
        if !self.request_seen && !forced && rm.combat.is_none() {
            self.request_ooc = Some(rm.clone());
        }
        self.request_seen = true;
    }
}

/// A search's result, for the advice.
#[derive(Clone, Debug)]
pub struct Searched {
    pub found: Found,
    /// Whether the critic priced the fight (else the fixed prices).
    pub critic: bool,
    pub ms: f64,
}

impl Searched {
    /// The advice's `search` block (logs and the workbench read it).
    #[must_use]
    pub fn to_json(&self) -> Value {
        let f = &self.found;
        json!({
            "prior": f.prior,
            "challenger": f.c_star,
            "took": f.took,
            "flipped": f.took != f.prior,
            "candidates": f.cands,
            "q": f.q.iter().map(|q| py::round(*q, 5)).collect::<Vec<_>>(),
            "diff": py::round(f.diff, 5),
            "se": py::round(f.se, 5),
            "rollouts": f.rollouts,
            "prices": if self.critic { "critic" } else { "fixed" },
            "ms": py::round(self.ms, 1),
        })
    }

    /// The advice note of a searched decision.
    #[must_use]
    pub fn note(&self, pick: &Pick) -> String {
        let dtype = py::get(&pick.decision, "decision_type");
        let dtype = if py::truthy(dtype) {
            py::str_of(dtype)
        } else {
            String::new()
        };
        let dtype = dtype.to_lowercase().replace('_', " ");
        let dtype = if is_zh() { tr_dyn(&dtype) } else { dtype };
        let f = &self.found;
        let pct = |c: usize| format!("{:.0}", pick.probs.get(c).copied().unwrap_or(0.0) * 100.0);
        let ms = format!("{:.0}", self.ms);
        if f.took == f.prior {
            trf(
                "Instinct (e2e net + search) · {dtype} · {p}% · the net's pick held over {n} rollouts · {ms} ms",
                &[
                    ("dtype", &dtype),
                    ("p", &pct(f.prior)),
                    ("n", &f.rollouts),
                    ("ms", &ms),
                ],
            )
        } else {
            trf(
                "Instinct (e2e net + search) · {dtype} · {p}% · the search took this over the net's {q}% pick ({n} rollouts) · {ms} ms",
                &[
                    ("dtype", &dtype),
                    ("p", &pct(f.took)),
                    ("q", &pct(f.prior)),
                    ("n", &f.rollouts),
                    ("ms", &ms),
                ],
            )
        }
    }
}

fn late(deadline: Option<Instant>) -> bool {
    deadline.is_some_and(|d| Instant::now() >= d)
}

/// One rollout branch per task on `threads` threads, each row one forward
/// of the student.
struct Threaded<'a> {
    fight: &'a Fight,
    net: &'a E2eNet,
    steps: usize,
    threads: usize,
    /// `None`: no cap.
    deadline: Option<Instant>,
}

impl Roller for Threaded<'_> {
    fn rollouts(&mut self, cands: &[usize], seeds: &[u64]) -> Result<Vec<Vec<Outcome>>, String> {
        let (fight, net, steps, deadline) = (self.fight, self.net, self.steps, self.deadline);
        let tasks: Vec<(usize, usize)> = (0..seeds.len())
            .flat_map(|j| (0..cands.len()).map(move |ci| (ci, j)))
            .collect();
        let next = AtomicUsize::new(0);
        let stop = AtomicBool::new(false);
        let work = || -> Result<Vec<(usize, usize, Outcome)>, String> {
            // The tokenizer's tables are per thread.
            let _tables = sts2_e2e::build::Scope::enter(net.build()?);
            let mut done = Vec::new();
            loop {
                let k = next.fetch_add(1, Ordering::Relaxed);
                let Some(&(ci, j)) = tasks.get(k) else {
                    return Ok(done);
                };
                let mut policy = |rows: &[TokRow]| -> Result<Vec<Vec<f32>>, String> {
                    rows.iter()
                        .map(|r| net.try_logits(&r.clone().into()))
                        .collect()
                };
                let mut keep_going = || !stop.load(Ordering::Relaxed) && !late(deadline);
                let out = rsearch::play_rollouts(
                    fight,
                    &[cands[ci]],
                    &[seeds[j]],
                    steps,
                    &mut policy,
                    &mut keep_going,
                );
                match out {
                    Ok(mut o) => done.push((ci, j, std::mem::take(&mut o[0][0]))),
                    Err(e) => {
                        stop.store(true, Ordering::Relaxed);
                        return Err(e);
                    }
                }
            }
        };
        let n = self.threads.clamp(1, tasks.len().max(1));
        let results: Vec<Result<Vec<(usize, usize, Outcome)>, String>> = std::thread::scope(|s| {
            let handles: Vec<_> = (0..n).map(|_| s.spawn(work)).collect();
            handles
                .into_iter()
                .map(|h| {
                    h.join()
                        .unwrap_or_else(|_| Err("a rollout thread panicked".to_string()))
                })
                .collect()
        });
        let mut out = vec![vec![Outcome::default(); seeds.len()]; cands.len()];
        let mut failed: Option<String> = None;
        for r in results {
            match r {
                Ok(done) => {
                    for (ci, j, o) in done {
                        out[ci][j] = o;
                    }
                }
                // A thread stopped by another's failure reports the stop:
                // the failure itself is the answer.
                Err(e) if failed.as_deref().is_none_or(|f| f == rsearch::STOPPED) => {
                    failed = Some(e);
                }
                Err(_) => {}
            }
        }
        match failed {
            Some(e) if e == rsearch::STOPPED && late(deadline) => Err("out of time".to_string()),
            Some(e) => Err(e),
            None => Ok(out),
        }
    }
}

/// The fight's prices: read once, at the first decision of the fight the
/// advisor is asked about (its HP and potions there are the fight's start).
fn prices(
    st: &mut SearchState,
    net: &E2eNet,
    cache: &TokCache,
    rm: &RunManager,
    room: &str,
    log: &mut Vec<String>,
) -> (ShadowPrices, bool) {
    let key = (rm.run_state.act_index, rm.run_state.total_floor);
    if let Some((k, sp, critic)) = &st.prices {
        if *k == key {
            return (sp.clone(), *critic);
        }
    }
    let hp0 = sts2_e2e::env::hp_now(rm);
    let max_hp = i64::from(
        rm.combat
            .as_ref()
            .map_or(rm.run_state.max_hp, |c| c.player.max_hp),
    );
    let pots0 = sts2_wire::emit::run_manager::potions(rm);
    // The position before this fight: on its floor (an event's fight) or the
    // one before it (the map).
    let pre = st.pre_fight.as_ref().filter(|pre| {
        let f = pre.run_state.total_floor;
        net.has_value() && (f == key.1 || f + 1 == key.1)
    });
    let mut asked = false;
    let read = {
        let mut value = |rows: &[TokRow]| -> Result<Vec<f64>, String> {
            asked = true;
            rows.iter()
                .map(|r| net.values(&r.clone().into()).map(|v| f64::from(v.v_run)))
                .collect()
        };
        rsearch::compute_shadow_prices(
            &mut value,
            pre,
            cache,
            i64::from(rm.seed),
            key.0,
            room,
            key.1,
            hp0,
            max_hp,
            &pots0,
        )
    };
    let (sp, critic) = match read {
        Ok(sp) => (sp, asked),
        Err(e) => {
            log.push(format!("instinct: search prices not read ({e})"));
            (
                ShadowPrices::fallback(
                    &pots0,
                    hp0,
                    max_hp,
                    rsearch::is_final_boss(key.0, room, key.1),
                ),
                false,
            )
        }
    };
    log.push(format!(
        "instinct: search prices for floor {} ({}): v0 {:.3}, {:.4}/HP, potions {:?}",
        key.1,
        if critic { "critic" } else { "fixed" },
        sp.v0,
        sp.alpha_hp,
        sp.alpha_pots
            .iter()
            .map(|a| py::round(*a, 4))
            .collect::<Vec<_>>(),
    ));
    st.prices = Some((key, sp.clone(), critic));
    (sp, critic)
}

/// Runs `search`, turning a panic into the error a failed search gives: the
/// advice must not die with its search (the rollout threads' panics are
/// caught where they are joined; this is for the caller's thread).
///
/// # Errors
///
/// What `search` returns, or its panic's message.
pub fn guarded<T>(search: impl FnOnce() -> Result<T, String>) -> Result<T, String> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(search)).unwrap_or_else(|p| {
        let why = p
            .downcast_ref::<&str>()
            .map(|s| (*s).to_string())
            .or_else(|| p.downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "no message".to_string());
        Err(format!("the search panicked: {why}"))
    })
}

/// The rollout root of the fight `rm` stands in (the grafted run, in the
/// fight): the advisor's own position, with `driver`'s intent history.
///
/// The advisor's run carries the fight's live HP (the graft reads the
/// board), so the rollouts' rows do too: the root's row is the one the
/// student answered.
///
/// # Errors
///
/// `rm` is not in a fight, or the fight does not advance.
pub fn fight_at(
    net: &E2eNet,
    driver: &Driver,
    cache: &TokCache,
    rm: &RunManager,
    room: &'static str,
) -> Result<Fight, String> {
    let cs = rm.combat.clone().ok_or("the run is not in a fight")?;
    let mut tok = cache.clone();
    tok.set_chars(net.fills("chars"));
    let base = FightBase::new(rm.clone(), room, true, tok, None);
    let ilog = driver.intent_log().cloned().unwrap_or_default();
    Fight::with_intent_log(base, cs, ilog)
}

/// Search the fight decision `pick` answers: `rm` is the grafted run in the
/// fight, `driver` this run's (its intent log is the fight's history).
/// `None` when the student does not hesitate here.
///
/// # Errors
///
/// The search could not run or ran out of time: the net's pick stands.
#[allow(clippy::too_many_arguments)]
pub fn search_decision(
    opts: &SearchOptions,
    st: &mut SearchState,
    net: &E2eNet,
    driver: &Driver,
    cache: &TokCache,
    rm: &RunManager,
    room: &'static str,
    pick: &Pick,
    log: &mut Vec<String>,
) -> Result<Option<Searched>, String> {
    let t0 = Instant::now();
    if rm.combat.is_none() {
        return Err("the run is not in a fight".into());
    }
    // Priced at the first decision of the fight, searched or not.
    let mut tok = cache.clone();
    tok.set_chars(net.fills("chars"));
    let (sp, critic) = prices(st, net, &tok, rm, room, log);
    // The budget is the search's: the fight's price read is not charged to
    // its first decision.
    let deadline = Instant::now().checked_add(opts.budget);
    let hard = rsearch::is_hard(room);
    let p_top = pick.probs.iter().copied().fold(0.0, f64::max);
    if pick.probs.len() < 2 || !opts.cfg.hesitates(p_top, hard) {
        return Ok(None);
    }
    let fight = fight_at(net, driver, cache, rm, room)?;
    let pending = fight
        .pending()
        .ok_or("the fight has no decision at this position")?;
    if py::get(&pending.d.to_value(), "classes") != py::get(&pick.decision, "classes") {
        return Err("the fight's decision is not the one the student answered".into());
    }
    let potion = rsearch::potion_classes(&fight);
    let root = Root {
        probs: &pick.probs,
        potion: &potion,
        hard,
        seed: i64::from(rm.seed),
        row: rsearch::position_row(&fight),
    };
    let mut roller = Threaded {
        fight: &fight,
        net,
        steps: opts.cfg.steps,
        threads: opts.n_threads(),
        deadline,
    };
    let found = rsearch::search(&opts.cfg, &sp, root, &mut roller)?;
    Ok(Some(Searched {
        found,
        critic,
        ms: t0.elapsed().as_secs_f64() * 1000.0,
    }))
}
