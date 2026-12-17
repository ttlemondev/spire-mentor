//! Play-time confirmed-flip combat search (`ppo.e2e.rsearch`, GH #2150).
//!
//! Greedy play of the student, except at a combat decision where it hesitates
//! (top class probability below [`SearchConfig::p_skip`]): the top
//! [`SearchConfig::top_m`] classes (plus the likeliest potion class) each
//! play [`SearchConfig::worlds`] greedy full-fight rollouts on resampled
//! worlds ([`crate::rollout`]), scored in run-value units by the fight's
//! [`ShadowPrices`]. A candidate that beats the net's pick is played again
//! with it on [`SearchConfig::confirm`] more worlds and taken only if its
//! mean advantage over all worlds exceeds [`SearchConfig::z`] standard
//! errors.
//!
//! [`search`] is the loop (`CombatSearchPolicy._search`); the rollouts come
//! through a [`Roller`], so a host decides how they run (serially through
//! [`FightRoller`], or on its own threads) and when to give up.
//! [`RunSearch`] is the search as one run's policy over an [`E2eEnv`]. The numbers
//! follow the Python reference operation for operation, numpy's summation
//! order included: `tests/rsearch_golden.rs` replays vectors recorded from
//! it.
//!
//! Nothing here reads a clock or starts a thread (the crate also builds for
//! the browser).

use sha2::{Digest, Sha256};
use sts2_core::run_manager::RunManager;

use crate::env::{Decision, E2eEnv, Step};
use crate::net::E2eNet;
use crate::rollout::{Fight, FightBase, Outcome};
use crate::tokens::{self, TokCache, TokRow};

type R<T> = Result<T, String>;

/// The search's knobs (`rsearch._DEFAULTS`, with the hesitation thresholds
/// of the best setting measured: 0.95 in hallway fights, 0.999 in elites and
/// bosses).
#[derive(Clone, Debug, PartialEq)]
pub struct SearchConfig {
    /// Search only when the net's top probability is below this.
    pub p_skip: f64,
    /// [`Self::p_skip`] in elite and boss fights.
    pub p_skip_hard: f64,
    /// Candidates: the net's top classes.
    pub top_m: usize,
    /// [`Self::top_m`] in elite and boss fights; 0 means `top_m`.
    pub top_m_hard: usize,
    /// Worlds every candidate plays first.
    pub worlds: usize,
    /// More worlds for the net's pick and its challenger.
    pub confirm: usize,
    /// Standard errors the challenger's mean advantage must exceed.
    pub z: f64,
    /// Greedy decisions a rollout may take.
    pub steps: usize,
    /// The scale of the rollout values against the log prior.
    pub cap: f64,
    /// The smallest value spread that gets the full `cap`, in HP.
    pub hp_floor: f64,
    /// Add the likeliest potion class to the candidates.
    pub potion: bool,
    /// Propose the best rollout mean instead of the prior-weighted pick.
    pub pure_q: bool,
}

impl Default for SearchConfig {
    fn default() -> Self {
        Self {
            p_skip: 0.95,
            p_skip_hard: 0.999,
            top_m: 4,
            top_m_hard: 0,
            worlds: 4,
            confirm: 8,
            z: 1.0,
            steps: 200,
            cap: 14.0,
            hp_floor: 2.0,
            potion: true,
            pure_q: false,
        }
    }
}

impl SearchConfig {
    /// The defaults with `opts` (`k=v,...`, the form of `STS2_RS_SEARCH`)
    /// applied.
    ///
    /// # Errors
    ///
    /// An unknown key, or a value that does not parse.
    pub fn from_opts(opts: &str) -> R<Self> {
        let mut c = Self::default();
        for kv in opts.split(',').map(str::trim).filter(|s| !s.is_empty()) {
            let (k, v) = kv
                .split_once('=')
                .ok_or_else(|| format!("search option {kv:?}: expected k=v"))?;
            let bad = || format!("search option {k}={v:?} does not parse");
            let float = || v.parse::<f64>().map_err(|_| bad());
            let int = || v.parse::<usize>().map_err(|_| bad());
            let flag = || match v {
                "1" => Ok(true),
                "0" => Ok(false),
                _ => Err(bad()),
            };
            match k {
                "p_skip" => c.p_skip = float()?,
                "p_skip_hard" => c.p_skip_hard = float()?,
                "top_m" => c.top_m = int()?,
                "top_m_hard" => c.top_m_hard = int()?,
                "worlds" => c.worlds = int()?,
                "confirm" => c.confirm = int()?,
                "z" => c.z = float()?,
                "steps" => c.steps = int()?,
                "cap" => c.cap = float()?,
                "hp_floor" => c.hp_floor = float()?,
                "potion" => c.potion = flag()?,
                "pure_q" => c.pure_q = flag()?,
                _ => return Err(format!("unknown search option {k:?}")),
            }
        }
        Ok(c)
    }

    /// Whether the net hesitates at a decision whose top probability is
    /// `p_top` (`hard`: an elite or boss fight), so the decision is searched.
    #[must_use]
    pub fn hesitates(&self, p_top: f64, hard: bool) -> bool {
        p_top < if hard { self.p_skip_hard } else { self.p_skip }
    }

