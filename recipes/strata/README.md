# Strata and PolyStrata (one PC)

| Catalog id | Engine | Model | RAM |
| --- | --- | --- | --- |
| `polystrata-qwen4` | PolyStrata `v0.2.20-poly.20` | Qwen4-35B-A3B UD-Q4_K_XL | 32 GB+ |
| `polystrata-qwen4-lite` | PolyStrata `v0.2.20-poly.20` | Qwen4-35B-A3B UD-Q3_K_XL | 16–24 GB |
| `strata-mistral5-ultra` / `-compact` | Strata `v0.2.49` | Mistral 5 Nano | 64 GB+ / 48 GB+ |
| `strata-muse` | Strata `v0.2.49` | Muse-Glimmer-1.5-30B GSQ-RCO-IQ3_S | 32 GB+ |

Both need a 12 GB+ NVIDIA GPU of compute capability 7.5 or newer and driver 580+. `polystrata-qwen4`
is also the sub-agent of the [dual-agent profile](../../examples/dual-agent.profile.toml) (for
example on an RTX 3060).

**Neither engine splits one model across two PCs.** For two PCs running one model, see
[rpc-llamacpp](rpc-llamacpp/README.md).

Status: PolyStrata Qwen4 (`run_strata.sh`) is smoke-tested on a 12 GB Ampere + 32 GB RAM PC on
`poly.14` (128K `q8_0`, 65.6 tok/s, free thinking; earlier runs also verified 256K `res=512`,
`threads=6`, lookup=3 / pin-workers). Strata Mistral 5 Nano Ultra has a 12 GB Blackwell + 64 GB RAM
record on earlier `v0.2.42` (256K, DMTP5, `cpu=8`, CPU vision). Thinking stays **uncapped (free
thinking)** — neither Strata nor PolyStrata injects `reasoning_budget_tokens`.
`TODO(verify-on-host)`: first install and launch on latest pinned `PolyStrata v0.2.20-poly.20` and
`Strata v0.2.49` (Mistral 5 Nano and Muse).

## Run

```bash
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/strata/scripts/setup_strata.sh                   # clones the pinned tag; downloads the model
python3 agent/profiles.py exec profile.toml --step 0     # stays in the foreground
```

`setup_strata.sh` asks the upstream setup to download and verify the weights. The launcher copies
the run config that setup wrote to `strata-*.st.json`, applies the profile values there, and leaves
the original alone. If there is more than one run config, set `STRATA_CONFIG` in the step env.
Without a profile, copy [config.example.env](config.example.env) to `config.env`.

**LAN access:** set `BIND_HOST` and `API_KEY_FILE` (a private file with one key of 16+ characters)
in the step env, or use `plan.py --lan`. An address beyond loopback without a key is refused.

## Tuning playbook

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 128K (12 GB), 256K (24 GB) | longer history; more KV | out of memory at load, fewer experts on the card |
| `STRATA_KV` | `q8_0` (Qwen4); Mistral `bf16`, Muse `auto` | fewer bits save VRAM; precision drops | worse answers late in long sessions |
| `STRATA_VRAM_RESERVE_MIB` (Qwen4) | 768 | lower puts more experts on the card (12 GB Ampere `poly.14` reference: `512`) | `out of memory`: raise to 1024 |
| `STRATA_THREADS` (Qwen4) | unset | CPU expert threads (12 GB Ampere `poly.14` reference: `6`, or `5` on a 6-core CPU) | lower tok/s than unset |
| `STRATA_DRAFTER=dflash2` | unset | Qwen4 only: extra drafter (790 MB download, more VRAM), used by `setup_strata.sh` | decode not faster, or out of memory |
| `STRATA_IDLE_UNLOAD` | 0 | seconds of idle before the model unloads; 0 keeps it | first request after idle is slow |

Watch: the startup log (experts in VRAM, experts in pinned RAM, drafter loaded), `nvidia-smi`, and
`free -h`. On the 3060 run, decode far below normal meant the drafter had not loaded or the experts
no longer fit in RAM and were read from SSD.
