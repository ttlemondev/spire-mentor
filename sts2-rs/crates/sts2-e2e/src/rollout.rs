//! Full-fight rollouts for the combat search teacher (`ppo.e2e.fgz`'s
//! `--mode rollout`), without Python in the inner loop.
//!
//! [`advance`] is `fgz.advance_combat_state`: it auto-advances forced combat
//! actions on a `CombatState` (one legal action, or one merged class) until a
//! decision with at least two merged classes, the fight's end, or a cap, and
//! builds the decision the tokenizer reads, as `fgz` builds its
//! `E2EDecision` (row 0, fight 0, fight row 0). [`Fight`] is one fight's
//! root; [`Rollouts`] plays `candidates x worlds` branches greedily to the
//! fight's end, each branch a `sample_world` of the root with one candidate
//! applied, the policy answering through batched logits.
//!
//! The run around the fight is one `RunManager` per fight ([`FightBase`]):
//! a branch's `CombatState` is swapped into it while its row is encoded. The
//! run keeps its fight-start HP and max HP, as the env reads them mid-fight
//! (`fgz._CombatRm` since ea8e313b9); `live_hp` reports the live values
//! instead (fgz before that fix).

use serde_json::Value;
use sts2_core::run_manager::RunManager;
use sts2_core::CombatState;

use crate::contracts::{self as ct, dt, Selection};
use crate::env::{
    bridge_action, merged_classes, round_of, snapshot_of, CombatView, Decision, DecisionKind,
};
use crate::intent_log::IntentLog;
use crate::pyjson::get;
use crate::snapshot;
use crate::tokens::{self, RareMap, TokCache, TokRow};
use sts2_wire::emit::run_manager as emit_rm;

type R<T> = Result<T, String>;

/// `fgz.MAX_ACTIONS_PER_TURN`.
pub const MAX_ACTIONS_PER_TURN: usize = 100;
/// `fgz.MAX_SEARCH_STEPS`: forced steps per [`advance`] call.
pub const MAX_SEARCH_STEPS: usize = 400;

/// How a fight ended (or was cut off): `fgz.CombatStep` when terminal.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Outcome {
    /// The fight was won (`terminal_value > 0` and the player alive).
    pub won: bool,
    /// The belief view's player HP.
    pub hp: i64,
    /// The belief view's player max HP.
    pub max_hp: i64,
    /// Held potions in slot order (wire names, empty slots dropped).
    pub potions: Vec<String>,
}

/// A decision of the fight, with what applying a class needs.
#[derive(Clone, Debug)]
pub struct Pending {
    /// The decision as the tokenizer reads it.
    pub d: Decision,
    /// The live HP (`player.hp` of the belief view).
    pub hp: i64,
    /// The live max HP.
    pub max_hp: i64,
    /// Held potions (wire names).
    pub potions: Vec<String>,
}

/// Where [`advance`] stopped.
#[derive(Clone, Debug)]
pub enum Stop {
    /// A decision with at least two merged classes.
    Decision(Box<Pending>),
    /// The fight ended, or a cap cut it off (`won` false).
    Terminal(Outcome),
}

fn player_of(d_bv: &Value) -> (i64, i64, Vec<String>) {
    let p = get(d_bv, "player");
    let int = |k: &str| {
        p.and_then(|p| get(p, k))
            .and_then(Value::as_i64)
            .unwrap_or(0)
    };
    let pots = p
        .and_then(|p| get(p, "potions"))
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    (int("hp"), int("max_hp"), pots)
}

fn belief(cs: &CombatState) -> R<(CombatState, Value)> {
    let bv = snapshot::belief_view(cs);
    let d_bv = snapshot::state_dict(&bv)?;
    Ok((bv, d_bv))
}

fn outcome(d_bv: &Value, won_if_alive: bool, rm_max_hp: i64) -> Outcome {
    let (hp, mhp, potions) = player_of(d_bv);
    Outcome {
        won: won_if_alive && hp > 0,
        hp,
        max_hp: if mhp > 0 { mhp } else { rm_max_hp.max(1) },
        potions,
    }
}

/// Apply member `ai` of a legal-action list to `cs` (`cs.apply(legal[ai])`).
///
/// # Errors
///
/// The action does not map to an engine action.
pub fn apply_legal(cs: &mut CombatState, legal: &[Value], ai: usize) -> R<()> {
    let a = legal
        .get(ai)
        .ok_or_else(|| format!("apply_legal: member {ai} of {}", legal.len()))?;
    let act = bridge_action(a)?;
    let _ = sts2_core::apply(cs, act);
    Ok(())
}

