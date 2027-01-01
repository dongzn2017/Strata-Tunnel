# MayaEngine v2.0.0 TCP stage split (archive, not for production)

A cross-PC stage split patch for [mw00/MayaEngine](https://github.com/mw00/MayaEngine) **`v2.0.0`**
(commit `472f6512d9a1`), tried with GLM-5.3-Flash Maya-S24 on a 12 GB + 64 GB node and a
12 GB + 32 GB node over 5GbE.

**Do not use this for daily work.** It was set aside after problems on the v2.0.x line, and the
weights it was measured with are no longer kept. The [v1.2.48 recipe](../../recipes/maya-v1.2.48-ds4/README.md)
is the maintained path. The patch applies cleanly to the pinned commit; it has not been rebuilt or
rerun for this release.

## Contents

| Path | What it is |
| --- | --- |
| `patches/maya-v2.0.0-tcp-phase2.5.patch` | 16 files in `maya-core/`, 2 in `maya_app/` |
| `scripts/build_maya_tcp.sh` | Clone, check the commit, apply, build |
| `scripts/run_back.sh`, `scripts/run_front_serve.sh` | Launchers |
| `dual_glm53.profile.example.toml` | Example for an external session manager |
| `licenses/` | Upstream licence texts and NOTICE |

## Use

```bash
# each node, with its own compute capability
CUDA_ARCH=86 SRC_DIR="$HOME/maya-v2-tcp" ./scripts/build_maya_tcp.sh

# back node first
CUDA_ARCH=86 MODEL_PATH=<first-shard.gguf> MAYA_TCP_LISTEN=<back-node-ip>:19090 ./scripts/run_back.sh
# then the front node
CUDA_ARCH=120 MODEL_PATH=<first-shard.gguf> MAYA_TCP_PEER=<back-node-ip>:19090 ./scripts/run_front_serve.sh
```

## Security

The patched TCP listener accepts **any** connection: no authentication, no encryption, no peer
filter. Firewall port 19090 so that only the front node can reach it. The HTTP server listens on
`127.0.0.1` by default; another address needs `MAYA_API_KEY`, which `maya_app serve` only takes on
the command line, so local users can see it in the process list.

## Reported results

Measured by the author with the original scripts, not re-verified: 4K prefill 315–328 tok/s
(24.85 in phase 1), 4K decode 18.31 tok/s with built-in MTP (draft 1, `0:30` + `30:46`),
11.69 tok/s with drafting off.

## Licences and attribution

MayaEngine (maya-core) by Peasant Smith / Project Maya - https://github.com/mw00/MayaEngine
(Apache-2.0; see NOTICE).

The patch is a **modification** of MayaEngine `v2.0.0` made by Strata-Tunnel contributors:

- changes under `maya-core/`, including the two new `tcp_stage_transport` files, are offered under
  [Apache-2.0](licenses/MayaEngine-Apache-2.0.txt), with the upstream
  [NOTICE](licenses/MayaEngine-NOTICE.txt);
- changes under `maya_app/` follow the upstream [MIT licence](licenses/MayaEngine-MIT.txt).

The patch contains short excerpts of upstream source as diff context. It is not endorsed by the
upstream project, and "MayaEngine" and "Project Maya" are their marks. Model weights have their own
licences and are not distributed here.
