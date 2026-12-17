"""Export the e2e student for the Rust port (the workbench brain): `ppo.e2e.export_wb`.

    PYTHONPATH=<pin>:python <python> -m ppo.e2e.export_wb weights CKPT OUT.e2ew
    PYTHONPATH=<pin>:python <python> -m ppo.e2e.export_wb weights CKPT OUT.e2ew --value only
    PYTHONPATH=<pin>:python <python> -m ppo.e2e.export_wb fixtures CKPT OUT_DIR SEED [SEED ...]

``weights`` writes the policy half of a `save_checkpoint` file (no value
module, no PRIV gain) as one little-endian f32 blob behind a JSON header:

    b"E2EW" | u32 version (1) | u32 header_len | header JSON (utf-8) | tensor data

The header carries the net config, the `Layout` the forward needs (ID and
small columns, their absent values and offsets, the main column), the stamps
(schema, vocab, prior sha256, game version) and one entry per tensor
(`name`, `shape`, `offset` in bytes from the start of the data). The Rust
loader (`sts2-e2e`) refuses a header whose stamps differ from its embedded
tables.

``--value`` chooses what happens to the value half (`priv_id_gain` and
`value.*`: the critic's `v_combat` and `v_run`, which the play-time combat
search prices HP and potions with, GH #2150). ``none`` (the default) leaves
it out and writes the same bytes as before the flag existed. ``with`` adds
its tensors to the policy file (header `"part": "policy+value"`). ``only``
writes them alone, under the same header stamps (`"part": "value"`): a file
to ship next to a policy file exported from the same checkpoint, which the
Rust `E2eNet::attach_value` adds to it after checking `source_sha256`, the
net config and the layout. `E2eNet::from_bytes` refuses a value-only file.

``fixtures`` plays each seed with the greedy student (CPU fp32, the
evaluation path: `make_student` + `E2EEnv`) and writes `OUT_DIR/<seed>.jsonl.gz`:
one header line, one line per decision, one terminal line. A decision line
holds the env's view (`dtype`, `kinds`, `keys`, `member_class`, `members`,
the raw `actions`), the tokenizer's policy row (`cat`, `cont` as float16 bit
patterns, `sec`, `tok_flags`, `cls_tok`, `cls_kind`, `pool_*`, the row
scalars), the net's `logits` (fp32) and the `chosen` class. The Rust gates
read these: G-net feeds `row` to the forward and compares `logits`; G-tok
and G-play replay `chosen` on the same seed and compare the env view and
the row decision by decision.
"""

from __future__ import annotations

import argparse
import dataclasses
import gzip
import hashlib
import json
import pathlib
import struct
import sys
from typing import Any

import numpy as np
import torch

MAGIC = b"E2EW"
VERSION = 1
#: Row-batch fields the policy forward reads (the rest are actor or PRIV fields).
POLICY_TOKEN_FIELDS = ("cat", "cont", "sec", "tok_flags")
POLICY_CLASS_FIELDS = ("cls_tok", "cls_kind")
POLICY_POOL_FIELDS = ("pool_tok", "pool_vid", "pool_w")
ENV_MEMBER_FIELDS = ("mem_tok", "mem_class")
ROW_SCALARS = ("is_combat", "dtype", "n_classes", "n_tok", "n_mem", "n_pool", "sctx_lo", "n_sctx")


#: `export_weights`' `value`: what to do with the value half.
VALUE_PARTS = ("none", "with", "only")
#: The header's `part` for each of them (`none` writes no such key).
_PART = {"with": "policy+value", "only": "value"}


def _policy_tensor(name: str) -> bool:
    return not (name.startswith("value.") or name == "priv_id_gain")


def layout_header(net: Any) -> dict[str, Any]:
    from . import contracts as C

    L = net.layout
    return {
        "n_cat": L.n_cat,
        "n_cont": L.n_cont,
        "n_prior": L.n_prior,
        "vocab_rows": L.vocab_rows,
        "n_section": L.n_section,
        "n_kind": L.n_kind,
        "cat_absent": list(L.cat_absent),
        "id_cols": list(L.id_cols),
        "main_col": L.main_col,
        "small_cols": list(L.small_cols),
        "small_sizes": list(L.small_sizes),
        "small_absent": list(L.small_absent),
        "small_offsets": list(L.small_offsets),
        "tf_hidden": int(C.TF_HIDDEN),
        "rmsnorm_eps": float(torch.finfo(torch.float32).eps),
    }


