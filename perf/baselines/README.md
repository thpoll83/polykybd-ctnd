# Performance baselines

A perf report compares a run with two earlier ones:

| column | what it is | where it comes from |
|---|---|---|
| **release** | the last firmware release | the asset `perf_split72_v<version>.json` of the newest release that has one, else `<label>.json` here |
| **before** | `PolyKybd` just before the change | the newest perf run on the `PolyKybd` branch |
| **this run** | the change | the run itself |

The verdict (🔺 / 🟢, ±15 % by default) is against **before**, so it is about the change.
The release column shows the drift since the last release, which small steps would hide.
Without a "before" the verdict is against the release.

## When to measure

- **Every release**: `release.yml` in qmk_firmware starts the run, and its report becomes
  an asset of the release.
- **Before a change that can move the timing**, such as an upstream merge: start
  `qmk-test.yml` on `PolyKybd` with `tier: perf`, and wait for it. Then label the PR
  `hil-perf`.

No file is rewritten by a run. A baseline that rewrites itself hides a slow regression,
because each run looks fine against the one before it.

## The files here

`split72.json` is the report of release 1.29.6 (`5e3e1b7c53`, 2026-12-26). It is the
release column until a newer release has a perf asset, and the baseline of **Measure
Perf** in the station UI. To move it, commit the `perf-report.json` of a release run and
say why in the message.

A file whose `schema` does not match `REPORT_SCHEMA` of the runner is ignored with a
warning. The runner also accepts `--update-baseline` for local work; CI resets the rig's
checkout before every run, so only a committed file stays.