    fn top_m_for(&self, hard: bool) -> usize {
        if hard && self.top_m_hard > 0 {
            self.top_m_hard
        } else {
            self.top_m
        }
    }
}

/// Whether a room is searched with the `_hard` knobs (`rsearch`: elites and
/// bosses).
#[must_use]
pub fn is_hard(room: &str) -> bool {
    matches!(room, "elite" | "boss")
}

// ── numpy's sums ──────────────────────────────────────────────────────────

/// numpy's `pairwise_sum` of doubles (blocks of 8 below 128 elements).
fn pairwise(a: &[f64]) -> f64 {
    let n = a.len();
    if n < 8 {
        let mut res = 0.0;
        for &x in a {
            res += x;
        }
        return res;
    }
    if n <= 128 {
        let mut r = [0.0f64; 8];
        r.copy_from_slice(&a[..8]);
        let mut i = 8;
        while i < n - (n % 8) {
            for k in 0..8 {
                r[k] += a[i + k];
            }
            i += 8;
        }
        let mut res = ((r[0] + r[1]) + (r[2] + r[3])) + ((r[4] + r[5]) + (r[6] + r[7]));
        for &x in &a[i..] {
            res += x;
        }
        return res;
    }
    let mut n2 = n / 2;
    n2 -= n2 % 8;
    pairwise(&a[..n2]) + pairwise(&a[n2..])
}

/// `np.add.reduce` of a contiguous double array: the first element, plus
/// the pairwise sum of the rest.
fn np_sum(a: &[f64]) -> f64 {
    match a.split_first() {
        None => 0.0,
        Some((first, rest)) => first + pairwise(rest),
    }
}

#[allow(clippy::cast_precision_loss)]
fn np_mean(a: &[f64]) -> f64 {
    np_sum(a) / a.len() as f64
}

// ── world seeds ───────────────────────────────────────────────────────────

/// `fgz._h(tag, seed, row, j)`: the first 8 bytes (little endian) of the
/// SHA-256 of Python's `repr` of the tuple, modulo 2^62.
#[must_use]
pub fn h(tag: &str, seed: i64, row: i64, j: usize) -> u64 {
    let digest = Sha256::digest(format!("('{tag}', {seed}, {row}, {j})").as_bytes());
    let mut b = [0u8; 8];
    b.copy_from_slice(&digest[..8]);
    u64::from_le_bytes(b) % (1 << 62)
}

/// The seed of world `j` of a rollout batch (`_h(...) % 2^31`).
#[must_use]
pub fn world_seed(tag: &str, seed: i64, row: i64, j: usize) -> u64 {
    h(tag, seed, row, j) % (1 << 31)
}

// ── shadow prices and the utility ─────────────────────────────────────────

/// `fgz._is_potion_key`: a class key that drinks a potion.
#[must_use]
pub fn is_potion_key(key: &str) -> bool {
    key.contains("potion")
}

/// `env._potion_wire_name`: `HeartOfIron` → `HEART_OF_IRON`.
#[must_use]
pub fn potion_wire_name(name: &str) -> String {
    let mut out = String::with_capacity(name.len() + 4);
    for (i, c) in name.chars().enumerate() {
        if c.is_uppercase() && i > 0 {
            out.push('_');
        }
        out.extend(c.to_uppercase());
    }
    out
}

/// `fgz._potion_canon`: one id for a potion whether the run names it
/// (`HeartOfIron`) or the fight does (`HEART_OF_IRON`).
#[must_use]
pub fn potion_canon(name: &str) -> String {
    let cased = name.chars().any(|c| c.is_uppercase() || c.is_lowercase());
    let upper = cased && !name.chars().any(char::is_lowercase);
    if name.contains('_') || upper {
        name.to_uppercase()
    } else {
        potion_wire_name(name)
    }
}

/// `fgz.ShadowPrices`: the run value at the fight's start, linear in the HP
/// and the potions the fight costs. In win-probability units.
#[derive(Clone, Debug, PartialEq)]
pub struct ShadowPrices {
    /// The run value at the fight's start.
    pub v0: f64,
    /// Run value per HP lost (at least 0).
    pub alpha_hp: f64,
    /// Run value of each starting potion slot (at least 0).
    pub alpha_pots: Vec<f64>,
    /// The starting potions, canonical ([`potion_canon`]), in slot order.
    pub pots0: Vec<String>,
    /// HP at the fight's start.
    pub hp0: i64,
    /// Max HP at the fight's start.
    pub max_hp: i64,
    /// The run's last fight: only winning it counts.
    pub is_final_boss: bool,
}

/// `compute_shadow_prices`' rule for the run's last fight (the second act-3
/// boss of an A10 run).
#[must_use]
pub fn is_final_boss(act: u8, room: &str, floor: i32) -> bool {
    act == 3 && room == "boss" && floor >= 46
}

