//! Forward of `ppo.e2e.net.E2ENet` (see the crate docs): the policy, and the
//! value module when the weights carry it.
//!
//! Plain fp32 Rust, batch size one, no ML crate: [`E2eNet::from_bytes`] loads
//! an `.e2ew` file (`ppo.e2e.export_wb weights`) and [`E2eNet::logits`] runs
//! `E2ENet.policy(to_batch(row))` on one [`PolicyRow`].
//!
//! Every shipped `.e2ew` holds the policy half alone. The value half
//! (`priv_id_gain` and `value.*`: the critic's `v_combat` and `v_run`) comes
//! either in the same file (`export_wb weights --value with`) or in a
//! value-only file (`--value only`, header `"part": "value"`) that
//! [`E2eNet::attach_value`] adds to a loaded policy net. With it,
//! [`E2eNet::values`] runs `E2ENet.forward(to_batch(row))`'s `v_combat` and
//! `v_run` on one [`ValueRow`] (the policy row plus its PRIV tokens), and
//! [`E2eNet::logits_values`] returns the logits from the same trunk pass.
//!
//! The policy forward, in `net.py`'s terms:
//!
//! - `to_batch`/`_index`: tokens flagged `TF_HIDDEN` are dropped; the class
//!   representatives (`cls_tok`) and pooled tokens (`pool_tok`) are remapped to
//!   positions among the visible tokens. At B=1 there is no padding, so every
//!   visible token is a key.
//! - `embed`/`_lookups`: section embedding + the four ID columns (shared ID
//!   table times a per-column gain) + the small-column `embedding_bag` (absent
//!   value -> row 0, i.e. nothing) + for a pooled token the weighted mean of its
//!   entries' ID rows (times `pool_gain`) and prior rows, the weight sum clamped
//!   to at least 1 (a sparse sum here, not the dense `[J, 4096]` matmul) + the
//!   numeric stem `Linear(SiLU(Linear(symlog([cont; prior]))))`, where `prior`
//!   is the content-prior row of `X_ID_MAIN`.
//! - `Block.forward` x `n_layers`: pre-norm RMSNorm, multi-head attention
//!   (scale `1/sqrt(head_dim)`), RMSNorm, SwiGLU, no biases. The last block
//!   runs its queries and MLP only at the tokens the heads read
//!   (`Block.forward_query`).
//! - final RMSNorm, then `PolicyHead` (`is_combat` picks combat or OOC):
//!   `out(SiLU(opt(h_opt) + kind(e_kind) + state(h_STATE)))`, `h_STATE` = token 0.
//!
//! The value forward (`E2ENet.forward`, `ValueModule.forward`):
//!
//! - the trunk with its last block run at EVERY token: the value module reads
//!   the whole residual stream (before the final norm), so it cannot take the
//!   policy's shortcut.
//! - the PRIV tokens through the same `embed`, with `priv_id_gain` in place of
//!   `id_gain`; a PRIV pool entry's token counts among the PRIV tokens.
//! - `value.blocks` over `[residual stream; PRIV embeddings]`, the last one
//!   with token 0 as its only query (`Block.forward_first`), then
//!   `value.norm` and the two `Linear(dim, 1)` heads at token 0.
//!
//! Linear weights are packed into 8-column panels at load, and every matmul
//! keeps a 4-token x 8-output tile in registers while it streams a panel:
//! plain loops LLVM vectorises (SSE/AVX natively, simd128 on wasm).

// Linear-algebra code: `x`, `w`, `y`, `t`, `n`, `d` read better than long names.
#![allow(clippy::many_single_char_names)]

use std::fmt;

use serde::Deserialize;

/// File magic of an `.e2ew` weight file.
pub const MAGIC: &[u8; 4] = b"E2EW";
/// The only `.e2ew` version this loader reads.
pub const VERSION: u32 = 1;
/// Header `part` of a policy-only file (also what an absent `part` means).
pub const PART_POLICY: &str = "policy";
/// Header `part` of a file with the policy and the value half.
pub const PART_BOTH: &str = "policy+value";
/// Header `part` of a value-only file ([`E2eNet::attach_value`]).
pub const PART_VALUE: &str = "value";

// ── f16 ───────────────────────────────────────────────────────────────────

/// Exact IEEE binary16 -> binary32 widening of the bit pattern `h`.
#[inline]
pub fn f16_to_f32(h: u16) -> f32 {
    let sign = u32::from(h >> 15) << 31;
    let exp = u32::from((h >> 10) & 0x1f);
    let man = u32::from(h & 0x3ff);
    let bits = if exp == 0 {
        if man == 0 {
            sign
        } else {
            // Subnormal: man * 2^-24, exact in f32.
            let v = man as f32 * (1.0 / 16_777_216.0);
            return if sign == 0 { v } else { -v };
        }
    } else if exp == 0x1f {
        sign | 0x7f80_0000 | (man << 13)
    } else {
        sign | ((exp + 112) << 23) | (man << 13)
    };
    f32::from_bits(bits)
}

/// IEEE binary32 -> binary16 bit pattern, round to nearest even (numpy's
/// `astype(np.float16)`); for producers of [`PolicyRow`]'s f16 fields.
pub fn f32_to_f16(x: f32) -> u16 {
    let b = x.to_bits();
    let sign = ((b >> 16) & 0x8000) as u16;
    let exp = ((b >> 23) & 0xff) as i32;
    let man = b & 0x007f_ffff;
    if exp == 0xff {
        // Inf / NaN (a NaN stays a quiet NaN).
        return sign
            | 0x7c00
            | if man == 0 {
                0
            } else {
                0x200 | (man >> 13) as u16
            };
    }
    let e = exp - 127 + 15;
    if e >= 0x1f {
        return sign | 0x7c00;
    }
    if e <= 0 {
        // Subnormal or zero in f16.
        if e < -10 {
            return sign;
        }
        let m = man | 0x0080_0000;
        let shift = (14 - e) as u32;
        let half = 1u32 << (shift - 1);
        let rem = m & ((1u32 << shift) - 1);
        let mut r = m >> shift;
        if rem > half || (rem == half && (r & 1) == 1) {
            r += 1;
        }
        return sign | r as u16;
    }
    let mut r = ((e as u32) << 10) | (man >> 13);
    let rem = man & 0x1fff;
    if rem > 0x1000 || (rem == 0x1000 && (r & 1) == 1) {
        r += 1; // may carry into the exponent (up to inf): still correct
    }
    sign | r as u16
}

// ── header ────────────────────────────────────────────────────────────────

/// `net` of the header: `ppo.e2e.net.NetConfig` (the sizes the forward reads).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct NetDims {
    pub dim: usize,
    pub n_layers: usize,
    pub n_heads: usize,
    pub ffn: usize,
    pub num_hidden: usize,
    pub head_hidden: usize,
    /// Blocks of the value module; read only when the file carries one.
    #[serde(default)]
    pub value_layers: Option<usize>,
}

/// `layout` of the header: the parts of `ppo.e2e.net.Layout` the forward reads.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct LayoutHeader {
    pub n_cat: usize,
    pub n_cont: usize,
    pub n_prior: usize,
    pub vocab_rows: usize,
    pub n_section: usize,
    pub n_kind: usize,
    pub cat_absent: Vec<i64>,
    pub id_cols: Vec<usize>,
    pub main_col: usize,
    pub small_cols: Vec<usize>,
    pub small_sizes: Vec<usize>,
    pub small_absent: Vec<i64>,
    pub small_offsets: Vec<usize>,
    pub tf_hidden: u8,
    pub rmsnorm_eps: f32,
}

#[derive(Debug, Clone, Deserialize)]
struct TensorEntry {
    name: String,
    shape: Vec<usize>,
    offset: usize,
}

/// The `.e2ew` JSON header (stamps, net config, layout).
#[derive(Debug, Clone, Deserialize)]
pub struct E2ewHeader {
    pub format: String,
    #[serde(default)]
    pub source: Option<String>,
    #[serde(default)]
    pub source_sha256: Option<String>,
    pub net: NetDims,
    #[serde(default)]
    pub schema_sha256: Option<String>,
    #[serde(default)]
    pub vocab_sha256: Option<String>,
    #[serde(default)]
    pub prior_sha256: Option<String>,
    #[serde(default)]
    pub game_version: Option<String>,
    /// The game mode the net trained on when it is not standard (`"dread"`);
    /// absent for a standard net.
    #[serde(default)]
    pub game_mode: Option<String>,
    #[serde(default)]
    pub variant: Option<String>,
    #[serde(default)]
    pub filled: Option<Vec<String>>,
    /// Which half of the net the file holds: absent or [`PART_POLICY`] (every
    /// shipped file), [`PART_BOTH`], or [`PART_VALUE`] (a value-only file,
    /// for [`E2eNet::attach_value`]).
    #[serde(default)]
    pub part: Option<String>,
    pub layout: LayoutHeader,
    /// The display-only win probe fitted on this student's `h_STATE` (GH
    /// #1222), when the file carries one: tensors `probe.l1`, `probe.l2`,
    /// `probe.out` (`ppo.e2e.probe.Probe`).
    #[serde(default)]
    pub probe: Option<ProbeHeader>,
    tensors: Vec<TensorEntry>,
    data_bytes: usize,
}

