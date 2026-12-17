//! Instinct — the e2e Ironclad student (`sts2-e2e`) — for Python.
//!
//! The game mod's advisor (`realgame_advisor.py` → `realgame_instinct.py`)
//! keeps an engine [`RunManager`] in step with the live run and asks the
//! student what it would play there. The workbench does the same over its
//! own run (`sts2-workbench/src/session_e2e.rs`); this module is the same
//! three pieces, no more:
//!
//! - [`PyE2eStudent`]: the net (`.e2ew` weights), checked against the build
//!   it was trained on.
//! - [`PyE2eDriver`]: the student's per-run state — the env driver
//!   ([`Driver`]: fight tracking and the fight's intent log, `grant_picked`)
//!   and the tokenizer's per-run cache ([`TokCache`]).
//! - [`PyE2ePeek`]: what the env does at the run's current position
//!   ([`Driver::peek`]): a decision with its merged classes, a forced step,
//!   or the end.
//!
//! Everything a Python caller sees is plain data (dicts of the engine's
//! run-action JSON), so the advisor maps a class to the live screen without
//! knowing the student's internals. The tokenizer, the forward and the env
//! driver are the parity-gated Rust port (`sts2-e2e/tests/*_parity.rs`);
//! nothing here re-implements any of them.

use std::sync::Arc;
use std::time::Instant;

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use serde_json::{json, Value};

use sts2_e2e::contracts as ct;
use sts2_e2e::env::{ApplyKind, Driver, Next};
use sts2_e2e::net::{E2eNet, PolicyRow, ValueRow};
use sts2_e2e::tokens::{self, TokCache};

use crate::run_manager::PyRunManager;
use crate::value_to_py;

/// The build the student plays: the process's lane build (`sts2_e2e::build`,
/// GH #1535), v0.111.0 unless `STS2_E2E_GAME_VERSION` names a later one.
fn game_version() -> &'static str {
    sts2_e2e::build::game_version()
}

fn apply_kind_name(kind: ApplyKind) -> &'static str {
    match kind {
        ApplyKind::Combat => "combat",
        ApplyKind::Run { .. } => "run",
    }
}

/// The student's weights. Immutable after load; shared across threads.
#[pyclass(name = "E2eStudent", module = "sts2_rs", frozen)]
pub struct PyE2eStudent {
    pub(crate) net: Arc<E2eNet>,
}

impl std::fmt::Debug for PyE2eStudent {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("E2eStudent")
            .field("variant", &self.net.header().variant)
            .finish_non_exhaustive()
    }
}

#[pymethods]
impl PyE2eStudent {
    /// Load the `.e2ew` weights at `path`; with `value`, also attach the
    /// value half from that value-only `.e2ew` (`ppo.e2e.export_wb weights
    /// --value only`, exported from the same checkpoint).
    ///
    /// Raises:
    ///     ValueError: a malformed file, one stamped for another game
    ///         build than the student plays, or a `value` file that is not
    ///         the value half of `path`'s net.
    ///     OSError: a file cannot be read.
    #[new]
    #[pyo3(signature = (path, value = None))]
    fn new(path: &str, value: Option<&str>) -> PyResult<Self> {
        let bytes = std::fs::read(path)?;
        let mut net = E2eNet::from_bytes(&bytes).map_err(PyValueError::new_err)?;
        if let Some(v) = net.header().game_version.as_deref() {
            if v != game_version() {
                return Err(PyValueError::new_err(format!(
                    "e2e weights are stamped for {v}, the student plays {}",
                    game_version()
                )));
            }
        }
        if let Some(value) = value {
            net.attach_value(&std::fs::read(value)?)
                .map_err(PyValueError::new_err)?;
        }
        Ok(Self { net: Arc::new(net) })
    }

