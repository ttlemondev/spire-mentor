"""GH #2150: the value half of the `.e2ew` export (`export_wb weights --value`)
and its Rust forward (`sts2_e2e::net::E2eNet::values`) against torch.

The Rust critic must give `E2ENet.forward`'s `v_combat` and `v_run` on the
same row, whether the value half came in the policy file (`with`) or was
attached from a value-only file (`none` + `only`), and must leave the policy
logits alone."""

from __future__ import annotations

import json
import struct
from typing import Any

import numpy as np
import pytest
import sts2_rs
import torch
from ppo.e2e import contracts as C
from ppo.e2e import export_wb as X
from ppo.e2e import net as N

#: Max |Rust - torch| of a value or a logit (fp32 on both sides; observed 3e-6).
TOL = 1e-4
#: What a critic that misses one of its inputs must move a value by (observed
#: 2e-3 at the least): far enough outside `TOL` for the comparison to see it.
TEETH = 10 * TOL
#: The header keys of a policy file before `--value` existed: `none` adds none.
POLICY_KEYS = {
    "format",
    "source",
    "source_sha256",
    "net",
    "schema_sha256",
    "vocab_sha256",
    "prior_sha256",
    "game_version",
    "variant",
    "from_state",
    "filled",
    "layout",
    "probe",
    "tensors",
    "data_bytes",
}
#: Header stamps a value-only file repeats from its policy file.
SHARED_STAMPS = (
    "source",
    "source_sha256",
    "net",
    "schema_sha256",
    "vocab_sha256",
    "prior_sha256",
    "game_version",
    "variant",
    "filled",
    "layout",
)


@pytest.fixture(scope="module", autouse=True)
def _few_threads():
    """Small CPU forwards on a shared, loaded host: many torch threads only contend."""
    n = torch.get_num_threads()
    torch.set_num_threads(2)
    yield
    torch.set_num_threads(n)


def _net(value_layers: int, seed: int = 0) -> N.E2ENet:
    """A small random net none of whose parts is at its init: the value heads
    start at zero, the PRIV gains at one, the prior and its stem columns at
    zero, so a fresh net could not tell a wrong value forward from a right one."""
    cfg = N.NetConfig(
        num_hidden=64, dim=64, n_layers=2, ffn=176, head_hidden=64, value_layers=value_layers
    )
    net = N.E2ENet(cfg, seed=seed)
    g = torch.Generator().manual_seed(100 + seed)
    with torch.no_grad():
        for p in net.parameters():
            p.add_(torch.randn(p.shape, generator=g) * 0.1)
        net.priv_id_gain.copy_(1.0 + 0.5 * torch.randn(net.priv_id_gain.shape, generator=g))
        for head in (net.head_combat, net.head_ooc):
            w = head.out.weight
            w.copy_(torch.randn(w.shape, generator=g) * 3.0 / w.shape[1] ** 0.5)
        for head in (net.value.v_combat, net.value.v_run):
            head.weight.copy_(torch.randn(head.weight.shape, generator=g) * 0.2)
            head.bias.copy_(torch.randn(head.bias.shape, generator=g))
    prior = np.random.default_rng(seed).standard_normal((C.VOCAB_ROWS, C.N_PRIOR))
    prior[0] = 0.0
    net.set_prior(prior.astype(np.float32))
    return net.eval()


def _header(path: Any) -> dict[str, Any]:
    raw = path.read_bytes()
    assert raw[:4] == X.MAGIC
    hl = struct.unpack("<I", raw[8:12])[0]
    header = json.loads(raw[12 : 12 + hl])
    assert len(raw) == 12 + hl + header["data_bytes"]
    return header


class Exported:
    """One net as a checkpoint and its three exports."""

    def __init__(self, root: Any, value_layers: int, seed: int = 0) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.net = _net(value_layers, seed)
        self.ckpt = root / "net.pt"
        N.save_checkpoint(self.ckpt, self.net, vocab_sha256=N.current_vocab_sha256(), stamps={})
        self.policy = root / "policy.e2ew"
        self.both = root / "both.e2ew"
        self.value = root / "value.e2ew"
        X.export_weights(str(self.ckpt), str(self.policy))
        X.export_weights(str(self.ckpt), str(self.both), value="with")
        X.export_weights(str(self.ckpt), str(self.value), value="only")


@pytest.fixture(scope="module", params=[1, 2], ids=["value_layers=1", "value_layers=2"])
def exported(request, tmp_path_factory) -> Exported:
    return Exported(tmp_path_factory.mktemp("e2ew"), request.param)