/// `probe` of the header: `ppo.e2e.probe.Probe`'s config and provenance.
#[derive(Debug, Clone, Deserialize)]
pub struct ProbeHeader {
    pub format: String,
    pub hidden: usize,
    /// The HP-loss quantile levels, ascending (`QUANTILES`).
    pub quantiles: Vec<f32>,
    /// HP units per output unit (`Probe.HP_SCALE`).
    pub hp_scale: f32,
    /// Where the probe came from (training panel, calibration read).
    #[serde(default)]
    pub meta: serde_json::Value,
}

/// The probe's read of one state, all "if the student plays on from here".
#[derive(Debug, Clone, PartialEq)]
pub struct Estimate {
    /// P(win the run).
    pub p_run: f32,
    /// P(win the current fight); `None` outside a fight.
    pub p_fight: Option<f32>,
    /// HP the current fight costs, at each of `quantiles` (end-of-fight heals
    /// included, a death counts as all current HP); empty outside a fight.
    pub hp_loss: Vec<f32>,
    /// The quantile levels of `hp_loss`.
    pub quantiles: Vec<f32>,
}

impl Estimate {
    /// The JSON the workbench and the mod read: `{p_run, p_fight, hp_loss:
    /// {q10, q25, q50, q75, q90} | null, hp_now}`. With `hp_now`, every HP
    /// quantile is clamped to it (a fight cannot cost more HP than there is).
    pub fn to_json(&self, hp_now: Option<i64>) -> serde_json::Value {
        let hp = if self.hp_loss.is_empty() {
            serde_json::Value::Null
        } else {
            let mut m = serde_json::Map::new();
            for (q, v) in self.quantiles.iter().zip(&self.hp_loss) {
                let v = hp_now.map_or(*v, |h| v.min(h as f32));
                m.insert(
                    format!("q{}", (q * 100.0).round() as i64),
                    serde_json::json!((f64::from(v) * 10.0).round() / 10.0),
                );
            }
            serde_json::Value::Object(m)
        };
        serde_json::json!({
            "p_run": self.p_run,
            "p_fight": self.p_fight,
            "hp_loss": hp,
            "hp_now": hp_now,
        })
    }
}

/// [`E2eNet::evaluate`]'s output: the policy logits and, when the weights
/// carry a probe, its estimate.
#[derive(Debug, Clone)]
pub struct Eval {
    pub logits: Vec<f32>,
    pub estimate: Option<Estimate>,
}

/// `ppo.e2e.probe.Probe`: `h -> SiLU(l1) -> SiLU(l2) -> out`, out =
/// `[run logit, fight logit, hp base, hp deltas...]`.
struct Probe {
    l1: Linear,
    l2: Linear,
    /// `out`: `[2 + n_q, hidden]` row-major, plain dot products (too few
    /// outputs for the packed [`Linear`]).
    out_w: Vec<f32>,
    out_b: Vec<f32>,
    quantiles: Vec<f32>,
    hp_scale: f32,
}

impl Probe {
    fn estimate(&self, h: &[f32], is_combat: bool) -> Estimate {
        let mut a = vec![0.0f32; self.l1.n_out];
        self.l1.forward(h, 1, &mut a);
        for v in &mut a {
            *v = silu(*v);
        }
        let mut b = vec![0.0f32; self.l2.n_out];
        self.l2.forward(&a, 1, &mut b);
        for v in &mut b {
            *v = silu(*v);
        }
        let hid = b.len();
        let o: Vec<f32> = self
            .out_b
            .iter()
            .enumerate()
            .map(|(k, &bias)| dot(&b, &self.out_w[k * hid..(k + 1) * hid]) + bias)
            .collect();
        let sigmoid = |x: f32| 1.0 / (1.0 + (-x).exp());
        let (p_fight, hp_loss) = if is_combat {
            let mut q = Vec::with_capacity(self.quantiles.len());
            let mut acc = o[2];
            q.push(acc * self.hp_scale);
            for &dv in &o[3..] {
                acc += softplus(dv);
                q.push(acc * self.hp_scale);
            }
            (Some(sigmoid(o[1])), q)
        } else {
            (None, Vec::new())
        };
        Estimate {
            p_run: sigmoid(o[0]),
            p_fight,
            hp_loss,
            quantiles: self.quantiles.clone(),
        }
    }
}

/// torch's `F.softplus` (beta 1, threshold 20).
fn softplus(x: f32) -> f32 {
    if x > 20.0 {
        x
    } else {
        x.exp().ln_1p()
    }
}

// ── the input row ─────────────────────────────────────────────────────────

/// The policy fields of one decision row (a `ppo.e2e.contracts` row batch
/// with one row), exactly as the tokenizer writes them. `T = sec.len()`
/// tokens; `cat` and `cont` are row-major `[T, n_cat]` / `[T, n_cont]`; `A =
/// cls_tok.len()` merged classes; `P = pool_tok.len()` pool entries.
///
/// The f16 fields (`cont`, `pool_w`) hold IEEE binary16 bit patterns, as the
/// row batch does (`np.float16`); [`f32_to_f16`] produces them from f32.
/// Token indices (`cls_tok`, `pool_tok`) count ALL tokens, hidden ones
/// included: the forward drops `TF_HIDDEN` tokens and remaps them itself.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct PolicyRow {
    /// `[T, n_cat]` categorical columns (int16).
    pub cat: Vec<i16>,
    /// `[T, n_cont]` continuous columns, f16 bits.
    pub cont: Vec<u16>,
    /// `[T]` section of each token.
    pub sec: Vec<u8>,
    /// `[T]` token flags (`TF_HIDDEN` tokens are dropped).
    pub tok_flags: Vec<u8>,
    /// `[A]` token index of each merged class's representative.
    pub cls_tok: Vec<u16>,
    /// `[A]` action kind of each class.
    pub cls_kind: Vec<u8>,
    /// `[P]` token index of each pool entry's pooled token.
    pub pool_tok: Vec<u16>,
    /// `[P]` vocabulary id of each pool entry (`1..vocab_rows`).
    pub pool_vid: Vec<u16>,
    /// `[P]` weight of each pool entry, f16 bits.
    pub pool_w: Vec<u16>,
    /// Row scalar `is_combat`: picks the combat or the OOC policy head.
    pub is_combat: bool,
}

/// One decision row for the value forward ([`E2eNet::values`]): the policy
/// row plus the row's privileged (PRIV) tokens, as the tokenizer writes them
/// with `priv` on. `N = psec.len()` PRIV tokens (none is fine); `pcat` and
/// `pcont` are row-major `[N, n_cat]` / `[N, n_cont]`; `Q = ppool_tok.len()`
/// PRIV pool entries. No PRIV token is ever hidden.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct ValueRow {
    /// The honest tokens, classes and pools: what the policy reads.
    pub policy: PolicyRow,
    /// `[N, n_cat]` categorical columns of the PRIV tokens (int16).
    pub pcat: Vec<i16>,
    /// `[N, n_cont]` continuous columns of the PRIV tokens, f16 bits.
    pub pcont: Vec<u16>,
    /// `[N]` section of each PRIV token.
    pub psec: Vec<u8>,
    /// `[Q]` index AMONG THE PRIV TOKENS of each PRIV pool entry's token.
    pub ppool_tok: Vec<u16>,
    /// `[Q]` vocabulary id of each PRIV pool entry (`1..vocab_rows`).
    pub ppool_vid: Vec<u16>,
    /// `[Q]` weight of each PRIV pool entry, f16 bits.
    pub ppool_w: Vec<u16>,
}

/// [`E2eNet::values`]'s output: the critic's two heads at this state, as
/// `E2ENet.forward`'s `v_combat` and `v_run` (fp32, the heads' raw outputs).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Values {
    /// `V_combat`: the learner's value target on combat rows.
    pub v_combat: f32,
    /// `V_run`: the run value, its target on out-of-combat rows.
    pub v_run: f32,
}

// ── weights ───────────────────────────────────────────────────────────────

/// A `Linear`, its weight packed as `TILE_C`-column panels: panel `p` holds
/// `W[p*C..(p+1)*C, :]` transposed, `[in, C]` contiguous, so a matmul streams
/// one panel (a few KB, L1-resident) per output tile.
struct Linear {
    wt: Vec<f32>,
    bias: Option<Vec<f32>>,
    n_in: usize,
    n_out: usize,
}

struct Block {
    n1: Vec<f32>,
    qkv: Linear,
    out: Linear,
    n2: Vec<f32>,
    /// `w1` and `v` as one `[in, 2*ffn]` linear: outputs `0..ffn` are `w1`,
    /// `ffn..2*ffn` are `v`.
    w1v: Linear,
    w2: Linear,
}

struct Head {
    opt: Linear,
    state: Linear,
    kind: Linear,
    out_w: Vec<f32>,
    out_b: f32,
}

/// `priv_id_gain` and `ppo.e2e.net.ValueModule`.
struct ValueHalf {
    /// `[4, d]`: the ID-column gains of PRIV tokens.
    priv_id_gain: Vec<f32>,
    blocks: Vec<Block>,
    norm: Vec<f32>,
    v_combat: (Vec<f32>, f32),
    v_run: (Vec<f32>, f32),
}

