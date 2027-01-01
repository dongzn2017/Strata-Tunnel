# Deployment guide for a local AI agent

You are deploying the `maya-v1.2.48-ds4` recipe: one model split over two Linux PCs. Follow the
steps in order. Report the output of each check. If a check fails, stop and say what failed.

## Rules

- **Ask before**: downloading weights, installing system packages, changing systemd or the
  firewall, starting or stopping any model server, and opening a port beyond `127.0.0.1`.
- Never kill a process or a tmux session you did not start, even if it holds the GPU or the port.
  Tell the user what is using it instead.
- Never print or commit `MAYA_API_KEY`, and never commit `config.env`.
- Run commands on the node named in the step. `cd` to `recipes/maya-v1.2.48-ds4` first.
- This repository does not manage sessions. Launchers stay in the foreground; if the user wants
  them in the background, the user's own tool (tmux, Cockpit, systemd) does that.

## 0. Collect facts (ask the user)

1. Which machine is the front node (64 GB RAM) and which is the back node (32 GB RAM)?
2. The IP address each node uses on the link between them.
3. Where to put the engine (`MAYA_ROOT`) and the model (`MODEL_DIR`), on NVMe.
4. Is anything already running on either GPU?

## 1. Configure — both nodes

```bash
git clone https://github.com/dongzn2017/Strata-Tunnel.git
cd Strata-Tunnel/recipes/maya-v1.2.48-ds4
cp config.example.env config.env
chmod 600 config.env                                      # it may hold the API key
nvidia-smi --query-gpu=compute_cap --format=csv,noheader   # 12.0 means CUDA_ARCH=120
```

Edit `config.env`, then load it in **every new shell** before any script:

```bash
set -a; . ./config.env; set +a
```

## 2. Preflight — read only

```bash
./scripts/preflight.sh front     # on the front node
./scripts/preflight.sh back      # on the back node
```

Success: last line `PREFLIGHT OK`. Each `PROBLEM:` line must be resolved first. If
`systemd-oomd` is active, explain why it matters and ask before disabling it.

## 3. Build — both nodes (ask first)

```bash
./scripts/build_maya_ds4.sh
```

Success: `DONE: <build dir>/maya-ds4 and <MAYA_ROOT>/.venv`. The build directory is
`$MAYA_ROOT/build-sm$CUDA_ARCH`.

## 4. Weights — front node (ask first, about 265 GB)

```bash
./scripts/download_weights.sh
./scripts/pack_model.sh
```

Success: `DONE: weights verified`, then `DONE: <MODEL_DIR>/maya-ds4`. The download resumes; run it
again after an interruption. A SHA-256 mismatch means delete the `.part` file and retry. Never
skip verification.

## 5. Copy to the back node — front node

Needs an SSH key login from the front node to the back node.

```bash
BACK_SSH=<alias> BACK_MODEL_DIR=<absolute path on back> ./scripts/sync_to_back.sh
```

Success: it prints `model_dir <BACK_MODEL_DIR>`. **On the back node**, set `MODEL_DIR` in
`config.env` to that same path and load the file again.

## 6. Start (ask first)

First check that port 19090 on the back node is firewalled to the front node only; it has no
authentication ([rules](recipes/maya-v1.2.48-ds4/README.md#network-and-security)). If it is not, tell
the user and let them decide before starting.

Check both GPUs are free: `nvidia-smi --query-gpu=memory.used --format=csv,noheader` should be
below 500 MiB. Then, in a terminal that stays open on each node:

```bash
./scripts/run_ds4_back.sh            # back node first; wait until it listens on 19090
./scripts/run_ds4_front_serve.sh     # then the front node
```

Do not run these through a tool call that waits for the command to finish: they never exit.

## 7. Verify — front node, second terminal

```bash
python3 scripts/check_ready.py
```

Success: `model: ds4-1214-maya-xs`, `text ok:`, `READY`. It waits up to 240 seconds; on a slow
first start run it again with `--timeout 900`. An open port alone is not success. If you set
`MAYA_API_KEY`, load `config.env` so the check can use it.

This split is **text only**: the engine does not carry pictures across the two PCs.

The endpoint is `http://127.0.0.1:8080/v1`, model `ds4-1214-maya-xs`, context 131072, output
16384. From another PC:

```bash
ssh -N -L 127.0.0.1:18080:127.0.0.1:8080 <front-node-ssh-alias>
```

## 8. Stop

Press Ctrl+C in the front terminal, then in the back terminal. Check both GPUs are back under
500 MiB.

## When something fails

| Symptom | Do this |
| --- | --- |
| Launcher says `no binary` | Wrong `CUDA_ARCH` for this node, or the build did not run. |
| Front exits: cannot connect | Back not listening, wrong `MAYA_BACK_IP`, or `MAYA_POOL_PEER` is not the front's address. |
| Process vanishes during loading | Check `check_oomd.sh` and `journalctl -u systemd-oomd`. |
| A request with an image fails | Expected: this split is text only. |
| Anything else | Read the newest file in `$MAYA_ROOT/logs/` on both nodes and quote the error. |

More detail and network rules: [the recipe README](recipes/maya-v1.2.48-ds4/README.md).
