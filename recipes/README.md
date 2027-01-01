# Recipes

One directory per tested setup. Each one carries everything it needs: a README, a
`config.example.env`, foreground `exec` launchers under `scripts/`, and a readiness check.

| Recipe | Engine | Topology | Status |
| --- | --- | --- | --- |
| [maya-v1.2.48-ds4](maya-v1.2.48-ds4/README.md) | Project Maya | two PCs, 12 GB + 12 GB | first release recipe |
| — | Basalt | single and dual GPU | planned |
| — | Strata | single and dual PC | planned |

## Adding a recipe

- Name it `<engine>-<version>-<model>`.
- Pin the engine commit or release, and the model revision with SHA-256 sums.
- Bind to `127.0.0.1` by default and refuse other addresses without a key.
- Launchers end in `exec` and stay in the foreground; no `nohup`, no `setsid`, no daemon.
- Use placeholders only: no real addresses, user names or personal paths.
- Run `python -m unittest discover -s tests -v`.