/// The e2e student, ready to run: the policy half and, when the weights
/// carry it, the value half.
pub struct E2eNet {
    header: E2ewHeader,
    d: usize,
    id_gain: Vec<f32>,
    pool_gain: Vec<f32>,
    prior: Vec<f32>,
    ids: Vec<f32>,
    small: Vec<f32>,
    sec: Vec<f32>,
    num_inp: Linear,
    num_out: Linear,
    blocks: Vec<Block>,
    norm: Vec<f32>,
    kind: Vec<f32>,
    head_combat: Head,
    head_ooc: Head,
    probe: Option<Probe>,
    value: Option<ValueHalf>,
}

impl fmt::Debug for E2eNet {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("E2eNet")
            .field("header", &self.header)
            .finish_non_exhaustive()
    }
}

struct Tensors<'a> {
    data: &'a [u8],
    entries: &'a [TensorEntry],
}

impl Tensors<'_> {
    fn get(&self, name: &str, shape: &[usize]) -> Result<Vec<f32>, String> {
        let e = self
            .entries
            .iter()
            .find(|e| e.name == name)
            .ok_or_else(|| format!("e2ew: missing tensor {name}"))?;
        if e.shape != shape {
            return Err(format!(
                "e2ew: tensor {name} has shape {:?}, expected {shape:?}",
                e.shape
            ));
        }
        let n: usize = shape.iter().product();
        let end = e
            .offset
            .checked_add(n * 4)
            .ok_or("e2ew: tensor offset overflow")?;
        let bytes = self
            .data
            .get(e.offset..end)
            .ok_or_else(|| format!("e2ew: tensor {name} lies outside the data"))?;
        let v: Vec<f32> = bytes
            .as_chunks::<4>()
            .0
            .iter()
            .map(|&c| f32::from_le_bytes(c))
            .collect();
        if v.iter().any(|x| !x.is_finite()) {
            return Err(format!("e2ew: tensor {name} has a non-finite value"));
        }
        Ok(v)
    }

    /// `nn.Linear` weight `[out, in]` (+ bias) as a packed [`Linear`].
    fn linear(&self, name: &str, n_in: usize, n_out: usize, bias: bool) -> Result<Linear, String> {
        let w = self.get(&format!("{name}.weight"), &[n_out, n_in])?;
        let bias = if bias {
            Some(self.get(&format!("{name}.bias"), &[n_out])?)
        } else {
            None
        };
        Linear::new(&w, bias, n_in, n_out).map_err(|e| format!("{name}: {e}"))
    }

    fn has(&self, name: &str) -> bool {
        self.entries.iter().any(|e| e.name == name)
    }

    /// A `ppo.e2e.net.Block` under `name` (`blocks.3`, `value.blocks.0`).
    fn block(&self, name: &str, d: usize, ffn: usize) -> Result<Block, String> {
        let w1 = self.get(&format!("{name}.w1.weight"), &[ffn, d])?;
        let v = self.get(&format!("{name}.v.weight"), &[ffn, d])?;
        let w1v = [w1, v].concat();
        Ok(Block {
            n1: self.get(&format!("{name}.n1.weight"), &[d])?,
            qkv: self.linear(&format!("{name}.qkv"), d, 3 * d, false)?,
            out: self.linear(&format!("{name}.out"), d, d, false)?,
            n2: self.get(&format!("{name}.n2.weight"), &[d])?,
            w1v: Linear::new(&w1v, None, d, 2 * ffn)?,
            w2: self.linear(&format!("{name}.w2"), ffn, d, false)?,
        })
    }

    /// A `Linear(d, 1)` as its weight row and bias.
    fn scalar_head(&self, name: &str, d: usize) -> Result<(Vec<f32>, f32), String> {
        Ok((
            self.get(&format!("{name}.weight"), &[1, d])?,
            self.get(&format!("{name}.bias"), &[1])?[0],
        ))
    }

    /// Whether the file carries any tensor of the value half.
    fn has_value(&self) -> bool {
        self.entries
            .iter()
            .any(|e| e.name == "priv_id_gain" || e.name.starts_with("value."))
    }

    /// The value half, sized by the header's `net`.
    fn value(&self, net: &NetDims) -> Result<ValueHalf, String> {
        let d = net.dim;
        let nb = net
            .value_layers
            .ok_or("e2ew: value tensors, but the header's net has no value_layers")?;
        if self.has(&format!("value.blocks.{nb}.n1.weight")) {
            return Err(format!(
                "e2ew: more value blocks than the header's value_layers ({nb})"
            ));
        }
        Ok(ValueHalf {
            priv_id_gain: self.get("priv_id_gain", &[4, d])?,
            blocks: (0..nb)
                .map(|i| self.block(&format!("value.blocks.{i}"), d, net.ffn))
                .collect::<Result<_, _>>()?,
            norm: self.get("value.norm.weight", &[d])?,
            v_combat: self.scalar_head("value.v_combat", d)?,
            v_run: self.scalar_head("value.v_run", d)?,
        })
    }

    fn head(&self, name: &str, d: usize, hh: usize) -> Result<Head, String> {
        Ok(Head {
            opt: self.linear(&format!("{name}.opt"), d, hh, true)?,
            state: self.linear(&format!("{name}.state"), d, hh, false)?,
            kind: self.linear(&format!("{name}.kind"), d, hh, false)?,
            out_w: self.get(&format!("{name}.out.weight"), &[1, hh])?,
            out_b: self.get(&format!("{name}.out.bias"), &[1])?[0],
        })
    }
}

/// The header and the tensor data of an `.e2ew` file: `b"E2EW" | u32 version
/// | u32 header_len | JSON | f32 LE data`. Checks the magic, the version, the
/// format and the data length.
fn parse(bytes: &[u8]) -> Result<(E2ewHeader, &[u8]), String> {
    if bytes.len() < 12 || &bytes[..4] != MAGIC {
        return Err("e2ew: bad magic".into());
    }
    let version = u32::from_le_bytes([bytes[4], bytes[5], bytes[6], bytes[7]]);
    if version != VERSION {
        return Err(format!(
            "e2ew: version {version}, this loader reads {VERSION}"
        ));
    }
    let hl = u32::from_le_bytes([bytes[8], bytes[9], bytes[10], bytes[11]]) as usize;
    let hb = bytes.get(12..12 + hl).ok_or("e2ew: truncated header")?;
    let header: E2ewHeader =
        serde_json::from_slice(hb).map_err(|e| format!("e2ew: header: {e}"))?;
    if header.format != "e2ew/1" {
        return Err(format!("e2ew: format {:?}", header.format));
    }
    let data = &bytes[12 + hl..];
    if data.len() != header.data_bytes {
        return Err(format!(
            "e2ew: {} data bytes, header says {}",
            data.len(),
            header.data_bytes
        ));
    }
    Ok((header, data))
}

impl E2eNet {
    /// Load an `.e2ew` file ([`parse`]'s framing). Checks the magic, the
    /// version, the data length, the layout's internal consistency and every
    /// tensor's shape against the header's net config and layout. The value
    /// half is loaded when the file carries it ([`E2eNet::has_value`]).
    ///
    /// # Errors
    ///
    /// A malformed file, or a value-only one (that goes to
    /// [`E2eNet::attach_value`]).
    pub fn from_bytes(bytes: &[u8]) -> Result<E2eNet, String> {
        let (header, data) = parse(bytes)?;
        match header.part.as_deref() {
            None | Some(PART_POLICY | PART_BOTH) => {}
            Some(PART_VALUE) => {
                return Err(
                    "e2ew: a value-only file (part \"value\"): load the policy file, \
                     then E2eNet::attach_value this one"
                        .into(),
                )
            }
            Some(other) => return Err(format!("e2ew: unknown part {other:?}")),
        }
        let (n, l) = (&header.net, &header.layout);
        let d = n.dim;
        if n.n_heads == 0 || d % n.n_heads != 0 {
            return Err(format!(
                "e2ew: dim {d} not divisible by n_heads {}",
                n.n_heads
            ));
        }
        let small_rows = 1 + l.small_sizes.iter().sum::<usize>();
        let ok_layout = l.id_cols.len() == 4
            && l.cat_absent.len() == l.n_cat
            && l.small_sizes.len() == l.small_cols.len()
            && l.small_absent.len() == l.small_cols.len()
            && l.small_offsets.len() == l.small_cols.len()
            && l.id_cols.iter().chain(&l.small_cols).all(|&c| c < l.n_cat)
            && l.main_col < l.n_cat
            && l.small_offsets
                .iter()
                .zip(&l.small_sizes)
                .all(|(&o, &s)| o >= 1 && o + s <= small_rows);
        if !ok_layout {
            return Err("e2ew: inconsistent layout".into());
        }
        let t = Tensors {
            data,
            entries: &header.tensors,
        };
        let stem_in = l.n_cont + l.n_prior;
        let mut blocks = Vec::with_capacity(n.n_layers);
        for i in 0..n.n_layers {
            blocks.push(t.block(&format!("blocks.{i}"), d, n.ffn)?);
        }
        let value = if header.part.as_deref() == Some(PART_BOTH) || t.has_value() {
            Some(t.value(n)?)
        } else {
            None
        };
        let net = E2eNet {
            d,
            id_gain: t.get("id_gain", &[4, d])?,
            pool_gain: t.get("pool_gain", &[d])?,
            prior: t.get("prior", &[l.vocab_rows, l.n_prior])?,
            ids: t.get("ids.weight", &[l.vocab_rows, d])?,
            small: t.get("small.weight", &[small_rows, d])?,
            sec: t.get("sec.weight", &[l.n_section, d])?,
            num_inp: t.linear("num.inp", stem_in, n.num_hidden, true)?,
            num_out: t.linear("num.out", n.num_hidden, d, true)?,
            blocks,
            norm: t.get("norm.weight", &[d])?,
            kind: t.get("kind.weight", &[l.n_kind, d])?,
            head_combat: t.head("head_combat", d, n.head_hidden)?,
            head_ooc: t.head("head_ooc", d, n.head_hidden)?,
            probe: match &header.probe {
                None => None,
                Some(p) => {
                    let nq = p.quantiles.len();
                    if nq == 0 || p.hidden == 0 || !p.hp_scale.is_finite() {
                        return Err("e2ew: probe header without quantiles or size".into());
                    }
                    Some(Probe {
                        l1: t.linear("probe.l1", d, p.hidden, true)?,
                        l2: t.linear("probe.l2", p.hidden, p.hidden, true)?,
                        out_w: t.get("probe.out.weight", &[2 + nq, p.hidden])?,
                        out_b: t.get("probe.out.bias", &[2 + nq])?,
                        quantiles: p.quantiles.clone(),
                        hp_scale: p.hp_scale,
                    })
                }
            },
            value,
            header,
        };
        Ok(net)
    }