impl ShadowPrices {
    /// The prices without a value estimate (`compute_shadow_prices` with no
    /// decision before the fight): fixed ones, or the last fight's.
    #[must_use]
    pub fn fallback(pots0: &[String], hp0: i64, max_hp: i64, is_final_boss: bool) -> Self {
        let pots0: Vec<String> = pots0.iter().map(|p| potion_canon(p)).collect();
        Self {
            v0: if is_final_boss { 1.0 } else { 0.7 },
            alpha_hp: if is_final_boss { 0.0 } else { 0.004 },
            alpha_pots: vec![if is_final_boss { 0.0 } else { 0.04 }; pots0.len()],
            pots0,
            hp0,
            max_hp,
            is_final_boss,
        }
    }

    /// The prices from the run values `vr`: of the state before the fight,
    /// of that state `dh` HP lower, then of that state without each of its
    /// first `n_held` potions in turn.
    #[must_use]
    #[allow(clippy::cast_precision_loss)]
    pub fn from_values(
        vr: &[f64],
        dh: i64,
        n_held: usize,
        pots0: &[String],
        hp0: i64,
        max_hp: i64,
    ) -> Self {
        let pots0: Vec<String> = pots0.iter().map(|p| potion_canon(p)).collect();
        let v = |i: usize| vr.get(i).copied().unwrap_or(vr[0]);
        Self {
            v0: v(0).max(0.05),
            alpha_hp: ((v(0) - v(1)) / dh.max(1) as f64).max(1e-4),
            alpha_pots: (0..pots0.len())
                .map(|j| {
                    if j < n_held {
                        (v(0) - v(2 + j)).max(0.0)
                    } else {
                        0.0
                    }
                })
                .collect(),
            pots0,
            hp0,
            max_hp,
            is_final_boss: false,
        }
    }
}

/// `fgz.pot_cost_from_remaining` (no expected future use): the price of the
/// starting potions no longer held in `pots_now`. Of two potions of a kind,
/// the first slot counts as the one used.
#[must_use]
pub fn pot_cost_from_remaining(sp: &ShadowPrices, pots_now: &[String]) -> f64 {
    let mut left: Vec<String> = pots_now.iter().map(|p| potion_canon(p)).collect();
    let mut kept = vec![false; sp.pots0.len()];
    for j in (0..sp.pots0.len()).rev() {
        if let Some(at) = left.iter().position(|p| *p == sp.pots0[j]) {
            left.swap_remove(at);
            kept[j] = true;
        }
    }
    let mut cost = 0.0;
    for (j, k) in kept.iter().enumerate() {
        if !k {
            cost += sp.alpha_pots[j];
        }
    }
    cost
}

/// `fgz.terminal_utility`: what a finished fight is worth, in run value.
#[must_use]
#[allow(clippy::cast_precision_loss)]
pub fn terminal_utility(sp: &ShadowPrices, o: &Outcome) -> f64 {
    if !o.won {
        return 0.0;
    }
    if sp.is_final_boss {
        return 1.0;
    }
    let hp_lost = (sp.hp0 - o.hp) as f64;
    (sp.v0 - sp.alpha_hp * hp_lost - pot_cost_from_remaining(sp, &o.potions)).max(0.0)
}

/// `fgz.compute_shadow_prices`: price HP and each held potion with the run
/// value of the last decision before the fight.
///
/// `rm_pre` is the run at that decision (out of combat); it is evaluated
/// with `hp0` HP, with `min(15, hp0 - 1)` HP less, and without each of its
/// potions in turn. `value` returns the run value (`v_run`) of each row it
/// is given (privileged rows). `pots0` are the potions held at the fight's
/// start. Without `rm_pre`, at the run's last fight, or when the run is not
/// at an out-of-combat decision, the prices are [`ShadowPrices::fallback`]'s.
///
/// # Errors
///
/// What `value` or the tokenizer raises.
#[allow(clippy::too_many_arguments)]
pub fn compute_shadow_prices(
    value: &mut dyn FnMut(&[TokRow]) -> R<Vec<f64>>,
    rm_pre: Option<&RunManager>,
    cache: &TokCache,
    seed: i64,
    act: u8,
    room: &str,
    floor: i32,
    hp0: i64,
    max_hp: i64,
    pots0: &[String],
) -> R<ShadowPrices> {
    let last = is_final_boss(act, room, floor);
    let Some(rm_pre) = rm_pre.filter(|_| !last) else {
        return Ok(ShadowPrices::fallback(pots0, hp0, max_hp, last));
    };
    let row_for = |rm: RunManager| -> R<Option<TokRow>> {
        let mut env = E2eEnv::over_run(rm, seed);
        match env.reset() {
            Step::Decision(d) if !d.is_combat() => {
                let mut cache = cache.clone();
                tokens::encode_with(&d, env.rm(), &mut cache, None, true, false).map(Some)
            }
            _ => Ok(None),
        }
    };
    let hp = |h: i64| Some(i32::try_from(h.max(1)).unwrap_or(1));
    let mut rm0 = rm_pre.clone();
    rm0.debug_set_player(hp(hp0), None, None);
    let Some(r0) = row_for(rm0.clone())? else {
        return Ok(ShadowPrices::fallback(pots0, hp0, max_hp, false));
    };
    let dh = 15.min((hp0 - 1).max(1));
    let mut rm_hp = rm0.clone();
    rm_hp.debug_set_player(hp(hp0 - dh), None, None);
    let mut rows = vec![row_for(rm_hp)?.unwrap_or_else(|| r0.clone())];
    let held = sts2_wire::emit::run_manager::potions(&rm0);
    for j in 0..held.len() {
        let without: Vec<String> = held
            .iter()
            .enumerate()
            .filter(|(i, _)| *i != j)
            .map(|(_, p)| potion_wire_name(p))
            .collect();
        let mut rm_p = rm0.clone();
        let row = match sts2_wire::graft::set_potion_state(&mut rm_p, &without, &[]) {
            Ok(()) => row_for(rm_p)?,
            Err(_) => None,
        };
        rows.push(row.unwrap_or_else(|| r0.clone()));
    }
    rows.insert(0, r0);
    let vr = value(&rows)?;
    if vr.len() != rows.len() {
        return Err(format!(
            "shadow prices: {} values for {} rows",
            vr.len(),
            rows.len()
        ));
    }
    Ok(ShadowPrices::from_values(
        &vr,
        dh,
        held.len(),
        pots0,
        hp0,
        max_hp,
    ))
}

