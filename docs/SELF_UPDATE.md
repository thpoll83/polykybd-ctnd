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
  applying (exit 10 = behind); `--no-restart` pulls and leaves out only the restart of this script. It does
  not keep the old code running: the UI's code watch (below) restarts the
  service at its next check with a free rig, when the pull changed station code.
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
- **The CI sync takes the rig lock.** `venv/bin/python -u -m station.ci_sync`
  (`station/ci_sync.py`) is the sync for the firmware workflow's "Sync station
  to current ctnd main" step. The workflow calls it after a follow-up change in
  `qmk_firmware` (`.github/workflows/qmk-test.yml`). Until that change is
  merged, the step runs its own git commands without the rig lock, and nothing
  below applies to it. The module forces the checkout to `origin/main`
  (`git checkout -q -f -B main origin/main`) and installs the Python
  dependencies when needed (see below), all while it holds the rig lock.
  - Lock free: it syncs at once.
  - Lock held (a run started from the UI, or this script): it waits up to
    `CI_SYNC_LOCK_WAIT_S` (15 min). If the lock is still held, it prints an
    `ERROR` line with the holder and exits 1, so the job fails and the code is
    not changed. Re-run the job when the rig is free. `--lock-wait SECONDS`
    sets a shorter wait for a job whose own time limit is 15 min or less (the
    perf job), so the job ends with this message and is not cancelled.
  - Fetch failed or gave no answer in time: a `WARNING` line, and the job runs
    on the installed code (as before). The dependency check below still runs:
    a pending install is done, and a failed one exits 1.
  - `git checkout` failed or gave no answer in time: it is done a second
    time. When that fails too, the script exits 1 and writes
    `var/checkout-broken` before it releases the lock, because the checkout can
    then hold files of two commits. While that file exists the UI refuses rig
    actions and does not restart. The next sync checks out again, also when
    its fetch fails, and removes the file after a checkout that succeeded.
  - A `.git/index.lock` left by a git process that was stopped at its time
    limit is removed before a checkout, but only when no git process works in
    the checkout. A git process that cannot be inspected (another user's)
    counts as working there, and a lock that was replaced during the check
    stays. A replaced lock that cannot be put back is kept as
    `.git/index.lock.stale.<pid>`, and the sync exits 1 without a checkout.
  - Dependencies: `var/requirements-installed` holds the `requirements.txt`
    blob id of the last `pip install` that succeeded. pip runs whenever the
    checked-out file differs from it (also with no record at all). The record
    is removed before pip starts and written only after pip succeeded. A
    failed pip exits 1, and the next sync installs again. A record that
    cannot be written after pip succeeded is a failed install too, in the sync
    and in `self-update.sh` (the log says `the install is not recorded`): make
    `var/` writable for the station user. `self-update.sh` uses
    the same file: it installs on a tick where the checkout is already up to
    date, and it does not restart the service after a failed install. On
    that tick it reads the record again after it took the rig lock, because
    another run can have installed in the meantime.
    - When git cannot say which `requirements.txt` the commit has (its time
      limit, another error), that is not read as "the commit has none": the
      sync exits 1, `self-update.sh` exits 1 without a restart, and the UI
      does not restart. The next run asks git again.
    - A `requirements.txt` with a local change is not installed (pip would
      read the file, and the record would name the committed one): the sync
      and `self-update.sh` exit 1. This is possible only when there was no
      checkout, for example after a failed fetch.
  - `self-update.sh` reads `var/checkout-broken` after it took the rig lock
    and exits 0 while the file exists: it does not install from these files
    and does not restart. When its own fast-forward reaches the time limit, it
    puts the files of the old commit back (`git reset --hard`) before it
    releases the lock. The old commit is read after the lock is taken. When
    the reset fails, or when tracked files had local edits (a reset would
    remove them; staged edits count), or when the script runs without the rig
    lock, it writes `var/checkout-broken` and does not reset.
  - The UI refuses a new rig action during the whole CI job (it sees the
    `Runner.Worker` process), and this script defers. So neither can change the
    code or start a run between the sync and the test.
- **The UI service restarts itself after the checkout changed.** The CI sync
  and the UI's fallback update can change the checkout without a restart. The
  service remembers the commit it started on. Every `CODE_WATCH_INTERVAL_S`
  (30 s) it compares that commit with `HEAD` (`_code_watch_once()` in
  `station/ui/app.py`). It also compares `var/requirements-installed` with the
  value it read at its start, so a pip install on an unchanged checkout (by a CI
  sync or the Update button) restarts it too. pip removes the record before it
  starts, so a record file that does not exist clears the start value (a file
  it cannot read does not; a record it cannot read at its start is replaced
  by the first one it can read; an install before that read is not seen, so
  restart the service by hand): the next install counts as a change, also when it writes the same value, and a restart that failed
  for the earlier install is tried again. When the commits differ in
  `station/` or `requirements.txt`, or the install record changed, it runs `sudo -n systemctl restart polykybd-ctnd.service`, but only when all
  of these hold:
  - its status is `idle` or `error`,
  - no CI job runs on the rig (no `Runner.Worker` process, and GitHub does not
    report the runner busy),
  - no run from this UI holds the UI's own lock,
  - no manual control of the UI (USB power, BOOTSEL, reset, handedness) is at
    work; one that runs at once takes no lock, so the service counts them for
    this check
    (`GET /status` reports the same as `manual_action`, and `self-update.sh`
    skips its tick while it is true). The same holds while a click on such a
    control waits in the queue
    ([`HIL_SUITE_NOTES.md`](HIL_SUITE_NOTES.md) → *The rig lock*). The script
    asks `/status` a second time directly before its restart. When a control
    is at work then, it does not restart, writes `var/restart-pending`, and
    the next run restarts (also when the checkout is up to date by then). It
    does the same when that second request gets no usable answer (curl's time
    limit, an HTTP error): the service runs, and a control can be at work. A
    refused connection (curl exit 7) means the service does not run, and the
    script restarts. ⚠️ A UI service that runs but never answers `/status` is
    therefore not restarted by the script: `sudo systemctl restart
    polykybd-ctnd.service`. When `var/restart-pending` cannot be written, the
    script exits 1 and logs the same command: no later run would restart. The
    UI service removes `var/restart-pending` when it starts, so a restart by
    its own code watch is not followed by a second one. A click is counted
    from before its check of the rig lock, and the script holds the rig lock
    when it asks: a click after that request finds the lock held and waits in
    the queue. Such a click is lost at the restart (the service log names it).
    When the script could not open the lock file, a control that starts after
    the second request can still be cut off,
  - it gets the rig lock without waiting (a lock file it cannot open counts as
    a rig in use: it tries again at the next check),
  - `var/checkout-broken` does not exist,
  - `var/requirements-installed` matches the checked-out `requirements.txt`.

  The last two are read again after the rig lock is taken, because a CI sync
  that held the lock until then can have changed them. A rig action from the
  UI (Flash, Run Tests, Measure Perf) reads both at the same point and is
  refused with a log line when either fails: after a failed pip install the
  venv matches no `requirements.txt`. Outside a git checkout the dependency
  check is left out.

  It holds both locks while systemd stops it, so no run can start during the
  restart. While the rig is in use it tries again at the next check, so the
  restart happens after the CI job or the UI run has ended. A commit that
  changes only docs, tests or scripts causes no restart. A process that is not
  `polykybd-ctnd.service` (a development server started by hand; the test is
  `/proc/self/cgroup`) never restarts the service. A restart that fails (for
  example a missing sudoers grant) is logged once with the command to run by
  hand, and is not tried again for the same commit. A restart that reached its
  time limit is tried again at a later check, when systemd has no job for the
  service any more. The start commit is read
  when the module loads, before the station modules are imported, so a sync
  during the start is also seen.
- **Time limits.** Every `git`, `pip`, `systemctl`, `uhubctl` and `picotool`
  call of the station and of this script has a time limit. The values and the
  reason for each are in `station/timeouts.py`. The shell scripts repeat the
  values they use, and `tests/timeouts_test.py` compares the copies. A call that
  reaches its limit is logged and counts as failed.
  - **A limit never releases the rig lock while the command may still run.**
    After the limit, `run_bounded()` sends a `sudo` command SIGTERM only, never
    SIGKILL. sudo passes SIGTERM on to its command and exits when the command
    has exited, so the wait for the sudo process is the wait for the root
    command. SIGKILL cannot be passed on: it would end sudo while the command
    still runs. If the command does not end within 5 s, one log line names the
    command and the pid to use with `sudo kill`, and the call waits, with no
    limit, until the command has ended. Only then the caller gets the failure.
    Ctrl-C follows the same rule. For the whole sudo call, SIGINT has a
    handler that raises nothing (main thread only; no other thread gets a
    KeyboardInterrupt). The first Ctrl-C sends SIGTERM to sudo and logs the
    pid; each later one is logged as ignored. `run_bounded()` raises
    KeyboardInterrupt when the command has ended. A process that ignores
    SIGINT keeps ignoring it.
    So the rig stays locked, and the log says why. sudo is started in its own
    session, because it does not pass on a signal that comes from the process
    group of its command. A command that does not run through sudo gets
    SIGTERM, then SIGKILL.
  - The UI's fallback update runs `self-update.sh` with one limit for the
    whole script (`UPDATE_SCRIPT_TIMEOUT_S`, 1655 s: every call of the script
    once at its own limit, plus one minute). At that limit the UI stops every process of the script's
    session (SIGTERM, then SIGKILL) and waits until all have ended. The
    process group is not enough: `timeout` puts git and pip into a group of
    their own, and they hold the rig lock of the script.
  - `systemctl restart` gets 120 s, because systemd itself waits up to 90 s for
    the old process. After that limit the restart job can still be queued in
    systemd. This script and the UI keep the rig lock until
    `systemctl show -p Job polykybd-ctnd.service` reports no job.
  - The limit for the runner service is inside the root-owned wrapper
    (`scripts/runner-ctl.sh`), so it applies only after
    `sudo bash ./scripts/setup.sh --units-only` has installed the new copy.
    `register-runner.sh --no-reinstall` removes the credentials only when
    `systemctl is-active` reports the runner as not active (exit 3). When the
    stop reached its limit, the runner is still active, or the query failed or
    gave no answer, it stops with an error and the registration is unchanged.
- **Known gaps.**
  - SIGTERM to the station process itself (for example `systemctl stop`
    during a run) ends it at once. Its rig lock is then free while a sudo
    command it started can still run.
  - On a rig that has no `var/requirements-installed` yet, the service does
    not restart itself and the UI refuses rig actions until one sync or one
    timer run has installed the dependencies and written the file.
  - A UI service that started before this feature was installed has no code
    watch. The first update that brings the feature must restart the service:
    the timer path does that; after a CI sync alone, restart it once by hand.
  - A CI sync that is killed (SIGKILL, power loss) while git changes files
    writes no `var/checkout-broken`. If HEAD still names the old commit,
    the UI accepts the mixed files.
  - A CI job that starts within the few seconds of a restart is not delayed.
    The service sets the RUN and BOOTSEL pins to released when it starts. A job
    needs longer than that for its sync and artifact download before it flashes.
- **`polykybd-update.service`** (oneshot) runs the script in its **own cgroup**,
  so the `restart polykybd-ctnd` it issues at the end does not kill the updater.
  **`polykybd-update.timer`** fires it `OnBootSec=2min` then every 5 min.
- **The `UP …` state ends without a restart too.** The Update button sets the
  badge to `UP …`. When the updater ended without a restart (it deferred, or
  the fallback could not restart), the next poll asks systemd whether
  `polykybd-update.service` still runs and sets the badge from git again.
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
  mid-pull; the restart follows a moved HEAD, and also an install of the
  dependencies on an unchanged checkout) and `_diagnose_unit_start_failure()` distinguishes a missing unit from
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