    /// The build the student plays.
    #[getter]
    #[allow(clippy::unused_self)]
    fn game_version(&self) -> &'static str {
        game_version()
    }

    /// Whether the weights carry a win probe (GH #1222): without one,
    /// `decide` answers `estimate: None`.
    #[getter]
    fn has_probe(&self) -> bool {
        self.net.has_probe()
    }

    /// Whether the weights carry the value half (the critic's `v_combat`
    /// and `v_run`): without it `row_values` raises.
    #[getter]
    fn has_value(&self) -> bool {
        self.net.has_value()
    }

    /// The weights file's provenance stamps (`source`, `variant`, hashes).
    #[getter]
    fn header<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let h = self.net.header();
        value_to_py(
            py,
            &json!({
                "format": h.format,
                "source": h.source,
                "source_sha256": h.source_sha256,
                "schema_sha256": h.schema_sha256,
                "vocab_sha256": h.vocab_sha256,
                "game_version": h.game_version,
                "variant": h.variant,
            }),
        )
    }

    /// Tokenize `peek`'s decision at `rm` (with `driver`'s per-run cache)
    /// and run the student: `{class, probs, logits, estimate, ms_tokenize,
    /// ms_net}`, `class` being the greedy merged class, `probs` the softmax
    /// per class and `estimate` the win probe's read of the state (GH #1222;
    /// `None` when the weights carry no probe): `{p_run, p_fight, hp_loss:
    /// {q10..q90} | None, hp_now}`.
    ///
    /// `rm` must still be at the position `peek` was taken at.
    ///
    /// Raises:
    ///     ValueError: `peek` is not a decision.
    ///     RuntimeError: the tokenizer or the forward refused the decision.
    fn decide<'py>(
        &self,
        py: Python<'py>,
        driver: &mut PyE2eDriver,
        peek: &PyE2ePeek,
        rm: &PyRunManager,
    ) -> PyResult<Bound<'py, PyAny>> {
        let Next::Decision(d) = &peek.next else {
            return Err(PyValueError::new_err("decide: the peek is not a decision"));
        };
        let t0 = Instant::now();
        let row = tokens::encode_for(&self.net, d, &rm.inner, &mut driver.cache)
            .map_err(PyRuntimeError::new_err)?;
        let t1 = Instant::now();
        let ev = self
            .net
            .evaluate(&row.into())
            .map_err(PyRuntimeError::new_err)?;
        let t2 = Instant::now();
        let logits = ev.logits;
        let estimate = ev.estimate.map_or(Value::Null, |e| {
            e.to_json(Some(sts2_e2e::env::hp_now(&rm.inner)))
        });
        value_to_py(
            py,
            &json!({
                "class": sts2_e2e::net::argmax(&logits),
                "probs": sts2_e2e::net::softmax(&logits),
                "logits": logits,
                "estimate": estimate,
                "ms_tokenize": (t1 - t0).as_secs_f64() * 1000.0,
                "ms_net": (t2 - t1).as_secs_f64() * 1000.0,
            }),
        )
    }

    /// Tokenize `peek`'s decision at `rm` with `driver`'s per-run cache into
    /// the row this net reads (the one [`decide`](Self::decide) evaluates):
    /// the policy row (`ppo.e2e.tokens.encode(d, rare=None, priv=False)`) as
    /// `{field: bytes}` (little-endian, row-major; `cont` and `pool_w` are
    /// float16 bit patterns) plus `n_tok`, `sctx_lo`, `n_sctx`, `dtype`,
    /// `is_combat`. A caller wraps the bytes with `np.frombuffer`.
    ///
    /// Raises:
    ///     ValueError: `peek` is not a decision.
    ///     RuntimeError: the tokenizer refused the decision.
    fn encode<'py>(
        &self,
        py: Python<'py>,
        driver: &mut PyE2eDriver,
        peek: &PyE2ePeek,
        rm: &PyRunManager,
    ) -> PyResult<Bound<'py, PyDict>> {
        let Next::Decision(d) = &peek.next else {
            return Err(PyValueError::new_err("encode: the peek is not a decision"));
        };
        let r = tokens::encode_for(&self.net, d, &rm.inner, &mut driver.cache)
            .map_err(PyRuntimeError::new_err)?;
        tokrow_dict(py, &r)
    }

    /// The policy logits of `row`, one per merged class: `row` is a
    /// `{field: bytes}` dict as [`encode`](Self::encode) returns (a
    /// `ppo.e2e` row batch of one row, each array's `tobytes()`, plus
    /// `is_combat`). For parity checks against `E2ENet.policy`.
    ///
    /// Raises:
    ///     ValueError: `row` lacks a field or one has an odd byte count.
    ///     RuntimeError: the forward refused the row.
    fn row_logits(&self, row: &Bound<'_, PyDict>) -> PyResult<Vec<f32>> {
        let row = value_row(row)?;
        self.net
            .try_logits(&row.policy)
            .map_err(PyRuntimeError::new_err)
    }

    /// The critic's read of `row` (a dict as [`row_logits`](Self::row_logits)
    /// takes, with the PRIV fields `pcat`, `pcont`, `psec`, `ppool_tok`,
    /// `ppool_vid`, `ppool_w`; absent ones mean no PRIV tokens): `{v_combat,
    /// v_run, logits}`, as `E2ENet.forward`'s, from one trunk pass.
    ///
    /// Raises:
    ///     ValueError: `row` lacks a field or one has an odd byte count.
    ///     RuntimeError: the weights carry no value half, or the forward
    ///         refused the row.
    fn row_values<'py>(
        &self,
        py: Python<'py>,
        row: &Bound<'py, PyDict>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let row = value_row(row)?;
        let (logits, v) = self
            .net
            .logits_values(&row)
            .map_err(PyRuntimeError::new_err)?;
        value_to_py(
            py,
            &json!({"v_combat": v.v_combat, "v_run": v.v_run, "logits": logits}),
        )
    }
}

