# Maya v1.2.48 dual-GPU DS4-1214 (Maya-XS)

One model, DeepSeek-V4.1-Flash-1214, split layer-wise across two PCs over Maya's native TCP link:
128K context, 16K output and DSpark drafting. **Text only**, see below.

Step-by-step commands with success criteria are in [AGENT_DEPLOY.md](../../AGENT_DEPLOY.md).

## Pictures do not work in the split

In `v1.2.48` the cross-PC link does not carry pictures: with `MAYA_MIXED_FRONT` (set by these
scripts) a request with an image is answered with `pictures are not read with two GPUs`. The
weights and the index still include the vision tower. `scripts/check_ready.py --vision` tests it if
a later engine version adds support.

## Hardware this was run on

| | Front node | Back node |
| --- | --- | --- |
| GPU | 12 GB, compute capability 12.0 (`CUDA_ARCH=120`) | 12 GB, compute capability 8.6 (`CUDA_ARCH=86`) |
| RAM | 64 GB | 32 GB |
| Disk | about 285 GB free NVMe | about 285 GB free NVMe |
| Holds | layers `0:24`, HTTP API | layers `25:39`, output head, all DSpark experts |

Linux x86-64, CUDA 12.x or newer (Blackwell needs 12.8+), CMake 3.24+, g++, Python 3.12+ with `venv`
(the pinned `numpy` has no build for older versions).
A direct wired link between the nodes is strongly preferred.

The operator reported about 16–24 tok/s decode on this hardware with the original launch scripts.
The scripts here are a cleaned-up version of those and still need a fresh run on real machines.

## Files

| File | Purpose |
| --- | --- |
| `config.example.env` | Copy to `config.env` on each node |
| `requirements.txt` | Pinned Python packages for `.venv` |
| `weights.sha256` | SHA-256 of all nine weight files at the pinned Hugging Face revision |
| `scripts/preflight.sh` | Read-only hardware and toolchain check |
| `scripts/build_maya_ds4.sh` | Clone v1.2.48, build `maya-ds4` for `CUDA_ARCH`, create the venv |
| `scripts/download_weights.sh` | Resumable, verified download |
| `scripts/pack_model.sh` | Build the zero-copy `maya-ds4/` index |
| `scripts/sync_to_back.sh` | Copy weights and index to the back node |
| `scripts/run_ds4_back.sh`, `scripts/run_ds4_front_serve.sh` | Foreground `exec` launchers |
| `scripts/check_ready.py` | Expected model listed, then a text request with a checked answer |
| `ds4_front.example.json` | Template the front launcher renders to `$MAYA_ROOT/ds4_front.json` |
| `dual_ds4.profile.example.toml` | Example for an external session manager |

## Network and security

The default HTTP address is `127.0.0.1`. Reach it from another PC through an SSH tunnel:

```bash
ssh -N -L 127.0.0.1:18080:127.0.0.1:8080 <front-node-ssh-alias>
```

To listen on the LAN, set `MAYA_HTTP_HOST` **and** `MAYA_API_KEY` (at least 16 characters, for
example `openssl rand -hex 24`). The front launcher refuses a non-loopback address without a key.
The key is read from the environment so it does not show up in the process list. The link is plain
HTTP: use it on a trusted network only.

Port 19090 on the back node has **no authentication and no encryption**. `MAYA_POOL_PEER` only
filters by source address. Firewall both ports:

```bash
# Front node: only the controlling PC may reach the API.
sudo ufw allow from <controller-ip> to any port 8080 proto tcp
sudo ufw deny 8080/tcp
# Back node: only the front node may reach the part server.
sudo ufw allow from <front-node-ip> to any port 19090 proto tcp
sudo ufw deny 19090/tcp
```

Add your SSH allow rule before enabling `ufw`, or you lock yourself out.

## Pitfalls

| Symptom | Cause and fix |
| --- | --- |
| Engine or tmux session disappears during the preload | `systemd-oomd` reacts to the page-cache pressure of a large `--ssd-cache`. `check_oomd.sh` refuses to start while it runs. |
| RAM use far above the cache size | `--mmap-experts auto` with `--ssd-cache` keeps two copies. Keep `--mmap-experts on`. |
| Experts slow down after a while with `--ssd-cache off` | They sit in evictable page cache instead of the engine's own memory. Set a cache size. |
| A request with an image is rejected | Expected: the split does not carry pictures (above). |
| `nvcc` rejects the compiler | Set `HOST_COMPILER=g++-14` (or an older release) and rebuild. |
| Port 8080 opens but requests fail | An open port is not readiness. Use `check_ready.py`. |
| Front cannot connect | Start the back node first and wait for `:19090`. Check `MAYA_POOL_PEER` is the front's address as the back sees it. |
| Changed layer split | `MAYA_SPLIT` must be the same on both nodes. |

Cache sizes: 44 GB on a 64 GB front node and 22 GB on a 32 GB back node. About 70 % is loaded at
start and it grows up to the cap, so allow a few minutes before the first answer.

## Logs

Both launchers stay in the foreground and also append to `$MAYA_ROOT/logs/` (`front-*.log`,
`back-*.log`). Set `MAYA_LOG_DIR` to put them elsewhere. The first start can take several minutes;
give `check_ready.py --timeout 900` on slow disks (the default is 240 seconds).

## Sources

- Engine: [mw00/project-maya](https://github.com/mw00/project-maya) tag `v1.2.48`
  (commit `580ba5b`), MIT and component licences. This repo ships no Maya source for this recipe.
- Weights: [peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF](https://huggingface.co/peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF)
  at revision `44a69fda788a7faacb54b71e49fdbe35244bcbaa`.