def probe_header(meta: dict[str, Any]) -> dict[str, Any]:
    """The `.e2ew` header's `probe` entry from `ppo.e2e.probe` metadata."""
    keep = ("train_seeds", "val_seeds", "train_rows", "w_distil", "epochs", "calibration")
    return {
        "format": meta["format"],
        "hidden": int(meta["hidden"]),
        "quantiles": [float(q) for q in meta["quantiles"]],
        "hp_scale": float(meta["hp_scale"]),
        "meta": {k: meta[k] for k in keep if k in meta},
    }


def export_weights(
    ckpt: str, out: str, probe: str | None = None, value: str = "none"
) -> dict[str, Any]:
    """Write checkpoint `ckpt` as the `.e2ew` file `out` (the module docstring).

    Args:
        ckpt: A `save_checkpoint` file.
        out: The file to write.
        probe: A `ppo.e2e.probe` fit to embed in a policy file.
        value: `"none"` (the policy half, as shipped), `"with"` (policy and
            value half) or `"only"` (the value half alone).

    Raises:
        ValueError: An unknown `value`, or a probe for a value-only file.
    """
    from . import net as N

    if value not in VALUE_PARTS:
        raise ValueError(f"value must be one of {VALUE_PARTS}, got {value!r}")
    if value == "only" and probe is not None:
        raise ValueError("the probe goes in the policy file, not in a value-only one")
    netm, cfg = N.load_checkpoint(ckpt, device="cpu")
    state = netm.state_dict()
    items = [] if value == "only" else [(k, v) for k, v in state.items() if _policy_tensor(k)]
    pmeta = None
    if probe is not None:
        from .probe import load_probe

        pm, pmeta = load_probe(probe)
        if pmeta["dim"] != netm.cfg.dim:
            raise SystemExit(f"probe dim {pmeta['dim']} != net dim {netm.cfg.dim}")
        items += [(f"probe.{k}", v) for k, v in pm.state_dict().items()]
    if value != "none":
        items += [(k, v) for k, v in state.items() if not _policy_tensor(k)]
    tensors, blobs, off = [], [], 0
    for name, t in items:
        a = np.ascontiguousarray(t.detach().cpu().numpy().astype("<f4"))
        tensors.append({"name": name, "shape": list(a.shape), "offset": off})
        blobs.append(a.tobytes())
        off += a.nbytes
    stamps = dict(cfg.get("stamps") or {})
    header = {
        "format": "e2ew/1",
        "source": pathlib.Path(ckpt).name,
        "source_sha256": N.file_sha256(ckpt),
        "net": cfg["net"],
        "schema_sha256": cfg.get("schema_sha256"),
        "vocab_sha256": cfg.get("vocab_sha256"),
        "prior_sha256": cfg.get("prior_sha256"),
        "game_version": stamps.get("game_version"),
        "variant": stamps.get("variant"),
        "from_state": stamps.get("from_state"),
        "filled": stamps.get("filled"),
        "layout": layout_header(netm),
        "probe": probe_header(pmeta) if pmeta is not None else None,
        "tensors": tensors,
        "data_bytes": off,
    }
    if value != "none":
        header["part"] = _PART[value]
    # A net trained on another game mode says so (`STS2_E2E_GAME_MODE=dread` at export):
    # a host tells Ironclad's Dread net from the Fool's, both v0.114.0, by this key. A
    # standard net's header has no such key, so its bytes are what they always were.
    from . import build as _build

    if _build.GAME_MODES[0] != _build.GAME_MODE:
        header["game_mode"] = _build.GAME_MODE
    hb = json.dumps(header, sort_keys=True).encode("utf-8")
    p = pathlib.Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("wb") as f:
        f.write(MAGIC + struct.pack("<II", VERSION, len(hb)) + hb)
        for b in blobs:
            f.write(b)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    return {"out": str(p), "bytes": p.stat().st_size, "sha256": sha, "tensors": len(tensors)}


def _arr(a: np.ndarray) -> dict[str, Any]:
    a = np.asarray(a)
    if a.dtype == np.float16:
        return {
            "dtype": "f16bits",
            "shape": list(a.shape),
            "data": a.view(np.uint16).ravel().tolist(),
        }
    return {"dtype": str(a.dtype), "shape": list(a.shape), "data": a.ravel().tolist()}