    /// Add the value half from a value-only `.e2ew` (`ppo.e2e.export_wb
    /// weights --value only`) to this policy net.
    ///
    /// # Errors
    ///
    /// A malformed file; one that is not value-only; a net that already has
    /// a value half; a file exported from another checkpoint
    /// (`source_sha256`, when both files are stamped) or whose `net` sizes or
    /// `layout` differ from the policy file's. The net is unchanged then.
    pub fn attach_value(&mut self, bytes: &[u8]) -> Result<(), String> {
        let (h, data) = parse(bytes)?;
        if h.part.as_deref() != Some(PART_VALUE) {
            return Err(format!(
                "e2ew: attach_value wants a value-only file (part \"value\"), got part {:?}",
                h.part
            ));
        }
        if self.value.is_some() {
            return Err("e2e net: it already has a value half".into());
        }
        if let (Some(a), Some(b)) = (&self.header.source_sha256, &h.source_sha256) {
            if a != b {
                return Err(format!(
                    "e2ew: the value file is from another checkpoint \
                     (source_sha256 {b}, the policy file's is {a})"
                ));
            }
        }
        if h.net != self.header.net {
            return Err(format!(
                "e2ew: the value file's net {:?} is not the policy file's {:?}",
                h.net, self.header.net
            ));
        }
        if h.layout != self.header.layout {
            return Err("e2ew: the value file's layout is not the policy file's".into());
        }
        let t = Tensors {
            data,
            entries: &h.tensors,
        };
        self.value = Some(t.value(&h.net)?);
        Ok(())
    }

    /// Whether the weights carry the value half ([`E2eNet::values`]).
    #[must_use]
    pub fn has_value(&self) -> bool {
        self.value.is_some()
    }

    /// Whether the net's launch declared fill event `event` (the header's
    /// `filled`), e.g. "chars": its rows must then carry the event too
    /// ([`crate::tokens::TokCache::set_chars`]).
    #[must_use]
    pub fn fills(&self, event: &str) -> bool {
        self.header()
            .filled
            .as_ref()
            .is_some_and(|f| f.iter().any(|e| e == event))
    }

    /// The build whose tables the net reads: its header's `game_version`
    /// (v0.111.0 when unstamped). Hosts enter it (`build::Scope::enter`)
    /// around every step and row of a run this net plays.
    ///
    /// # Errors
    ///
    /// A stamp naming a build no e2e lane plays.
    pub fn build(&self) -> Result<sts2_core::GameVersion, String> {
        crate::build::resolve(self.header().game_version.as_deref())
    }

    /// The parsed header (stamps: `schema_sha256`, `vocab_sha256`,
    /// `prior_sha256`, `game_version`, `variant`, `filled`; net config; layout).
    pub fn header(&self) -> &E2ewHeader {
        &self.header
    }

    /// One fp32 logit per merged class (`row.cls_tok.len()`), as
    /// `E2ENet.policy(to_batch(row), bf16=False)[0, :n_classes]`. Panics on a
    /// malformed row; see [`E2eNet::try_logits`].
    pub fn logits(&self, row: &PolicyRow) -> Vec<f32> {
        self.try_logits(row).unwrap_or_else(|e| panic!("{e}"))
    }

    /// The greedy class: the first maximum of [`E2eNet::logits`] (torch's argmax).
    pub fn act_greedy(&self, row: &PolicyRow) -> usize {
        argmax(&self.logits(row))
    }

    /// [`E2eNet::logits`], with `to_batch`'s structural checks as errors.
    pub fn try_logits(&self, row: &PolicyRow) -> Result<Vec<f32>, String> {
        self.forward_row(row).map(|(logits, _)| logits)
    }

    /// Whether the weights carry a win probe ([`E2eNet::evaluate`] estimates).
    pub fn has_probe(&self) -> bool {
        self.probe.is_some()
    }

    /// The logits and, with a probe, its estimate of the state: one forward.
    pub fn evaluate(&self, row: &PolicyRow) -> Result<Eval, String> {
        let (logits, h) = self.forward_row(row)?;
        let estimate = self.probe.as_ref().map(|p| p.estimate(&h, row.is_combat));
        Ok(Eval { logits, estimate })
    }

    /// The probe's estimate from a given `h_STATE` (`[dim]`); `None` without
    /// a probe. For parity checks against `ppo.e2e.probe`.
    pub fn estimate_from_state(&self, h: &[f32], is_combat: bool) -> Option<Estimate> {
        self.probe.as_ref().map(|p| p.estimate(h, is_combat))
    }

    /// The forward: `(logits, h_STATE)`, `h_STATE` being the final-normed
    /// RUNCTX output (`[dim]`).
    fn forward_row(&self, row: &PolicyRow) -> Result<(Vec<f32>, Vec<f32>), String> {
        let out = self.forward_row_inner(row)?;
        crate::tokens::dump_pick(argmax(&out.0), out.0.len());
        Ok(out)
    }

    fn forward_row_inner(&self, row: &PolicyRow) -> Result<(Vec<f32>, Vec<f32>), String> {
        let ix = self.index(row)?;
        let n = ix.vis.len();
        let mut x = self.embed(&self.id_gain, &ix.toks(row))?;
        let all: Vec<usize> = (0..n).collect();
        let want = ix.want();
        let mut ws = Work::new(n, self.d, self.header.net.ffn);
        let nl = self.blocks.len();
        for (i, blk) in self.blocks.iter().enumerate() {
            let q = if i + 1 == nl { &want } else { &all };
            self.block(blk, &mut x, n, q, &mut ws);
        }
        Ok(self.heads(row, &x, &ix.cls_pos, &want))
    }

    /// `E2ENet.forward(to_batch(row), bf16=False)`'s `v_combat` and `v_run`
    /// for one row. About 1.5x the cost of [`E2eNet::logits`]: the trunk's
    /// last block runs at every token, then the value blocks.
    ///
    /// # Errors
    ///
    /// A net without a value half ([`E2eNet::has_value`]), or a malformed
    /// row (as [`E2eNet::try_logits`], and the same checks on the PRIV
    /// fields).
    pub fn values(&self, row: &ValueRow) -> Result<Values, String> {
        self.forward_value(row, false).map(|(_, v)| v)
    }

    /// [`E2eNet::try_logits`] and [`E2eNet::values`] of one row from one
    /// trunk pass (the logits are bit-identical to `try_logits`'). Unlike
    /// the policy entry points this does not write the pick to
    /// `STS2_E2E_ROW_DUMP`.
    ///
    /// # Errors
    ///
    /// As [`E2eNet::values`].
    pub fn logits_values(&self, row: &ValueRow) -> Result<(Vec<f32>, Values), String> {
        self.forward_value(row, true)
            .map(|(logits, v)| (logits.unwrap_or_default(), v))
    }

