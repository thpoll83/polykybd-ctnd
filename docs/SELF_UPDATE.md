# Rig self-update mechanism

Extracted from `CLAUDE.md` 2026-09-14. The prose is unchanged; only heading levels
and relative links were adjusted to suit a standalone file.

## Self-update mechanism

- **`scripts/self-update.sh`** is the single actuator, run by both the timer
  (unattended) and the UI button. It fetches the tracked branch (`update.branch`
  in `config.yaml`, default `main`), and if behind: **defers while busy** (polls
  `GET /status`; any status other than `idle`/`error` ⇒ skip this tick, retry
  next — never aborts a flash/HIL run), else fast-forwards (`--ff-only`, so it
  never clobbers the gitignored `config.yaml` or rewrites history), pip-installs
  only if `requirements.txt` changed, and `sudo systemctl restart
  polykybd-ctnd`. The whole body is in a `{ … }` group with an explicit `exit` so
  bash parses the entire file before running — a pull that rewrites the script
  mid-run can't desync the interpreter. `--check` reports behind/ahead without
  applying (exit 10 = behind); `--no-restart` pulls without bouncing the service.
- **A CI job also defers the update.** A HIL or perf job is a separate process
  that `GET /status` does not report. It holds the rig lock (`var/rig.lock`, an
  `fcntl.flock` taken in `station/rig_lock.py`) for the whole run. The script
  asks for the same lock with `flock -n`. When the lock is held it skips this
  tick. When it gets the lock it keeps it until it exits, so a CI job that
  starts during the apply waits until the script has ended. With
  `--no-restart` (the UI's fallback path) the script ends, and releases the
  lock, before the UI restarts the service. The UI restarts only when the
  script moved `HEAD`, and only when the rig is free; otherwise the code watch
  below restarts it later.
  When `flock` is not installed, or the lock file cannot be opened, the script
  logs a `WARNING` line and continues without the lock.
- **The script also defers while a CI job runs.** A CI job does not hold the rig
  lock between two of its steps (the sync, the artifact download, the run). The
  runner has one `Runner.Worker` process per job, and the script skips this tick
  while one exists. This is the same test as `_ci_job_on_rig()` in
  `station/ui/app.py`.
- **The CI sync takes the rig lock.** The firmware workflow's "Sync station to
  current ctnd main" step runs `venv/bin/python -u -m station.ci_sync`
  (`station/ci_sync.py`). It forces the checkout to `origin/main`
  (`git checkout -q -f -B main origin/main`) and reinstalls the Python
  dependencies when `requirements.txt` changed, all while it holds the rig lock.
  - Lock free: it syncs at once.
  - Lock held (a run started from the UI, or this script): it waits up to
    `CI_SYNC_LOCK_WAIT_S` (15 min). If the lock is still held, it prints an
    `ERROR` line with the holder and exits 1, so the job fails and the code is
    not changed. Re-run the job when the rig is free. `--lock-wait SECONDS`
    sets a shorter wait for a job whose own time limit is 15 min or less (the
    perf job), so the job ends with this message and is not cancelled.
  - Fetch failed or gave no answer in time: a `WARNING` line, exit 0, and the
    job runs on the installed code (as before).
  - `git checkout` gave no answer in time: exit 1. The checkout can then hold
    files of two commits; the next sync repairs it.
  - The UI refuses a new rig action during the whole CI job (it sees the
    `Runner.Worker` process), and this script defers. So neither can change the
    code or start a run between the sync and the test.
- **The UI service restarts itself after the checkout changed.** The CI sync
  and the UI's fallback update can change the checkout without a restart. The
  service remembers the commit it started on. Every `CODE_WATCH_INTERVAL_S`
  (30 s) it compares that commit with `HEAD` (`_code_watch_once()` in
  `station/ui/app.py`). When the two differ in `station/` or `requirements.txt`,
  it runs `sudo -n systemctl restart polykybd-ctnd.service`, but only when all
  of these hold:
  - its status is `idle` or `error`,
  - no CI job runs on the rig (no `Runner.Worker` process, and GitHub does not
    report the runner busy),
  - no run from this UI holds the UI's own lock,
  - it gets the rig lock without waiting.

  It holds both locks while systemd stops it, so no run can start during the
  restart. While the rig is in use it tries again at the next check, so the
  restart happens after the CI job or the UI run has ended. A commit that
  changes only docs, tests or scripts causes no restart. A process that is not
  `polykybd-ctnd.service` (a development server started by hand; the test is
  `/proc/self/cgroup`) never restarts the service. A restart that fails (for
  example a missing sudoers grant) is logged once with the command to run by
  hand, and is not tried again for the same commit.
- **Time limits.** Every `git`, `pip`, `systemctl`, `uhubctl` and `picotool`
  call of the station and of this script has a time limit. The values and the
  reason for each are in `station/timeouts.py`. The shell scripts repeat the
  values they use, and `tests/timeouts_test.py` compares the copies. A call that
  reaches its limit is logged and counts as failed: this script ends, and the
  next timer tick starts again. `systemctl restart` gets 120 s, because systemd
  itself waits up to 90 s for the old process. The limit for the runner service
  is inside the root-owned wrapper (`scripts/runner-ctl.sh`), so it applies only
  after `sudo bash ./scripts/setup.sh --units-only` has installed the new copy.
- **Known gaps.**
  - A UI service that started before this feature was installed has no code
    watch. The first update that brings the feature must restart the service:
    the timer path does that; after a CI sync alone, restart it once by hand.
  - A CI job that starts within the few seconds of a restart is not delayed.
    The service sets the RUN and BOOTSEL pins to released when it starts. A job
    needs longer than that for its sync and artifact download before it flashes.
- **`polykybd-update.service`** (oneshot) runs the script in its **own cgroup**,
  so the `restart polykybd-ctnd` it issues at the end does not kill the updater.
  **`polykybd-update.timer`** fires it `OnBootSec=2min` then every 5 min.
- **UI**: the `UPDATE` header badge (`app.py` `_update_poll_once`, 120 s) shows
  `UP ✓` (current) / `UP ↓N` (behind) / `UP …` (updating); tap = two-tap-confirm
  `update_now`, which fetches, logs the incoming commits, and kicks the oneshot
  via `sudo -n systemctl start --no-block polykybd-update.service`. The badge
  re-polls to `current` after the service restarts and the browser reconnects.
- **`setup.sh`** installs both units (enables the timer) and a scoped
  `/etc/sudoers.d/polykybd-update` granting the station user NOPASSWD on exactly
  `systemctl restart polykybd-ctnd.service` and `systemctl start
  polykybd-update.service`.
- ⚠️ **A rig provisioned before a unit landed never gets it — `setup.sh` is the
  only installer, and nothing re-runs it.** Hit 2026-08-03: the UPDATE button
  failed with `Unit polykybd-update.service not found`, i.e. the rig predates the
  self-update feature, so **the timer was missing too and unattended updates had
  never run there** (HIL was unaffected only because `qmk-test.yml` force-syncs
  the station to `origin/main` itself — see the stale-rig warning in `CLAUDE.md` § Development workflow). The unit
  is just the *carrier*; `scripts/self-update.sh` is the actuator, so `update_now`
  now falls back to running it in-process (`--no-restart`, then a separate
  `systemctl restart` — the script's own restart would tear down the UI's cgroup
  mid-pull) and `_diagnose_unit_start_failure()` distinguishes a missing unit from
  a missing sudoers grant, which need opposite fixes. Recovery is
  **`sudo bash ./scripts/setup.sh --units-only`** (`bash …`, not `./…`: an older
  checkout lacks the execute bit, and with no `x` bit set *even root* gets
  `Permission denied`) — installs only the units + service
  sudoers grants (no apt, no venv rebuild, no `config.yaml`/chown churn), which is
  what you want on a *working* rig. Don't send someone through a full `setup.sh`
  run to drop two files.
  - ⚠️ **Why it hid for the rig's whole life: the CI force-sync masked it.** The
    "Sync station to current ctnd main" step was added so a *lagging* timer
    couldn't leave HIL on stale code — and it also removed the only symptom that
    would have revealed a timer that was never installed *at all*. HIL stayed
    green throughout; the UPDATE badge polls git directly, so it correctly showed
    "N behind" while reporting nothing about whether the mechanism that applies
    updates exists. Generalise before adding the next such workaround: **a
    compensating sync hides the difference between "slow" and "absent", and
    nothing here checks that the installed units/grants still match the repo.**