/// `fgz.advance_combat_state`: auto-advance forced actions on `cs` in place.
///
/// `act`/`floor` stamp the decision; `rm_max_hp` is the fallback max HP of
/// a terminal whose belief view reports none.
///
/// # Errors
///
/// A schema error from classifying the actions, or an unmappable action.
pub fn advance(
    cs: &mut CombatState,
    ilog: &mut IntentLog,
    room: &'static str,
    act: u8,
    floor: i32,
    rm_max_hp: i64,
    max_steps: usize,
) -> R<Stop> {
    let mut steps = 0usize;
    let mut turn_actions = 0usize;
    let mut last_round = -1i64;
    while steps < max_steps {
        let (done, tv) = sts2_core::terminal_value(cs);
        if done {
            let (_, d_bv) = belief(cs)?;
            return Ok(Stop::Terminal(outcome(&d_bv, tv > 0.0, rm_max_hp)));
        }
        let legal = match sts2_wire::emit::legal_actions(cs) {
            Value::Array(a) => a,
            _ => Vec::new(),
        };
        if legal.is_empty() {
            let (_, d_bv) = belief(cs)?;
            return Ok(Stop::Terminal(outcome(&d_bv, false, rm_max_hp)));
        }
        let (bv, d_bv) = belief(cs)?;
        let rnd = round_of(&d_bv);
        if rnd != last_round {
            last_round = rnd;
            turn_actions = 0;
        }
        if rnd > ct::MAX_FIGHT_TURNS || turn_actions >= MAX_ACTIONS_PER_TURN {
            return Ok(Stop::Terminal(outcome(&d_bv, false, rm_max_hp)));
        }
        let snap = ilog.observe(snapshot_of(&bv, &d_bv, room));
        if legal.len() == 1 {
            apply_legal(cs, &legal, 0)?;
            steps += 1;
            turn_actions += 1;
            continue;
        }
        let cc = merged_classes(cs, &legal, &bv, &d_bv)?;
        if cc.members.len() == 1 {
            apply_legal(cs, &legal, cc.members[0][0])?;
            steps += 1;
            turn_actions += 1;
            continue;
        }
        let (hp, mhp, potions) = player_of(&d_bv);
        let max_hp = if mhp > 0 { mhp } else { rm_max_hp.max(1) };
        let sel = if matches!(cc.dtype, dt::COMBAT_CHOICE | dt::CARD_GRANT) {
            ct::combat_selection(sts2_wire::emit::pending_choice(&bv).as_ref(), &cc.kinds)
        } else {
            Selection::default()
        };
        let d = Decision {
            row: 0,
            kind: DecisionKind::Combat,
            dtype: cc.dtype,
            kinds: cc.kinds,
            actions: legal,
            obs_actions: cc.obs_actions,
            classes: cc.classes,
            members: cc.members,
            keys: cc.keys,
            sel,
            event_name: None,
            act,
            floor,
            combat: Some(CombatView {
                encounter_id: None,
                bv,
                d_bv,
                snap,
                room,
                fight: 0,
                turn: rnd,
                fight_row: 0,
            }),
            ooc: None,
        };
        return Ok(Stop::Decision(Box::new(Pending {
            d,
            hp,
            max_hp,
            potions,
        })));
    }
    let (_, d_bv) = belief(cs)?;
    Ok(Stop::Terminal(outcome(&d_bv, false, rm_max_hp)))
}

/// The run around one fight, and the tokenizer's state for it.
#[derive(Clone, Debug)]
pub struct FightBase {
    /// The run at the fight (phase combat); its `combat` is swapped per row.
    pub rm: RunManager,
    /// `monster` / `elite` / `boss`.
    pub room: &'static str,
    /// The run's act and floor at the fight.
    pub act: u8,
    /// See `act`.
    pub floor: i32,
    /// Report the fight's live HP / max HP as the run's (off in training).
    pub live_hp: bool,
    /// The tokenizer's per-run cache (fill events set by the caller).
    pub cache: TokCache,
    /// The combat teacher's rare map (`tokens.encode(rare=...)`).
    pub rare: Option<std::sync::Arc<RareMap>>,
    /// The encounter of the fight (`emit_rm::combat_encounter_id`).
    pub encounter_id: Option<&'static str>,
}

impl FightBase {
    /// A base over `rm` (a run in combat).
    #[must_use]
    pub fn new(
        rm: RunManager,
        room: &'static str,
        live_hp: bool,
        cache: TokCache,
        rare: Option<std::sync::Arc<RareMap>>,
    ) -> Self {
        let act = rm.run_state.act_index;
        let floor = rm.run_state.total_floor;
        let encounter_id = emit_rm::combat_encounter_id(&rm);
        Self {
            rm,
            room,
            act,
            floor,
            live_hp,
            cache,
            rare,
            encounter_id,
        }
    }

    pub(crate) fn max_hp(&self) -> i64 {
        i64::from(self.rm.run_state.max_hp)
    }