    fn forward_value(
        &self,
        row: &ValueRow,
        logits: bool,
    ) -> Result<(Option<Vec<f32>>, Values), String> {
        let Some(vh) = &self.value else {
            return Err(
                "e2e net: the weights carry no value half (see E2eNet::attach_value)".into(),
            );
        };
        let l = &self.header.layout;
        let d = self.d;
        let np = row.psec.len();
        if row.pcat.len() != np * l.n_cat || row.pcont.len() != np * l.n_cont {
            return Err("e2e row: pcat/pcont lengths disagree with psec".into());
        }
        if row.ppool_vid.len() != row.ppool_tok.len() || row.ppool_w.len() != row.ppool_tok.len() {
            return Err("e2e row: ppool_tok/ppool_vid/ppool_w lengths differ".into());
        }
        let ix = self.index(&row.policy)?;
        let n = ix.vis.len();
        let nz = n + np;
        let all: Vec<usize> = (0..nz).collect();
        let mut z = self.embed(&self.id_gain, &ix.toks(&row.policy))?;
        // The PRIV tokens: all visible, a pool entry's token counted among them.
        let e_priv = self
            .embed(
                &vh.priv_id_gain,
                &Toks {
                    cat: &row.pcat,
                    cont: &row.pcont,
                    sec: &row.psec,
                    vis: &all[..np],
                    newpos: &all[..np],
                    pool_tok: &row.ppool_tok,
                    pool_vid: &row.ppool_vid,
                    pool_w: &row.ppool_w,
                },
            )
            .map_err(|e| format!("{e} (PRIV tokens)"))?;

        // The trunk, its last block at every token: the value module reads
        // the whole residual stream.
        let mut ws = Work::new(nz, d, self.header.net.ffn);
        for blk in &self.blocks {
            self.block(blk, &mut z, n, &all[..n], &mut ws);
        }
        let logits = logits.then(|| self.heads(&row.policy, &z, &ix.cls_pos, &ix.want()).0);

        // `ValueModule.forward`: blocks over [stream; PRIV], the last with
        // RUNCTX as its only query, then the norm and the heads there.
        z.extend_from_slice(&e_priv);
        let nb = vh.blocks.len();
        for (i, blk) in vh.blocks.iter().enumerate() {
            let q = if i + 1 == nb { &all[..1] } else { &all[..] };
            self.block(blk, &mut z, nz, q, &mut ws);
        }
        let mut hs = vec![0.0f32; d];
        rmsnorm(&z[..d], &vh.norm, l.rmsnorm_eps, &mut hs);
        let values = Values {
            v_combat: dot(&hs, &vh.v_combat.0) + vh.v_combat.1,
            v_run: dot(&hs, &vh.v_run.0) + vh.v_run.1,
        };
        Ok((logits, values))
    }

    /// `to_batch`/`_index` on one row: its structural checks, the visible
    /// tokens and the classes' positions among them.
    fn index(&self, row: &PolicyRow) -> Result<Indexed, String> {
        let l = &self.header.layout;
        let nt = row.sec.len();
        if nt == 0 {
            return Err("e2e row: no tokens".into());
        }
        if row.cat.len() != nt * l.n_cat
            || row.cont.len() != nt * l.n_cont
            || row.tok_flags.len() != nt
        {
            return Err("e2e row: cat/cont/tok_flags lengths disagree with sec".into());
        }
        let na = row.cls_tok.len();
        if na == 0 || row.cls_kind.len() != na {
            return Err("e2e row: no classes, or cls_tok/cls_kind lengths differ".into());
        }
        let np = row.pool_tok.len();
        if row.pool_vid.len() != np || row.pool_w.len() != np {
            return Err("e2e row: pool_tok/pool_vid/pool_w lengths differ".into());
        }

        // Visible tokens and their positions (`_index`'s newpos).
        let mut newpos = vec![usize::MAX; nt];
        let mut vis = Vec::with_capacity(nt);
        for (g, &f) in row.tok_flags.iter().enumerate() {
            if f & l.tf_hidden == 0 {
                newpos[g] = vis.len();
                vis.push(g);
            }
        }
        if newpos[0] != 0 {
            return Err("e2e row: token 0 (RUNCTX) is hidden".into());
        }
        let mut cls_pos = Vec::with_capacity(na);
        for (&ct, &ck) in row.cls_tok.iter().zip(&row.cls_kind) {
            let p = *newpos
                .get(usize::from(ct))
                .ok_or("e2e row: class token outside the row")?;
            if p == usize::MAX {
                return Err("e2e row: a class representative is hidden".into());
            }
            if usize::from(ck) >= l.n_kind {
                return Err("e2e row: cls_kind outside its table".into());
            }
            cls_pos.push(p);
        }
        Ok(Indexed {
            vis,
            newpos,
            cls_pos,
        })
    }

    /// `E2ENet.embed` of the tokens `t` `[n, d]`, `gain` being the `[4, d]`
    /// ID-column gains (`id_gain`, or `priv_id_gain` for PRIV tokens): the
    /// lookups, the pools and the numeric stem.
    fn embed(&self, gain: &[f32], t: &Toks<'_>) -> Result<Vec<f32>, String> {
        let l = &self.header.layout;
        let d = self.d;
        let n = t.vis.len();
        let n_prior = l.n_prior;
        let stem_in = l.n_cont + n_prior;
        let mut x = vec![0.0f32; n * d];
        let mut stem = vec![0.0f32; n * stem_in];
        let mut bag = vec![0.0f32; d];
        for (p, &g) in t.vis.iter().enumerate() {
            let cat = &t.cat[g * l.n_cat..(g + 1) * l.n_cat];
            let xr = &mut x[p * d..(p + 1) * d];
            let s = usize::from(t.sec[g]);
            if s >= l.n_section {
                return Err("e2e row: section outside its table".into());
            }
            xr.copy_from_slice(&self.sec[s * d..(s + 1) * d]);
            for (k, &col) in l.id_cols.iter().enumerate() {
                let id = id_index(cat[col], l.vocab_rows)?;
                let e = &self.ids[id * d..(id + 1) * d];
                let gn = &gain[k * d..(k + 1) * d];
                for ((o, &a), &b) in xr.iter_mut().zip(e).zip(gn) {
                    *o += a * b;
                }
            }
            bag.fill(0.0);
            for (((&col, &size), &absent), &off) in l
                .small_cols
                .iter()
                .zip(&l.small_sizes)
                .zip(&l.small_absent)
                .zip(&l.small_offsets)
            {
                let v = i64::from(cat[col]);
                if v < 0 || v as usize >= size {
                    return Err(format!("e2e row: column {col} value {v} outside 0..{size}"));
                }
                if v == absent {
                    continue;
                }
                let r = v as usize + off;
                axpy(&mut bag, 1.0, &self.small[r * d..(r + 1) * d]);
            }
            axpy(xr, 1.0, &bag);
            let sr = &mut stem[p * stem_in..(p + 1) * stem_in];
            let cont = &t.cont[g * l.n_cont..(g + 1) * l.n_cont];
            for (o, &h) in sr[..l.n_cont].iter_mut().zip(cont) {
                *o = f16_to_f32(h);
            }
            let m = id_index(cat[l.main_col], l.vocab_rows)?;
            sr[l.n_cont..].copy_from_slice(&self.prior[m * n_prior..(m + 1) * n_prior]);
        }

        // Pools: per pooled token, the weighted mean of its entries.
        let np = t.pool_tok.len();
        let mut done = vec![false; n];
        let mut pe = vec![0.0f32; d];
        let mut pp = vec![0.0f32; n_prior];
        for i in 0..np {
            let pt = t.pool_tok[i];
            let p = *t
                .newpos
                .get(usize::from(pt))
                .ok_or("e2e row: pool token outside the row")?;
            if p == usize::MAX {
                return Err("e2e row: a pool entry's token is hidden".into());
            }
            if done[p] {
                continue;
            }
            done[p] = true;
            let mut w_sum = 0.0f32;
            pe.fill(0.0);
            pp.fill(0.0);
            for j in i..np {
                if t.pool_tok[j] != pt {
                    continue;
                }
                let vid = usize::from(t.pool_vid[j]);
                if vid == 0 || vid >= l.vocab_rows {
                    return Err("e2e row: pool_vid outside 1..vocab_rows".into());
                }
                let w = f16_to_f32(t.pool_w[j]);
                w_sum += w;
                axpy(&mut pe, w, &self.ids[vid * d..(vid + 1) * d]);
                axpy(&mut pp, w, &self.prior[vid * n_prior..(vid + 1) * n_prior]);
            }
            let w = w_sum.max(1.0);
            let xr = &mut x[p * d..(p + 1) * d];
            for ((o, &a), &g) in xr.iter_mut().zip(&pe).zip(&self.pool_gain) {
                *o += a / w * g;
            }
            let sr = &mut stem[p * stem_in + l.n_cont..(p + 1) * stem_in];
            for (o, &a) in sr.iter_mut().zip(&pp) {
                *o += a / w;
            }
        }

        // Numeric stem: symlog -> Linear -> SiLU -> Linear.
        for v in &mut stem {
            *v = if *v == 0.0 {
                0.0
            } else {
                v.signum() * v.abs().ln_1p()
            };
        }
        let mut hid = vec![0.0f32; n * self.num_inp.n_out];
        self.num_inp.forward_sparse(&stem, n, &mut hid);
        for v in &mut hid {
            *v = silu(*v);
        }
        let mut add = vec![0.0f32; n * d];
        self.num_out.forward(&hid, n, &mut add);
        axpy(&mut x, 1.0, &add);
        Ok(x)
    }

    /// The final norm and the policy head on the trunk's output `x` `[n, d]`,
    /// whose rows `want` (token 0 and the classes' tokens) are current:
    /// `(logits, h_STATE)`.
    fn heads(
        &self,
        row: &PolicyRow,
        x: &[f32],
        cls_pos: &[usize],
        want: &[usize],
    ) -> (Vec<f32>, Vec<f32>) {
        let d = self.d;
        let eps = self.header.layout.rmsnorm_eps;
        let mut hn = vec![0.0f32; x.len()];
        for &p in want {
            rmsnorm(
                &x[p * d..(p + 1) * d],
                &self.norm,
                eps,
                &mut hn[p * d..(p + 1) * d],
            );
        }
        let head = if row.is_combat {
            &self.head_combat
        } else {
            &self.head_ooc
        };
        let hh = head.opt.n_out;
        let mut s = vec![0.0f32; hh];
        head.state.forward(&hn[..d], 1, &mut s);
        let mut z = vec![0.0f32; hh];
        let mut zk = vec![0.0f32; hh];
        let mut out = Vec::with_capacity(cls_pos.len());
        for (&p, &ck) in cls_pos.iter().zip(&row.cls_kind) {
            let k = usize::from(ck);
            head.opt.forward(&hn[p * d..(p + 1) * d], 1, &mut z);
            head.kind
                .forward(&self.kind[k * d..(k + 1) * d], 1, &mut zk);
            for ((a, &b), &c) in z.iter_mut().zip(&zk).zip(&s) {
                *a = silu(*a + b + c);
            }
            out.push(dot(&z, &head.out_w) + head.out_b);
        }
        hn.truncate(d);
        (out, hn)
    }

