# Instinct weights

The trained Instinct nets: one transformer (4 blocks × 256, 6.1M parameters)
that makes every decision of a Slay the Spire 2 run, fights included, in one
forward pass with no search. They were trained by self-play in this
repository's simulator.

The files are assets of this repository's
[releases](https://github.com/tfriedel/spire-mentor/releases), not part of the
git history. [`weights.json`](weights.json) lists each current file with its
release tag, size and sha256.

```sh
just fetch-weights            # the runnable .e2ew of every net (5 × 21 MB)
just fetch-weights --train    # also the .pt checkpoints (5 × 24–28 MB)
just fetch-weights --net allchar
```

## Licence

MIT, the same as the code ([LICENSE](../LICENSE)). You may run the nets,
fine-tune them, distil them into other models and redistribute the results.

## The nets

| id | Plays | Game build | Trained for | File stem |
|---|---|---|---|---|
| `allchar` | Ironclad, Silent, Defect, Regent, Necrobinder | v0.111.0 | 11.0B decisions | `allchar_e2e_d11000_ema0999` |
| `fool-v0115` | The Fool | v0.115.0 | `fool-v0114` plus 330M decisions on v0.115.0 | `fool_e2e_v0115_d330_ema0999` |
| `fool-v0114` | The Fool | v0.114.0 | 1.65B decisions on v0.114.0 | `fool_e2e_v0114_d1650_ema0996` |
| `fool` | The Fool | v0.113.0 | 850M decisions | `fool_e2e_d850_ema0996` |
| `allchar-d4500` | Ironclad, Silent, Defect, Regent, Necrobinder | v0.111.0 | 4.5B decisions | `allchar_e2e_d4500_ema0999` |
| `ironclad` | Ironclad | v0.111.0 | 9.0B decisions | `ironclad_e2e_d9000_ema0999` |

The hosts (the workbench, the advisor and the mod) use `allchar` for the
five characters and, for The Fool, `fool-v0114` in a v0.114.0 game and
`fool` in a v0.113.0 one; the advisor and the mod play a v0.115.0 Fool game
with `fool-v0115` (the workbench's Fool stays on v0.114.0). The v0.114.0
beta reworked The Fool; `fool-v0114` started from `fool` and trained on the
new rules, and `fool-v0115` is `fool-v0114` fine-tuned on v0.115.0's. `allchar` was trained on
v0.111.0, and the hosts also serve it to v0.113.0 and v0.114.0 games.
`allchar-d4500` is the previous `allchar` (release `weights-2026-11-23`);
the `sts2-e2e` parity tests read it. `ironclad` is the final net of the
first campaign, which trained on Ironclad alone. No host selects it by
default.

Win rates at Ascension 10, greedy play, no search, in the simulator, with
the Rust player (`sts2-e2e`, as the hosts run the nets): 1,000 runs per
row, development seeds 160000000–160000999.

| Net | Character | Game build | Win rate | Previous net, same seeds |
|---|---|---|---|---|
| `allchar` | Ironclad | v0.111.0 | 83.8% | 82.0% (`allchar-d4500`) |
| `allchar` | Defect | v0.111.0 | 75.7% | 69.6% |
| `allchar` | Regent | v0.111.0 | 73.0% | 65.3% |
| `allchar` | Silent | v0.111.0 | 68.2% | 61.1% |
| `allchar` | Necrobinder | v0.111.0 | 61.2% | 54.8% |
| `fool-v0114` | The Fool | v0.114.0 | 52.9% | 23.2% (`fool`) |

On v0.115.0 runs, seeds 160001000–160001999, `fool-v0115` wins 52.3% and
`fool-v0114` 49.6% (paired: 177 seeds won only by `fool-v0115`, 150 only by
`fool-v0114`; not a significant difference).

The rework made The Fool harder: `fool` wins 59.4% of v0.113.0 runs (500
development seeds) but 23.2% of v0.114.0 ones. On v0.114.0 runs, `allchar`
wins 74.8% (Ironclad), 73.2% (Defect), 70.4% (Regent), 69.2% (Silent) and
61.5% (Necrobinder). `ironclad` won 3,255 of 4,000 runs (81.4%) on its
campaign's sealed test panel, read once.

## The two files of a net

- **`.e2ew`** is for running. It holds the policy half only (no value head) as
  fp32 tensors behind a JSON header that carries the net config, the input
  layout and the stamps (schema, vocabulary, game build). The Rust crate
  `sts2-rs/crates/sts2-e2e` reads it, natively and as WebAssembly. Its logits
  are also all a distillation target needs.
- **`.pt`** is for training. It is a `torch.save` dict with `format`, `cfg`
  (net config and stamps) and `state_dict`: the EMA weights of the policy
  **and the value head**, without optimizer state. The code is
  `sts2-pycli/python/ppo/e2e`.

To play runs with a `.e2ew` and print the win rate:

```sh
cd sts2-rs
cargo run --release -p sts2-e2e --example play -- ../sts2-pycli/data/e2e/allchar_e2e_d11000_ema0999.e2ew 160000000 100
```

`STS2_E2E_CHARACTER` picks the character (default Ironclad; `Fool` for a
Fool net). The runs are built on the game build in the net's header.

To warm-start a training lane from a `.pt`, pass it to the learner's `--init`.
The learner checks the file's stamps against its own tables, so a checkpoint
only starts a lane of the same game build and schema;
`python -m ppo.e2e.migrate` carries a v0.111.0 net to a v0.113.0 lane.
`python -m ppo.e2e.export_wb weights CKPT OUT.e2ew` turns a checkpoint into a
`.e2ew`.

## Limits

- A net plays the game build in its header. The hosts refuse a file whose
  stamps differ from their tables.
- The nets were trained and measured in the simulator, at Ascension 10.
- The `fool` and `fool-v0114` nets were trained mostly on The Fool and play
  the other five characters worse than `allchar` does; use them for The
  Fool only.