// ── the pick rule ─────────────────────────────────────────────────────────

/// `fgz._rollout_t_pi`: the improved policy `pi` over all classes and the
/// scaled values `q_scaled`, from the log prior `raw_logp` and the rollout
/// means `q_mean` of `cands` (an unseen class gets the prior-weighted mean
/// of the seen ones).
#[must_use]
pub fn rollout_t_pi(
    raw_logp: &[f64],
    cands: &[usize],
    q_mean: &[f64],
    cap: f64,
    q_floor: f64,
) -> (Vec<f64>, Vec<f64>) {
    let p_seen: Vec<f64> = cands.iter().map(|&c| raw_logp[c].exp()).collect();
    let weighted: Vec<f64> = p_seen.iter().zip(q_mean).map(|(p, q)| p * q).collect();
    let mixed = np_sum(&weighted) / np_sum(&p_seen).max(1e-12);
    let mut q_full = vec![mixed; raw_logp.len()];
    for (&c, &q) in cands.iter().zip(q_mean) {
        q_full[c] = q;
    }
    let low = q_mean.iter().copied().fold(f64::INFINITY, f64::min);
    let high = q_mean.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let scale = cap / (high - low).max(q_floor).max(1e-8);
    let q_scaled: Vec<f64> = q_full.iter().map(|q| (q - low) * scale).collect();
    let z: Vec<f64> = raw_logp.iter().zip(&q_scaled).map(|(l, q)| l + q).collect();
    let top = z.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let e: Vec<f64> = z.iter().map(|z| (z - top).exp()).collect();
    let total = np_sum(&e).max(1e-12);
    (e.iter().map(|x| x / total).collect(), q_scaled)
}

/// Plays rollouts for [`search`].
pub trait Roller {
    /// Every class of `cands` played greedily to the fight's end on every
    /// world of `seeds`: the outcomes, `[candidate][world]`.
    ///
    /// # Errors
    ///
    /// The rollouts could not be played, or the host gave up (a deadline):
    /// the search ends with the error.
    fn rollouts(&mut self, cands: &[usize], seeds: &[u64]) -> R<Vec<Vec<Outcome>>>;
}

/// One decision to search.
#[derive(Clone, Copy, Debug)]
pub struct Root<'a> {
    /// The net's probability of each merged class.
    pub probs: &'a [f64],
    /// Whether each class drinks a potion ([`is_potion_key`] of its first
    /// member's key).
    pub potion: &'a [bool],
    /// An elite or boss fight ([`is_hard`]).
    pub hard: bool,
    /// The run's seed and the decision's row: they name the worlds.
    pub seed: i64,
    /// See `seed`.
    pub row: i64,
}

/// What [`search`] found.
#[derive(Clone, Debug, PartialEq)]
pub struct Found {
    /// The net's top probability.
    pub p_top: f64,
    /// The net's pick.
    pub prior: usize,
    /// The candidates, likeliest first (then the potion class).
    pub cands: Vec<usize>,
    /// Each candidate's mean utility over the first worlds.
    pub q: Vec<f64>,
    /// The challenger (the net's pick when nothing beat it).
    pub c_star: usize,
    /// The class to play: `c_star` when it was confirmed, else `prior`.
    pub took: usize,
    /// The challenger's mean advantage over all worlds (0 unchallenged).
    pub diff: f64,
    /// Its standard error.
    pub se: f64,
    /// Rollouts played.
    pub rollouts: usize,
}

fn utilities(sp: &ShadowPrices, out: &[Vec<Outcome>], n_c: usize, n_w: usize) -> R<Vec<Vec<f64>>> {
    if out.len() != n_c || out.iter().any(|w| w.len() != n_w) {
        return Err(format!(
            "rollouts: expected {n_c} candidates x {n_w} worlds"
        ));
    }
    Ok(out
        .iter()
        .map(|w| w.iter().map(|o| terminal_utility(sp, o)).collect())
        .collect())
}