def _rows() -> list[dict[str, np.ndarray]]:
    """Combat and OOC rows with and without PRIV tokens, one with a PRIV pool."""
    rng = np.random.default_rng(7)
    shapes = [
        dict(combat=True, priv=(6, 16), ppool=True),
        dict(combat=True, priv=(0, 0)),
        dict(combat=False, priv=(1, 6), ppool=True),
        dict(combat=False, priv=(0, 0)),
        dict(combat=True, priv=(1, 1)),
        dict(combat=False, priv=(8, 16)),
    ]
    rows = [N.synthetic_row(rng, t=i, **kw) for i, kw in enumerate(shapes)]
    assert [int(r["n_priv"][0]) > 0 for r in rows] == [True, False, True, False, True, True]
    assert int(rows[0]["n_ppool"][0]) > 0 and int(rows[2]["n_ppool"][0]) > 0
    assert any((r["tok_flags"] & C.TF_HIDDEN).any() for r in rows)
    return rows


_LE16 = {
    "cat": "<i2",
    "cont": "<f2",
    "cls_tok": "<u2",
    "pool_tok": "<u2",
    "pool_vid": "<u2",
    "pool_w": "<f2",
    "pcat": "<i2",
    "pcont": "<f2",
    "ppool_tok": "<u2",
    "ppool_vid": "<u2",
    "ppool_w": "<f2",
}
_U8 = ("sec", "tok_flags", "cls_kind", "psec")


def _rs_row(rb: dict[str, np.ndarray], priv: bool = True) -> dict[str, Any]:
    """A one-row batch as the `{field: bytes}` dict `E2eStudent.row_values` reads."""
    out: dict[str, Any] = {k: np.asarray(rb[k]).astype(t).tobytes() for k, t in _LE16.items()}
    out.update({k: np.asarray(rb[k]).astype(np.uint8).tobytes() for k in _U8})
    out["is_combat"] = bool(rb["is_combat"][0])
    if not priv:
        for k in ("pcat", "pcont", "psec", "ppool_tok", "ppool_vid", "ppool_w"):
            del out[k]
    return out


def _torch(net: N.E2ENet, rb: dict[str, np.ndarray]) -> tuple[np.ndarray, float, float]:
    """`(logits, v_combat, v_run)` of one row, fp32."""
    with torch.no_grad():
        out = net.forward(N.to_batch(rb), bf16=False)
    n = int(rb["n_classes"][0])
    return out.logits[0, :n].numpy(), float(out.v_combat[0]), float(out.v_run[0])