    /// Encode `p` with `cs` as the run's combat (`tokens.encode(d, priv=priv_)`).
    ///
    /// # Errors
    ///
    /// The tokenizer refused the decision.
    pub fn encode(&mut self, p: &mut Pending, cs: &CombatState, priv_: bool) -> R<TokRow> {
        if let Some(cv) = p.d.combat.as_mut() {
            cv.encounter_id = self.encounter_id;
        }
        let saved_hp = (self.rm.run_state.current_hp, self.rm.run_state.max_hp);
        if self.live_hp {
            self.rm.run_state.current_hp = i32::try_from(p.hp).unwrap_or(0);
            self.rm.run_state.max_hp = i32::try_from(p.max_hp).unwrap_or(1);
        }
        let saved = self.rm.combat.replace(cs.clone());
        let out = tokens::encode_with(
            &p.d,
            &self.rm,
            &mut self.cache,
            self.rare.as_deref(),
            priv_,
            false,
        );
        self.rm.combat = saved;
        self.rm.run_state.current_hp = saved_hp.0;
        self.rm.run_state.max_hp = saved_hp.1;
        out
    }
}

/// One fight's root: the true combat state, its intent log and where it
/// stands.
#[derive(Clone, Debug)]
pub struct Fight {
    /// The run and tokenizer around the fight.
    pub base: FightBase,
    /// The true combat state at the root.
    pub cs: CombatState,
    /// The fight's intent log.
    pub ilog: IntentLog,
    /// The current stop.
    pub stop: Stop,
}

impl Fight {
    /// Start a fight at `cs` (advanced to its first decision).
    ///
    /// # Errors
    ///
    /// What [`advance`] raises.
    pub fn new(base: FightBase, cs: CombatState) -> R<Self> {
        Self::with_intent_log(base, cs, IntentLog::new())
    }

    /// [`Fight::new`] for a fight joined after its start: `ilog` is the
    /// intent history its host has kept so far (the advisor's, GH #2150).
    ///
    /// # Errors
    ///
    /// What [`advance`] raises.
    pub fn with_intent_log(base: FightBase, mut cs: CombatState, mut ilog: IntentLog) -> R<Self> {
        let stop = advance(
            &mut cs,
            &mut ilog,
            base.room,
            base.act,
            base.floor,
            base.max_hp(),
            MAX_SEARCH_STEPS,
        )?;
        Ok(Self {
            base,
            cs,
            ilog,
            stop,
        })
    }

    /// The pending decision, if any.
    #[must_use]
    pub fn pending(&self) -> Option<&Pending> {
        match &self.stop {
            Stop::Decision(p) => Some(p),
            Stop::Terminal(_) => None,
        }
    }

    /// Encode the pending decision.
    ///
    /// # Errors
    ///
    /// No pending decision, or the tokenizer refused it.
    pub fn encode(&mut self, priv_: bool) -> R<TokRow> {
        let Stop::Decision(p) = &mut self.stop else {
            return Err("encode: the fight is over".to_owned());
        };
        self.base.encode(p, &self.cs, priv_)
    }

    /// Apply class `c`'s first member and advance.
    ///
    /// # Errors
    ///
    /// No pending decision, `c` out of range, or [`advance`] failed.
    pub fn apply_class(&mut self, c: usize) -> R<()> {
        let Stop::Decision(p) = &self.stop else {
            return Err("apply_class: the fight is over".to_owned());
        };
        let ai =
            *p.d.members
                .get(c)
                .and_then(|m| m.first())
                .ok_or_else(|| format!("apply_class: class {c} of {}", p.d.members.len()))?;
        let legal = p.d.actions.clone();
        apply_legal(&mut self.cs, &legal, ai)?;
        self.stop = advance(
            &mut self.cs,
            &mut self.ilog,
            self.base.room,
            self.base.act,
            self.base.floor,
            self.base.max_hp(),
            MAX_SEARCH_STEPS,
        )?;
        Ok(())
    }

    /// Branches `cands x seeds` from the pending decision: for every world
    /// seed (outer) and candidate class (inner), `sample_world(seed)` of the
    /// root, the candidate's first member applied, then advanced.
    ///
    /// # Errors
    ///
    /// No pending decision, a candidate out of range, or [`advance`] failed.
    pub fn rollouts(&self, cands: &[usize], seeds: &[u64], max_steps: usize) -> R<Rollouts> {
        let Stop::Decision(p) = &self.stop else {
            return Err("rollouts: the fight is over".to_owned());
        };
        let mut branches = Vec::with_capacity(cands.len() * seeds.len());
        for (j, &ws) in seeds.iter().enumerate() {
            for (ci, &c) in cands.iter().enumerate() {
                let ai =
                    *p.d.members
                        .get(c)
                        .and_then(|m| m.first())
                        .ok_or_else(|| format!("rollouts: class {c} of {}", p.d.members.len()))?;
                let mut w = self.cs.clone();
                sts2_core::blindfold::blindfold_root(&mut w, ws);
                let mut ilog = self.ilog.clone();
                apply_legal(&mut w, &p.d.actions, ai)?;
                let stop = advance(
                    &mut w,
                    &mut ilog,
                    self.base.room,
                    self.base.act,
                    self.base.floor,
                    self.base.max_hp(),
                    MAX_SEARCH_STEPS,
                )?;
                branches.push(Branch {
                    ci,
                    j,
                    cs: w,
                    ilog,
                    stop,
                    steps: 0,
                });
            }
        }
        let mut r = Rollouts {
            base: self.base.clone(),
            branches,
            max_steps,
            live: Vec::new(),
        };
        r.relive();
        Ok(r)
    }
}