/// The first index of the largest value (`np.argmax`, Python's `max`).
fn first_max(v: impl IntoIterator<Item = f64>) -> usize {
    let mut best = (0, f64::NEG_INFINITY);
    for (i, x) in v.into_iter().enumerate() {
        if i == 0 || x > best.1 {
            best = (i, x);
        }
    }
    best.0
}

/// `CombatSearchPolicy._search`: search one decision (the caller has
/// already found that the net hesitates, [`SearchConfig::hesitates`]).
///
/// # Errors
///
/// A root without classes, or what `roller` raises.
#[allow(clippy::cast_precision_loss)]
pub fn search(
    cfg: &SearchConfig,
    sp: &ShadowPrices,
    root: Root<'_>,
    roller: &mut dyn Roller,
) -> R<Found> {
    let n_cls = root.probs.len();
    if n_cls == 0 || root.potion.len() != n_cls {
        return Err("search: no classes, or probs and potion flags differ in length".into());
    }
    let raw_logp: Vec<f64> = root
        .probs
        .iter()
        .map(|p| p.clamp(1e-12, 1.0).ln())
        .collect();
    let prior = first_max(raw_logp.iter().copied());
    // `np.argsort(-raw_logp, kind="stable")`: likeliest first, ties by index.
    let mut order: Vec<usize> = (0..n_cls).collect();
    order.sort_by(|&a, &b| raw_logp[b].total_cmp(&raw_logp[a]));
    let mut cands: Vec<usize> = order[..cfg.top_m_for(root.hard).min(n_cls)].to_vec();
    if cfg.potion && n_cls > cands.len() {
        let pots: Vec<usize> = (0..n_cls)
            .filter(|c| root.potion[*c] && !cands.contains(c))
            .collect();
        if !pots.is_empty() {
            cands.push(pots[first_max(pots.iter().map(|&c| raw_logp[c]))]);
        }
    }
    if cands.is_empty() {
        return Err("search: no candidates (top_m is 0)".into());
    }
    let q_floor = if sp.is_final_boss {
        0.04
    } else {
        (sp.alpha_hp * cfg.hp_floor).max(0.002)
    };
    let seeds = |tag: &str, n: usize| -> Vec<u64> {
        (0..n)
            .map(|j| world_seed(tag, root.seed, root.row, j))
            .collect()
    };
    let p_top = root.probs.iter().copied().fold(f64::NEG_INFINITY, f64::max);

    let ws = seeds("psw", cfg.worlds);
    let u1 = utilities(sp, &roller.rollouts(&cands, &ws)?, cands.len(), ws.len())?;
    let mut rollouts = cands.len() * ws.len();
    let q: Vec<f64> = u1.iter().map(|u| np_mean(u)).collect();
    let (_, qs) = rollout_t_pi(&raw_logp, &cands, &q, cfg.cap, q_floor);
    let c_star = if cfg.pure_q {
        cands[first_max(q.iter().copied())]
    } else {
        cands[first_max(cands.iter().map(|&c| raw_logp[c] + qs[c]))]
    };
    let (mut took, mut diff, mut se) = (prior, 0.0, 0.0);
    if c_star != prior {
        let at = |c: usize| cands.iter().position(|&x| x == c);
        let (Some(i0), Some(i1)) = (at(prior), at(c_star)) else {
            return Err("search: the net's pick is not a candidate".into());
        };
        let ws = seeds("psc", cfg.confirm);
        let u2 = utilities(sp, &roller.rollouts(&[prior, c_star], &ws)?, 2, ws.len())?;
        rollouts += 2 * ws.len();
        let dd: Vec<f64> = u1[i1]
            .iter()
            .chain(&u2[1])
            .zip(u1[i0].iter().chain(&u2[0]))
            .map(|(a, b)| a - b)
            .collect();
        let n = dd.len();
        diff = np_mean(&dd);
        if n > 1 {
            // `dd.std(ddof=1) / sqrt(n)`.
            let dev: Vec<f64> = dd.iter().map(|d| (d - diff) * (d - diff)).collect();
            se = (np_sum(&dev) / (n - 1) as f64).sqrt() / (n as f64).sqrt();
        }
        if diff > (cfg.z * se).max(0.0) {
            took = c_star;
        }
    }
    Ok(Found {
        p_top,
        prior,
        cands,
        q,
        c_star,
        took,
        diff,
        se,
        rollouts,
    })
}

// ── rollouts of a real fight ──────────────────────────────────────────────