def _jsonable(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    if isinstance(x, np.ndarray):
        return x.tolist()
    return x


def play_fixture(pol: Any, seed: int, out_dir: pathlib.Path, probe: Any = None) -> dict[str, Any]:
    from .env import E2EDecision, E2EEnv

    pol.begin_run(seed)
    env = E2EEnv(seed)
    d = env.reset()
    out = out_dir / f"{seed}.jsonl.gz"
    n = 0
    with gzip.open(out, "wt", encoding="utf-8") as f:
        from . import factory

        # The Rust gates rebuild the run from these (GH #1197: any character;
        # "chars" on Ironclad rows when the launch declared it).
        head = {
            "seed": seed,
            "format": "e2e-fixture/1",
            "character": str(env.rm.character),
            "chars": factory.fill_chars(),
        }
        f.write(json.dumps(head) + "\n")
        while isinstance(d, E2EDecision):
            rb = pol.row(d)
            with torch.no_grad():
                from .net import to_batch

                b = to_batch(rb, pol.device)
                _, h = pol.net.trunk(b)
                logits = pol.net._logits(h, b)[0, : d.n_classes].float().cpu().numpy()
                h_state = h[0, 0].float().cpu().numpy()
            chosen = int(np.argmax(logits))
            rec = {
                "i": n,
                "row": d.row,
                "kind": d.kind,
                "dtype": d.dtype,
                "act": d.act,
                "floor": d.floor,
                "kinds": list(map(int, d.kinds)),
                "keys": list(d.keys),
                "member_class": list(map(int, d.classes)),
                "members": [list(map(int, m)) for m in d.members],
                "actions": _jsonable(list(d.actions)),
                "obs_actions": _jsonable(list(d.obs_actions)),
                "sel": _jsonable(dataclasses.asdict(d.sel)),
                "event_name": d.event_name,
                "turn": d.turn,
                "row_scalars": {k: int(np.asarray(rb[k])[0]) for k in ROW_SCALARS},
                "rowb": {
                    k: _arr(rb[k])
                    for k in POLICY_TOKEN_FIELDS
                    + POLICY_CLASS_FIELDS
                    + POLICY_POOL_FIELDS
                    + ENV_MEMBER_FIELDS
                },
                "logits": [float(x) for x in logits],
                "chosen": chosen,
            }
            if probe is not None:
                from .probe import predict

                e = predict(probe, h_state[None])
                rec["estimate"] = {
                    "p_run": float(e["run"][0]),
                    "p_fight": float(e["fight"][0]) if d.is_combat else None,
                    "hp_loss": [float(x) for x in e["hp_q"][0]] if d.is_combat else [],
                }
            f.write(json.dumps(rec) + "\n")
            d = env.step(chosen)
            n += 1
        term = {"terminal": True, "won": bool(d.won), "outcome": str(d.outcome), "decisions": n}
        f.write(json.dumps(term) + "\n")
    return {"seed": seed, "decisions": n, "won": bool(d.won), "file": str(out)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ppo.e2e.export_wb")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("weights")
    w.add_argument("ckpt")
    w.add_argument("out")
    w.add_argument("--probe", help="a ppo.e2e.probe fit to embed (GH #1222)")
    w.add_argument(
        "--value",
        choices=VALUE_PARTS,
        default="none",
        help="the value half (the critic): leave it out, add it, or write it alone (GH #2150)",
    )
    fx = sub.add_parser("fixtures")
    fx.add_argument("ckpt")
    fx.add_argument("out_dir")
    fx.add_argument("seeds", nargs="+", type=int)
    fx.add_argument("--probe", help="also record the probe's estimate per decision")
    a = ap.parse_args(argv)
    if a.cmd == "weights":
        print(json.dumps(export_weights(a.ckpt, a.out, a.probe, a.value)))
        return 0
    from . import net as N

    torch.set_num_threads(1)
    pol = N.make_student(a.ckpt, device="cpu")
    od = pathlib.Path(a.out_dir)
    od.mkdir(parents=True, exist_ok=True)
    probe = None
    if a.probe:
        from .probe import load_probe

        probe = load_probe(a.probe)[0]
    for s in a.seeds:
        print(json.dumps(play_fixture(pol, s, od, probe)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
