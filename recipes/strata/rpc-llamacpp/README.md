# Two PCs, one model: llama.cpp RPC

This is **upstream llama.cpp** (`ggml-rpc-server` + `llama-server`), not Strata or PolyStrata:
neither of those splits a model across PCs. Pinned to `b13800` (commit `3234c40`).

| Catalog id | Model | Front PC | Back PC |
| --- | --- | --- | --- |
| `llamacpp-rpc-muse` | Muse-Glimmer-1.5-30B UD-Q4_K_XL | 12 GB GPU, 24 GB+ RAM | 12 GB GPU |

Larger models such as Agent-Venus-125B are not part of this release.

Status: all CLI flags are verified against the `b13800` source, and the tuning reference values
below come from a real 12 GB + 12 GB dual-PC RPC run of Muse-Glimmer-1.5-30B. Thinking stays
**uncapped (free thinking)** — this launcher never injects `--reasoning-budget`.
`TODO(verify-on-host)`: fresh smoke run of these wrapper scripts on pinned `b13800`.

**Security:** `ggml-rpc-server` has no authentication and no encryption. Bind it to the address of
the link between the PCs and firewall port 50052 to the front PC only. Wildcard addresses are refused.

## Run

Fill `<BACK_NODE_IP>` in `profile.toml` and copy the file to the back PC.

```bash
# each PC, with the env of its own step (back = 0, front = 1)
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/strata/rpc-llamacpp/scripts/build_llamacpp.sh
# front PC only
python3 agent/stage.py llamacpp-rpc-muse --weights-only      # add --vision for the projector
# back PC first, then front PC; both stay in the foreground
python3 agent/profiles.py exec profile.toml --step 0
python3 agent/profiles.py exec profile.toml --step 1
```

Without a profile, copy [config.example.env](config.example.env) to `config.env` on each PC.

**LAN access** to `llama-server`: set `BIND_HOST` and `API_KEY_FILE` in the front step env, or use
`plan.py --lan`. This does not affect the RPC port.

## Tuning playbook

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 64K | longer history; more KV on both cards | load fails |
| `LLAMA_KV` | `q8_0` | `f16` keeps precision and doubles KV memory | out of memory |
| `LLAMA_TENSOR_SPLIT` | unset (automatic) | the share per device, e.g. `1,1` (12 GB + 12 GB reference: `0.56,0.44`); check device order in load log | one card full, the other half empty |
| `LLAMA_NGL` | unset (automatic) | layers on GPUs; the rest runs on the front CPU | out of memory |
| `LLAMA_DRAFT_MODEL`, `LLAMA_SPEC_TYPE`, `LLAMA_DRAFT_MAX`, `LLAMA_DEVICE_DRAFT` | unset | drafter GGUF, kind (`draft-dflash`), draft cap (e.g. `8`), and draft device (e.g. `CUDA0`) | decode not faster, out of memory |
| `LLAMA_THREADS`, `LLAMA_FLASH_ATTN` | unset | CPU threads; flash attention `on`/`off`/`auto` | lower tok/s |
| `LLAMA_BATCH`, `LLAMA_UBATCH` | unset (2048 / 512) | bigger reads prompts faster and uses more VRAM | out of memory on the first long prompt |

### Verified 12 GB + 12 GB dual-PC RPC reference

Keep the conservative defaults (`64K` context, `16K` output, `q8_0`) for first boot, then step up:
`context = 262144`, `output = 32768`, `LLAMA_KV=q8_0`, `LLAMA_TENSOR_SPLIT=0.56,0.44`, DFlash2
drafter with `LLAMA_DEVICE_DRAFT=CUDA0` + `LLAMA_DRAFT_MAX=8`, and `vision = true` (`--mmproj`).

Watch: the load log (buffer sizes per device), `nvidia-smi` on both PCs, and the timings in each
response. The link carries traffic for every token, so use 2.5 GbE or faster.
