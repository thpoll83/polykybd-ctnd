# PolyKybd security audit — findings tracker

Cross-repo tracker for the security audit findings (`FW-*` firmware, `HOST-*` host app,
`HIL-*` rig/CI). It lives here because most of the still-open items are rig items, but it
covers every repo in the project — check the **Where** column before going looking for code.

Status verified against: `polykybd-ctnd` @ `0d1463a`, `qmk_firmware` @ `0.11.0`,
`PolyKybdHost` @ `0.11.0`, `polykybd-docs` @ PR #35. **2026-08-29**: an external scan
(Aikido) raised five findings — two real and fixed (HIL-10, HOST-4), three inert in this
fork and recorded under *"Checked and NOT vulnerable"* so the next scan does not re-open
them. That scan also reached a **fifth** repo the ID scheme did not cover
(`Adafruit-GFX-Library`); tracked under `SCAN-1` rather than a new prefix, since the
finding was in an accidentally-committed build directory rather than in our code.

**2027-01-01**: HOST-12 extended to Chinese (same command, same verdict). **2026-12-31**: FW-14, two CodeRabbit concerns on qmk#620 about typed text that reaches another window: one fixed in it, one accepted. HOST-12, our own review of the kanji conversion before its pull request: the unfinished text goes over USB. **2026-12-18**: HOST-10 raised by CodeQL on host#1215 (exponential bind regex in the niri config reader), and a second part by CodeRabbit on ctnd#219 (quadratic block-comment strip in the same reader); both fixed in host#1215 before merge. **2026-12-17**: SCAN-8 re-checked after Dependabot alert 13 (critical, `vite` dev-server code execution): same verdict, not in CI or the firmware; a local `qmk docs` run is now exposed to code execution, not only file reads. **2026-12-06**: SCAN-8, ten Dependabot alerts on upstream QMK's docs generator in
qmk_firmware (not in CI or the firmware; the `vite` alerts apply only to a local `qmk docs` run, accepted), and SCAN-9, a low
Dependabot alert on `minimatch` in the VS Code extension's packaging tool (dev-only,
lock file updated in host#1115). **2026-12-03**: SCAN-7, a Sourcery `defusedxml` finding on the rig-hat fab export
(ctnd#197): inert, the input is our own kicad-cli netlist. **2026-11-24**: FW-13, found by code review while choosing new fuzz targets (after
qmk#476): the slave's split-link `set_buffer` trusted a peer `size` byte; fixed in qmk#479.
The fuzz work in qmk#476 also fixed a font-pack sort index that wrote below a stack array
for packs over 129 fonts (an unsigned resource, see FW-11 for the same input). **2026-11-23**: SCAN-6, an Aikido scan of PolyKybdHost: two `yaml.load` findings (false
positives, both loaders were already safe). HOST-8 from the same scan: Pillow 12.x CVEs
(floor raised to 13.0.0 on Python 3.11+, Python 3.10 accepted, host#1016). **2026-11-17**: SCAN-5, a Dependabot alert on `minimatch` in the VS Code extension's
packaging tool: dev-only and not shipped, fixed with an npm override. **2026-11-16**: HOST-7 raised by CodeQL on host#916 and fixed in the same PR before
merge (exponential regex in the TF2/Apex bind-file reader). **2026-10-25**: HOST-3 extended with the daily archive's read token (no change needed;
recorded). **2026-08-06**: HOST-3 added alongside
the telemetry feature — a single new surface reviewed on its own, not a fresh sweep of the
tracker, so the review scope below still stands. Last full review **2026-08-05 (evening)** —
a *fresh* evaluation of the surfaces FW-2 changed, plus one never examined before. It
raised **FW-9** (executable DOOM pack is unsigned — it bypasses FW-2 entirely), FW-10 and
HOST-2. Earlier the same day: FW-2 enforced, with the unsigned-build escape hatch moved to
an on-keycap ACCEPT/REJECT prompt. Previous review 2026-08-04 (HIL-2 confirmed set; HIL-6
remediated on the rig; HIL-7 raised and fixed; HIL-8 raised and remediated; HIL-9 raised
and partly mitigated; FW-2 key provisioned).

⚠️ **Firmware signing did not, on its own, close the code-execution surface —
the executable DOOM pack was CRC-checked only. FW-9 (below) fixed that with a
load-time Ed25519 check on the pack; the warning is kept as the record of why
signing the firmware image alone was not enough.**

> The finding IDs originate from an audit that was only ever held in session context. This
> file is the first committed record of them, reconstructed and re-verified against the
> code — so treat the *status* here as authoritative and the *numbering* as historical.

## Status at a glance

| ID | Title | Where | Status |
|---|---|---|---|
| FW-1 | ROI clamp | qmk | ✅ fixed |
| FW-2 | Firmware image signing (Ed25519) | qmk / host / docs | ✅ enforced — key provisioned, both verdicts confirmed on hardware |
| FW-9 | Executable DOOM pack (`.plyx`) is CRC-checked, not signed — arbitrary code execution, bypasses FW-2 | qmk | ✅ fixed (load-time Ed25519, qmk #243) |
| FW-10 | Unsigned-flash confirmation is a repeatable input DoS (60 s modal) | qmk | 🟡 accepted + documented |
| FW-3 / FW-5 | Dynamic-keymap buffer OOB | qmk | ✅ fixed (PR #112) |
| FW-4 | `get_overlay` OOB | qmk | ✅ fixed |
| FW-6 | (note only) | qmk | ✅ closed (PR #112) |
| FW-7 | Plain-overlay 1-byte over-read | qmk / host / rig | ✅ fixed as the protocol-11 reframe (#120 / #96 / #43) |
| FW-8 | RLE non-aligned OOB | qmk | ✅ fixed (PR #112) |
| FW-11 | Font-pack (`.plyf`) glyph offset unvalidated — persistent HardFault DoS from an unsigned resource | qmk | ✅ fixed (offset alignment + extent checks) |
| FW-12 | Bulk pipe (CDC) frame parser: bounds of the one buffer; FW_CHUNK writes staging | qmk | ✅ checked, not vulnerable (same gate as HID's FW_UP_CHUNK) |
| FW-13 | Split-link slave `set_buffer` trusted the peer's `size` byte — read past the 36-byte frame into the keymap | qmk | ✅ fixed (qmk#479) |
| FW-14 | 2026-12-31 CodeRabbit on qmk#620 (Japanese kana typed by the keyboard), two concerns about text that reaches another window. (1) A change of the typing mode or the language typed the unfinished kana or Hangul into the window with the focus. (2) Text that Enter ended goes out one character at a time, about 60 ms each (calculated), so a click on another window sends the rest there | qmk | (1) ✅ fixed in qmk#620 (`c825a468`, merged 2026-12-31): a switch forgets the unfinished text. (2) 🟡 accepted by the maintainer and documented (`docs/features/user-languages.md` → *Japanese kana*): the keyboard cannot know which window has the focus |
| HOST-1 | Legacy plaintext window relay on by default | host | ✅ fixed (PR #133) |
| HOST-2 | Confirmation polling holds `worker.exclusive()` for up to 75 s | host | 🟡 accepted + documented |
| HOST-3 | Usage telemetry: new outbound surface, unauthenticated collector, on by default | host | 🟡 accepted + documented |
| HIL-1 | Control UI bound to all interfaces | ctnd | ✅ fixed |
| HIL-2 | Self-hosted runner reachable from fork PRs | qmk *(repo settings)* | ✅ fixed (settings) |
| HIL-3 | Self-update pulls and runs `main` unverified | ctnd | 🔲 open (accepted risk, documented) |
| HIL-4 | Unauthenticated privileged SocketIO handlers | ctnd | 🟡 accepted + documented (mitigated by HIL-1) |
| HIL-5 | Firmware-filename path traversal | ctnd | ✅ fixed |
| HIL-6 | PAT in `config.yaml` with default perms | ctnd | ✅ fixed |
| HIL-7 | Sudoers wildcard admits extra `systemctl` arguments | ctnd | ✅ fixed |
| HIL-8 | Station user holds blanket passwordless root | ctnd *(rig state)* | ✅ fixed (rig) |
| HIL-9 | Operator account and Actions runner are the same user | ctnd *(rig state)* | 🟡 (1) fixed; (2) deferred by decision |
| HIL-10 | `bump-version.yml` interpolates a PR label into a `run:` body — shell injection | qmk, host | ✅ fixed (qmk #251; host copy found and fixed 2026-10-09) |
| HOST-4 | `Pillow` unpinned — CVE-2026-54058 reachable via overlay image open-by-filename | host | ✅ fixed (PR #201) |
| SCAN-1 | 2026-08-29 external scan: 3 findings inert in this fork (upstream workflow, committed build dir, uncompiled doom `textscreen/`) | qmk / gfx | ✅ checked — see "don't re-litigate" |
| HOST-5 | Daylight brightness: a `requests` exception put the user's coordinates in the host log at WARNING, so they reached every log bundle | host | ✅ fixed — host [#428](https://github.com/thpoll83/PolyKybdHost/pull/428) (`12589656`), released in [v1.17.40](https://github.com/thpoll83/PolyKybdHost/releases/tag/v1.17.40) |
| SCAN-2 | 2026-10-21 CodeQL backlog: all 206 open Python alerts triaged against host `057559da` (1.17.34), none needing a code change. HOST-5 was found beside them and CodeQL did NOT raise it | host | ✅ checked — see "don't re-litigate" |
| HOST-6 | Window-report endpoint authenticates the handshake, not each message; the agent keys add a sink for remote agents and a raise relay to the forwarder | host | 🟡 accepted + documented (off by default; two opt-ins, a third for the raise) |
| SCAN-3 | 2026-11-03 Sourcery (opengrep): the overlay generators run `scripts/generate_app_overlays.py` with `subprocess.run` (host#508) — an argv list, no shell, repository paths | host | ✅ checked, not vulnerable (audit note + `nosemgrep`) |
| SCAN-4 | 2026-11-14 Sourcery (trivy): 10 "unknown license" findings on `@vscode/vsce-sign` and its platform packages in the VS Code extension's `package-lock.json` (host#839) — dev-only packaging tool, not in the `.vsix` | host | 🟡 accepted by the maintainer 2026-11-14 |
| SCAN-5 | 2026-11-17 Dependabot: CVE-2026-118764 (GHSA-g3hv-75wg-m249), `minimatch` 10.2.6 under `@vscode/vsce` > `glob` in the VS Code extension's `package-lock.json` — dev-only packaging tool, not in the `.vsix` | host | ✅ checked, not vulnerable; dependency updated in host#970 |
| HOST-7 | Game bind-file reader (`game_assets/key_files.py`, TF2 and Apex): the bind-line regex backtracked exponentially on a line of backslashes, stalling the game-art build thread | host | ✅ fixed in host [#916](https://github.com/thpoll83/PolyKybdHost/pull/916) before merge |
| SCAN-6 | 2026-11-23 Aikido on PolyKybdHost: two `yaml.load` calls flagged as unsafe (B506), already `CSafeLoader`/`SafeLoader` on our own specs | host | ✅ checked, not vulnerable; changed to `yaml.safe_load` anyway, host [#1016](https://github.com/thpoll83/PolyKybdHost/pull/1016) (`0bdb99e`) |
| HOST-8 | 2026-11-23 Aikido on PolyKybdHost: Pillow 12.x CVEs (58 listed). Floor is 13.0.0 on Python 3.11+; Python 3.10 cannot install Pillow 13 | host | 🟡 3.11+ fixed once bootstrap's pip install succeeds (a failed install keeps 12.x until a later launch); 3.10 stays on 12.x, accepted and logged at startup. 🔲 `zerofish` pin (12.2.0) not touched |
| HOST-12 | Kanji and Chinese conversion (HID cmd 55, protocol v62, not merged yet): the host reads the unfinished Japanese or Chinese text from the keyboard. Another program of the user that can open the keyboard's HID interface can read it too, and can answer with other text for the keyboard to type | qmk / host | 🟡 accepted by the maintainer, documented. Only the unfinished text (at most 64 characters), and only while the keyboard shows one of these languages and types it itself. The keyboard types an answer only after the user pressed Space or picked a candidate. The kanji setting is off by default, Chinese is on only after the user chose that the keyboard types it, the text goes into no log, and the picked words are in `kanji_picks.json`, which only the user can read. The dictionary and font downloads (Chinese: the font only) are checked against SHA-256 sums in the source |
| HOST-9 | MCP server for AI assistants (`polyctl mcp`): an assistant can call keyboard tools, and text it read elsewhere can make it call one the user did not ask for (prompt injection) | host | 🟡 accepted + documented (off by default behind `mcp_enabled`; frozen allow-list of 52 tools and 48 control methods, checked by the MCP server and again by the host; no firmware, font-pack or network method, and the only flash write is a user language slot (3 sectors, logged for undo); no `settings.set`, and `settings.get` for `brightness_set_daylight_dependent` only; the keyboard settings it can set are language, brightness, idle style and timeout, glyph script, legend size and placement, tap terms and Auto Shift, lighting and the overlay switch, through their own methods, not logged for undo; the `screen_effect` tool (`screen.fx`) draws moving particles on the keycaps, from a preset or from up to four 8x8 sprites the assistant gives, for at most 300 s, and stops by itself; the host checks every field against the firmware's limits; overlay files written only inside `user_overlays/`, tutorial scripts only inside `assistant_tutorials/`; keys, combos and macros written only through logged `assistant.*` methods; macro text never returned; no line break or tab in an assistant's macro) |
| SCAN-8 | 2026-12-06 Dependabot on qmk_firmware: 10 alerts (2 high) on `vite`, `@vue/server-renderer` and `esbuild` in `builddefs/docsgen/yarn.lock` — upstream QMK's docs site generator, never part of the firmware | qmk | ✅ not vulnerable in CI and the firmware; ✅ accepted for a local `qmk docs` run (the maintainer does not use it, 2026-12-06); 2026-12-17: alert 13 (critical, `vite` dev-server code execution) added, same verdict; the 11 alerts are still open on GitHub, dismissal pending |
| SCAN-9 | 2026-12-06 Dependabot on PolyKybdHost (alert 3, low): `minimatch` 11.0.9 under `@vscode/vsce` > `glob` in the VS Code extension's `package-lock.json` — dev-only packaging tool, not in the `.vsix` (as SCAN-5) | host | ✅ checked, not vulnerable; lock file updated to 11.0.10 in host#1115 |
| SCAN-10 | 2026-12-18 CodeRabbit on PolyKybdHost#1201 (CWE-377): `scripts/run_tests.py` wrote its running-test marker to a fixed name in the shared system temp folder outside CI, and `Path.write_text` follows a link another account placed there. Test tooling only, never shipped | host | ✅ fixed in host#1201 (`bc8cd289`) before merge: outside CI the marker is `.run_tests_current.txt` in the checkout; CI keeps `$RUNNER_TEMP` (per job) |
| HOST-10 | Tiling window manager bindings (`services/wm_bindings.py`, niri): two regexes on the niri config were super-linear on hostile input. (1) The one-line bind regex had a repeated group for the optional properties and backtracked exponentially (CodeQL alert 567, high). (2) The block-comment strip `/\*.*?\*/` ran over the whole file and scanned to its end from every unterminated `/*`: 16,000 openings took 4.05 s, each doubling about 4 to 7 times more (CodeRabbit on ctnd#219). The input is the user's own `$XDG_CONFIG_HOME/niri/config.kdl` (default `~/.config/niri/config.kdl`, read up to 1 MB), read on the core tick every 5 s, so a crafted file would stall that thread | host | ✅ fixed in host [#1215](https://github.com/thpoll83/PolyKybdHost/pull/1215) before merge: (1) the bind line is split by hand (`_kdl_bind`), two plain regexes for the combo and the action, and a 60,000-character hostile line returns at once; (2) block comments are cut in one pass (`_cut_block_comments`): 350,000 unterminated openings (1 MB) take 16 ms. The per-line `//` comment regex stays linear (under 10 ms on 40,000-character hostile lines) |
| HOST-11 | Online location lookup (daylight brightness, regional flags) asked ip-api.com over plain HTTP, the only protocol of its free tier: the answer (coordinates, country, region) could be read and changed on the network path. Found during review of [PolyKybdHost#1258](https://github.com/thpoll83/PolyKybdHost/pull/1258), which made the lookup also choose the regional flags. On by default (*Online location lookup*, `brightness_allow_online_location_lookup` is `True` in `polyhost/settings.py`), so every host with default settings sent the request | host | ✅ fixed in host v1.41.5 ([#1275](https://github.com/thpoll83/PolyKybdHost/pull/1275), published 2026-12-22): the host asks our own Cloudflare Worker `poly-geo` over HTTPS (`geo-lookup/`, `GET /v1/geo` from `request.cf`). The Worker stores and logs nothing and allows 10 requests per minute per IP address. The host asks at most once a day while it runs, and once an hour after a failure. A restart starts a new lookup. Decided by the maintainer 2026-12-22 |

---

## 🔲 Open

### FW-10 — the unsigned-flash confirmation is a repeatable input DoS

Raised **2026-08-05**, as a known cost of the FW-2 escape hatch rather than a defect.

Reaching COMMIT with an unsigned image raises the on-keycap prompt, which blanks every
keycap and makes `process_record_user` swallow **all** key events for up to
`FW_CONFIRM_WINDOW_MS` (60 s). Anyone who can talk raw HID can do this, repeatedly, by
streaming ~446 KB and committing — so the keyboard can be held unusable in 60-second
windows.

**Accepted.** Severity is bounded and the trade is clearly worth it:

- Pressing **R** ends it instantly, and the status OLED says what is being asked, so the
  user is not left guessing.
- The attacker is one who could *already* flash arbitrary firmware before FW-2 was
  enforced. This is what a total-compromise capability was reduced *to*.
- A flash already disrupts typing regardless (`poly_prepare_for_flash` drops to the base
  layer), so the marginal new capability is the 60 s modal window.

Revisit only if the window is ever raised, or if the prompt is made reachable without a
completed, CRC-valid transfer.


### HIL-9 — the operator account and the Actions runner are the same user

Raised 2026-08-03, immediately after HIL-8 — removing blanket root revealed the next layer
rather than finishing the job.

The Actions runner executes workflow code as `thpoll`, which is also the human operator's
login. Two consequences survive HIL-8:

1. ~~**The sudo credential cache is shared.**~~ **CLOSED 2026-08-03.** The rig ran
   `Defaults timestamp_type=global` (its own stock file, `/etc/sudoers.d/010_global-tty`,
   containing exactly that one line), so one successful `sudo` authenticated the *user*,
   not the terminal, for `timestamp_timeout` (15 min default) — any process running as
   `thpoll` in that window, workflow code included, could `sudo` to root without knowing
   the password, with the operator opening the window just by working on the desktop.
   Removed, reverting sudo to its upstream default `timestamp_type=tty`: the credential is
   keyed to the authenticating terminal, and the runner service has no tty (a pty it
   allocated would be a different one). See the verification below.
2. **CI has write access to the station code.** `qmk-test.yml` force-syncs the checkout
   (`git checkout -q -f -B main origin/main`) and then runs
   `venv/bin/python -m station.test_runner` from it. So workflow code can modify station
   code that later runs as `thpoll` under systemd — an escalation that needs no sudo at
   all, just patience.

(2) remains, and is gated in practice by HIL-2 (fork PRs need approval) — which is again
doing more work than a settings toggle should have to.

**Partial mitigation applied 2026-08-03.** Chosen over `timestamp_timeout=0`, which buys
the same thing but makes the operator retype a password on every single `sudo`; per-tty
scoping keeps normal ergonomics within one terminal. Verified with two terminals:

```console
# terminal A
$ sudo -k && sudo true      # authenticate A
# terminal B
$ sudo -n true
sudo: a password is required
```

B failing is the proof — before the change it succeeded silently by borrowing A's
credential, which is precisely what workflow code could do. Nothing on the rig depends on
the shared cache: `self-update.sh` and the UI use `sudo -n` against NOPASSWD grants, and
`flash.py`'s `uhubctl`/`picotool` are NOPASSWD too — none consult a timestamp. The only
visible change is a password once per terminal instead of once per 15 minutes across all
of them.

**The full fix for (2) is a dedicated unprivileged runner user**, separate from the login.
Not attempted, because it is more than a `useradd` — anyone taking it on needs:

- group membership for the hardware the tests drive: `gpio` (RPi.GPIO in `flash.py`) and
  `plugdev` (hidraw, per `99-polykybd.rules`);
- the `uhubctl` and `picotool` scoped grants — the HIL job really does flash through
  `sudo`, so those follow the runner user, not the operator;
- **write access to the station checkout**, because of the force-sync above. That is the
  awkward part: it either re-opens consequence 2 for the new user, or the sync has to move
  somewhere the runner cannot write to;
- re-registration of the runner under the new account (`svc.sh install <user>`).

**Decision 2026-08-03: (2) is deferred, not rejected.** The dedicated-runner-user work is
recorded as a recommendation in the rig setup guide (`README.md` §5d) so a new rig build
sees it at the point it would be cheapest to do — before the runner is registered — rather
than only in this tracker. Revisit if the rig ever serves a repo taking outside
contributions routinely; until then HIL-2's approval gate is what keeps untrusted code off
the box.

⚠️ Like HIL-8 this is **rig state, not repo state** — re-check with `sudo -l` and
`systemctl show -p User actions.runner.*.service` when re-auditing.

### HIL-3 — self-update pulls and runs `main` unverified (accepted risk)

`scripts/self-update.sh` fetches `origin/$BRANCH` (default `main`), `git merge --ff-only`s
it and `systemctl restart`s the station. There is no signature or tag verification, so
anyone who can push to `main` — or any compromised token with push rights — gets code
execution on the rig at the next timer tick (≤5 min).

Mitigating factors: push access to `main` is already fully trusted, the merge is
`--ff-only` (no history rewrite), and the update defers while the rig is busy.

**If we ever want to close it:** require signed commits on `main` and verify with
`git verify-commit` before the fast-forward, or pin the rig to reviewed release tags
instead of a branch head. Not urgent. Note that HIL-2 and HIL-3 compound — runner
compromise is a plausible route to obtaining push credentials — so the urgency of this one
now rests on HIL-2's *settings* state holding, which nothing in the repo enforces.

---

## 🟡 Accepted and documented

### HOST-2 — the confirmation poll holds `worker.exclusive()` for up to 75 s

Raised **2026-08-05**. When the keyboard raises the unsigned-image prompt, the host polls
COMMIT for up to `CONFIRM_POLL_TIMEOUT_S` (75 s) — all of it inside the
`worker.exclusive()` the flash already held. For that window the daemon serves no other
device RPC: `polyctl` device calls return the "suspended" error, and the reconnect probe
does not run.

**Accepted.** A flash already monopolises the device by design, this only extends it by
the user's decision time, and the failure mode is an honest error rather than a stale
answer (see the `polyctl fw version` note in `polykybd-claude/docs/repos/PolyKybdHost.md` — returning a cached
value instead was the actual bug). Worth revisiting only if the daemon ever needs to serve
something time-critical during a flash.


### HOST-8 — Python 3.10 installs stay on Pillow 12.x (accepted, 2026-11-23)

Aikido listed 58 Pillow vulnerabilities on PolyKybdHost and named Pillow 13.0.0 as the fix
for all of them. I did not check the 58 one by one. The reachable path is the one HOST-4
found: `im_converter.open()` calls `Image.open(filename)` on a user-chosen overlay image.
Host [#1016](https://github.com/thpoll83/PolyKybdHost/pull/1016) (`0bdb99e`) raised the
floor to 13.0.0.

- ⚠️ Pillow 13 needs Python 3.11 or newer, and the host still supports 3.10 (README,
  `scripts/install.sh`, `polyhost/__main__.py`). `requirements.txt` and
  `tools/requirements.txt` use environment markers: `Pillow>=13.0.0` on 3.11 and newer,
  `Pillow>=12.3.0` on 3.10. **A Python 3.10 install stays on 12.x and keeps the exposure
  to whatever 13.0.0 fixes beyond 12.3.0.** `main_app.main()` logs one WARNING at startup
  on 3.10 (log bundles show it).
- The 3.11+ fix holds once bootstrap's `pip install -r requirements.txt` succeeds. If pip
  fails, `bootstrap_dependencies` returns without recording success, so the app starts on
  the old Pillow for that launch and the next launch retries. Check the installed version
  with `python -m pip show pillow`: it must report 13.0.0 or later on Python 3.11+.
- **Accepted:** the maintainer kept Python 3.10 supported and asked for the warning.
  Dropping 3.10 would close this and changes the README, `install.sh` and the startup
  check. Revisit when 3.10 reaches end of life (October 2026 upstream; it has already
  passed).
- Also fixed in #1016: `polyhost/_bootstrap.py` `missing_requirements` only checked that
  a package was installed, so a manual source update never ran pip for a raised floor.
  It now compares the installed version with the specifier (`packaging`, with a
  standard-library fallback for `>=` and `==` on the first run). Before this, any floor
  bump had the same gap.
- 🔲 **Open, outside this project's repositories:** `zerofish` pins Pillow 12.2.0 in
  `requirements.txt` (Aikido lists CVE-2026-112900 and CVE-2026-112398 there). It was not
  attached to the session and was not touched. It needs the same bump to 13.0.0.

Review state of #1016: Sourcery, CodeRabbit (after its first review) and Revix were out
of budget, and J-Bot's `review` check failed because its Gemini credits were depleted.
CodeRabbit reviewed only the first commit (`965f492`) and found the 3.10 and bootstrap
gaps. The fix commits `76b6a59` (markers) and `967eb61` (bootstrap check, 3.10 warning)
were merged without a bot review.

### HOST-9 — the MCP server lets an AI assistant change the keyboard (2026-11-27)

`polyctl mcp` (`polyhost/mcp/`, plan in PolyKybdHost `docs/mcp-server-plan.md`) is an MCP
server that the AI client starts over stdio. It opens no port. Each tool call connects to
the control socket with the local authkey, as `polyctl` does, so the trust boundary does
not move: the server can do only what the same user can already do with `polyctl`.

- **The new risk is prompt injection.** Text the assistant read in a web page, a file or
  an issue can make it call a tool the user did not ask for. The tools are an allow-list:
  `get_status`, `list_languages`, `get_keymap`, `list_app_overlays`, `list_keys`,
  `show_layout`, `set_language`, `set_brightness`, `set_idle_style`, `set_glyph_script`,
  `set_key`, `set_overlays`, and since version 2a (2026-11-27) `find_icons`,
  `list_overlay_keys`, `list_user_overlays`, `create_overlay`, `draw_key`, `clear_key`,
  `delete_overlay` and `preview_overlay`, and since version 3 (2026-12-01) `ring_key`,
  `list_tutorials`, `get_tutorial`, `save_tutorial`, `delete_tutorial`, `start_tutorial`,
  `tutorial_step` and `tutorial_status`. The worst case is a changed language,
  brightness, idle style, glyph script, overlay switch, one keycode, an unwanted
  picture on keys, a ringing key or a tutorial on the keyboard; each one can be set back
  or stopped. Since the user language slots (below), it also includes wear of a slot's
  flash sector by repeated `define_language` calls, which nothing reverts. `set_key` returns the previous keycode, and the tray dialog *Made by AI
  assistants…* removes a picture set or a tutorial without the assistant.
- **Files it makes the host write (version 2a).** The host, not the MCP server, writes
  `user_overlays/<app>/set.yaml` and the overlay PNGs in the config directory
  (`services/user_overlays.py`). The folder name comes from the app name, which must
  match `[a-z0-9][a-z0-9 ._+-]{0,63}` (or be `"*"`), and anything else is refused before
  a path is built, so `..`, `/`, `\` and `,` cannot reach the path or the mapping key;
  a test checks that the files stay inside the folder. A drawing is a checked shape list
  (`services/key_drawing.py`: at most 200 shapes, 2000 points, 64 characters of Latin
  text, icons only from the shipped library), never a file name or a URL: the host reads
  no file the assistant names and downloads nothing. A set has at most 400 bindings and
  there are at most 100 sets. The files are loaded with `yaml.safe_load` and Pillow,
  like the shipped overlays.
- **Tutorial scripts it makes the host write (version 3).** The host writes
  `assistant_tutorials/<id>.yaml` in the config directory
  (`services/tutorials/loader.py`, `save_assistant`). The file name comes from the
  script's `id`, which must match `[a-z0-9][a-z0-9-]*` after the whole script passed
  `parse_script()`, the check the shipped scripts pass; `delete_tutorial` takes the same
  id form, so `..` and `/` cannot reach a path. A script is data only (YAML read with
  `yaml.safe_load`, every field known, no field runs code), at most 64 KB, and there are
  at most 50. It cannot use the id of a shipped or user tutorial, so it never replaces
  one; the loader skips an assistant file whose id another script has. `get_tutorial`
  returns a script's text, never its path. `ring_key` asks for 1 to 255 rings, never
  "until cancelled", and is refused while a tutorial runs.
- **Keys, combos, macros and lighting (2026-12-01).** The tools `set_keys`, `swap_keys`,
  `list_changes`, `undo`, `get_lighting`, `set_lighting`, `list_combos`, `set_combo`,
  `set_tap_dance`, `clear_combo`, `list_macros`, `set_macro` and `clear_macro` were
  added. Keys, combos and macros are written only through `assistant.*` control
  methods: the host checks every change of a call before the first write, puts earlier
  keys back after a failed write, and logs the call in
  `assistant_changes.json` (newest 100 changes) for `undo`. `keymap.set`, `combos.set`
  and `macro.*` are off the allow-list. A macro can type a password, so
  `assistant.macros` returns labels and sizes only, and `set_macro` overwrites a macro
  that is not empty only with `replace: true`. The log keeps a replaced macro's text in
  the config folder for undo; no tool returns it. The new risk: an injected prompt can
  set a macro that types text, or a combo, on the user's keyboard; `list_changes` and
  `undo` show and revert it.
- **No line break in an assistant's macro (2026-12-01).** A line break types Enter, so
  an injected prompt could put a command plus Enter on a key, and one key press in a
  terminal would run it. `assistant.macro.set` refuses text with a line break (`\n`,
  `\r`) or a tab, so the macro only types the text and the user presses Enter after
  seeing it. The macro text path has no modifier chords (GUI+R and similar are not
  expressible). Tray → Maintenance → "Made by AI assistants" shows each macro an
  assistant wrote, its text and the keys that play it, with Remove; that text comes
  from `assistant.macro.review`, which is not on the MCP allow-list. A notification
  on each such write is planned with the notification area.
- **User language slots (2026-12-10, host #1121).** `list_language_slots`,
  `define_language` and `clear_language_slot` reach `user_lang.get`,
  `assistant.user_lang.define` and `assistant.user_lang.clear`. These are the only MCP
  tools that write the keyboard's flash: one 4 KB sector per slot, 3 slots, staged and
  checked by the firmware (HID cmd 51, CRC over the legends, every legend checked,
  a code that breaks the code rules refused before the erase). The host checks the
  legends and the code first and logs each define and clear for `undo`. The new risk:
  an injected prompt can replace a built-in language with an override slot, or wear a
  sector by defining it over and over; `list_changes`, `undo` and `clear_language_slot`
  revert the first, and the second needs many thousands of calls (NOR flash erase
  endurance) that each take seconds.
- **Settings and legends (2026-12-11, host #1125).** `get_settings`, `get_legends` and
  `find_character` read only (`find_character` takes at most 32 characters).
  `set_idle_timeout`, `set_legend_size`, `set_legend_placement` and `set_tap_terms` set
  values the tray and `polyctl` already set, each from a closed list or a number the
  firmware range-checks, and return the previous value; they are not logged for undo,
  like the other settings. The new risk: an injected prompt can change the tapping term
  or turn Auto Shift on, which changes how typing behaves; the result names the
  previous values. The host OS and the Unicode mode are read only.
- **Methods it can reach:** `tools.TOOL_METHODS` names 48 control methods. `HostLink.call()`
  refuses every other method before it sends anything, and `settings.get` only for
  `brightness_set_daylight_dependent`. It never reaches `fw.*`, `fontpack.*`, `doom.*`,
  `update.install`, `host.shutdown`, `keymap.reset`, `commands.execute`, `settings.set`,
  `overlay.mapping_send`, `overlay.reset_*`, `window.report`, `agents.*` or `telemetry.*`.
  `tests/mcp/tools_test.py` freezes the list and checks that each excluded method is
  refused with nothing sent.
- **Results are built field by field** (`tools.RESULT_FIELDS`), never by passing a host
  reply through. No result has a window title, URL, agent session title or file path. The
  test gives `get_status` a status with a window title, a URL and a pipe port, and checks
  that none of them is returned.
- **What a client asks before a call is the client's choice.** Every write tool has
  `readOnlyHint: false`, and `set_key` has `destructiveHint: true`. A client set to run
  tools without asking runs them.
- **Off by default.** The host setting `mcp_enabled` (Settings > Connections > Allow AI
  assistants (MCP)) is False. The MCP server names its connection with
  `client.identify {"client": "mcp"}`, and `ControlServer.dispatch()` then refuses every
  request on it with `ERR_MCP_DISABLED` while the setting is off. The setting is read on
  every request. On such a connection the host also checks the allow-list itself
  (`ControlServer._mcp_refusal`), so a changed MCP server cannot reach a method the
  allow-list does not name. Against a host too old to know `client.identify`, the MCP
  server fails closed: it refuses to work and asks for a host update (J-Bot on host
  #1076).
- ⚠️ **The setting gates an honest client, not code that runs as the user.** A
  connection that does not identify itself (`polyctl`, the tray app) is not gated, and
  any process that can read the authkey file can open one. That process could already
  do everything `polyctl` can, so the setting adds no hole and closes none at that level.
- **Accepted:** the maintainer asked for the server and for the setting (2026-11-27),
  with `set_key` in the first version.

### HOST-3 — usage telemetry is a new outbound surface, and it is on by default

Raised **2026-08-06** with the telemetry feature (`PolyKybdHost/polyhost/services/telemetry.py`,
collector in `PolyKybdHost/telemetry-collector/`). Full payload + rationale in
`PolyKybdHost/docs/telemetry.md`. Four things a reviewer should know before touching it:

- **The collector endpoint is unauthenticated, deliberately.** Any credential shipped in an
  open-source client is a public credential, so pretending otherwise buys nothing. Consequences
  accepted: `install_id` is client-generated and spoofable, so the counts are a floor with noise,
  not an audit. Abuse is bounded by `UNIQUE(install_id, day)` — the Worker inserts with
  `INSERT OR IGNORE`, so a same-day repeat is silently discarded rather than erroring — plus a
  per-IP rate limit, not by authentication. **Never treat a number out of this dataset as
  attested.** ⚠️ That rate limit is a **Workers rate-limit binding**, not a WAF rule: WAF rules
  are zone-scoped and the endpoint is on `workers.dev`, which is Cloudflare's zone, not ours.
- **The payload is allow-listed at BOTH ends, and that is load-bearing.** The host process sees
  active window titles, application names and (with daylight brightness) an approximate location.
  The guarantee is the pair of **runtime** checks: `build_payload()` copies named fields only and
  never filters a dict, and the Worker re-validates rather than trusting the client. The test that
  pins the payload to a frozen key set is the *regression guard* on the first of those — it is
  what makes an accidental new field fail CI, not what stops one being sent. Do not "simplify"
  either runtime check into a passthrough.
- **The client IP reaches the collector** (it must — it is a TCP connection). The Worker derives a
  country from it and stores neither the IP nor anything derived beyond that. Cloudflare, as the
  operator, sees connections regardless; that is disclosed in the user-facing doc rather than
  papered over.
- **`TELEMETRY_ENDPOINT` ships empty** — a build that posted to a hostname we had not yet
  registered would invite someone to register it and collect the pings. Sending stays off until
  that string names a host we own.

**Consent posture: on by default, with NO in-app consent step.** ⚠️ This was originally
shipped with a first-run dialog whose dismiss/Esc path turned telemetry *off* — a fail-safe
where the ambiguous answer never sent data. That dialog was **removed** (2026-08-07,
`PolyKybdHost#153`) as an unwanted interruption on every upgrade, so the fail-safe is gone
with it: an install reports unless someone deliberately turns it off.

What carries the disclosure now, all of it passive: the **release notes** (which a user reads
at download time, before the app runs — so the notes for any release that changes the payload
are part of the disclosure, not marketing), the public *Usage Data & Privacy* page,
`PolyKybdHost/docs/telemetry.md`, the `Settings → Telemetry` checkbox, an INFO line the core
logs on every start, and `polyctl telemetry preview` printing the exact bytes.

Still a deliberate product decision — an opt-in buried in settings yields numbers too sparse
to act on — taken while the user base is a handful of known testers who were told directly.
It is the weakest part of this entry, and the part to revisit first if the install base ever
stops being people we know.

**A read credential exists since 2026-10-22, outside the Worker.** The Worker still has no read
route. A daily archive reads D1 directly instead: the private repo
`thpoll83/polykybd-telemetry-data` runs a scheduled workflow that exports every finished UTC day
to `data/YYYY/YYYY-MM-DD.json` and commits a rendered `dashboard.html`
(`PolyKybdHost/telemetry-collector/SETUP.md` §7). What that adds:

- **A Cloudflare API token that can read the whole `ping` table**, stored as that repo's
  `CLOUDFLARE_API_TOKEN` secret. It is a custom token with D1 permission only, separate from the
  deploy token in PolyKybdHost (Workers Scripts: Edit), so it cannot change or redeploy the
  Worker. A leak exposes the raw rows: `install_id`, country, versions, OS and counters, no IP.
  Rotation: create a new token, replace the secret, delete the old token
  (`polykybd-telemetry-data/README.md`).
- **A second copy of the dataset**, in a private GitHub repo. Anyone with read access to that
  repo can read every row. Today that is the maintainer only.
- **Code from another repo runs with the token.** The workflow checks out
  `telemetry-collector/` from PolyKybdHost `main` and runs `dashboard.py` with the token in its
  environment, and `npx` installs `wrangler@4.119.0` (pinned exact, like the deploy job). So
  anyone who can merge to PolyKybdHost `main` can make the next run send the token or the data
  elsewhere. Today that is the maintainer only. A manual run can name another PolyKybdHost ref
  (`host_ref`); only people with write access to the private repo can start one.

The public *Usage Data & Privacy* page describes what a report contains and what it never
contains. It says nothing about where the collected rows are kept, so the archive changes no
statement on it.

**Accepted.** Revisit if the endpoint ever grows a read API (it has none by design — the Worker
only accepts writes, so there is no route to leak the dataset), if anyone besides the maintainer
gets write access to PolyKybdHost `main` or read access to `polykybd-telemetry-data`, if the payload gains a field that
is not obviously non-identifying, or when the install base is large enough that "anonymous" should
mean an anonymity set rather than just an absence of identifiers.


### HIL-4 — the control UI has no authentication at all

Every SocketIO handler in `station/ui/app.py` is unauthenticated — not just the privileged
four originally flagged. The full set: `flash`, `usb_power`, `bootsel`, `reset_board`,
`set_handedness`, `run_tests`, `run_perf`, `run_diagnostics`, `restart_runner`,
`reregister_runner`, `update_now`. Several shell out via `sudo` (systemctl, the runner
register script) or drive GPIO and the flasher.

**Decision: no auth layer.** The UI is a local touch kiosk; HIL-1 keeps it on loopback and
scopes the SocketIO CORS origins to `localhost`, so there is no remote caller to
authenticate in the default configuration. Adding a token would mean the kiosk browser
carrying a secret for no gain.

⚠️ **The whole mitigation is the loopback bind.** Setting `ui.allow_lan: true` hands full,
unauthenticated rig control to every host that can reach the port *and* widens CORS to
`"*"`. If remote access is needed, use an SSH tunnel to the loopback bind rather than
`allow_lan`. This caveat is repeated in `config/config.yaml.example`, which is where
someone about to make the mistake will actually read it.

The Runner tab's `cancel_stale_runs` handler (2026-11-26) cancels workflow runs on GitHub
with the PAT, and deletes a run when GitHub answers 409 to both cancel and force-cancel.
It takes no input: it lists the queued and running runs itself and acts only on those
`_is_stale` accepts (queued with no jobs, or in progress with every job completed,
unchanged for an hour). A caller can at most cancel or delete runs GitHub would never
finish; a deleted run loses its logs. It needs `Actions: Read and write` on the PAT; without it GitHub refuses and the
log says so.

If `allow_lan` ever becomes a routine deployment mode, revisit this — a shared-secret
token on connect (required only when `allow_lan` is set) is the intended next step.

⚠️ HIL-4 is also the **amplifier** for every station-user privilege: the UI runs as that
user, so anything the station user can do without a password (see HIL-7, and HIL-8 for
why that set was, until 2026-08-03, *everything*) is reachable by whoever can reach the
UI. Weigh new sudo grants with that in mind.

---

## ✅ Checked and NOT vulnerable — don't re-litigate

Things this audit examined and found sound. Recorded because each one looks like a hole
until you read the guard, and re-deriving that costs more than reading it.

### FW-12 — the bulk pipe parser (CDC serial, 2026-10-18) takes any host bytes

The `POLYKYBD_BULK_PIPE` firmware adds a CDC-ACM interface that any process able to
open a serial port can write to, with no gate (the same trust level as raw HID,
which also needs only device access). The parser (`keyboards/polykybd/lib/hid/poly_pipe.c`)
was read for memory safety: the only buffer is the 512-byte `s_buf` for `ECHO`, a
frame whose length exceeds it sets `s_oversize` and is drained without storing,
`SINK` payloads are counted and CRC-chained byte by byte and never stored, every
index into `s_buf` is `s_pos < s_len <= 512`, and a bad CRC is counted and dropped
with no reply. A malformed stream can only inflate the counters. The measurement
commands change no keyboard state.

**FW_CHUNK (pipe protocol 2, 2026-10-19)** is the first command that does: it is the
firmware update's CHUNK step on the pipe. Read for the same properties as HID's
`FW_UP_CHUNK`, which it shares its handler with (`fw_up_xfer_block()`):

- bounds: the payload is `s_buf`, `s_len <= 512`, and the handler refuses anything
  outside 5..4 + `FW_UP_RELAY_CHUNK_MAX` (236) bytes before touching it; the split relay
  sends header + `len` and the slave rejects a message whose `in_len` disagrees with
  its own `len` field, both asserted against `RPC_M2S_BUFFER_SIZE` at compile time;
- gate: `fw_staging_write_chunk()` refuses a chunk outside a staging session opened by
  `FW_UP_BEGIN` over HID, and one whose offset is not the cursor, so a stray frame
  cannot write anywhere; the rig's graded test `bulk pipe FW_CHUNK refused outside
  staging` checks that on hardware;
- trust: the pipe and raw HID need the same device access, and what the chunks
  stage is still verified at COMMIT (CRC32, then the Ed25519 signature or the
  on-keycap prompt) before APPLY will install it. The pipe adds no path around the
  signature check;
- the handler runs inside `virtser_task()` on the main loop and programs flash
  there, like the HID handler inside `raw_hid_receive()`; the host paces itself by
  the replies (keyboards/polykybd/docs/protocol/bulk-pipe.md), and a host that does not only stalls the keyboard's
  own main loop for the length of its stream.

### Key injection is double-gated — host debug flag AND firmware debug flag

Asked directly during the 2026-08-05 review ("is the execute-command file gated by the
firmware debug flag?"). The answer has two halves and they are *different* flags:

| layer | gate | default | how it unlocks |
|---|---|---|---|
| Host — command file / `commands.execute` RPC | `allow_key_injection`, set from the host's `--debug` | off | restart the host in debug mode |
| Firmware — HID **cmd 14** itself | `debug_enable` | off | **`DB_TOGG` key — physical access** |
| Firmware — a `-e POLYKYBD_DEBUG=yes` build | `debug_enable` | **on at boot** | test images only: the qmk-test.yml `tutorial-test` job builds them for the rig; no release workflow passes the option |

`PolyCore.execute_commands` runs `strip_key_injection()` (`poly_core.py`), dropping
`press`/`release` unless the host process was started in debug mode — so a command file,
or an unauthenticated caller on the control socket, cannot drive keystrokes on a
production host. Everything *else* in a command file still runs; only the injection subset
is gated.

That is a host **policy**, and a policy on the host is not a control on the keyboard — any
local process can talk raw HID directly and skip it. What actually holds is the second
gate: `hid_com.c` case 14 is wrapped in `if (debug_enable)` and NACKs otherwise. So key
injection needs a debug host **and** a physically unlocked keyboard.

⚠️ The residual to check if this is ever revisited: anything *other than* `DB_TOGG` that
can set `debug_enable` (a VIA/QMK-side debug toggle reachable over HID would collapse the
second gate to nothing). Not observed, not exhaustively ruled out.

### The FW-2 confirmation state machine cannot be raced

The prompt leaves a window — up to 60 s — between the CRC being verified and the header
being stamped. Two ways that could have gone wrong, both closed:

- **Swapping the image while the user decides.** `fw_staging_write_chunk()` rejects
  `offset >= s_image_size`, so once a complete image has been staged no further bytes can
  be written without a new BEGIN — and `fw_staging_begin` resets `s_confirm` to `IDLE`, so
  a new image always re-asks. (`write_chunk` does *not* test `s_fw_up_active`, which
  finalize has already cleared by then — the size bound is what actually holds the line.)
- **Reusing an acceptance.** `CONFIRM_ACCEPTED` is consumed by the finalize that acts on
  it, and that finalize re-checks the CRC and the signature of the staged image. One
  confirmation authorises exactly one image.

### Cancelling the prompt over HID is safe; accepting it is not exposed

COMMIT carrying `'x'` in `data[2]` resolves a pending prompt to a **refusal**. That is
reachable by anyone who can talk HID, deliberately: a cancel can only ever *deny*, so it
grants an attacker nothing they did not already have (they can simply not flash). The
worst case is refusing a legitimate user's own in-progress confirmation — an annoyance,
not an escalation. Accepting remains a keypress on the matrix and must stay that way.

### The 2026-08-29 external scan: three findings that are inert in this fork

An external scanner (Aikido) reported five findings across the repos. **Two were real and
fixed** (see below); the other three are recorded here because each one is a true statement
about the *file* and a false statement about the *shipped artifact*, so a path-based
scanner will raise all three again on every run.

| Reported | Where | Why it is inert |
|---|---|---|
| Template-expression injection — `qmk find -km ${{ inputs.keymap }}` | `qmk_firmware/.github/workflows/ci_build_major_branch_keymap.yml` | Byte-identical to upstream QMK; `workflow_call`-only; its sole caller is gated `if: github.repository == 'qmk/qmk_firmware'`, permanently false in a fork |
| `eval("0x" + agl_values[g])` on parsed input | `Adafruit-GFX-Library/fontconvert/cmake-build-pinned/.../src/tools/glnames.py` | FreeType's own build script, inside a **build directory committed by accident**. The directory is untracked as of Adafruit#11, so the path no longer exists in the repo |
| Use-after-free (`txt_window.c:561`) and `system()` (`txt_window.c:557`, `txt_fileselect.c:570`) | `qmk_firmware/keyboards/polykybd/doom/engine/textscreen/` | **No `textscreen/*.c` is in any `SRC` list** — not one translation unit from that directory enters the RP2040 firmware build, in either the monolith or the pack flavour |

Verification for each, so it is re-checkable rather than re-argued:

```bash
# 1. is the workflow ours, or stock upstream?
curl -sSL https://raw.githubusercontent.com/qmk/qmk_firmware/master/.github/workflows/ci_build_major_branch_keymap.yml \
  | diff - qmk_firmware/.github/workflows/ci_build_major_branch_keymap.yml   # empty => stock
grep -rn "ci_build_major_branch_keymap" qmk_firmware/.github/workflows/      # find the caller
grep -n "if: github.repository" qmk_firmware/.github/workflows/ci_build_major_branch.yml

# 3. is any textscreen source compiled?
grep -rn "textscreen" qmk_firmware/keyboards/polykybd/*.mk qmk_firmware/keyboards/polykybd/rules.mk
```

⚠️ **The doom finding must NOT be "fixed" in place.** `doom/engine/` is a verbatim
upstream rp2040-doom snapshot, refetchable by `mirror_rp2040_doom.py`; a local patch is
silently reverted by the next mirror and makes the tree undiffable against upstream in the
meantime. Its disposition lives with the code, in
`qmk_firmware/keyboards/polykybd/doom/engine/PROVENANCE.md` § *"Static analysis: what is
compiled, and what only looks alarming"* — that file is the thing to update if the build
membership ever changes.

⚠️ **Do not repeat the "`#ifndef _WIN32` means desktop-only" argument** for the doom
findings. It is wrong and it was written down once before being caught: an RP2040 build is
not `_WIN32` either, so the preprocessor takes exactly that branch. **The only reason those
findings are inert is build membership**, and if a `textscreen` file is ever added to a
`SRC` list they become live immediately.

### The 2026-08-29 external scan: the two findings that WERE real

Recorded because neither was where the report was looking, which is the reusable part.

- **Shell injection in `bump-version.yml`** (`qmk_firmware`, fixed in #251). It
  interpolated `${{ toJson(github.event.pull_request.labels.*.name) }}` straight into a
  `run:` body, and a PR label is attacker-controllable text — a label containing a quote
  and a `;` executes as shell in the workflow. **The scanner did not flag this**; it
  flagged the inherited upstream workflow above instead. Every `${{ }}` in that file now
  goes through `env:` and is read as `"$VAR"` / `os.environ[...]`, so nothing interpolates
  into a shell or Python body.
  ⚠️ **PolyKybdHost's `bump-version.yml` carried the same line and was missed** until
  2026-10-09, when the host's bump was reworked to land through a PR. It now reads the
  labels and the bump type from `env:` as well. A copied workflow is a copied finding:
  when one repo's workflow is fixed, grep the sibling repos for the same shape.
- **`Pillow` unpinned** (`PolyKybdHost`, fixed in #201) — CVE-2026-54058, an
  out-of-bounds read decoding a McIdas AREA image opened *by filename*, which is exactly
  what `im_converter.open()` does with a user-chosen overlay image. ⚠️ The fix had to be a
  version **floor** (`Pillow>=12.3.0`), not a comment: an unpinned requirement is satisfied
  by whatever is already installed, so pip will never upgrade an existing 10.x.

### PolyKybdHost lets workflow tokens open and merge PRs (accepted, 2026-10-09)

`main` on PolyKybdHost requires a pull request, and the built-in `GITHUB_TOKEN` cannot be
on a personal repository's bypass list. So `bump-version.yml` lands each version bump
through a PR it opens and merges itself (PolyKybdHost#329), which needs **Settings →
Actions → General → "Allow GitHub Actions to create and approve pull requests"**.

That setting lets ANY workflow whose token has `pull-requests: write` open, approve and
merge a PR into `main`. It is accepted because it opens no path that did not exist
before the rule:
- A workflow with `contents: write` could already push to `main` directly before the
  rule; this route needs that and more.
- The rule requires a PR and nothing else, so "approve" grants nothing extra.
- Fork PRs get a read-only token and no secrets, so an outside contributor's workflow
  cannot use it.
- Only `bump-version.yml` holds `pull-requests: write`, and it runs only on a merged PR.
  Its one external input, the label list, arrives through `env:` (HIL-10).

Re-check this entry if the rule gains required approvals or checks, or another workflow
gets `pull-requests: write`. The firmware repo meets the same rule with a personal access
token on the `PolyKybd` bypass list instead (`secrets.BUMP_PAT`): no such setting, but a
long-lived write token in Actions secrets.

### The `polykybd-usb-suspend` grant writes only the keyboard's own sysfs (2026-10-13)

The HIL suspend/wake check (ctnd#114) needs root for four sysfs writes. Revix flagged
the first cut, which used `sudo tee <path>`: granted, that is a root write to any file,
and on a rig after HIL-8 it would not have worked anyway (it prompts). The grant is on
`/usr/local/sbin/polykybd-usb-suspend` instead, a root-owned copy of
`scripts/usb-suspend-ctl.sh` installed by `setup.sh` (same installed-copy rule as
HIL-7). It accepts `unbind|bind <intf>`, `control <dev> on|auto` and `delay <dev> <ms>`,
checks every name against a strict pattern, and refuses any device whose
`idVendor:idProduct` is not 2021:2007. The sysfs root override used by the offline tests
is ignored when the script runs as root. Worst case through the grant: the station user
can suspend or unbind the keyboard, which it can already disrupt over raw HID.
`tests/usb_suspend_test.py` pins the refusals. Correction (2026-10-14): ctnd#114 did not
add the `setup.sh` step this paragraph describes. It landed later, as
`/etc/sudoers.d/polykybd-usb-suspend` with one line,
`<station user> ALL=(root) NOPASSWD: /usr/local/sbin/polykybd-usb-suspend`. The grant
has no argument list, because the wrapper validates its own arguments, so the
wrapper is the boundary. `grant_missing()` probes the grant by running the wrapper as
root with no arguments. The wrapper's first check (`$# -ge 2`) exits 2 on that before
any write.

Widened (2026-11-13): `unbind|bind <intf> [driver]` also takes `cdc_acm` (the bulk pipe)
and `snd-usb-audio` (USB MIDI), the two other drivers of the keyboard's interfaces;
`usbhid` stays the default. The driver name is checked against that fixed list before it
is used in the sysfs path, so no other driver and no path segment can be named, and the
interface must still belong to a 2021:2007 device. Worst case is unchanged: the station
user can unbind the keyboard's own interfaces. `tests/usb_suspend_test.py` pins the new
refusals (an unknown driver, a path in the driver name, a fourth argument, another
vendor's device). The installed copy changes only after `setup.sh --units-only`.

### The flasher's picotool targeting adds arguments, not privilege (2026-10-29)

ctnd#130 made `station/flash.py` pass `--bus <n> --address <n>` to `sudo picotool load`
and `sudo picotool reboot`, so a half already in BOOTSEL no longer makes picotool refuse
(exit 248). The `/etc/sudoers.d/polykybd-usb` grant is the picotool binary with no
argument list, so it already allowed these arguments and `setup.sh` is unchanged. Both
values are integers parsed from `lsusb` output by a regex, never shell-interpolated.
What the change could break is which board receives an image, not who may write one:
the review on ctnd#130 found that a failed baseline `lsusb` read counted as "no
bootrom", which could have flashed the half already in BOOTSEL. The follow-up makes the
baseline read strict (`_scan_bootsel()` raises, `flash()` refuses). Worst case either
way is the wrong HIL image on one half, which the next run's BOOTSEL flash replaces.

### SCAN-2 — the CodeQL backlog on PolyKybdHost (206 alerts, 2026-10-21)

`codeql.yml` analyses every PR, and its alerts had accumulated unread: 203 open in
the Security tab. The whole set was reproduced locally with the CodeQL CLI 2.27.3 and
the same suite GitHub runs (`python-security-and-quality`) over a clean `git archive`
of `main` — 206 results, the same 21 rules, counts within three of the tab's
(`py/import-and-import-from` 48 vs 45, from commits since the last scan). So the
dispositions below are against the engine's own locations, not a reconstruction.

⚠️ **The scanned tree was host `057559da` (version 1.17.34), and every line number
below is against that commit, not against today's `main`.** `main` moved three
patch versions while this entry was in review, so without the sha the line numbers
decay into guesses (Greptile, ctnd #125). To re-derive the same set:

```bash
cd PolyKybdHost
# `tar -C` needs the directory to exist, and a reused one would add leftover
# files to the scan, so make a fresh pair.
SRC=$(mktemp -d); DB=$(mktemp -d)/db
git archive 057559da | tar -x -C "$SRC"      # 573 .py files
codeql database create "$DB" --language=python --source-root="$SRC"
codeql database analyze "$DB" \
    codeql/python-queries:codeql-suites/python-security-and-quality.qls \
    --format=sarif-latest --output=results.sarif
```

These were run as written, not composed from memory: the first version named a
`/tmp/scan-src` that nothing created, so `tar` exited with "Cannot open: No such
file or directory" and the block could not reproduce anything (Greptile,
ctnd #125).

**Not one of the 206 needed a code change.** The one real problem, HOST-5 below,
is not in this list: CodeQL did not raise it, and it was found by reading the code
around two of its false positives.

The rows below sum to the 206 (97 itemised + 109 lumped). The lumped figure read 140
in the first version of this table, which made the rows sum to 237 — caught in review
on ctnd #125.

| rule | n | where | disposition |
|---|---|---|---|
| `py/clear-text-logging-sensitive-data` | 5 | `sunlight_helper.py:41` ×2, `:101`, `:110`; `brightness_diag.py:115` | **4 false, 1 true but intended — and all of them beside a real one.** FALSE: `:41` is `log.debug("Location lat %f long %f", …)`, DEBUG on purpose with the reason in a comment above it; `:101`/`:110` are tainted through the HTTP round trip, because CodeQL applies the request URL's taint to the response and what those lines log is open-meteo's `time` table of timestamps. TRUE BUT INTENDED: `brightness_diag.py:115` really does print the coordinates (`print(f"location: lat {s.latitude:.4f} …")`), so CodeQL is right about the code and wrong only about the risk — that module runs when an operator types `python -m polyhost.services.brightness_diag`, writes to their own terminal, and is not in `log_bundle.LOG_SOURCES`. Dismissed in the Security tab as *false positive* and *won't fix* respectively. |
| `py/tarslip` | 1 | `updater.py:634` | False. That is the `tar.extractall(path=dest)` of the **legacy branch**, which runs only below Python 3.12 and only after the loop above it rejects link members and resolves every member against `dest`. CodeQL does not model the loop as a sanitizer. From 3.12 the function delegates to `extractall(filter="data")`. Both branches are pinned by `updater_test.py`, which asserts a refusal AND that nothing was written outside `dest` (host #403). |
| `py/bind-socket-all-network-interfaces` | 1 | `remote_window.py:46` | Known and gated. This is the legacy plaintext relay of HOST-1, `enable_legacy_relay=False` by default and started only when `dev_legacy_plaintext_relay` opts in. The wildcard bind of `WindowReportServer` is deliberate and authenticated, and is not what CodeQL flagged. |
| `py/catch-base-exception` | 3 | `hid_worker.py:285`, `:292`, `:308` | Deliberate. The HID worker thread must not die from a job, an `on_done` or a periodic; each handler calls `log.exception()`, so nothing is swallowed silently. |
| `py/uninitialized-local-variable` | 1 | `main_app.py:264` | False. `is_plain_gui` is assigned unconditionally at `:242` at function-body indent; there is no `try`, loop or `del` between the two lines, and CodeQL reports no path of its own for this one. |
| `py/empty-except` | 51 (38 in `polyhost/`) | `protocol.py`, `instance.py`, `mpc_listener.py`, `poly_kybd.py`, … | No change. Every one read is a NARROW typed except (`except OSError: pass`, `except FileNotFoundError: pass`) on a best-effort cleanup path, with a comment. The rule fires on the bare `pass`, not on the breadth of the catch. ⚠️ One is worth a note rather than a fix: `protocol.py:290` tightens the control socket to 0600 and passes on `OSError`, so a failed `chmod` is silent. The authkey is the actual gate, so a looser mode grants nothing on its own, but a WARNING there would be one line. |
| `py/file-not-closed` | 33 | 31 in `dev/tools/`+`scripts/`, 1 test, `crash_log.py:380` | No change. The `crash_log.py` one is REQUIRED to stay open: `faulthandler` owns that descriptor, and closing it is the rule this repo already states. The rest are hand-run developer scripts. |
| `py/side-effect-in-assert` | 1 | `tests/device/overlay_cmdctrl_test.py:65` | Real pattern, test-only: `assert conv.open(png)` does the loading, so `python -O` would skip it. Nothing here runs tests with `-O`. One-line fix when that file is next touched. |
| `py/implicit-string-concatenation-in-list` | 1 | `problem_report.py:158` | False. One sentence wrapped over three source lines inside a list of Markdown parts — not a missing comma. (Checked because a missing comma in a curated pattern list is exactly how `CONSOLE_PATTERNS` would lose an entry; this is not that list.) |
| `py/missing-call-to-init`, `py/overwritten-inherited-attribute`, `py/unused-import`, `py/import-and-import-from`, `py/repeated-import`, `py/unused-global-variable`, `py/unused-local-variable`, `py/commented-out-code`, `py/imprecise-assert`, `py/mixed-returns`, `py/multiple-definition`, `py/overly-complex-delete` | 109 | mostly `tests/` and `dev/tools/` | Known style backlog with a written stance already: `PolyKybdHost/docs/testing.md` → *No test CI* names five of these rules and the fix for each (host #301), and `.claude/rules/tests.md` repeats them. The two error/warning-severity ones are the documented pair — `_Helper(HidHelper)` skipping `super().__init__()` (`hid_reboot_wait_test.py:25`) and the `log` attribute in `observable.py:37` — whose settled shape is the `HidHelper._enumerate()`/`_open()` hook. No security content. One visible side effect: that stub's `_open` returns a bare `object()`, so `HidHelper.__del__` prints an `AttributeError` traceback into the suite output on every run. Noise, not a failure. |

The CodeQL check on a PR compares against the base, so this backlog is also why a PR
can go red on alerts it did not introduce (host #403): the check says so itself when
"the code changes were too large".

### HOST-5 — the user's coordinates reached every log bundle (FIXED, RELEASED 1.17.40)

`sunlight_helper` resolves a coarse location by IP for the daylight-brightness
periodic, then asks open-meteo for irradiance. It keeps exact coordinates out of
routine logs on purpose:

```python
self.log.info("Location resolved (timezone %s)", data.get("timezone", "?"))
self.log.debug("Location lat %f long %f", self.latitude, self.longitude)
```

The irradiance URL, though, is built from those coordinates — and a `requests`
exception includes the whole request URL in its `str()`. So the handler below it
logged them at **WARNING**, which is the default level:

```
Online irradiance lookup failed (ProxyError: HTTPSConnectionPool(host=…): Max
retries exceeded with url: /v1/forecast?latitude=12.3456&longitude=65.4321&…)
```

Measured, not reasoned: a real `requests.get` against an unreachable host produced
exactly that string, with full 4-decimal precision — about 11 m.

Why it leaves the machine: that logger is `PolyHost`, so the line is in `host_log.txt`
/ `daemon_log.txt`, both in `log_bundle.LOG_SOURCES`, which is what "Collect logs…"
and the Report a Problem dialog attach to a GitHub issue. The bundle's redaction
masks **window titles** (`_TITLE_PATTERNS`) and two settings values
(`browser_report_token`, `telemetry_install_id`). Coordinates match neither, with
`redact=True` as much as without — and the dialog's own reassurance to the user is
about window titles.

Fixed in the host by scrubbing every logged string that can hold a coordinate
(`scrub_coords`), at the irradiance handler, the geolocation handler and the
geolocation response body. The diagnosis a support round needs — exception type,
host, cause — survives the scrub.

⚠️ **Two separators, not one.** The first pattern matched `latitude=52.52` and
missed `'lat': 52.52`, which is how a logged response **dict** reads; the
geolocation-body test caught it. A mutation sweep then showed one of the three call
sites has no reachable leak today (the geolocation URL has no coordinates), so
that test was vacuous and was removed rather than left to look like coverage; the
call stays, with the reason in a comment.

Fixed by [#428](https://github.com/thpoll83/PolyKybdHost/pull/428), merged
2026-10-22 as `12589656`: the scrub and its tests, synthetic coordinates in the
example, and the quoted-value and scientific-notation shapes.

**Released the same day in [v1.17.40](https://github.com/thpoll83/PolyKybdHost/releases/tag/v1.17.40)**
(published 07:09 UTC, tag `20f9c945`), so the fix reaches users on update. Checked
against the tag rather than assumed: its tree contains `scrub_coords`, declares
`__patch__ = 40`, and has the fix merge as an ancestor.

Logs written by an older host keep the coordinates, since nothing rewrites a log
already on disk. They rotate out, and `redact_text` does not mask coordinates, so a
bundle collected from a long-lived installation can still carry them. **The
maintainer accepted that residual exposure on 2026-10-22**: the installed base is
his own testers, and a bundle from one of them reaches him and nobody else. Do not
re-raise it at that scale. It is worth re-reading if the host ever ships to users
who are not testers, because then a bundle attached to a public issue is a bundle
anyone can download.

The version was written only after its bump commit existed on `main`, per the
release rule in `polykybd-claude/CLAUDE.md`: parallel sessions take the next
numbers, and docs#104 named a version that three later merges took.

Not changed, and **decided rather than left open**: `redact_text` does not mask
coordinates and will not be changed to. With 1.17.40 writing none, it would only
help for logs already on disk, and it would add a second, non-title rule to a
function whose contract is titles. The maintainer accepted that on 2026-10-22 for
the current tester audience — recorded here so the next scan or session finds a
decision instead of an open question.

### HOST-6 — the window-report endpoint authenticates the handshake, not the messages; the agent keys use it

Recorded **2026-11-10** with the agent-keys prototype (PolyKybdHost#763, firmware
qmk_firmware#424). The underlying fact was first written up for the older AI-key
attempt in polykybd-ctnd#95, which was never merged (and its number, HOST-5, was
taken since); this entry replaces it.

**The fact.** The network window-report endpoint (`server/window_report_server.py`,
off by default behind `window_report_network_enabled`, its own authkey) uses
`multiprocessing.connection`. Its HMAC challenge/response proves only that both ends
hold the authkey when the connection opens. After that the stream is plain
length-prefixed data with no encryption and no per-message tag, so an attacker on the
path can change a frame or forge a reply. This was already true for `window.report`,
which carries window titles and browser URLs.

**What the agent keys add** (both only with `agents_enabled` **and**
`agents_remote_enabled` on; the second is a separate setting, off by default):

1. **A second method, `agents.report`**, for agents on a forwarder's machine. It is
   served only when the host injects the `on_agents_report` callback; the server still
   holds no `PolyCore`. The sink bounds every field first
   (`services/agents/remote.sanitize_report`: lengths, a closed list of states, an
   integer pid) and only writes the agent registry. Worst case from a forged or
   tampered report, or from anyone on the LAN who holds the authkey: agents that do not
   exist appear on the number row, with up to 80 characters of text each. It reaches
   no keyboard command, no file and no process on the keyboard computer.
2. **A raise relay in the reply to `window.report`** (`agent_raise`, a counter plus
   the agent's pid, folder, window id and title as that machine reported them). The
   forwarder raises at most one window per new counter value
   (`RemoteRaiseFollower`), and **only when `agents_raise_here` is on on the
   forwarder's own computer** (off by default). Without it a press raises only the
   remote-desktop viewer on the keyboard computer, a local action that no reply
   controls (`services/agents/viewer.py`). Worst case from a forged reply with the
   setting on: the forwarder brings one of **its own existing windows** to the front.
   Unlike the design in ctnd#95, the target IS on the wire here, so a forger can
   choose which existing window. It cannot start a program, type, or read anything
   back.
3. **A shorter heartbeat**: while a forwarder's machine has agents on the keys, the
   reply asks it to report every second instead of every 15 s (`agents_fast`). More
   reports on the same channel; no new kind of data.

4. **Pairing prints the key** (host#763, CodeQL "clear-text logging of sensitive
   information", alert 477, 2026-11-11, `polyctl.py` `forwarder pairing-code`). The
   command prints the endpoint's authkey as a code of 8 groups, to stdout, so the user
   can type it on the forwarder's computer. The tray app shows the same code in a
   dialog. Printing it is the purpose of the command; it is written to no log file.
   Not changed; the alert is to be dismissed as "won't fix". ⚠️ Nothing revokes a code
   that leaked: `polyctl forwarder unpair` deletes only the forwarder's copy. To revoke
   it, delete `polykybd-winreport.authkey` in the keyboard computer's config folder
   and restart the app (it creates a new key), then pair every forwarder again.

**Accepted.** The consequences are a wrong picture on the keys and one window raised
on the forwarder's machine, behind a network endpoint that is off by default and a
feature that needs two more settings. An attacker able to forge replies is already
on the path of the window-title feed.

**What would fix it** is the same as before: authenticated TLS on the endpoint, for
all its methods. ⚠️ Do **not** add a MAC to the agent messages only: it would leave
`window.report`, the larger and more sensitive payload, unprotected while suggesting
the endpoint is secure. Guidance in the host's setup doc: a LAN feature; over
anything else, use a VPN.


### SCAN-3 — overlay generator scripts run the overlay generator with `subprocess.run` (2026-11-03)

Sourcery (opengrep `dangerous-subprocess-use-audit` and
`dangerous-subprocess-use-tainted-env-args`) marked two blocking issues on host#508 at
`polyhost/res/overlay_sources/slicers/gen_slicer_bindings.py`, where `--render` runs
`scripts/generate_app_overlays.py` once per binding file. The call passes an argv list
with no shell, the program is `sys.executable`, and the arguments are repository paths
plus the `--preview` directory the developer typed on their own command line. It is a
developer tool that is not shipped or run by the app, so no outside input reaches it.
The call carries a written audit and a `# nosemgrep` marker for both rule ids, the
repo's pattern for this rule (`_bootstrap.py`, `build_info.py`). `gen_vim_bindings.py`
(host#493) has the same call and gets the same answer if it is flagged.

### SCAN-4 — unknown license on the VS Code packaging tool's signer (2026-11-14)

Sourcery (trivy, license check) marked 10 blocking issues on host#839 in
`vscode-extension/package-lock.json`: `@vscode/vsce-sign` 2.1.1 and its nine optional
per-platform packages (`-win32-x64`, `-darwin-arm64`, `-linux-x64`, ...). Their
`license` field is `SEE LICENSE IN LICENSE.txt`, which trivy cannot classify. The file
is the *Microsoft Software License Terms* for vsce-sign: use is allowed only with
Microsoft's Visual Studio products, to develop and test your applications.

- All ten are `dev: true` in the lock file. They come in through `@vscode/vsce`
  (a devDependency), which `vscode-extension/build.sh` runs to package the `.vsix`.
- None of them is shipped: the extension has no runtime dependencies, and
  `.vscodeignore` excludes `node_modules/**`, so the `.vsix` holds only the compiled
  `out/` files and `package.json`. The repository commits only the lock file entries,
  not the packages.
- Packaging a VS Code extension with Microsoft's own tool is the use the terms allow.

The maintainer accepted the findings on 2026-11-14 (keep the lock file and `@vscode/vsce`).
The Sourcery check on host#839 stays red for these ten; that is expected. The acceptance
covers `@vscode/vsce-sign` 2.1.1 only. A lock file update that changes its version must
re-read that version's `LICENSE.txt` (`npm pack @vscode/vsce-sign@<version>`) and record
the result here; only the same terms and the same dev-only, not-shipped use keep this answer.

### SCAN-5 — minimatch and glob in the VS Code packaging tool (Dependabot, 2026-11-17)

Dependabot raised CVE-2026-118764 (moderate) on PolyKybdHost: `minimatch` >= 7.0.0,
< 11.0.1 in `package-lock.json`. `npm audit` names the same issue GHSA-g3hv-75wg-m249
("denial of service via globparts amplification") and one more, GHSA-3g3m-2fjr-6pw4 in
`glob` 9.0.0 - 14.0.1 ("AbortSignal cancellation bypass").

- The only lock file with an affected copy is `vscode-extension/package-lock.json`:
  `node_modules/glob/node_modules/minimatch` 10.2.6, under `glob` 11.1.0, under
  `@vscode/vsce` 3.2.2, a devDependency. All three are `dev: true`. The top-level
  `minimatch` 3.1.5 is outside the affected range.
- Not shipped, for the reason in SCAN-4: the `.vsix` excludes `node_modules/**`.
- Not reachable with outside input. `vsce package` runs in `build.sh` on the
  maintainer's machine, and the glob patterns it matches come from our own
  `.vscodeignore` and `package.json`.

Updated anyway in host#970 (merge it before this entry), because the fix is small: `"overrides": { "glob": "^14.0.6" }` in
`vscode-extension/package.json`, which brings `minimatch` 11.0.9. `npm audit` then
reports 0 vulnerabilities, `build.sh` passes (30 tests) and builds both `.vsix` files.
Compared with a build from the old lock file, the file lists are the same and only
`extension/package.json` grows by 108 bytes (the `overrides` block). `vsce` copies
`package.json` into the `.vsix`, so the shipped `polyhost/res/vscode/polykybd-mode-reporter.vsix`
was rebuilt too (CI compares it with the sources). Its digest changed, so Integrations →
Editors shows VS Code as "outdated" once for users who installed the extension; the
maintainer accepted that on 2026-11-17. The remote `.vsix` did not change.
`@vscode/vsce-sign` stays at 2.1.1, so SCAN-4 is unchanged.

⚠️ Do not override `minimatch` itself: `vsce` 3.2.2 calls the top-level `minimatch` 3.x
as a default import, and with 11.x `vsce package` fails with
`(0 , minimatch_1.default) is not a function`.

```bash
cd PolyKybdHost/vscode-extension
npm ci --no-audit --no-fund && npm audit        # found 0 vulnerabilities
npm ls minimatch glob                            # glob 14.0.6 > minimatch 11.0.9; minimatch 3.1.5
./build.sh                                       # both .vsix files under dist/
```

### SCAN-6 — Aikido on PolyKybdHost: two `yaml.load` calls (2026-11-23)

Aikido reported two Critical `yaml.load` findings (Bandit B506) on PolyKybdHost, in the
same scan as the Pillow group tracked in HOST-8. Host
[#1016](https://github.com/thpoll83/PolyKybdHost/pull/1016) (squash-merged as `0bdb99e`)
handled both.

**Not vulnerable.**

- `.claude/skills/generate-app-overlays/regen_all.py:33` and
  `scripts/build_icon_library.py:73` passed `Loader=CSafeLoader` (or `SafeLoader` where
  PyYAML has no libyaml). Both loaders build only plain Python types. B506 flags every
  `yaml.load` call whose loader it cannot see as a literal `SafeLoader`.
- The input is our own `polyhost/res/overlay_sources/*/*.yaml` specs, read by two
  developer scripts. Neither runs inside the app, and no outside input reaches them.
- Both now call `yaml.safe_load`, to end the finding. The cost is speed: on the 485 real
  specs (4 MB) `SafeLoader` takes 7.76 s and `CSafeLoader` 0.84 s. The icon library build
  is a manual, rare step, so the maintainer accepted the extra 7 s.

```bash
cd PolyKybdHost
.venv/bin/python -c "import yaml; print(yaml.__with_libyaml__)"        # True: CSafeLoader was used
grep -rn "yaml.load(" --include=*.py . | grep -v "^./.venv"            # no match after #1016
```

### SCAN-7 — Sourcery: `xml.etree` parse in the rig-hat fab export (2026-12-03)

Sourcery (opengrep rule `python.lang.security.use-defused-xml-parse`) flagged
`hardware/rig-hat/tools/export_fab.py`, the `ET.parse` of the schematic netlist, on
[#197](https://github.com/thpoll83/polykybd-ctnd/pull/197).

**Not vulnerable.**

- The parsed file is the netlist that `kicad-cli sch export netlist` has just written
  from our own `rig_hat.kicad_sch` into a new `tempfile.TemporaryDirectory()`. The script
  is a developer tool run by hand; no outside input reaches it, and the netlist has no
  `<!DOCTYPE>` or `<!ENTITY>`.
- `xml.etree` does not fetch external entities: a `SYSTEM` entity is a `ParseError`
  ("undefined entity"). Entity expansion ("billion laughs") is stopped by expat's
  amplification limit (expat 2.4.0 and later; the container has 2.9.0).
- `defusedxml` would add a dependency to a KiCad script for no gain, so the call stays.

```bash
python3 -c 'import pyexpat; print(pyexpat.EXPAT_VERSION)'               # expat_2.9.0
printf '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/hostname">]><x>&e;</x>' > /tmp/x.xml
python3 -c 'import xml.etree.ElementTree as E; E.parse("/tmp/x.xml")'   # ParseError: undefined entity
cd hardware/rig-hat && kicad-cli sch export netlist --format kicadxml -o /tmp/n.xml rig_hat.kicad_sch \
  && grep -c '<!DOCTYPE\|<!ENTITY' /tmp/n.xml                           # 0
```

### SCAN-8 — Dependabot: upstream QMK's docs generator in qmk_firmware (2026-12-06)

Dependabot lists 10 open alerts on qmk_firmware: 8 on `vite` 5.4.21, 1 on
`@vue/server-renderer` 3.5.30 and 1 on `esbuild` 0.21.5. All are in
`builddefs/docsgen/yarn.lock`, upstream QMK's VitePress generator for the qmk.fm site.
The lock file is byte-identical to upstream `qmk/qmk_firmware` `master`.

**CI and the firmware: not vulnerable.** No `rules.mk` and no PolyKybd workflow uses
`builddefs/docsgen/`. `docs.yml` and `develop_docs.yml`, the only workflows that install
it, are `disabled_manually` since 2026-12-06 (`keyboards/polykybd/docs/build/ci-checks.md`
→ *When GitHub switches Actions off for the fork*). The PolyKybd documentation is built
by `polykybd-docs` (Astro), not by this generator.

**A local `qmk docs` run: accepted for the `vite` alerts.** `lib/python/qmk/cli/docs.py`
runs `yarn docs:dev`, which is `vitepress dev --host 0.0.0.0`. The dev server listens on
every interface, not only on localhost. Per package:

- `vite` 5.4.21 (8 alerts): reachable while the dev server runs. The `server.fs.allow`
  and `server.fs.deny` bypasses and the `.map` path traversal let a host on the same
  network, or a page that the developer's browser opens, read files outside the docs
  tree. The `launch-editor` alerts concern vite's open-in-editor endpoint and are
  Windows-only.
- `esbuild` 0.21.5 (1 alert): not reachable. The advisory concerns esbuild's own `serve`
  API. Vite uses esbuild to transform and pre-bundle dependencies and serves files
  itself.
- `@vue/server-renderer` 3.5.30 (1 alert): not reachable from outside. The XSS needs an
  attacker-controlled attribute name in the rendered content, and the content is this
  repository's own `docs/*.md`.

Nothing in this project runs `qmk docs`. A developer who runs it is exposed until upstream
updates the lock file. Do not update the lock file here: it conflicts with the next
upstream merge.

**Disposition (2026-12-06): accepted.** The maintainer has never run `qmk docs`. The 10
alerts are dismissed in the GitHub UI as "Vulnerable code is not actually used". A
developer who starts `qmk docs` on a shared network takes on the `vite` exposure above.
Read this entry again when upstream updates `builddefs/docsgen/yarn.lock`.

**Re-check (2026-12-17): alert 13, and the alerts are not dismissed.** Dependabot opened
alert 13 (critical, GHSA-p4f5-76q4-ffq7, CVE-2026-140097) on `vite` 5.4.21, fixed in 6.4.6.
The `__vite-browser-external:` and `__vite-optional-peer-dep:` virtual modules embed the
request URL without escaping, so an HTTP request to the dev server can make vite read any
file and run code on the server (vite uses `eval` for `new Worker` and `import.meta.glob`).
The advisory applies only when the dev server is exposed with `--host` or `server.host`.
`docs:dev` is `vitepress dev --host 0.0.0.0`, so a local `qmk docs` run is affected: any host
on the same network can run code as the developer while the server runs. `vitepress build`
starts no server, so CI is not affected. The rest of the verdict above did not change: the
lock file is still byte-identical to upstream `master` (checked at qmk `1686cde5`),
`docs.yml` and `develop_docs.yml` are still `disabled_manually`, and no PolyKybd doc or
skill runs `qmk docs` or `qmk generate-docs`.

Dependabot's own security update for alert 13 failed (run 50153094172,
`security_update_not_possible`): `vitepress` 1.6.4 requires `vite@^5.4.14`, and every vite
fix is in 6.x (6.4.2 to 6.4.4 for alerts 2 to 4 and 8 to 12). Removing all the vite alerts
needs vite 6.4.6 or newer, the fix for alert 13. Only a vitepress major update or a
`resolutions` override can do that, and either one conflicts with the next upstream merge.

The 2026-12-06 dismissal is not on GitHub. On 2026-12-17 alerts 1 to 4, 6 and 8 to 13 were
`open` with no `dismissed_at`; only 5 (`auto_dismissed`) and 7 (`fixed`) were closed.
List them with:

```bash
gh api "repos/thpoll83/qmk_firmware/dependabot/alerts?state=open&per_page=50" \
  --jq '.[]|[.number,.security_advisory.severity,.dependency.package.name,.security_advisory.ghsa_id]|@tsv'
```

```bash
cd qmk_firmware
curl -sSL https://raw.githubusercontent.com/qmk/qmk_firmware/master/builddefs/docsgen/yarn.lock \
  | diff -q - builddefs/docsgen/yarn.lock && echo IDENTICAL
grep -rln docsgen .github/workflows                  # docs.yml, develop_docs.yml (+ unit_test path filter)
grep -n "docs:dev" lib/python/qmk/cli/docs.py builddefs/docsgen/package.json   # vitepress dev --host 0.0.0.0
gh api "repos/thpoll83/qmk_firmware/actions/workflows?per_page=100" \
  --jq '.workflows[]|select(.path|test("docs"))|[.state,.path]|@tsv'   # disabled_manually
```

### SCAN-9 — minimatch in the VS Code packaging tool again (Dependabot, 2026-12-06)

Dependabot alert 3 (low) on PolyKybdHost: `minimatch` >= 11.0.6, <= 11.0.9, fixed in
11.0.10. The copy is `node_modules/glob/node_modules/minimatch` 11.0.9, the one SCAN-5
brought in with the `glob` override. Not shipped and not reachable, for the reasons in
SCAN-5. Updated anyway in host#1115 with `npm update minimatch --package-lock-only`: only
the lock file changes, `npm audit` finds 0 vulnerabilities, `build.sh` passes, and the
built `.vsix` has the same files with the same content as the shipped one.

### SCAN-10: a fixed path in `/tmp` in a layout test script (FIXED, polykybd-claude #113)

A reviewer reported that the macOS test script of the keyboard-layout study wrote
`/tmp/x.keylayout` (CWE-61, CWE-377): another account on the same computer can place a
link there first, and the script then writes through it. The script is a developer tool
in `polykybd-claude/docs/investigations/`, no product runs it. Fixed in `af108a2d`: it
writes into a folder made with `mktemp -d`.

### If a scan lands again, the disposition goes here — even when nothing changes

The three inert findings above cost real verification and produced no artifact at the time;
this section is that artifact. A dismissed finding with no written disposition is
re-litigated in full by the next scan, at the same cost. `.claude/skills/verify-security-finding/`
carries the procedure.

---

## ✅ Fixed — verification notes

Kept because "is this actually fixed?" was re-asked once per finding; these are the checks
that answer it.

### FW-13 — the slave's split-link `set_buffer` trusted the peer's size (FIXED, qmk#479)

`user_sync_dynamic_keymap_data_handler` (`keyboards/polykybd/lib/split_link/split_sync.c`),
case `id_dynamic_keymap_set_buffer`, passed `size = command_data[2]` (0..255) to
`dynamic_keymap_set_buffer_poly` without checking it against the frame. The frame is
`dynamic_keymap_sync_t`: `crc32` + `commands[RAW_EPSIZE]`, 36 bytes, and the payload
starts at byte 8. A `size` above 28 read up to ~220 bytes past the frame and stored them
in the keymap EEPROM area.

- **Who can send it:** only the other half over the bridge. The master clamps the same
  byte on the HID side before bridging (FW-5, `hid_com.c`), so normal traffic never has
  it. A forged or faulty peer half is the same trust boundary as FW-6.
- **What it could not do:** write outside the keymap area. `dynamic_keymap_set_buffer_poly`
  already clamps `offset + size` to `DYNAMIC_KEYMAP_UPDATE_MAX_LAYER_COUNT * MATRIX_ROWS *
  MATRIX_COLS * 2`.
- **Fix:** a frame whose `size` is more than `in_len - 8` or `sizeof(commands) - 4` (the
  bytes it holds after crc32 (4), command (1), offset (2) and size (1)) is refused with
  `SYNC_NACK_REFUSED` and writes nothing. It is not truncated: a partial write answered
  with `SYNC_ACK` would tell the master the whole update had been written. A frame shorter
  than 8 bytes is refused before `offset` and `size` are read, because the RPC buffer is
  shared and the missing bytes would be stale data from an earlier frame.

Check it is still fixed:
```bash
grep -n "FW-13" -A9 keyboards/polykybd/lib/split_link/split_sync.c   # the refusal before set_buffer
```
Found by reading the code while choosing new fuzz targets (2026-11-24), not by a fuzzer:
the split-link handlers need ChibiOS transactions and do not build on the host.

### HOST-7 — the bind-file regex backtracked exponentially (FIXED before merge)

CodeQL `py/redos` (high) on host#916, `polyhost/services/game_assets/key_files.py`.
`_BIND` read a quoted key as `"((?:\\\\|[^"])*)"`: a backslash matches both
alternatives, so a line `bind "` followed by many backslashes and no closing quote
makes the matcher try every split. Measured: 16 escaped backslashes 0.46 s, 20 took
21 s, 22 did not finish in 60 s. The input is a game's own config file in the user's
folders (TF2 `tf/cfg/config.cfg`, Apex `local/settings.cfg`), read on the background
build thread when the overlay is first sent. So the reach is a planted or damaged
file on the user's machine, and the effect a stalled thread, not code execution.

Fix: each quoted part is one `[^"]*` run and the unquoted key `[^\s"]+`, so no two
alternatives can match the same characters. `source_token` still unescapes `"\\"`.
Check:

```bash
cd PolyKybdHost
.venv/bin/python -c "
import time; from polyhost.services.game_assets import key_files as k
t=time.time(); k._BIND.match('bind \"' + '\\\\'*50000); print(time.time()-t)"   # ~0.001 s
.venv/bin/python -m unittest tests.services.game_assets_f2p_keys_test   # test_a_line_of_backslashes_...
```

The regression test hangs (killed at 30 s) when the old pattern is restored. The PoE
reader (`poe_keys.py`) splits lines with `str.partition` and uses no regex.

### FW-11 — a crafted `.plyf` could HardFault the board persistently (FIXED)

**✅ Fixed 2026-09-01.** `fontpack_load_at()` cast the pack's **file-controlled**
`glyph_off` straight to `PolyColGlyph *`, validating only that it was
`< total_size`. Two holes, both reachable from data flashed over the **unsigned**
resource transport (cmds `0x50`–`0x52`) — the surface FW-9's tail already names:
*".whx / .plyf ride the same transport and are still authenticity-unchecked — but
they are data, so the exposure is parser bugs, not direct code execution."* This
was one of those parser bugs.

1. **Odd offset → unaligned 16-bit read → HardFault.** `PolyColGlyph` begins with
   a `uint16_t`, so an odd `glyph_off` faults the M0+ on *every* glyph lookup.
   Severity comes from persistence: the pack lives in the 4–8 MB resource region
   and `fontpack_load()` runs at boot, so a crafted pack is a **boot fault loop
   that only BOOTSEL clears** — the same recovery cost as the FW-2 brick, reached
   without any signature or keypress.
2. **Extent unchecked.** Only the *start* of the glyph array was bounded; the
   array is `last - first + 1` records and all of them are read, so a truthful
   offset with an oversized range walks off the end of the pack. An out-of-bounds
   read of mapped XIP flash — garbage glyphs, not a fault, but unbounded.

**Fix**: reject an odd `glyph_off`, an inverted `first > last`, and a glyph array
whose extent passes `total_size`. Verified against every shipped bundle before
landing — 8 packs / 158 fonts, **zero** rejected, so the checks cost no
compatibility.

**How it was found**, which is the part worth keeping: not by review or by a
scanner, but by turning on **`-Wcast-align`** for PolyKybd's own sources
(`keyboards/polykybd/rules.mk`) after the HID-apply brick (qmk#258) turned out to
be that exact shape — a `uint8_t` buffer word-copied through a widening cast. The
flag flagged this loader on its first build. A compile-time check aimed at one
known bug found an unrelated, more exposed instance of the same class; that is
the argument for keeping it on.

### FW-9 — the executable DOOM pack was CRC-checked, not signed (FIXED)

**✅ Fixed 2026-08-29 (qmk #243).** The `.plyx` now carries a 64-byte Ed25519
signature over *(header ‖ image)*, appended after the image (its position derives
from `image_size`, so the pack ABI is unchanged and a signed pack still loads on
pre-signature firmware). `doom_pack_load()` verifies it against `FW_SIGNING_PUBKEY`
under `FW_REQUIRE_SIGNATURE` **at load time** — immediately before computing the
entry pointer, not at flash COMMIT, because flash can be rewritten after a COMMIT
succeeds. Signing the header too is load-bearing: `entry_off`/`ram_base` are what an
attacker would edit to re-target a signed image. There is no on-keycap escape hatch
(unlike an unsigned firmware image): the load runs at idle with nobody present to
answer a prompt, so an unsigned pack is refused and the fire demo runs.
`dev/tools/sign_doompack.py` appends the trailer and `release.yml` signs the `.plyx`
beside the `.bin`; `PACK_VERSION` 3→4 so the enforcing firmware release ships a
matching signed pack (host `validate_doompack` tolerates the trailer, so no host
change). The `.whx` / `.plyf` note below still stands — those are data, not code,
and the resource-flash path still has no notion of authenticity for them.

The original finding, kept as the record:

> **(as raised — the exposure below is now closed by the fix above.)**

Raised **2026-08-05**, by a fresh look at what FW-2 does *not* cover. FW-2 signs the
**firmware image**. It does not sign the **DOOM engine pack** (`.plyx`) — which is
executable code, flashed over the same HID transport, and *called* by the firmware.

`doom/doom_pack_load.c` validates a flashed pack with: the `PlyX` magic, `abi ==
DOOM_PACK_ABI`, `image_size` fits the slot, the `ram_base`/`ram_size` pairing, and a
**CRC32** over the body. Every one of those is an integrity/compatibility check. **None
authenticates the author** — a CRC32 is trivially satisfied by whoever crafts the image.
It then does:

```c
doom_pack_init_fn init = (…)(slot + sizeof(*hdr) + hdr->entry_off + 1u);
const doom_pack_api_t *api = init(&s_fw_api);
```

i.e. it **branches into attacker-supplied bytes at an attacker-supplied offset**, on a
Cortex-M0+ with no MPU. Once executing, the code is not confined to `s_fw_api` — it has
the whole address space, including the flash-write routines.

**The chain needs no physical access and no user interaction:**

1. Flash a crafted `.plyx` (cmds `0x50`–`0x52`, DOOMPACK target). No signature is checked
   on this path — `fw_staging_check_signature()` is only called in the `FW_TARGET_FIRMWARE`
   branch of `fw_staging_finalize_impl`.
2. Set the idle style to `IDLE_STYLE_IDDQD` (2) over **HID cmd 28** — in range, so it is
   accepted.
3. Wait for the keyboard to idle. `doom_begin` → `doom_session_start` →
   `doom_pack_load()` → the call above.

So an attacker who can open the raw HID interface gets **arbitrary code execution with
full firmware privilege**, which is precisely the outcome FW-2 exists to prevent. It
applies to shipped keyboards: `release.yml` builds the `POLYKYBD_DOOM_PACK` flavour, and
the `.plyx` is a published release asset.

**Fix (recommended): verify the pack with the existing Ed25519 machinery, at LOAD time.**
The verifier and `FW_SIGNING_PUBKEY` are already compiled in (`base/crypto/`,
`base/fw_pubkey.h`). Put the 64-byte signature in the PlyX header (a `PACK_VERSION` bump)
and check it in `doom_pack_load()` immediately before computing `init`. Verify at *load*,
not at COMMIT: flash can be rewritten afterwards, so a "was validated once" flag is not a
control. The cost is one SHA-512 over ~211 KB at session start — the loader already walks
the whole image for the CRC there, so it is the same order of work, once per game session,
not per frame. `release.yml` signs the `.plyx` alongside the `.bin`.

**Interim mitigation** if that is not done promptly: build releases without
`POLYKYBD_DOOM_PACK`. That removes the feature, so it is a stopgap, not a fix.

⚠️ **The same "flashed over HID, authenticated by CRC only" property applies to the WAD
(`.whx`) and the font-pack bundles (`.plyf`)** — but those are *data*, so the exposure is
parser bugs in `fontpack.c` / the WAD reader rather than direct code execution. Lower
severity, same root cause: the resource-flash path has no notion of authenticity.


### HIL-8 — the station user held blanket passwordless root

Found 2026-08-03 while verifying HIL-7 on the rig, by the check that was supposed to
prove the new grant was exact:

```console
$ sudo /usr/local/sbin/polykybd-runner-ctl status   # expected: refused by sudo
usage: polykybd-runner-ctl {start|stop|restart}     # actual: it RAN, as root
```

`status` is not one of the three permitted commands, so something else was granting it.
`sudo -l` on the rig:

```text
(ALL : ALL) ALL          ← sudo group membership (password required)
(ALL) NOPASSWD: ALL      ← /etc/sudoers.d/010_pi-nopasswd, stock Raspberry Pi OS
```

**Consequence: every scoped grant in this repo is decorative on a stock rig.** The HIL-7
wrapper, `polykybd-update`, `polykybd-uhubctl`, `polykybd-usb` — the station user does not
need any of them, it can ask for root directly. And because the Actions runner executes
workflow code **as that user**, on such a rig *code execution on the rig* and *root on the
rig* are the same thing. That is what made HIL-2's approval setting load-bearing well
beyond what its own entry claimed.

**What it costs to remove** — checked against the tree, not assumed. Every automated path
is already covered by a scoped grant:

| Path | Needs | Covered by |
|---|---|---|
| `flash.py` | `sudo uhubctl`, `sudo picotool` | `polykybd-uhubctl`, `polykybd-usb` |
| UI restart / self-update | `sudo -n systemctl …` on two units | `polykybd-update` |
| UI ⟳ Restart, ↻ Re-register | `sudo polykybd-runner-ctl …` | `polykybd-runner` |
| `register-runner.sh` `run_as_ctnd()` | `sudo -u $CTND_USER` | n/a — skipped, already that user |
| **HIL CI jobs** | nothing | `qmk-test.yml` contains no `sudo` at all |
| HIL suspend/wake check (added 2026-10-13, ctnd#114) | four sysfs writes | `polykybd-usb-suspend` |

Only two things start prompting, both interactive admin operations where that is correct:
first-time runner installation (`sudo ./svc.sh install`, in the full registration path —
*not* the kiosk button) and `setup.sh` itself.

**Remediated on the rig 2026-08-03** — `/etc/sudoers.d/010_pi-nopasswd` removed, leaving
`(ALL : ALL) ALL` (password required) plus the scoped NOPASSWD grants. ⚠️ Confirm
`sudo passwd -S <user>` reports `P` before removing it on any rig: with no usable password
this takes away sudo entirely.

⚠️ **Verify by whether sudo PROMPTS, not by whether it refuses.** The obvious check —
"a non-granted command must be refused" — is wrong for any user in the `sudo` group:
`(ALL : ALL) ALL` permits everything *with a password*, so a non-granted command prompts,
it is never refused. Worse, `timestamp_type=global` means a recent `sudo` elsewhere makes
it run with no prompt at all, which looks exactly like the blanket rule still being there.
That false negative cost a round here. Clear the cache first:

```console
$ sudo -k
$ sudo /usr/local/sbin/polykybd-runner-ctl status   # PROMPTS  → blanket rule is gone
$ sudo -k
$ sudo /usr/local/sbin/polykybd-runner-ctl start    # no prompt → scoped grant works
```

Both confirmed on the rig. The `status` run also exercised the HIL-7 wrapper end to end on
real hardware: sudo let it through on the password, and the wrapper itself rejected the
action with its usage message and exit 2.

`setup.sh` **warns** when it detects this (`warn_if_blanket_sudo`) rather than removing
it — pulling a distro file out from under an operator who may have no password set is not
something an install script should do unasked. The warning is what stops the next person
installing scoped grants and reasonably assuming they mean something.

⚠️ **This finding is rig state, not repo state** — nothing in the repo can pin it, and a
reimaged Pi will have it again, which is why `setup.sh` warns rather than assuming. Re-check
with `sudo -l` when re-auditing. Removing the blanket rule does not finish the job: see
HIL-9 for what it exposed.

### HIL-7 — sudoers wildcard admitted extra `systemctl` arguments

Raised by CodeRabbit on PR #51, recorded there, fixed separately.

The grant `setup.sh` used to install was:

```text
$CTND_USER ALL=(root) NOPASSWD: /usr/bin/systemctl start actions.runner.*, … stop …, … restart …
```

Sudoers matches command-line arguments as a single concatenated string and `*` **matches
space characters**, so that did not mean "one unit whose name starts with
`actions.runner.`" — it permitted any argument tail beginning with that prefix, including
further unit names and `systemctl` options. Because the control UI runs as the station
user with no authentication (HIL-4), whatever it admitted was reachable by anyone who
could open the page.

**The fix is not a tighter pattern** — sudoers cannot express "one word", so no wildcard
formulation is safe. Instead the unit name was taken out of the caller's hands:

- `scripts/runner-ctl.sh` (installed as `/usr/local/sbin/polykybd-runner-ctl`, root-owned
  `0755`) takes **exactly one argument** from `{start, stop, restart}` and **discovers the
  unit itself** with the same query `register-runner.sh` uses. No caller-supplied string
  reaches `systemctl`, so there is nothing to inject.
- The sudoers rule is now three **literal** commands with no arguments to fill in:
  `polykybd-runner-ctl start`, `… stop`, `… restart`.
- `register-runner.sh` calls the wrapper via `runner_ctl()`, falling back to the old
  `sudo systemctl` path when the wrapper is absent — so a rig provisioned before this
  change keeps its recovery button until `setup.sh` re-runs.

⚠️ **The wrapper must be granted at its `/usr/local/sbin` path, never at its repo path.**
The station user can write to the checkout, and self-update rewrites it unattended, so a
sudo grant pointing into the repo would hand back exactly the escalation this removes.
That also means **a change to `runner-ctl.sh` only takes effect once `setup.sh` has re-run
on the rig** — the installed copy is what the grant refers to.

`tests/runner_ctl_test.py` pins the refusal paths (extra arguments, unknown actions,
missing/odd unit names) against a fake `systemctl` on `PATH`, because the security value
here is entirely in what the script *refuses* and none of that is visible from reading the
sudoers rule.

**Deploy step:** `sudo bash scripts/setup.sh --units-only` on the rig installs the wrapper
and replaces the grant. Until then the rig still carries the wildcard. Confirm with
`sudo -l | grep runner-ctl`.

**2026-12-05, time limit in the wrapper.** The wrapper now ends with
`exec timeout 120 systemctl "$action" "$unit"`, and its unit query runs under
`timeout 10`, so a `systemctl` that hangs cannot block the caller without end. The limit is inside the wrapper because the station user cannot
kill a root process. `timeout` is resolved through `PATH` like `systemctl`, so it depends
on the same `secure_path` setting; the wrapper still accepts one argument from the fixed
set and passes no caller string on. The same deploy step installs the new copy.

Not established, and deliberately not claimed: whether the old wildcard had a concrete
root-code-execution path (it depends on what `systemctl` does with a second argument, and
the dev container has no systemd PID 1 to test against). The fix does not rest on that
question — the argument tail should never have been reachable either way.

Still worth a look while in the area: `/etc/sudoers.d/polykybd-usb` uses the same
grant shape for `uhubctl`/`picotool` and was not part of this change.

### HIL-2 — self-hosted runner RCE from fork PRs

`.github/workflows/qmk-test.yml` in the **public** `thpoll83/qmk_firmware` repo runs six
jobs on the rig (`runs-on: [self-hosted, polykybd-ctnd]`) and triggers on
`pull_request: [opened, synchronize, reopened, labeled]`. A fork PR that reached the
runner would execute attacker-controlled code on the Pi — which holds the GitHub PAT,
drives GPIO, and can flash the keyboard.

Closed by tightening the repo setting (Settings → Actions → General → *Fork pull request
workflows from outside collaborators*) to **Require approval for all external
contributors**. GitHub's default is only *first-time* contributors, which is not enough:
one merged trivial PR would earn an attacker unreviewed runner access from then on.

**Verified 2026-08-03** by the repo owner:

```console
$ gh api repos/thpoll83/qmk_firmware/actions/permissions/fork-pr-contributor-approval
{ "approval_policy": "all_external_contributors" }
```

⚠️ **This one is a settings state, not code, so nothing in the repo pins it** — it can be
changed back at any time with no diff, no review and no CI signal, and the affected
workflows keep passing either way. Re-run the command above when re-auditing rather than
trusting this entry. (Note it is not readable from a Claude Code session: the agent proxy
refuses `/actions/permissions/*` with *"Access to this GitHub Actions path is not
permitted through this proxy"*, so it has to be checked by a human or from CI.)

Still worth considering as defence in depth, since approval is now the only thing standing
between a fork PR and the hardware: isolate the runner on its own network segment, and
stop keeping a long-lived PAT on the box.

#### Why only `qmk_firmware` and not the other repos

The question comes up every time, so: the setting is deliberately **not** applied to the
other seven repos. The risk is not "fork PRs run CI", it is "fork PRs run CI **on our
Pi**", and only `qmk_firmware` has a self-hosted job a fork PR can reach. Surveyed
2026-08-03 — all eight repos are public, so fork PRs are possible everywhere:

| Repo | Self-hosted job reachable by a fork PR? |
|---|---|
| `qmk_firmware` | **yes** — 2 jobs `runs-on: [self-hosted, polykybd-ctnd]`, triggered by `pull_request` |
| `polykybd-ctnd` | no — its workflow *mentions* `self-hosted` but is the reference copy, `on: workflow_dispatch` only (needs write access to fire) |
| `PolyKybdHost`, `polykybd-docs`, `wincompose`, `Adafruit-GFX-Library` | no — all `ubuntu-latest` |
| `PolyKybd`, `gnome-wayland-winreader` | no workflows |

On `ubuntu-latest` an attacker gets an ephemeral VM that GitHub destroys afterwards, with a
read-only `GITHUB_TOKEN` and no secrets (`pull_request` from a fork withholds them by
design) — running untrusted code there is what it is for. On the rig they get a persistent
box holding the PAT, wired to GPIO, able to flash the keyboard. Same trigger, entirely
different blast radius. Enabling approval on the other repos buys ~nothing and costs a
manual click before every contributor's CI run.

**The rule to apply going forward is "does a fork PR reach a self-hosted runner?", not "is
this repo public?"** If a `runs-on: [self-hosted, …]` job is ever added to another repo,
that repo needs this setting on the same day.

⚠️ **The approval setting does not gate `pull_request_target`.** That trigger runs in the
*base* repo context with secrets and a write token no matter what the fork-PR policy says.
`qmk_firmware` has one — the stock upstream `labeler.yml` — which is safe as written
because it runs on `ubuntu-latest` and never checks out the PR's code. If any
`pull_request_target` workflow ever gains a checkout of
`github.event.pull_request.head.sha`, that is a full compromise regardless of HIL-2.

### HIL-1 — UI bind

`station/config.py`: `ALLOW_LAN` is parsed with a strict `_as_bool()` (plain `bool()`
would make the string `"false"` truthy), and without it a non-loopback `ui.host` is
**overridden** to `127.0.0.1` with a warning rather than honoured — so an already-deployed
rig whose gitignored `config.yaml` still says `0.0.0.0` is protected by the upgrade.
`UI_CORS_ORIGINS` is scoped to the three localhost origins unless `ALLOW_LAN`.

### HIL-5 — firmware path traversal

`station/ui/app.py` `_selected_firmware()`. Verified against each escape shape:

| Input | Rejected by |
|---|---|
| `/etc/passwd` | `Path(name).name != name` (`'passwd' != '/etc/passwd'`) |
| `a/../b` | same (`'b' != 'a/../b'`) |
| `..` | passes the name check (`Path('..').name == '..'`), then caught by `path.parent != root` and `is_file()` |
| symlink in `firmware/` → outside | `resolve()` follows the link, so `path.parent != root` |

Only a bare filename resolving to a real file directly in `FIRMWARE_DIR` is accepted.

### HIL-6 — PAT file permissions

`config.yaml` holds a GitHub PAT that needs `Administration: read/write` to mint runner
registration tokens. `scripts/setup.sh` now `chown`s it to the station user and `chmod`s
it `600` **on every run**, not only when creating it from the example — an existing rig
was provisioned before this line and still carries the `0644` umask default, so re-running
`setup.sh` is what fixes it in the field.

**Rig remediated 2026-08-03** — the deployed `config.yaml` was `chmod 600`'d by hand
(faster than a full `setup.sh` re-run on a healthy rig), and the **PAT was rotated**. The
rotation is the part that mattered: the file had been world-readable while HIL-2 still let
returning contributors run code on the box, so tightening the mode afterwards would not
have helped if the old token had been read. Any token predating 2026-08-03 is
revoked. The initial `cp` also runs under `umask 077`, so
the file is never briefly world-readable; note that the window it closes never contained a
secret (a freshly-copied file is the example, whose `token` is empty) — the point is that
the invariant should not depend on that remaining true.

---

## ✅ FW-2 — firmware signing is enforced

The Ed25519 image-signature check is **enforced**: an image without a valid signature over
the project key is not applied. The steps, in the order they had to happen:

1. ✅ **Done 2026-08-04** (qmk PR #183) — real keypair generated with
   `dev/tools/gen_signing_key.py`; `base/fw_pubkey.h` committed with the real public key (no
   longer the all-zero placeholder). The private half was generated on the maintainer's
   machine and never entered the repo or a transcript. Build + HIL both green with it.
2. ✅ **Done 2026-08-04** — `FW_SIGNING_KEY` set; `PolyKybd-fw-v0.9.94` ships
   `polykybd_split72_default.bin.sig` (64 B). Verified beyond "the asset exists": the
   released `.bin` + `.sig` check out against the committed `fw_pubkey.h`, so the secret's
   private key and the firmware's public key are a confirmed pair.
   ⚠️ Two traps hit here, both costing a release run. The signing step fails **quietly**
   when the secret is *absent* (`::notice::FW_SIGNING_KEY not set`, unsigned release, job
   still green) — so check for the `.sig`, never a green run. And when the secret is
   *malformed* the job fails **loudly but misleadingly**: `base64.b64decode` discards
   non-alphabet characters while keeping letters, so a value short by one character (or
   carrying the tool's label) raises `binascii.Error: Incorrect padding` with the trailing
   `=` plainly present — which reads as a padding problem and sends you to the wrong place.
   qmk PR #184 replaces that with the character count and a regeneration one-liner.
3. ✅ **Done 2026-08-04** — flashed `PolyKybd-fw-v0.9.94` over HID; the console printed
   `FW_UP: image signature OK`. That is the first moment the private key, the committed
   public key and the firmware's Monocypher verifier were shown to agree on hardware.
   ⚠️ **The verdict is invisible from the host log** — a flash runs under
   `worker.exclusive()`, which suspends the console-read periodic, and QMK drops console
   output nobody drains. Capture it with `PolyKybdHost/tools/poly_console.py` in a second
   terminal (`qmk console` refuses to run outside MSYS2 MinGW64 on Windows). The verdict
   prints at COMMIT, before APPLY reboots, so staging alone is enough — no need to apply.
   ✅ **Negative case confirmed the same day**: a byte-flipped `.sig` produced
   `FW_UP: image signature INVALID`. This is the test that matters — enforcement rejects
   on `sig != 1`, so a verifier that returned OK for a bad signature would make step 4
   pure theatre, and the passing case cannot distinguish the two. Verified OK *and*
   INVALID, so the check genuinely discriminates. ✅ **`UNSIGNED` exercised 2026-08-05**
   as a side effect of testing the confirmation prompt — an unsigned developer build now
   has its own path, so all three verifier branches have been seen on hardware.

   ⚠️ **UNSIGNED and INVALID are not the same event and must not share a path.** No
   signature is a developer build; a signature that fails to verify is an image that is
   not what it claims to be. The physical confirmation is offered only for the first.
   Offering it for the second would hand an attacker the one thing the gate exists to
   withhold — a user who has been told to press A.
4. ✅ **Done 2026-08-05** (qmk PR #186) — `OPT_DEFS += -DFW_REQUIRE_SIGNATURE` in
   `keyboards/polykybd/rules.mk`. Enabled only after step 3's *negative* case, since a
   verifier that rubber-stamped would make enforcement theatre.

   The escape hatch for unsigned developer builds is an **on-keycap confirmation**, not a
   host dialog: at COMMIT the keyboard blanks every keycap except a big **A / ACCEPT** on
   the left half's home-row index key and **R / REJECT** on the right's, and waits 60 s for
   a press. COMMIT answers a new `?` status meanwhile and the host re-polls — it must not
   block, because COMMIT runs on the same main loop that scans the matrix, so a busy-wait
   would guarantee the keypress is never seen.

   ⚠️ **Accepting must stay physical.** FW-2's threat model is *any process that can talk
   the HID flash protocol*, so an acknowledgement carried over that channel is forgeable by
   exactly the attacker it is meant to stop. Cancelling the prompt (COMMIT with `'x'` in
   `data[2]`) *is* exposed over HID, because a cancel can only ever deny — the host's abort
   path and the HIL rig use it rather than leaving the board modal for the full window.
   Do not turn the accept side into a host-side checkbox.

Note that after step 1 a keyboard logs `UNSIGNED` for every flash until releases are
actually signed. That is expected, not a regression.

⚠️ **Step 4 only after 1–3** — otherwise the firmware refuses to flash anything, including
the image that would undo it (BOOTSEL/UF2 remains the unconditional recovery path, since it
bypasses `fw_staging` entirely). Full procedure:
`qmk_firmware/keyboards/polykybd/docs/fw-update/signing.md`.

Enforcement needs **no slave-side work**: verification is master-only by design, on the
argument that reaching the slave requires a cable to the UART bridge, and anyone with that
access can flash over BOOTSEL anyway — so slave verification would add
split-transaction-window risk for no real threat reduction.