/// One rollout branch.
#[derive(Clone, Debug)]
pub struct Branch {
    /// Candidate index (into the `cands` passed to [`Fight::rollouts`]).
    pub ci: usize,
    /// World index.
    pub j: usize,
    cs: CombatState,
    ilog: IntentLog,
    /// Where the branch stands.
    pub stop: Stop,
    /// Greedy decisions taken.
    pub steps: usize,
}

/// `candidates x worlds` greedy rollouts of one decision.
#[derive(Clone, Debug)]
pub struct Rollouts {
    base: FightBase,
    /// The branches, world-major (`j` outer, candidate inner).
    pub branches: Vec<Branch>,
    max_steps: usize,
    live: Vec<usize>,
}

impl Rollouts {
    fn relive(&mut self) {
        self.live = self
            .branches
            .iter()
            .enumerate()
            .filter(|(_, b)| matches!(b.stop, Stop::Decision(_)) && b.steps < self.max_steps)
            .map(|(i, _)| i)
            .collect();
    }

    /// Branches still waiting for a policy answer.
    #[must_use]
    pub fn n_live(&self) -> usize {
        self.live.len()
    }

    /// Encode every live branch's decision (public tokens), in `live` order.
    ///
    /// # Errors
    ///
    /// The tokenizer refused a decision.
    pub fn rows(&mut self) -> R<Vec<TokRow>> {
        let mut out = Vec::with_capacity(self.live.len());
        for &i in &self.live {
            let b = &mut self.branches[i];
            let Stop::Decision(p) = &mut b.stop else {
                continue;
            };
            out.push(self.base.encode(p, &b.cs, false)?);
        }
        Ok(out)
    }

    /// Number of merged classes of each live branch, in `live` order.
    #[must_use]
    pub fn n_classes(&self) -> Vec<usize> {
        self.live
            .iter()
            .map(|&i| match &self.branches[i].stop {
                Stop::Decision(p) => p.d.members.len(),
                Stop::Terminal(_) => 0,
            })
            .collect()
    }

    /// Answer every live branch with the argmax of its row of `logits`
    /// (`stride` floats per row, the first `n_classes` read), then advance.
    ///
    /// # Errors
    ///
    /// Too few logits, or [`advance`] failed.
    pub fn feed(&mut self, logits: &[f32], stride: usize) -> R<()> {
        if logits.len() < self.live.len() * stride {
            return Err(format!(
                "feed: {} logits for {} rows of {stride}",
                logits.len(),
                self.live.len()
            ));
        }
        let max_hp = self.base.max_hp();
        for (r, &i) in self.live.iter().enumerate() {
            let b = &mut self.branches[i];
            let Stop::Decision(p) = &b.stop else {
                continue;
            };
            let k = p.d.members.len().min(stride);
            let row = &logits[r * stride..r * stride + k];
            // `np.argmax`: the first maximum.
            let mut best = 0usize;
            for (c, &v) in row.iter().enumerate() {
                if v > row[best] {
                    best = c;
                }
            }
            let ai = p.d.members[best][0];
            let legal = p.d.actions.clone();
            apply_legal(&mut b.cs, &legal, ai)?;
            b.stop = advance(
                &mut b.cs,
                &mut b.ilog,
                self.base.room,
                self.base.act,
                self.base.floor,
                max_hp,
                MAX_SEARCH_STEPS,
            )?;
            b.steps += 1;
        }
        self.relive();
        Ok(())
    }

    /// Each branch's `(ci, j, outcome)`: a branch cut off by the step cap
    /// reports `won` false with its live HP and potions.
    #[must_use]
    pub fn results(&self) -> Vec<(usize, usize, Outcome)> {
        self.branches
            .iter()
            .map(|b| {
                let o = match &b.stop {
                    Stop::Terminal(o) => o.clone(),
                    Stop::Decision(p) => Outcome {
                        won: false,
                        hp: p.hp,
                        max_hp: p.max_hp,
                        potions: p.potions.clone(),
                    },
                };
                (b.ci, b.j, o)
            })
            .collect()
    }
}