/// Play `cands x seeds` rollouts of `fight`'s pending decision to the end,
/// `policy` answering every batch of live rows with one logit row each:
/// the outcomes, `[candidate][world]`. `keep_going` is asked before every
/// batch; `false` ends the rollouts with an error.
///
/// # Errors
///
/// What the rollout core or `policy` raises; `keep_going` said stop.
pub fn play_rollouts(
    fight: &Fight,
    cands: &[usize],
    seeds: &[u64],
    max_steps: usize,
    policy: &mut dyn FnMut(&[TokRow]) -> R<Vec<Vec<f32>>>,
    keep_going: &mut dyn FnMut() -> bool,
) -> R<Vec<Vec<Outcome>>> {
    let mut ro = fight.rollouts(cands, seeds, max_steps)?;
    while ro.n_live() > 0 {
        if !keep_going() {
            return Err(STOPPED.into());
        }
        let rows = ro.rows()?;
        let logits = policy(&rows)?;
        if logits.len() != rows.len() {
            return Err(format!(
                "rollouts: {} logit rows for {} decisions",
                logits.len(),
                rows.len()
            ));
        }
        let stride = logits.iter().map(Vec::len).max().unwrap_or(0);
        let mut flat = vec![f32::NEG_INFINITY; rows.len() * stride];
        for (r, l) in logits.iter().enumerate() {
            flat[r * stride..r * stride + l.len()].copy_from_slice(l);
        }
        ro.feed(&flat, stride)?;
    }
    let mut out = vec![vec![Outcome::default(); seeds.len()]; cands.len()];
    for (ci, j, o) in ro.results() {
        out[ci][j] = o;
    }
    Ok(out)
}

/// The error of rollouts a host stopped (`keep_going` returned `false`).
pub const STOPPED: &str = "rollouts stopped";

/// A [`Roller`] over a real fight, one batch at a time on the caller's
/// thread.
#[allow(missing_debug_implementations)] // two closures
pub struct FightRoller<'a> {
    /// The fight, standing at the decision to search.
    pub fight: &'a Fight,
    /// [`SearchConfig::steps`].
    pub max_steps: usize,
    /// One logit row per decision row.
    pub policy: &'a mut dyn FnMut(&[TokRow]) -> R<Vec<Vec<f32>>>,
    /// Asked before every batch; `false` stops the search.
    pub keep_going: &'a mut dyn FnMut() -> bool,
}

impl Roller for FightRoller<'_> {
    fn rollouts(&mut self, cands: &[usize], seeds: &[u64]) -> R<Vec<Vec<Outcome>>> {
        play_rollouts(
            self.fight,
            cands,
            seeds,
            self.max_steps,
            self.policy,
            self.keep_going,
        )
    }
}

/// The potion flag of each class of `fight`'s pending decision
/// ([`Root::potion`]); empty when the fight is over.
#[must_use]
pub fn potion_classes(fight: &Fight) -> Vec<bool> {
    fight.pending().map_or_else(Vec::new, |p| {
        p.d.members
            .iter()
            .map(|m| {
                m.first()
                    .and_then(|&ai| p.d.keys.get(ai))
                    .is_some_and(|k| is_potion_key(k))
            })
            .collect()
    })
}

/// The search as the policy of one run of an [`E2eEnv`]
/// (`CombatSearchPolicy.act_decisions`, for one env): greedy at every
/// decision, searched where the net hesitates in a fight. Rollouts run on
/// the caller's thread, one row per forward.
#[derive(Debug)]
pub struct RunSearch {
    cfg: SearchConfig,
    seed: i64,
    /// The run at the last out-of-combat decision.
    last_ooc: Option<RunManager>,
    /// The current fight's `(act, floor)` and prices.
    prices: Option<((u8, i32), ShadowPrices)>,
    /// What the search did so far.
    pub stats: SearchStats,
}

/// [`RunSearch`]'s counters.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SearchStats {
    /// Fight decisions with at least two classes.
    pub decisions: usize,
    /// Of those, searched (the net hesitated).
    pub searched: usize,
    /// Of those, with a challenger that went to confirmation.
    pub challenged: usize,
    /// Of those, taken instead of the net's pick.
    pub flips: usize,
    /// Rollouts played.
    pub rollouts: usize,
    /// Searches that failed (the net's pick stood).
    pub failed: usize,
}

impl RunSearch {
    /// The search over the run of `seed` (the seed names the worlds).
    #[must_use]
    pub fn new(cfg: SearchConfig, seed: i64) -> Self {
        Self {
            cfg,
            seed,
            last_ooc: None,
            prices: None,
            stats: SearchStats::default(),
        }
    }

    fn prices_for(
        &mut self,
        net: &E2eNet,
        env: &E2eEnv,
        d: &Decision,
        room: &str,
        cache: &TokCache,
    ) -> ShadowPrices {
        let key = (d.act, d.floor);
        if let Some((k, sp)) = &self.prices {
            if *k == key {
                return sp.clone();
            }
        }
        let rm = env.rm();
        let hp0 = i64::from(rm.run_state.current_hp);
        let max_hp = i64::from(rm.run_state.max_hp);
        let pots0 = sts2_wire::emit::run_manager::potions(rm);
        let mut value = |rows: &[TokRow]| -> R<Vec<f64>> {
            rows.iter()
                .map(|r| net.values(&r.clone().into()).map(|v| f64::from(v.v_run)))
                .collect()
        };
        let pre = self.last_ooc.as_ref().filter(|_| net.has_value());
        let sp = compute_shadow_prices(
            &mut value, pre, cache, self.seed, d.act, room, d.floor, hp0, max_hp, &pots0,
        )
        .unwrap_or_else(|_| {
            ShadowPrices::fallback(&pots0, hp0, max_hp, is_final_boss(d.act, room, d.floor))
        });
        self.prices = Some((key, sp.clone()));
        sp
    }

