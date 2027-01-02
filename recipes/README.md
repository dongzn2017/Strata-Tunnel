# Recipes

One directory per engine setup, each with a README (needs, status, tuning playbook) and foreground
`exec` launchers. Which one fits a machine is decided by [catalog.json](../catalog/catalog.json)
through `agent/plan.py`.

| Recipe | Engine | Topology | Models |
| --- | --- | --- | --- |
| [basalt](basalt/README.md) | Basalt v0.12.0 | one PC, Blackwell | Qwen4, Mistral 5 Nano, Hy4.1-Flash |
| [strata](strata/README.md) | Strata v0.2.49 / PolyStrata v0.2.20-poly.20 | one PC | Qwen4, Mistral 5 Nano, Muse-Glimmer |
| [strata/rpc-llamacpp](strata/rpc-llamacpp/README.md) | llama.cpp b13800 RPC (locked dual) | two PCs | Muse-Glimmer |
| [maya-v2-single](maya-v2-single/README.md) | MayaEngine v2.0.4 (source build) | one PC | Mistral 5 Nano, Hy4.1-Flash |
| [maya-v1.2.48-ds4](maya-v1.2.48-ds4/README.md) | Project Maya v1.2.48 (locked dual) | two PCs | DeepSeek-V4.1-Flash-1214 |

`_common/` holds the shell helpers and the JSON merge tool the launchers share.

## Adding a recipe

- Add the engine and the choice to `catalog/catalog.json`: pinned commit or release, model revision,
  SHA-256, memory needs, the profile step with its env, and `tested` (`maintainer`, `history` or `none`).
- Launchers read `ST_*` with `${NAME:-default}`, never assign them, end in `exec`, and stay in the
  foreground: no `nohup`, no `setsid`, no daemon. Offer the same knobs in a `config.example.env`.
- Bind to `127.0.0.1` unless `BIND_HOST` says otherwise, and refuse other addresses without a key.
- Write only commands checked against the upstream source. Mark the rest `TODO(verify-on-host)`.
- Use placeholders only: no real addresses, user names or personal paths.
- Run `python -m unittest discover -s tests -v`.