    /// `Block.forward` (`q` = every token) or `Block.forward_query` (`q` a
    /// subset): updates rows `q` of `x` `[n, d]`; other rows go stale.
    fn block(&self, b: &Block, x: &mut [f32], n: usize, q: &[usize], ws: &mut Work) {
        let d = self.d;
        let eps = self.header.layout.rmsnorm_eps;
        let heads = self.header.net.n_heads;
        let hd = d / heads;
        let scale = 1.0 / (hd as f32).sqrt();
        let m = q.len();
        for t in 0..n {
            rmsnorm(
                &x[t * d..(t + 1) * d],
                &b.n1,
                eps,
                &mut ws.h[t * d..(t + 1) * d],
            );
        }
        b.qkv.forward(&ws.h[..n * d], n, &mut ws.qkv[..n * 3 * d]);
        let qkv = &ws.qkv;
        let att = &mut ws.att[..m * d];
        att.fill(0.0);
        let sc = &mut ws.scores[..n];
        for (r, &qi) in q.iter().enumerate() {
            for hix in 0..heads {
                let qo = qi * 3 * d + hix * hd;
                let qv = &qkv[qo..qo + hd];
                let mut mx = f32::NEG_INFINITY;
                for (j, s) in sc.iter_mut().enumerate() {
                    let ko = j * 3 * d + d + hix * hd;
                    *s = dot(qv, &qkv[ko..ko + hd]) * scale;
                    mx = mx.max(*s);
                }
                let mut sum = 0.0f32;
                for s in sc.iter_mut() {
                    *s = (*s - mx).exp();
                    sum += *s;
                }
                let inv = 1.0 / sum;
                let o = &mut att[r * d + hix * hd..r * d + (hix + 1) * hd];
                for (j, &s) in sc.iter().enumerate() {
                    let vo = j * 3 * d + 2 * d + hix * hd;
                    axpy(o, s * inv, &qkv[vo..vo + hd]);
                }
            }
        }
        // x[q] += out(att); h = n2(x[q]); x[q] += w2(silu(w1 h) * v h).
        b.out.forward(att, m, &mut ws.proj[..m * d]);
        for (r, &qi) in q.iter().enumerate() {
            let xr = &mut x[qi * d..(qi + 1) * d];
            axpy(xr, 1.0, &ws.proj[r * d..(r + 1) * d]);
            rmsnorm(xr, &b.n2, eps, &mut ws.h[r * d..(r + 1) * d]);
        }
        let f = b.w2.n_in;
        b.w1v.forward(&ws.h[..m * d], m, &mut ws.ffn[..m * 2 * f]);
        for r in 0..m {
            let (a, v) = ws.ffn[r * 2 * f..(r + 1) * 2 * f].split_at(f);
            for ((g, &a), &v) in ws.gate[r * f..(r + 1) * f].iter_mut().zip(a).zip(v) {
                *g = silu(a) * v;
            }
        }
        b.w2.forward(&ws.gate[..m * f], m, &mut ws.proj[..m * d]);
        for (r, &qi) in q.iter().enumerate() {
            axpy(
                &mut x[qi * d..(qi + 1) * d],
                1.0,
                &ws.proj[r * d..(r + 1) * d],
            );
        }
    }
}

/// [`E2eNet::index`]'s read of one row's honest tokens.
struct Indexed {
    /// Index of each visible token, in order.
    vis: Vec<usize>,
    /// Position among the visible tokens of every token (`usize::MAX`: hidden).
    newpos: Vec<usize>,
    /// Position of each class's representative.
    cls_pos: Vec<usize>,
}

impl Indexed {
    /// The row's honest tokens for [`E2eNet::embed`].
    fn toks<'a>(&'a self, row: &'a PolicyRow) -> Toks<'a> {
        Toks {
            cat: &row.cat,
            cont: &row.cont,
            sec: &row.sec,
            vis: &self.vis,
            newpos: &self.newpos,
            pool_tok: &row.pool_tok,
            pool_vid: &row.pool_vid,
            pool_w: &row.pool_w,
        }
    }

    /// The positions the policy heads read, ascending: token 0 and the
    /// classes' representatives.
    fn want(&self) -> Vec<usize> {
        let mut want: Vec<usize> = std::iter::once(0)
            .chain(self.cls_pos.iter().copied())
            .collect();
        want.sort_unstable();
        want.dedup();
        want
    }
}

/// The tokens one [`E2eNet::embed`] call reads: a row's honest tokens (the
/// hidden ones dropped) or its PRIV tokens.
struct Toks<'a> {
    /// `[_, n_cat]`, `[_, n_cont]` and `[_]` of every token, dropped or not.
    cat: &'a [i16],
    cont: &'a [u16],
    sec: &'a [u8],
    /// Index of each embedded token, in order.
    vis: &'a [usize],
    /// Position among `vis` of every token (`usize::MAX`: dropped).
    newpos: &'a [usize],
    /// The pool entries: each one's token (an index like `vis`' values), its
    /// vocabulary id and its f16 weight.
    pool_tok: &'a [u16],
    pool_vid: &'a [u16],
    pool_w: &'a [u16],
}

/// Per-forward scratch buffers, reused across layers.
struct Work {
    h: Vec<f32>,
    qkv: Vec<f32>,
    att: Vec<f32>,
    proj: Vec<f32>,
    ffn: Vec<f32>,
    gate: Vec<f32>,
    scores: Vec<f32>,
}

impl Work {
    fn new(n: usize, d: usize, ffn: usize) -> Work {
        Work {
            h: vec![0.0; n * d],
            qkv: vec![0.0; n * 3 * d],
            att: vec![0.0; n * d],
            proj: vec![0.0; n * d],
            ffn: vec![0.0; n * 2 * ffn],
            gate: vec![0.0; n * ffn],
            scores: vec![0.0; n],
        }
    }
}

fn id_index(v: i16, rows: usize) -> Result<usize, String> {
    match usize::try_from(v) {
        Ok(i) if i < rows => Ok(i),
        _ => Err(format!("e2e row: id {v} outside 0..{rows}")),
    }
}

/// Softmax in f64 (max-subtracted), as the workbench's `e2e::softmax`:
/// the class probabilities every host reports.
#[must_use]
pub fn softmax(logits: &[f32]) -> Vec<f64> {
    let m = logits.iter().copied().fold(f32::NEG_INFINITY, f32::max);
    let e: Vec<f64> = logits
        .iter()
        .map(|&x| (f64::from(x) - f64::from(m)).exp())
        .collect();
    let z: f64 = e.iter().sum();
    e.into_iter().map(|x| x / z).collect()
}

/// The index of the first maximum (torch's `argmax`); 0 for an empty slice.
pub fn argmax(v: &[f32]) -> usize {
    let mut best = 0;
    for (i, &x) in v.iter().enumerate() {
        if x > v[best] {
            best = i;
        }
    }
    best
}

#[inline]
fn silu(x: f32) -> f32 {
    x / (1.0 + (-x).exp())
}

#[inline]
fn axpy(y: &mut [f32], a: f32, x: &[f32]) {
    for (o, &v) in y.iter_mut().zip(x) {
        *o += a * v;
    }
}

/// Dot product with 16 independent accumulators (vectorisable).
#[inline]
fn dot(a: &[f32], b: &[f32]) -> f32 {
    const L: usize = 16;
    let mut acc = [0.0f32; L];
    let (ca, ra) = a.as_chunks::<L>();
    let (cb, rb) = b.as_chunks::<L>();
    for (x, y) in ca.iter().zip(cb) {
        for i in 0..L {
            acc[i] += x[i] * y[i];
        }
    }
    let mut s: f32 = acc.iter().sum();
    for (x, y) in ra.iter().zip(rb) {
        s += x * y;
    }
    s
}

/// `nn.RMSNorm`: `x * rsqrt(mean(x^2) + eps) * w`.
fn rmsnorm(x: &[f32], w: &[f32], eps: f32, out: &mut [f32]) {
    let ms = dot(x, x) / x.len() as f32;
    let r = 1.0 / (ms + eps).sqrt();
    for ((o, &a), &g) in out.iter_mut().zip(x).zip(w) {
        *o = a * r * g;
    }
}

/// Output columns per register tile of [`Linear::forward`].
const TILE_C: usize = 8;
/// Tokens per register tile of [`Linear::forward`].
const TILE_R: usize = 4;