/// What the env does at one run position ([`Driver::peek`]).
#[pyclass(name = "E2ePeek", module = "sts2_rs", frozen)]
#[derive(Debug)]
pub struct PyE2ePeek {
    next: Next,
}

#[pymethods]
impl PyE2ePeek {
    /// `"decision"`, `"forced"` or `"terminal"`.
    #[getter]
    fn kind(&self) -> &'static str {
        match &self.next {
            Next::Decision(_) => "decision",
            Next::Forced(_) => "forced",
            Next::Terminal(_) => "terminal",
        }
    }

    /// The decision as a dict (`decision_type`, `classes[]` with each
    /// member's run-action dict, `selection`, ...), else `None`.
    #[getter]
    fn decision<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        match &self.next {
            Next::Decision(d) => value_to_py(py, &d.to_value()).map(Some),
            _ => Ok(None),
        }
    }

    /// A forced step: `{action, kind}` (`kind` `"run"` / `"combat"`), else
    /// `None`.
    #[getter]
    fn forced<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        match &self.next {
            Next::Forced(f) => value_to_py(
                py,
                &json!({"action": f.action, "kind": apply_kind_name(f.kind)}),
            )
            .map(Some),
            _ => Ok(None),
        }
    }

    /// The end: `{outcome, won, cap, error, floor, act}`, else `None`.
    #[getter]
    fn terminal<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        match &self.next {
            Next::Terminal(t) => value_to_py(
                py,
                &json!({
                    "outcome": t.outcome,
                    "won": t.won,
                    "cap": t.cap,
                    "error": t.error,
                    "floor": t.floor,
                    "act": t.act,
                }),
            )
            .map(Some),
            _ => Ok(None),
        }
    }

    /// The run-action dict the env applies for merged class `class` (its
    /// representative) and how: `{action, kind}`.
    ///
    /// Raises:
    ///     ValueError: not a decision, or `class` out of range.
    fn class_action<'py>(&self, py: Python<'py>, class: usize) -> PyResult<Bound<'py, PyAny>> {
        let Next::Decision(d) = &self.next else {
            return Err(PyValueError::new_err(
                "class_action: the peek is not a decision",
            ));
        };
        let (action, kind) = d.class_action(class).map_err(PyValueError::new_err)?;
        value_to_py(
            py,
            &json!({"action": action, "kind": apply_kind_name(kind)}),
        )
    }

    fn __repr__(&self) -> String {
        match &self.next {
            Next::Decision(d) => format!(
                "E2ePeek(decision {} with {} classes)",
                ct::dtype_name(d.dtype),
                d.n_classes()
            ),
            Next::Forced(f) => format!("E2ePeek(forced {})", f.action),
            Next::Terminal(t) => format!("E2ePeek(terminal {})", t.outcome),
        }
    }
}