    /// The class to play at `d`, the pending decision of `env`: the net's
    /// greedy class, or the one the search took. A search that fails leaves
    /// the greedy class ([`SearchStats::failed`]).
    ///
    /// # Errors
    ///
    /// The row does not tokenize or the net refuses it (as greedy play).
    pub fn act(
        &mut self,
        net: &E2eNet,
        env: &E2eEnv,
        d: &Decision,
        cache: &mut TokCache,
    ) -> R<usize> {
        let row = tokens::encode_for(net, d, env.rm(), cache)?;
        let logits = net.try_logits(&row.into())?;
        let greedy = crate::net::argmax(&logits);
        let Some(cv) = d.combat.as_ref() else {
            self.last_ooc = Some(env.rm().clone());
            return Ok(greedy);
        };
        let room = cv.room;
        // Priced at the fight's first decision, searched or not.
        let sp = self.prices_for(net, env, d, room, cache);
        if d.members.len() < 2 {
            return Ok(greedy);
        }
        self.stats.decisions += 1;
        let probs = crate::net::softmax(&logits[..d.members.len().min(logits.len())]);
        let p_top = probs.iter().copied().fold(0.0, f64::max);
        let hard = is_hard(room);
        if !self.cfg.hesitates(p_top, hard) {
            return Ok(greedy);
        }
        self.stats.searched += 1;
        let found = self.search_fight(net, env, d, room, cache, &sp, &probs, hard);
        let Ok(f) = found else {
            self.stats.failed += 1;
            return Ok(greedy);
        };
        self.stats.rollouts += f.rollouts;
        self.stats.challenged += usize::from(f.c_star != f.prior);
        self.stats.flips += usize::from(f.took != f.prior);
        Ok(f.took)
    }

    #[allow(clippy::too_many_arguments)]
    fn search_fight(
        &self,
        net: &E2eNet,
        env: &E2eEnv,
        d: &Decision,
        room: &'static str,
        cache: &TokCache,
        sp: &ShadowPrices,
        probs: &[f64],
        hard: bool,
    ) -> R<Found> {
        let cs = env.rm().combat.clone().ok_or("the run is not in a fight")?;
        // The run keeps its fight-start HP mid-fight, as the env's rows do.
        let base = FightBase::new(env.rm().clone(), room, false, cache.clone(), None);
        let ilog = env.intent_log().cloned().unwrap_or_default();
        let fight = Fight::with_intent_log(base, cs, ilog)?;
        let same = fight
            .pending()
            .is_some_and(|p| p.d.members == d.members && p.d.keys == d.keys);
        if !same {
            return Err("the fight's decision is not the env's".into());
        }
        let potion = potion_classes(&fight);
        let mut policy = |rows: &[TokRow]| -> R<Vec<Vec<f32>>> {
            rows.iter()
                .map(|r| net.try_logits(&r.clone().into()))
                .collect()
        };
        let mut keep_going = || true;
        let mut roller = FightRoller {
            fight: &fight,
            max_steps: self.cfg.steps,
            policy: &mut policy,
            keep_going: &mut keep_going,
        };
        let root = Root {
            probs,
            potion: &potion,
            hard,
            seed: self.seed,
            row: i64::try_from(d.row).unwrap_or(0),
        };
        search(&self.cfg, sp, root, &mut roller)
    }
}