impl Linear {
    /// From an `nn.Linear` weight `w` `[n_out, n_in]` (row-major) and bias.
    fn new(w: &[f32], bias: Option<Vec<f32>>, n_in: usize, n_out: usize) -> Result<Linear, String> {
        if !n_out.is_multiple_of(TILE_C) || w.len() != n_in * n_out {
            return Err(format!(
                "linear {n_out}x{n_in}: out not a multiple of {TILE_C}"
            ));
        }
        let mut wt = vec![0.0; w.len()];
        for o in 0..n_out {
            let (p, k) = (o / TILE_C, o % TILE_C);
            for i in 0..n_in {
                wt[p * n_in * TILE_C + i * TILE_C + k] = w[o * n_in + i];
            }
        }
        Ok(Linear {
            wt,
            bias,
            n_in,
            n_out,
        })
    }

    fn init(&self, n: usize, y: &mut [f32]) {
        for yr in y[..n * self.n_out].chunks_exact_mut(self.n_out) {
            match &self.bias {
                Some(b) => yr.copy_from_slice(b),
                None => yr.fill(0.0),
            }
        }
    }

    /// `y[n, out] = x[n, in] @ W^T (+ b)`, register-tiled: per weight panel,
    /// a `TILE_R` x `TILE_C` block of outputs accumulates over all inputs in
    /// registers, each step one `TILE_C` panel row and `TILE_R` inputs.
    fn forward(&self, x: &[f32], n: usize, y: &mut [f32]) {
        let (ni, no) = (self.n_in, self.n_out);
        debug_assert!(x.len() >= n * ni && y.len() >= n * no);
        self.init(n, y);
        for (p, panel) in self.wt.chunks_exact(ni * TILE_C).enumerate() {
            let j0 = p * TILE_C;
            let mut t = 0;
            while t + TILE_R <= n {
                let xs: [&[f32]; TILE_R] =
                    std::array::from_fn(|r| &x[(t + r) * ni..(t + r + 1) * ni]);
                let mut acc = [[0.0f32; TILE_C]; TILE_R];
                for (i, w) in panel.as_chunks::<TILE_C>().0.iter().enumerate() {
                    for r in 0..TILE_R {
                        let a = xs[r][i];
                        for k in 0..TILE_C {
                            acc[r][k] += a * w[k];
                        }
                    }
                }
                for (r, ar) in acc.iter().enumerate() {
                    let yr = &mut y[(t + r) * no + j0..(t + r) * no + j0 + TILE_C];
                    for (o, &a) in yr.iter_mut().zip(ar) {
                        *o += a;
                    }
                }
                t += TILE_R;
            }
            while t < n {
                let xr = &x[t * ni..(t + 1) * ni];
                let mut acc = [0.0f32; TILE_C];
                for (&a, w) in xr.iter().zip(panel.as_chunks::<TILE_C>().0) {
                    for k in 0..TILE_C {
                        acc[k] += a * w[k];
                    }
                }
                let yr = &mut y[t * no + j0..t * no + j0 + TILE_C];
                for (o, &a) in yr.iter_mut().zip(&acc) {
                    *o += a;
                }
                t += 1;
            }
        }
    }