def _without_priv(rb: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    out = dict(rb)
    out["n_priv"] = np.zeros(1, np.int32)
    out["n_ppool"] = np.zeros(1, np.int32)
    for k in ("pcat", "pcont", "psec", "ppool_tok", "ppool_vid", "ppool_w"):
        out[k] = rb[k][:0]
    return out


def test_none_writes_the_policy_file_as_before(exported, tmp_path):
    h = _header(exported.policy)
    assert set(h) == POLICY_KEYS
    names = [t["name"] for t in h["tensors"]]
    assert names == [k for k in exported.net.state_dict() if X._policy_tensor(k)]
    assert not any(n.startswith("value.") or n == "priv_id_gain" for n in names)
    X.export_weights(str(exported.ckpt), str(tmp_path / "none.e2ew"), value="none")
    assert (tmp_path / "none.e2ew").read_bytes() == exported.policy.read_bytes()


def test_value_parts_of_the_header(exported):
    pol, both, val = (_header(p) for p in (exported.policy, exported.both, exported.value))
    state = exported.net.state_dict()
    value_names = [k for k in state if not X._policy_tensor(k)]
    n_blocks = exported.net.cfg.value_layers
    assert "priv_id_gain" in value_names and "value.v_run.weight" in value_names
    assert sum(n.endswith(".qkv.weight") for n in value_names) == n_blocks
    assert both["part"] == "policy+value" and val["part"] == "value"
    assert [t["name"] for t in val["tensors"]] == value_names
    assert [t["name"] for t in both["tensors"]] == [t["name"] for t in pol["tensors"]] + value_names
    for h in (both, val):
        assert set(h) == POLICY_KEYS | {"part"}
        assert {k: h[k] for k in SHARED_STAMPS} == {k: pol[k] for k in SHARED_STAMPS}
    assert pol["source_sha256"] == N.file_sha256(exported.ckpt)
    assert pol["net"]["value_layers"] == n_blocks
    # A tensor of the value-only file is the checkpoint's, f32 little-endian.
    raw = exported.value.read_bytes()
    data = raw[len(raw) - val["data_bytes"] :]
    for t in val["tensors"]:
        n = int(np.prod(t["shape"]))
        got = np.frombuffer(data, "<f4", n, t["offset"]).reshape(t["shape"])
        assert np.array_equal(got, state[t["name"]].numpy())


def test_rust_values_match_torch(exported):
    net = exported.net
    policy = sts2_rs.E2eStudent(str(exported.policy))
    both = sts2_rs.E2eStudent(str(exported.both))
    attached = sts2_rs.E2eStudent(str(exported.policy), value=str(exported.value))
    assert both.has_value and attached.has_value and not policy.has_value
    worst_v = worst_l = 0.0
    for rb in _rows():
        logits, vc, vr = _torch(net, rb)
        row = _rs_row(rb)
        base = policy.row_logits(row)
        for student in (both, attached):
            got = student.row_values(row)
            worst_v = max(worst_v, abs(got["v_combat"] - vc), abs(got["v_run"] - vr))
            # The value half changes no logit, and its trunk pass gives the policy's own.
            assert student.row_logits(row) == base and got["logits"] == base
        worst_l = max(worst_l, float(np.abs(np.asarray(base) - logits).max()))
        # The check has teeth: the two heads differ, and so does a critic that
        # misses the PRIV tokens, their pool or their gains.
        assert abs(vc - vr) > TEETH
        if int(rb["n_priv"][0]):
            blind = _torch(net, _without_priv(rb))
            assert max(abs(blind[1] - vc), abs(blind[2] - vr)) > TEETH
            assert both.row_values(_rs_row(rb, priv=False))["v_run"] == pytest.approx(
                blind[2], abs=TOL
            )
            gain = net.priv_id_gain.detach().clone()
            with torch.no_grad():
                net.priv_id_gain.copy_(net.id_gain)
            honest = _torch(net, rb)
            with torch.no_grad():
                net.priv_id_gain.copy_(gain)
            assert max(abs(honest[1] - vc), abs(honest[2] - vr)) > TEETH
        if int(rb["n_ppool"][0]):
            unpooled = dict(rb, n_ppool=np.zeros(1, np.int32))
            for k in ("ppool_tok", "ppool_vid", "ppool_w"):
                unpooled[k] = rb[k][:0]
            flat = _torch(net, unpooled)
            assert max(abs(flat[1] - vc), abs(flat[2] - vr)) > TEETH
    print(f"max |dv| {worst_v:.3g}, max |dlogit| {worst_l:.3g}")
    assert worst_v < TOL and worst_l < TOL


def test_policy_only_net_has_no_values(exported):
    student = sts2_rs.E2eStudent(str(exported.policy))
    row = _rs_row(_rows()[0])
    assert not student.has_value and len(student.row_logits(row)) > 1
    with pytest.raises(RuntimeError, match="no value half"):
        student.row_values(row)


def test_wrong_value_files_are_refused(exported, tmp_path):
    with pytest.raises(ValueError, match="value-only"):
        sts2_rs.E2eStudent(str(exported.value))
    for not_value in (exported.policy, exported.both):
        with pytest.raises(ValueError, match="value-only"):
            sts2_rs.E2eStudent(str(exported.policy), value=str(not_value))
    with pytest.raises(ValueError, match="already has a value half"):
        sts2_rs.E2eStudent(str(exported.both), value=str(exported.value))
    other = Exported(tmp_path / "other", exported.net.cfg.value_layers, seed=1)
    assert _header(other.value)["net"] == _header(exported.policy)["net"]
    with pytest.raises(ValueError, match="another checkpoint"):
        sts2_rs.E2eStudent(str(exported.policy), value=str(other.value))
    with pytest.raises(OSError):
        sts2_rs.E2eStudent(str(exported.policy), value=str(tmp_path / "missing.e2ew"))


def test_malformed_rows_raise(exported):
    student = sts2_rs.E2eStudent(str(exported.both))
    row = _rs_row(_rows()[0])
    with pytest.raises(ValueError, match="no field"):
        student.row_values({k: v for k, v in row.items() if k != "cls_tok"})
    with pytest.raises(ValueError, match="odd byte count"):
        student.row_values(dict(row, pcat=row["pcat"][:-1]))
    with pytest.raises(RuntimeError, match="pcat/pcont"):
        student.row_values(dict(row, pcat=row["pcat"][:-2]))
    outside = np.full(len(row["ppool_tok"]) // 2, 999, "<u2").tobytes()
    with pytest.raises(RuntimeError, match=r"pool token outside the row \(PRIV"):
        student.row_values(dict(row, ppool_tok=outside))


def test_export_arguments(exported, tmp_path):
    with pytest.raises(ValueError, match="value must be one of"):
        X.export_weights(str(exported.ckpt), str(tmp_path / "x.e2ew"), value="both")
    with pytest.raises(ValueError, match="probe"):
        X.export_weights(str(exported.ckpt), str(tmp_path / "x.e2ew"), "probe.pt", value="only")
    assert not (tmp_path / "x.e2ew").exists()
    out = tmp_path / "cli.e2ew"
    assert X.main(["weights", str(exported.ckpt), str(out), "--value", "only"]) == 0
    assert out.read_bytes() == exported.value.read_bytes()