/// The student's per-run state: the env driver and the tokenizer cache.
///
/// One per live run. `peek` is not idempotent at a decision (it counts the
/// row; the caps read the counts): ask "what would the student play here?"
/// on a [`Self::copy`] unless the answer is what the run will do.
#[pyclass(name = "E2eDriver", module = "sts2_rs")]
#[derive(Clone, Debug)]
pub struct PyE2eDriver {
    pub(crate) driver: Driver,
    pub(crate) cache: TokCache,
}

#[pymethods]
impl PyE2eDriver {
    /// A fresh state for the run with integer seed `seed` (a run start, or
    /// the first look at a run already under way).
    #[new]
    fn new(seed: i64) -> Self {
        Self {
            driver: Driver::new(seed),
            cache: TokCache::new(),
        }
    }

    /// An independent copy (the cache shares its immutable map read).
    fn copy(&self) -> Self {
        self.clone()
    }

    /// What the env does at `rm`'s current position. Binds a pending
    /// event's callback (idempotent); nothing else touches the run.
    fn peek(&mut self, rm: &mut PyRunManager) -> PyE2ePeek {
        PyE2ePeek {
            next: self.driver.peek(&mut rm.inner),
        }
    }

    /// Show the driver the current combat position, so the fight's intent
    /// log (a policy input) sees every round's first snapshot. A no-op out
    /// of combat.
    ///
    /// Raises:
    ///     RuntimeError: the combat state could not be emitted.
    fn observe_combat_position(&mut self, rm: &PyRunManager) -> PyResult<()> {
        self.driver
            .observe_combat_position(&rm.inner)
            .map_err(PyRuntimeError::new_err)
    }

    /// Picks already made on the open card grant.
    #[getter]
    fn grant_picked(&self) -> i64 {
        self.driver.grant_picked()
    }

    #[setter]
    fn set_grant_picked(&mut self, n: i64) {
        self.driver.set_grant_picked(n);
    }

    /// Apply `action` (a run-action dict; `kind` `"run"` or `"combat"`, as
    /// a peek names it) to `rm` with the env's bookkeeping. Returns the
    /// engine's result string.
    ///
    /// Raises:
    ///     ValueError: an unknown `kind`, or the engine/parser refused it.
    #[pyo3(signature = (rm, action, kind = "run", strict = true))]
    fn apply(
        &mut self,
        rm: &mut PyRunManager,
        action: &Bound<'_, PyAny>,
        kind: &str,
        strict: bool,
    ) -> PyResult<&'static str> {
        let action: Value = pythonize::depythonize(action)
            .map_err(|e| PyValueError::new_err(format!("apply: bad action: {e}")))?;
        let kind = match kind {
            "run" => ApplyKind::Run { strict },
            "combat" => ApplyKind::Combat,
            other => {
                return Err(PyValueError::new_err(format!(
                    "apply: unknown kind {other:?} (expected \"run\" or \"combat\")"
                )))
            }
        };
        self.driver
            .apply(&mut rm.inner, &action, kind)
            .map_err(PyValueError::new_err)
    }

    /// Start the tokenizer cache over (a new run on the same state).
    fn begin_run(&mut self) {
        self.cache.begin_run();
    }
}