    /// [`Linear::forward`] for mostly-zero inputs (the numeric stem's): only
    /// the non-zero inputs are visited. Skipping a zero input is exact (the
    /// weights are finite).
    fn forward_sparse(&self, x: &[f32], n: usize, y: &mut [f32]) {
        let (ni, no) = (self.n_in, self.n_out);
        self.init(n, y);
        let mut nz = Vec::with_capacity(ni);
        for t in 0..n {
            let xr = &x[t * ni..(t + 1) * ni];
            nz.clear();
            nz.extend(
                xr.iter()
                    .enumerate()
                    .filter(|(_, &a)| a != 0.0)
                    .map(|(i, &a)| (i, a)),
            );
            let yr = &mut y[t * no..(t + 1) * no];
            for (panel, yp) in self
                .wt
                .chunks_exact(ni * TILE_C)
                .zip(yr.as_chunks_mut::<TILE_C>().0)
            {
                let mut acc = [0.0f32; TILE_C];
                for &(i, a) in &nz {
                    let w = &panel[i * TILE_C..(i + 1) * TILE_C];
                    for k in 0..TILE_C {
                        acc[k] += a * w[k];
                    }
                }
                for (o, &a) in yp.iter_mut().zip(&acc) {
                    *o += a;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn f16_roundtrip_every_pattern() {
        for h in 0..=u16::MAX {
            let f = f16_to_f32(h);
            if f.is_nan() {
                assert!(f16_to_f32(f32_to_f16(f)).is_nan());
                continue;
            }
            assert_eq!(f32_to_f16(f), h, "pattern {h:#06x} -> {f}");
        }
    }

    #[test]
    fn f16_known_values() {
        assert_eq!(f16_to_f32(0x3c00), 1.0);
        assert_eq!(f16_to_f32(0xc000), -2.0);
        assert_eq!(f16_to_f32(0x7bff), 65504.0);
        assert_eq!(f16_to_f32(0x0001), 2f32.powi(-24));
        assert_eq!(f16_to_f32(17664), 5.0);
        // Round to nearest even: 1 + 2^-11 ties between 1 and 1 + 2^-10.
        assert_eq!(f32_to_f16(1.0 + 2f32.powi(-11)), 0x3c00);
        assert_eq!(f32_to_f16(1.0 + 3.0 * 2f32.powi(-11)), 0x3c02);
        assert_eq!(f32_to_f16(1e6), 0x7c00);
        assert_eq!(f32_to_f16(65520.0), 0x7c00);
        assert_eq!(f32_to_f16(2f32.powi(-26)), 0);
        assert_eq!(f32_to_f16(3.0 * 2f32.powi(-26)), 1);
    }

    #[test]
    fn from_bytes_rejects_bad_files() {
        let hdr = br#"{"format":"e2ew/1"}"#;
        let file = |magic: &[u8], version: u32| {
            let mut b = magic.to_vec();
            b.extend(version.to_le_bytes());
            b.extend((hdr.len() as u32).to_le_bytes());
            b.extend(hdr);
            b
        };
        assert!(E2eNet::from_bytes(b"E2E").unwrap_err().contains("magic"));
        assert!(E2eNet::from_bytes(&file(b"E2EX", 1))
            .unwrap_err()
            .contains("magic"));
        assert!(E2eNet::from_bytes(&file(b"E2EW", 2))
            .unwrap_err()
            .contains("version"));
        assert!(E2eNet::from_bytes(&file(b"E2EW", 1))
            .unwrap_err()
            .contains("header"));
    }

    /// A small random net as `.e2ew` bytes. A tensor's values depend on its
    /// name alone, so the parts of one `Tiny` shape are one net.
    #[derive(Clone, Copy)]
    struct Tiny {
        /// Header `part`; `None` writes a policy file as shipped.
        part: Option<&'static str>,
        sha: &'static str,
        value_layers: usize,
        n_kind: usize,
    }

    const TINY: Tiny = Tiny {
        part: None,
        sha: "a",
        value_layers: 2,
        n_kind: 3,
    };

    impl Tiny {
        fn bytes(self) -> Vec<u8> {
            const D: usize = 8;
            let mut names: Vec<(String, Vec<usize>)> = Vec::new();
            let mut add = |name: &str, shape: &[usize]| names.push((name.into(), shape.to_vec()));
            let block = |add: &mut dyn FnMut(&str, &[usize]), p: &str| {
                add(&format!("{p}.n1.weight"), &[D]);
                add(&format!("{p}.qkv.weight"), &[3 * D, D]);
                add(&format!("{p}.out.weight"), &[D, D]);
                add(&format!("{p}.n2.weight"), &[D]);
                add(&format!("{p}.w1.weight"), &[8, D]);
                add(&format!("{p}.v.weight"), &[8, D]);
                add(&format!("{p}.w2.weight"), &[D, 8]);
            };
            if self.part != Some(PART_VALUE) {
                add("id_gain", &[4, D]);
                add("pool_gain", &[D]);
                add("prior", &[7, 2]);
                add("ids.weight", &[7, D]);
                add("small.weight", &[6, D]);
                add("sec.weight", &[5, D]);
                add("num.inp.weight", &[8, 5]);
                add("num.inp.bias", &[8]);
                add("num.out.weight", &[D, 8]);
                add("num.out.bias", &[D]);
                add("norm.weight", &[D]);
                add("kind.weight", &[self.n_kind, D]);
                for h in ["head_combat", "head_ooc"] {
                    add(&format!("{h}.opt.weight"), &[8, D]);
                    add(&format!("{h}.opt.bias"), &[8]);
                    add(&format!("{h}.state.weight"), &[8, D]);
                    add(&format!("{h}.kind.weight"), &[8, D]);
                    add(&format!("{h}.out.weight"), &[1, 8]);
                    add(&format!("{h}.out.bias"), &[1]);
                }
                block(&mut add, "blocks.0");
                block(&mut add, "blocks.1");
            }
            if self.part.is_some_and(|p| p != PART_POLICY) {
                add("priv_id_gain", &[4, D]);
                for i in 0..self.value_layers {
                    block(&mut add, &format!("value.blocks.{i}"));
                }
                add("value.norm.weight", &[D]);
                for h in ["value.v_combat", "value.v_run"] {
                    add(&format!("{h}.weight"), &[1, D]);
                    add(&format!("{h}.bias"), &[1]);
                }
            }
            let mut data: Vec<u8> = Vec::new();
            let mut tensors = Vec::new();
            for (name, shape) in &names {
                tensors
                    .push(serde_json::json!({"name": name, "shape": shape, "offset": data.len()}));
                // An LCG seeded by the name: values in [-0.5, 0.5).
                let mut x = name
                    .bytes()
                    .fold(17u32, |a, b| a.wrapping_mul(31).wrapping_add(u32::from(b)));
                for _ in 0..shape.iter().product::<usize>() {
                    x = x.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                    let v = (x >> 8) as f32 / 16_777_216.0 - 0.5;
                    data.extend(v.to_le_bytes());
                }
            }
            let header = serde_json::json!({
                "format": "e2ew/1",
                "source_sha256": self.sha,
                "net": {
                    "dim": D, "n_layers": 2, "n_heads": 2, "ffn": 8, "num_hidden": 8,
                    "head_hidden": 8, "value_layers": self.value_layers,
                },
                "layout": {
                    "n_cat": 6, "n_cont": 3, "n_prior": 2, "vocab_rows": 7, "n_section": 5,
                    "n_kind": self.n_kind, "cat_absent": [0, 0, 0, 0, 0, 0],
                    "id_cols": [0, 1, 2, 3], "main_col": 0, "small_cols": [4, 5],
                    "small_sizes": [3, 2], "small_absent": [0, 0], "small_offsets": [1, 4],
                    "tf_hidden": 1, "rmsnorm_eps": f32::EPSILON,
                },
                "part": self.part,
                "tensors": tensors,
                "data_bytes": data.len(),
            })
            .to_string();
            let mut b = MAGIC.to_vec();
            b.extend(VERSION.to_le_bytes());
            b.extend((header.len() as u32).to_le_bytes());
            b.extend(header.bytes());
            b.extend(data);
            b
        }

        fn net(self) -> E2eNet {
            E2eNet::from_bytes(&self.bytes()).unwrap()
        }
    }

    /// `n` tokens of [`Tiny`]'s layout: `(cat, cont, sec)`.
    fn tiny_toks(n: usize, salt: usize) -> (Vec<i16>, Vec<u16>, Vec<u8>) {
        let cat = (0..n * 6)
            .map(|i| match i % 6 {
                4 => ((i + salt) % 3) as i16,
                5 => ((i / 6 + salt) % 2) as i16,
                _ => ((i * 5 + salt) % 7) as i16,
            })
            .collect();
        let cont = (0..n * 3)
            .map(|i| f32_to_f16(((i + salt) as f32 * 0.9).sin() * 3.0))
            .collect();
        let sec = (0..n).map(|i| ((i + salt) % 5) as u8).collect();
        (cat, cont, sec)
    }

    /// Five honest tokens (token 3 hidden, a pool on token 1, classes at
    /// tokens 2 and 4) and `n_priv` PRIV tokens, with a pool on PRIV token 1.
    fn tiny_row(n_priv: usize, ppool: bool) -> ValueRow {
        let (cat, cont, sec) = tiny_toks(5, 0);
        let (pcat, pcont, psec) = tiny_toks(n_priv, 3);
        let one = f32_to_f16(1.0);
        ValueRow {
            policy: PolicyRow {
                cat,
                cont,
                sec,
                tok_flags: vec![0, 0, 0, 1, 0],
                cls_tok: vec![4, 2],
                cls_kind: vec![1, 2],
                pool_tok: vec![1, 1],
                pool_vid: vec![3, 6],
                pool_w: vec![one, f32_to_f16(2.0)],
                is_combat: true,
            },
            pcat,
            pcont,
            psec,
            ppool_tok: if ppool { vec![1, 1, 1] } else { Vec::new() },
            ppool_vid: if ppool { vec![2, 4, 5] } else { Vec::new() },
            ppool_w: if ppool { vec![one; 3] } else { Vec::new() },
        }
    }

    #[test]
    fn value_half_in_the_file_or_attached() {
        let both = Tiny {
            part: Some(PART_BOTH),
            ..TINY
        }
        .net();
        let mut pol = TINY.net();
        assert!(both.has_value() && !pol.has_value());
        let rows = [tiny_row(0, false), tiny_row(3, false), tiny_row(3, true)];
        assert!(pol.values(&rows[1]).unwrap_err().contains("no value half"));
        let value = Tiny {
            part: Some(PART_VALUE),
            ..TINY
        };
        pol.attach_value(&value.bytes()).unwrap();
        assert!(pol.has_value());
        let mut seen = Vec::new();
        for row in &rows {
            let v = both.values(row).unwrap();
            assert!(v.v_combat.is_finite() && v.v_run.is_finite());
            assert_ne!(v.v_combat, v.v_run);
            assert_eq!(pol.values(row).unwrap(), v);
            // The value half leaves the policy alone, and the shared trunk
            // pass gives the policy's own logits, bit for bit.
            let logits = pol.try_logits(&row.policy).unwrap();
            assert_eq!(TINY.net().try_logits(&row.policy).unwrap(), logits);
            assert_eq!(both.logits_values(row).unwrap(), (logits, v));
            seen.push(v);
        }
        // The PRIV tokens and their pool reach both values.
        for (a, b) in [(seen[0], seen[1]), (seen[1], seen[2])] {
            assert!((a.v_combat - b.v_combat).abs() > 1e-6);
            assert!((a.v_run - b.v_run).abs() > 1e-6);
        }
    }

    #[test]
    fn value_files_are_checked() {
        let value = Tiny {
            part: Some(PART_VALUE),
            ..TINY
        };
        assert!(E2eNet::from_bytes(&value.bytes())
            .unwrap_err()
            .contains("value-only"));
        let refused = |file: Tiny| TINY.net().attach_value(&file.bytes()).unwrap_err();
        assert!(refused(TINY).contains("value-only"));
        let both = Tiny {
            part: Some(PART_BOTH),
            ..TINY
        };
        assert!(refused(both).contains("value-only"));
        assert!(refused(Tiny { sha: "b", ..value }).contains("another checkpoint"));
        let layers = Tiny {
            value_layers: 1,
            ..value
        };
        assert!(refused(layers).contains("net"));
        assert!(refused(Tiny { n_kind: 4, ..value }).contains("layout"));
        let mut net = TINY.net();
        let mut cut = value.bytes();
        cut.truncate(cut.len() - 4);
        assert!(net.attach_value(&cut).unwrap_err().contains("data bytes"));
        assert!(!net.has_value());
        net.attach_value(&value.bytes()).unwrap();
        assert!(net
            .attach_value(&value.bytes())
            .unwrap_err()
            .contains("already"));
        let other = Tiny {
            part: Some("other"),
            ..TINY
        };
        assert!(E2eNet::from_bytes(&other.bytes())
            .unwrap_err()
            .contains("unknown part"));
    }

    #[test]
    fn values_refuses_a_malformed_priv_row() {
        let net = Tiny {
            part: Some(PART_BOTH),
            ..TINY
        }
        .net();
        let ok = tiny_row(3, true);
        net.values(&ok).unwrap();
        let bad = |edit: &dyn Fn(&mut ValueRow)| {
            let mut row = ok.clone();
            edit(&mut row);
            net.values(&row).unwrap_err()
        };
        assert!(bad(&|r| r.pcat.truncate(7)).contains("pcat/pcont"));
        assert!(bad(&|r| r.ppool_w.truncate(1)).contains("ppool_tok"));
        assert!(bad(&|r| r.psec[2] = 5).contains("section outside its table (PRIV"));
        assert!(bad(&|r| r.pcat[6] = 7).contains("(PRIV"));
        assert!(bad(&|r| r.ppool_tok[0] = 3).contains("pool token outside the row (PRIV"));
        assert!(bad(&|r| r.ppool_vid[2] = 0).contains("pool_vid"));
        assert!(bad(&|r| r.policy.cls_tok[0] = 3).contains("hidden"));
    }

    #[test]
    fn argmax_first_max() {
        assert_eq!(argmax(&[1.0, 3.0, 3.0, 2.0]), 1);
        assert_eq!(argmax(&[f32::NEG_INFINITY]), 0);
    }

    #[test]
    fn linear_matches_naive() {
        for (ni, no) in [(5, 8), (5, 32), (19, 48)] {
            let w: Vec<f32> = (0..ni * no).map(|i| (i as f32 * 0.37).sin()).collect();
            let b: Vec<f32> = (0..no).map(|i| i as f32 * 0.1).collect();
            let lin = Linear::new(&w, Some(b.clone()), ni, no).unwrap();
            for n in [1, 4, 6, 9] {
                let x: Vec<f32> = (0..n * ni)
                    .map(|i| {
                        if i % 3 == 0 {
                            0.0
                        } else {
                            (i as f32 * 0.71).cos()
                        }
                    })
                    .collect();
                for sparse in [false, true] {
                    let mut y = vec![f32::NAN; n * no];
                    if sparse {
                        lin.forward_sparse(&x, n, &mut y);
                    } else {
                        lin.forward(&x, n, &mut y);
                    }
                    for t in 0..n {
                        for o in 0..no {
                            let want: f32 =
                                b[o] + (0..ni).map(|i| w[o * ni + i] * x[t * ni + i]).sum::<f32>();
                            assert!((y[t * no + o] - want).abs() < 1e-5, "{ni}x{no} n={n}");
                        }
                    }
                }
            }
        }
    }
}
