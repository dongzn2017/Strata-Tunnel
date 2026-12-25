# Strata-Tunnel v1.0.0 Release Notes — Clean Decoupling (Strategy + Protocol + Checks Only)

## Breaking Architectural Changes

1. **Removed embedded `cockpit/` monorepo directory (14 legacy files deleted)**
   - Control-plane UIs, visual launchers, voice commanders, and MCP plugins no longer live inside `Strata-Tunnel`.
   - Added [`ecosystem.json`](ecosystem.json) and zero-dependency [`fetch-companion.py`](fetch-companion.py) so users (or AI assistants) can pull independent companion repositories (**AI Cockpit**, **EarthDive MCP**) cleanly into gitignored `.companions/` without ever merging them into one monolithic repository.

2. **Explicit Strategy-First & Compilation Scope Boundary**
   - Added [`docs/strategies/OVERVIEW.md`](docs/strategies/OVERVIEW.md) and [`docs/strategies/CROSS-COMPILE-AND-GOTCHAS.md`](docs/strategies/CROSS-COMPILE-AND-GOTCHAS.md).
   - Clearly documents why script-level automatic engine recompilation across fast-moving upstream releases is intentionally out of scope, focusing instead on:
     - Reproducible pinned-commit patches & SHM/TCP transport sources,
     - Cross-compilation strategies (`sm_86` + `sm_120` from one CUDA 13.5 host, `GGML_NATIVE=OFF` across Intel→AMD),
     - Battle-tested gotchas (GCC 15 `kSlice` lambda bug, Strata `v0.2.42+` `systemd-oomd` cold-start throttling fix, shared CUDA 13 runtime hygiene, zero-VRAM CPU `mmproj` vision on `llama.cpp`).

3. **New Runnable Multi-Host Preflight Checker (`checks/preflight-check.py`)**
   - Zero-dependency Python CLI probing local or SSH compute nodes in parallel for GPU model/`sm_XX`/VRAM/PCIe, NIC link speed & MTU, RAM/disk headroom, CUDA `nvcc` version, GCC 15 warnings, and active `systemd-oomd`, then recommending optimal inference strategies (with `--json` output for coding agents).

4. **Repository-Wide Sanitization & Regression Guardrails**
   - Removed all remaining legacy personal paths, hostnames, and private LAN IPs across scripts, examples, and docs.
   - Expanded [`test_tunnel_decoupling.py`](test_tunnel_decoupling.py) to enforce zero embedded `cockpit/` regression, `ecosystem.json` / `fetch-companion.py` integrity, `checks/preflight-check.py` simulation checks, and automated zero-leak auditing.