/// The campaign run the student trained on for `seed` (Ironclad, v0.111.0,
/// Neow start, rolled act 1, agent mode, interactive potion swap), at
/// `ascension` (default: the training one). For tests and parity checks.
#[pyfunction]
#[pyo3(signature = (seed, ascension = None))]
pub fn e2e_new_run(seed: i64, ascension: Option<u8>) -> PyResult<PyRunManager> {
    if !(0..1_i64 << 31).contains(&seed) {
        return Err(PyValueError::new_err(format!(
            "seed {seed} outside [0, 2**31)"
        )));
    }
    let rm = sts2_e2e::env::new_run_at(seed, ascension.unwrap_or(sts2_e2e::env::ASCENSION));
    Ok(PyRunManager::from_inner(rm))
}

/// The student plays `seed` greedily from the start on a fresh campaign run
/// (at most `max_decisions` decisions) — the `examples/play.rs` loop, for a
/// Python-side check that the binding plays exactly the native env.
/// `{won, outcome, decisions, chosen, error, floor, act}`.
#[pyfunction]
#[pyo3(signature = (student, seed, max_decisions = 6000))]
pub fn e2e_selfplay<'py>(
    py: Python<'py>,
    student: &PyE2eStudent,
    seed: i64,
    max_decisions: usize,
) -> PyResult<Bound<'py, PyAny>> {
    use sts2_e2e::env::{E2eEnv, Step};
    if !(0..1_i64 << 31).contains(&seed) {
        return Err(PyValueError::new_err(format!(
            "seed {seed} outside [0, 2**31)"
        )));
    }
    let net = Arc::clone(&student.net);
    let out = py.allow_threads(move || {
        let mut env = E2eEnv::over_run(sts2_e2e::env::new_run(seed), seed);
        let mut cache = TokCache::new();
        let mut chosen: Vec<usize> = Vec::new();
        let mut step = env.reset();
        loop {
            match step {
                Step::Terminal(t) => {
                    break json!({
                        "won": t.won, "outcome": t.outcome, "error": t.error,
                        "floor": t.floor, "act": t.act,
                        "decisions": chosen.len(), "chosen": chosen,
                    })
                }
                Step::Decision(d) => {
                    if chosen.len() >= max_decisions {
                        break json!({"won": false, "outcome": "stopped", "error": null,
                                     "decisions": chosen.len(), "chosen": chosen});
                    }
                    let class = match tokens::encode_for(&net, &d, env.rm(), &mut cache)
                        .and_then(|row| net.try_logits(&row.into()))
                    {
                        Ok(logits) => sts2_e2e::net::argmax(&logits),
                        Err(e) => {
                            break json!({"won": false, "outcome": "error", "error": e,
                                         "decisions": chosen.len(), "chosen": chosen})
                        }
                    };
                    chosen.push(class);
                    step = env.step(class);
                }
            }
        }
    });
    value_to_py(py, &out)
}