/// A [`Root::row`] for a host that keeps no decision counter: a number of
/// the position itself (its public state), so asking about one board twice
/// plays the same worlds. 0 when the fight is over.
#[must_use]
pub fn position_row(fight: &Fight) -> i64 {
    fight
        .pending()
        .and_then(|p| p.d.combat.as_ref())
        .map_or(0, |cv| {
            let digest = Sha256::digest(crate::pyjson::dumps(&cv.d_bv).as_bytes());
            let mut b = [0u8; 4];
            b.copy_from_slice(&digest[..4]);
            i64::from(u32::from_le_bytes(b) >> 1)
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn options_parse_and_reject() {
        let c = SearchConfig::from_opts("p_skip=0.88, p_skip_hard=0.96,pure_q=1,top_m=3").unwrap();
        assert!((c.p_skip - 0.88).abs() < 1e-12 && c.pure_q && c.top_m == 3);
        assert_eq!(
            SearchConfig::from_opts("").unwrap(),
            SearchConfig::default()
        );
        assert!(SearchConfig::from_opts("nope=1").is_err());
        assert!(SearchConfig::from_opts("top_m=x").is_err());
        assert!(SearchConfig::from_opts("potion=yes").is_err());
    }

    #[test]
    fn the_net_hesitates_below_the_rooms_threshold() {
        let c = SearchConfig::default();
        assert!(c.hesitates(0.94, false) && !c.hesitates(0.95, false));
        assert!(c.hesitates(0.99, true) && !c.hesitates(0.9995, true));
        assert!(is_hard("elite") && is_hard("boss") && !is_hard("monster"));
    }

    #[test]
    fn potion_names_have_one_canonical_form() {
        assert_eq!(potion_canon("HeartOfIron"), "HEART_OF_IRON");
        assert_eq!(potion_canon("HEART_OF_IRON"), "HEART_OF_IRON");
        assert_eq!(potion_canon("Fire_Potion"), "FIRE_POTION");
        assert_eq!(potion_canon("FIRE"), "FIRE");
        assert_eq!(potion_wire_name("FirePotion"), "FIRE_POTION");
        assert!(is_potion_key("use_potion:2") && !is_potion_key("play:STRIKE"));
    }

    #[test]
    fn the_first_of_two_same_potions_is_the_one_used() {
        let sp = ShadowPrices {
            v0: 0.8,
            alpha_hp: 0.004,
            alpha_pots: vec![0.01, 0.07],
            pots0: vec!["FIRE_POTION".into(), "FIRE_POTION".into()],
            hp0: 40,
            max_hp: 50,
            is_final_boss: false,
        };
        let cost = pot_cost_from_remaining(&sp, &["FirePotion".to_string()]);
        assert!((cost - 0.01).abs() < 1e-15);
        let lost = Outcome::default();
        assert!(terminal_utility(&sp, &lost).abs() < 1e-15);
    }

    /// A roller with fixed utilities per class: world `j` of class `c` wins
    /// with `hp[c]` HP left.
    struct Fixed(Vec<i64>, Vec<(Vec<usize>, usize)>);
    impl Roller for Fixed {
        fn rollouts(&mut self, cands: &[usize], seeds: &[u64]) -> R<Vec<Vec<Outcome>>> {
            self.1.push((cands.to_vec(), seeds.len()));
            Ok(cands
                .iter()
                .map(|&c| {
                    vec![
                        Outcome {
                            won: true,
                            hp: self.0[c],
                            max_hp: 50,
                            potions: Vec::new(),
                        };
                        seeds.len()
                    ]
                })
                .collect())
        }
    }

    fn prices() -> ShadowPrices {
        ShadowPrices::fallback(&[], 40, 50, false)
    }

    #[test]
    fn a_better_class_is_confirmed_and_taken() {
        let mut r = Fixed(vec![10, 40, 12], Vec::new());
        let root = Root {
            probs: &[0.5, 0.3, 0.2],
            potion: &[false, false, false],
            hard: false,
            seed: 7,
            row: 3,
        };
        let f = search(&SearchConfig::default(), &prices(), root, &mut r).unwrap();
        assert_eq!((f.prior, f.c_star, f.took), (0, 1, 1));
        assert_eq!(f.cands, vec![0, 1, 2]);
        assert_eq!(r.1, vec![(vec![0, 1, 2], 4), (vec![0, 1], 8)]);
        assert_eq!(f.rollouts, 3 * 4 + 2 * 8);
        assert!(f.diff > 0.0 && f.se.abs() < 1e-12);
    }

    #[test]
    fn the_nets_pick_stands_when_nothing_beats_it() {
        let mut r = Fixed(vec![40, 10, 12], Vec::new());
        let root = Root {
            probs: &[0.5, 0.3, 0.2],
            potion: &[false, false, true],
            hard: true,
            seed: 7,
            row: 3,
        };
        let f = search(&SearchConfig::default(), &prices(), root, &mut r).unwrap();
        assert_eq!((f.prior, f.c_star, f.took), (0, 0, 0));
        assert_eq!(r.1.len(), 1, "no confirmation without a challenger");
    }

    #[test]
    fn the_potion_class_joins_the_candidates() {
        let mut r = Fixed(vec![40, 10, 12, 9, 9, 9], Vec::new());
        let root = Root {
            probs: &[0.4, 0.2, 0.15, 0.12, 0.08, 0.05],
            potion: &[false, false, false, false, true, true],
            hard: false,
            seed: 1,
            row: 1,
        };
        let f = search(&SearchConfig::default(), &prices(), root, &mut r).unwrap();
        assert_eq!(f.cands, vec![0, 1, 2, 3, 4]);
        let cfg = SearchConfig {
            potion: false,
            ..SearchConfig::default()
        };
        let f = search(&cfg, &prices(), root, &mut r).unwrap();
        assert_eq!(f.cands, vec![0, 1, 2, 3]);
    }

    #[test]
    fn a_roller_error_ends_the_search() {
        struct Stop;
        impl Roller for Stop {
            fn rollouts(&mut self, _: &[usize], _: &[u64]) -> R<Vec<Vec<Outcome>>> {
                Err(STOPPED.into())
            }
        }
        let root = Root {
            probs: &[0.5, 0.5],
            potion: &[false, false],
            hard: false,
            seed: 0,
            row: 0,
        };
        let e = search(&SearchConfig::default(), &prices(), root, &mut Stop).unwrap_err();
        assert_eq!(e, STOPPED);
    }
}