/// A tokenized row as `{field: bytes}` (little-endian, row-major; `cont` and
/// `pool_w` are float16 bit patterns) plus `n_tok`, `sctx_lo`, `n_sctx`,
/// `dtype`, `is_combat`.
pub(crate) fn tokrow_dict<'py>(
    py: Python<'py>,
    r: &tokens::TokRow,
) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    fn le16<T: Copy>(v: &[T], f: impl Fn(T) -> [u8; 2]) -> Vec<u8> {
        v.iter().flat_map(|&x| f(x)).collect()
    }
    out.set_item("cat", PyBytes::new(py, &le16(&r.cat, i16::to_le_bytes)))?;
    out.set_item("cont", PyBytes::new(py, &le16(&r.cont, u16::to_le_bytes)))?;
    out.set_item("sec", PyBytes::new(py, &r.sec))?;
    out.set_item("tok_flags", PyBytes::new(py, &r.tok_flags))?;
    out.set_item(
        "mem_tok",
        PyBytes::new(py, &le16(&r.mem_tok, u16::to_le_bytes)),
    )?;
    out.set_item(
        "mem_class",
        PyBytes::new(py, &le16(&r.mem_class, u16::to_le_bytes)),
    )?;
    out.set_item(
        "cls_tok",
        PyBytes::new(py, &le16(&r.cls_tok, u16::to_le_bytes)),
    )?;
    out.set_item("cls_kind", PyBytes::new(py, &r.cls_kind))?;
    out.set_item(
        "pool_tok",
        PyBytes::new(py, &le16(&r.pool_tok, u16::to_le_bytes)),
    )?;
    out.set_item(
        "pool_vid",
        PyBytes::new(py, &le16(&r.pool_vid, u16::to_le_bytes)),
    )?;
    out.set_item(
        "pool_w",
        PyBytes::new(py, &le16(&r.pool_w, u16::to_le_bytes)),
    )?;
    out.set_item("pcat", PyBytes::new(py, &le16(&r.pcat, i16::to_le_bytes)))?;
    out.set_item("pcont", PyBytes::new(py, &le16(&r.pcont, u16::to_le_bytes)))?;
    out.set_item("psec", PyBytes::new(py, &r.psec))?;
    out.set_item(
        "ppool_tok",
        PyBytes::new(py, &le16(&r.ppool_tok, u16::to_le_bytes)),
    )?;
    out.set_item(
        "ppool_vid",
        PyBytes::new(py, &le16(&r.ppool_vid, u16::to_le_bytes)),
    )?;
    out.set_item(
        "ppool_w",
        PyBytes::new(py, &le16(&r.ppool_w, u16::to_le_bytes)),
    )?;
    out.set_item("n_tok", r.n_tok())?;
    out.set_item("sctx_lo", r.sctx_lo)?;
    out.set_item("n_sctx", r.n_sctx)?;
    out.set_item("dtype", r.dtype)?;
    out.set_item("is_combat", r.is_combat)?;
    Ok(out)
}

/// [`tokrow_dict`]'s inverse for the fields the net reads: the policy row and
/// the PRIV fields (an absent PRIV field is empty).
fn value_row(row: &Bound<'_, PyDict>) -> PyResult<ValueRow> {
    let bytes = |key: &str, required: bool| -> PyResult<Vec<u8>> {
        match row.get_item(key)? {
            Some(v) => Ok(v
                .downcast::<PyBytes>()
                .map_err(|_| PyValueError::new_err(format!("row: {key} is not bytes")))?
                .as_bytes()
                .to_vec()),
            None if required => Err(PyValueError::new_err(format!("row: no field {key:?}"))),
            None => Ok(Vec::new()),
        }
    };
    fn le16<T>(key: &str, b: &[u8], f: impl Fn([u8; 2]) -> T) -> PyResult<Vec<T>> {
        let (pairs, rest) = b.as_chunks::<2>();
        if !rest.is_empty() {
            return Err(PyValueError::new_err(format!(
                "row: {key} has an odd byte count"
            )));
        }
        Ok(pairs.iter().map(|c| f(*c)).collect())
    }
    let u16s = |key: &str, required: bool| le16(key, &bytes(key, required)?, u16::from_le_bytes);
    let i16s = |key: &str, required: bool| le16(key, &bytes(key, required)?, i16::from_le_bytes);
    let is_combat = row
        .get_item("is_combat")?
        .ok_or_else(|| PyValueError::new_err("row: no field \"is_combat\""))?
        .extract::<bool>()?;
    Ok(ValueRow {
        policy: PolicyRow {
            cat: i16s("cat", true)?,
            cont: u16s("cont", true)?,
            sec: bytes("sec", true)?,
            tok_flags: bytes("tok_flags", true)?,
            cls_tok: u16s("cls_tok", true)?,
            cls_kind: bytes("cls_kind", true)?,
            pool_tok: u16s("pool_tok", true)?,
            pool_vid: u16s("pool_vid", true)?,
            pool_w: u16s("pool_w", true)?,
            is_combat,
        },
        pcat: i16s("pcat", false)?,
        pcont: u16s("pcont", false)?,
        psec: bytes("psec", false)?,
        ppool_tok: u16s("ppool_tok", false)?,
        ppool_vid: u16s("ppool_vid", false)?,
        ppool_w: u16s("ppool_w", false)?,
    })
}
