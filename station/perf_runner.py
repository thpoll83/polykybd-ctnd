# SPDX-License-Identifier: GPL-2.0-only
"""Flash a profiling firmware, run the performance workloads, report the numbers.

Flashes the ``POLYKYBD_LOOP_PROFILE`` HIL images, waits with the HIL suite's
readiness gates, runs each workload in a profiler window (:mod:`station.perf`)
and emits a JSON report (``--json``), a markdown summary (job summary and
``--markdown``) and a comparison against a stored baseline::

    python -m station.perf_runner --left  fw/…_hil_left.uf2 \\
                                  --right fw/…_hil_right.uf2 \\
                                  --json perf.json --markdown perf.md

``--no-flash`` measures what is on the rig; ``--update-baseline`` records the
run as the new reference.

**Reporting, not gating.** A regression never fails the process: wall-clock
numbers on a shared rig are noisy, and a flaky red check gets ignored. Only a
*measurement* failure (no profiler, device not responding) exits non-zero.
"""
import argparse
import json
import os
import sys
import time

from . import bulk_pipe
from .hid import HIDConsole
from .perf import (
    RESOURCE_TRANSFER_BYTES, Profiler, ProfilerUnavailable, load_app_switch_fixtures,
    measure_app_switch, measure_hid_latency, measure_idle_overhead, measure_overlay_burst,
    measure_resource_transfer,
)
from .test_runner import (
    POLY_CHANNEL, CMD_GET_ID, TestRunner, _derive_label,
)
from .hil_tests import parse_device_caps

# Report schema version — bumped if the JSON layout changes, so a baseline
# recorded by an older harness is refused rather than compared field-by-field
# against a report that means something different.
REPORT_SCHEMA = 1

# Metrics compared against the baseline:
# (dotted path into the report, human label, unit, higher_is_worse).
# Histograms and iteration counts move with workload size and stay out.
TRACKED_METRICS = [
    ("overlay_plain.worst_iter_ms",       "Overlay burst (plain) — worst iteration",   "ms",   True),
    ("overlay_plain.ovl_wall_ms",         "Overlay burst (plain) — total overlay time", "ms",  True),
    ("overlay_plain.ovl_bridge_ms",       "Overlay burst (plain) — bridge (to slave)", "ms",   True),
    ("overlay_plain.ovl_render_ms",       "Overlay burst (plain) — render (keycaps)",  "ms",   True),
    ("overlay_compressed.worst_iter_ms",  "Overlay burst (RLE/core1) — worst iteration", "ms", True),
    ("overlay_compressed.ovl_wall_ms",    "Overlay burst (RLE/core1) — total overlay time", "ms", True),
    ("app_switch.word.cold.host_wall_ms", "App switch Word (cold) — host wall",     "ms",   True),
    ("app_switch.word.cold.ovl_wall_ms",  "App switch Word (cold) — overlay time",  "ms",   True),
    ("app_switch.word.warm.host_wall_ms", "App switch Word (warm) — host wall",     "ms",   True),
    ("app_switch.word.warm.ovl_wall_ms",  "App switch Word (warm) — overlay time",  "ms",   True),
    ("app_switch.jetbrains.cold.host_wall_ms", "App switch JetBrains (cold) — host wall", "ms", True),
    ("resource_transfer.hid.worst_iter_ms",  "Resource transfer (HID) — worst loop pass", "ms", True),
    ("resource_transfer.hid.mean_iter_ms",   "Resource transfer (HID) — mean loop pass",  "ms", True),
    ("resource_transfer.hid.kb_per_s",       "Resource transfer (HID) — rate",            "KB/s", False),
    ("resource_transfer.pipe.worst_iter_ms", "Resource transfer (pipe) — worst loop pass", "ms", True),
    ("resource_transfer.pipe.mean_iter_ms",  "Resource transfer (pipe) — mean loop pass", "ms", True),
    ("resource_transfer.pipe.kb_per_s",      "Resource transfer (pipe) — rate",           "KB/s", False),
    ("resource_transfer.hid.erase.worst_iter_ms", "Slot erase (BEGIN) — worst loop pass",  "ms", True),
    ("hid_latency.p50",                   "HID round-trip p50",                        "ms",   True),
    ("hid_latency.p95",                   "HID round-trip p95",                        "ms",   True),
    ("hid_latency.max",                   "HID round-trip max",                        "ms",   True),
    ("idle.worst_iter_ms",                "Idle — worst iteration",                    "ms",   True),
    ("idle.iters_per_s",                  "Idle — main-loop rate",                     "/s",   False),
    ("timing.boot_to_ready_s",            "Boot to first stable HID",                  "s",    True),
]

# A metric must move by more than this to be called a regression/improvement.
# Rig measurements are noisy (USB scheduling, the rig's own load, thermal drift),
# and a 5% band flagged essentially every run in practice.
DEFAULT_TOLERANCE_PCT = 15.0

# Console lines worth keeping in the report for a human reading it later: the
# profiler's own summary block and the split-link health counter.
CONSOLE_KEEP_PREFIXES = ("LoopProf:", "  norm", "  ovl", "  ovltot", "Split link:",
                         # The slot erase's own account: how many units the BEGIN
                         # erased, which the erase window's pass count is read against.
                         "FONTPACK_BEGIN:", "FONTPACK_COMMIT:", "fw_staging_process_deferred:")
CONSOLE_TAIL_MAX = 40


def dig(data: dict, path: str):
    """Fetch a dotted path out of a nested dict, or None if any hop is missing.

    >>> dig({"a": {"b": 2}}, "a.b")
    2
    >>> dig({"a": {}}, "a.b") is None
    True
    >>> dig({}, "a.b.c") is None
    True
    """
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def metric_is_usable(data: dict, path: str) -> bool:
    """False when any section on the way to ``path`` marks itself invalid.

    A section with ``"valid": False`` (replay stopped, master never answered)
    describes a clipped window: never compared nor stored. Every ancestor is
    checked.

    >>> metric_is_usable({"a": {"b": {"valid": False, "x": 1}}}, "a.b.x")
    False
    >>> metric_is_usable({"a": {"b": {"x": 1}}}, "a.b.x")
    True
    >>> metric_is_usable({"a": {"valid": False, "b": {"x": 1}}}, "a.b.x")
    False
    """
    parts = path.split(".")
    for depth in range(len(parts) - 1):
        section = dig(data, ".".join(parts[:depth + 1]))
        if isinstance(section, dict) and section.get("valid") is False:
            return False
    return True


def baseline_safe(report: dict) -> dict:
    """A copy of ``report`` without the sections and app-switch phases marked invalid.

    A stored invalid section would hide that metric from every later comparison.

    >>> r = {"app_switch": {"w": {"cold": {"valid": False}, "warm": {"valid": True}}}}
    >>> baseline_safe(r)["app_switch"]
    {'w': {'warm': {'valid': True}}}
    >>> r["app_switch"]["w"]["cold"]   # the report itself is untouched
    {'valid': False}
    >>> "idle" in baseline_safe({"idle": {"valid": False, "iters_per_s": 3013.0}})
    False
    >>> r = {"resource_transfer": {"hid": {"valid": True}, "pipe": {"valid": False}}}
    >>> baseline_safe(r)["resource_transfer"]
    {'hid': {'valid': True}}
    """
    out = {k: v for k, v in report.items()
           if not (isinstance(v, dict) and v.get("valid") is False)}
    apps = report.get("app_switch")
    if apps:
        out["app_switch"] = {
            name: {ph: r for ph, r in phases.items() if r.get("valid") is not False}
            for name, phases in apps.items()
        }
    transfers = report.get("resource_transfer")
    if transfers:
        out["resource_transfer"] = {
            t: r for t, r in transfers.items() if r.get("valid") is not False
        }
    return out


def same_workload(report: dict, baseline: dict, path: str) -> bool:
    """False when the two reports measured ``path`` on different workloads.

    The resource transfer size is ``--resource-kb``; a different size changes
    the result. The other workloads are fixed.

    >>> same_workload({"resource_transfer": {"hid": {"bytes": 1}}},
    ...               {"resource_transfer": {"hid": {"bytes": 2}}},
    ...               "resource_transfer.hid.kb_per_s")
    False
    >>> same_workload({"resource_transfer": {"hid": {"bytes": 1}}},
    ...               {"resource_transfer": {"hid": {"bytes": 1}}},
    ...               "resource_transfer.hid.kb_per_s")
    True
    >>> same_workload({"idle": {"iters_per_s": 1.0}}, {}, "idle.iters_per_s")
    True
    """
    if not path.startswith("resource_transfer."):
        return True
    section = ".".join(path.split(".")[:2])     # resource_transfer.<transport>
    return dig(report, section + ".bytes") == dig(baseline, section + ".bytes")


def resource_size_notes(report: dict, baseline: dict) -> list:
    """One line per resource-transfer row whose size differs from the baseline's,
    so the report says why those rows have no comparison."""
    notes = []
    for t, r in (report.get("resource_transfer") or {}).items():
        base = dig(baseline, f"resource_transfer.{t}")
        if not isinstance(r, dict) or not isinstance(base, dict):
            continue
        if r.get("bytes") is not None and base.get("bytes") is not None \
                and r["bytes"] != base["bytes"]:
            notes.append(f"Resource transfer ({t}) was not compared: this run moved "
                         f"{r['bytes']} bytes, the baseline {base['bytes']}.")
    return notes


def compare_to_baseline(report: dict, baseline: dict,
                        tolerance_pct: float = DEFAULT_TOLERANCE_PCT) -> list:
    """Diff the tracked metrics against a baseline report.

    One record per comparable metric, ``verdict`` ``regression`` / ``improvement``
    / ``same``. A metric missing on either side is skipped (a new metric is not
    an infinite regression).

    >>> rep  = {"hid_latency": {"p50": 11.0}}
    >>> base = {"hid_latency": {"p50": 10.0}}
    >>> [r["verdict"] for r in compare_to_baseline(rep, base, tolerance_pct=15)]
    ['same']
    >>> [r["verdict"] for r in compare_to_baseline(rep, base, tolerance_pct=5)]
    ['regression']
    >>> compare_to_baseline({"hid_latency": {"p50": 11.0}}, {}) # metric absent -> skipped
    []
    >>> c = compare_to_baseline({"idle": {"iters_per_s": 500.0}},
    ...                         {"idle": {"iters_per_s": 1000.0}}, tolerance_pct=5)
    >>> c[0]["verdict"], c[0]["delta_pct"]        # lower rate is worse
    ('regression', -50.0)
    >>> rep  = {"resource_transfer": {"hid": {"bytes": 65536, "kb_per_s": 11.0}}}
    >>> base = {"resource_transfer": {"hid": {"bytes": 32768, "kb_per_s": 11.0}}}
    >>> compare_to_baseline(rep, base)            # a different size: not comparable
    []
    """
    out = []
    for path, label, unit, higher_is_worse in TRACKED_METRICS:
        if not (metric_is_usable(report, path) and metric_is_usable(baseline, path)):
            continue
        if not same_workload(report, baseline, path):
            continue
        cur, base = dig(report, path), dig(baseline, path)
        if cur is None or base is None:
            continue
        try:
            cur, base = float(cur), float(base)
        except (TypeError, ValueError):
            continue
        if base == 0:
            # No meaningful percentage against a zero baseline; report the raw
            # move so it is still visible, but never call it a regression.
            delta_pct = None
            verdict = "same"
        else:
            delta_pct = round((cur - base) / abs(base) * 100.0, 1)
            worse = delta_pct > 0 if higher_is_worse else delta_pct < 0
            if abs(delta_pct) <= tolerance_pct:
                verdict = "same"
            else:
                verdict = "regression" if worse else "improvement"
        out.append({
            "metric": path, "label": label, "unit": unit,
            "current": round(cur, 2), "baseline": round(base, 2),
            "delta_pct": delta_pct, "verdict": verdict,
        })
    return out


def three_way_table(release: list, before: list, release_name: str, before_name: str) -> list:
    """The last release, the measurement before the change and this run, one row per
    metric. ``release`` and ``before`` are compare_to_baseline() results; a metric
    that only one of them has shows a dash for the other.

    >>> rep = {"hid_latency": {"p50": 12.0}}
    >>> rel = compare_to_baseline(rep, {"hid_latency": {"p50": 10.0}})
    >>> bef = compare_to_baseline(rep, {"hid_latency": {"p50": 12.0}})
    >>> print(three_way_table(rel, bef, "1.0", "abc")[-1])
    | ▪️ HID round-trip p50 | 10.0 ms | 12.0 ms | 12.0 ms | +20.0% | +0.0% |
    """
    mark = {"regression": "🔺", "improvement": "🟢", "same": "▪️"}
    rel = {c["metric"]: c for c in release}
    bef = {c["metric"]: c for c in before}

    def change(c):
        return "–" if c is None or c["delta_pct"] is None else f"{c['delta_pct']:+.1f}%"

    lines = [f"| metric | release {release_name} | before ({before_name}) | this run "
             "| vs release | vs before |", "|---|---:|---:|---:|---:|---:|"]
    for path, label, unit, _ in TRACKED_METRICS:
        a, b = rel.get(path), bef.get(path)
        if a is None and b is None:
            continue
        old = ["–" if c is None else f"{c['baseline']} {unit}" for c in (a, b)]
        lines.append(f"| {mark[b['verdict']] if b else '▪️'} {label} | {old[0]} | {old[1]} "
                     f"| {(b or a)['current']} {unit} | {change(a)} | {change(b)} |")
    return lines


def format_markdown(report: dict, comparison: list = None,
                    tolerance_pct: float = DEFAULT_TOLERANCE_PCT,
                    notes: list = None, before: list = None,
                    baseline_name: str = "", before_name: str = "") -> str:
    """Render the report as the markdown posted to the CI job summary.
    ``comparison`` is against the last release. ``before`` is against a measurement
    taken just before the change; with it, the verdict is about the change.
    ``notes`` are lines shown as information under the comparison, such as a
    row that was not compared and why."""
    label = report.get("label") or "PolyKybd"
    dev = report.get("device", {})
    lines = [f"## ⏱️ Firmware performance — {label}", ""]
    if dev:
        lines.append(f"Firmware `{dev.get('fw', '?')}`, protocol "
                     f"`P{dev.get('protocol', '?')}`")
        lines.append("")

    # The readiness gates log and proceed on timeout, so a run *can* be taken
    # inside the master's boot-time busy window. Say so loudly — otherwise those
    # numbers read as clean and could be committed as a baseline.
    timing = report.get("timing", {})
    if timing.get("ready_gate_ok") is False or timing.get("settled") is False:
        lines += ["> ⚠️ **A readiness gate timed out during this run.** The master may "
                  "still have been in its boot-time busy window, so these numbers can "
                  "reflect the boot rather than the workload. Re-run before drawing a "
                  "conclusion, and do not record this run as a baseline.", ""]

    # A profiler reply that was lost and re-sent stretches its window by 3 s per
    # retry. Snapshot v2 measures the window on the keyboard, so the rates stay
    # right, but the run still lost HID replies and a human should know.
    lossy = [(k, report[k].get("hid_retries", 0)) for k in ("idle", "overlay_plain",
             "overlay_compressed") if isinstance(report.get(k), dict)]
    for name, phases in (report.get("app_switch") or {}).items():
        lossy += [(f"{name} {ph}", r.get("hid_retries", 0)) for ph, r in phases.items()]
    for t, r in (report.get("resource_transfer") or {}).items():
        lossy.append((f"resource transfer {t}", r.get("hid_retries", 0)))
    lossy = [(k, n) for k, n in lossy if n]
    if lossy:
        where = ", ".join(f"{k} ({n})" for k, n in lossy)
        lines += [f"> ⚠️ **Profiler replies were lost and re-sent:** {where}. "
                  "Each retry waited 3 s.", ""]
    idle = report.get("idle") or {}
    if idle.get("window_source") and idle["window_source"] != "device":
        lines += [f"> ⚠️ The idle rate was timed on the **{idle['window_source']}** clock: "
                  "the firmware predates snapshot v2, which reports the window itself.", ""]

    regressions = [c for c in (before or comparison or []) if c["verdict"] == "regression"]
    if before:
        if regressions:
            lines.append(f"> ⚠️ **{len(regressions)} metric(s) regressed** against the "
                         f"measurement before this change, beyond the ±{tolerance_pct:g}% "
                         "tolerance. Confirm with a re-run before treating one as real.")
        else:
            lines.append(f"> ✅ No metric moved beyond the ±{tolerance_pct:g}% tolerance "
                         "against the measurement before this change.")
        lines += ["", *three_way_table(comparison or [], before, baseline_name or "?",
                                       before_name or "?"), ""]
    elif comparison:
        if regressions:
            lines.append(f"> ⚠️ **{len(regressions)} metric(s) regressed** beyond the "
                         f"±{tolerance_pct:g}% tolerance. Perf numbers are measured on "
                         "shared hardware — confirm with a re-run before treating one as real.")
        else:
            lines.append(f"> ✅ No metric moved beyond the ±{tolerance_pct:g}% tolerance.")
        against = f"release {baseline_name}" if baseline_name else "baseline"
        lines += ["", f"| metric | current | {against} | change |", "|---|---:|---:|---:|"]
        mark = {"regression": "🔺", "improvement": "🟢", "same": "▪️"}
        for c in comparison:
            delta = "n/a" if c["delta_pct"] is None else f"{c['delta_pct']:+.1f}%"
            lines.append(
                f"| {mark[c['verdict']]} {c['label']} | {c['current']} {c['unit']} "
                f"| {c['baseline']} {c['unit']} | {delta} |"
            )
        lines.append("")
    else:
        lines += ["_No baseline recorded yet — this run establishes the reference._", ""]
    for note in notes or ():
        lines += [f"> ℹ️ {note}", ""]

    lines += ["| measurement | value |", "|---|---:|"]
    excluded = []
    for path, mlabel, unit, _ in TRACKED_METRICS:
        val = dig(report, path)
        if val is None:
            continue
        if not metric_is_usable(report, path):
            excluded.append(mlabel)
            continue
        lines.append(f"| {mlabel} | {val} {unit} |")
    lines.append("")
    if excluded:
        lines += [f"> ⚠️ Not a valid measurement, left out of the table, the baseline "
                  f"comparison and `--update-baseline`: {', '.join(excluded)}.", ""]

    # The bucket histograms answer "how many iterations were long enough to eat a
    # keystroke", which the scalar table cannot show.
    histograms = [("overlay_plain", "Overlay burst (plain)"),
                  ("overlay_compressed", "Overlay burst (RLE/core1)"),
                  ("idle", "Idle")]
    histograms += [(("resource_transfer", t), f"Resource transfer ({t})")
                   for t in (report.get("resource_transfer") or {})]
    for key, title in histograms:
        section = dig(report, ".".join(key)) if isinstance(key, tuple) else report.get(key)
        if not section:
            continue
        norm, ovl = section.get("hist_norm", {}), section.get("hist_ovl", {})
        if not norm and not ovl:
            continue
        lines += [f"<details><summary>{title} — main-loop iteration histogram</summary>", ""]
        buckets = list(norm or ovl)
        lines.append("| iterations | " + " | ".join(buckets) + " |")
        lines.append("|---" * (len(buckets) + 1) + "|")
        lines.append("| normal | " + " | ".join(str(norm.get(b, 0)) for b in buckets) + " |")
        lines.append("| overlay | " + " | ".join(str(ovl.get(b, 0)) for b in buckets) + " |")
        lines += ["",
                  f"Iterations ≥ 10 ms (a fast tap can be missed inside one): "
                  f"**{section.get('long_iters_ge_10ms', 0)}**", "", "</details>", ""]

    apps = report.get("app_switch") or {}
    if apps:
        lines += ["### Recorded app switches", "",
                  "Replayed from `perf/fixtures/app_switch_*.json` (PolyKybdHost's own "
                  "report stream). **cold** uploads every image; **warm** finds every image "
                  "in the pool and sends only prepare + mapping + enable.", "",
                  "| app | phase | reports | host wall | of which paused | overlay | "
                  "bridge | render | rest | worst iter | iters ≥ 10 ms |",
                  "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        invalid = []
        for name, phases in apps.items():
            for phase, r in phases.items():
                mark = ""
                if r.get("valid") is False:
                    mark = " ⚠️"
                    invalid.append(f"{name} {phase}")
                lines.append(
                    f"| {name} | {phase}{mark} | {r['reports']} | {r['host_wall_ms']} ms "
                    f"| {r['pause_s'] * 1000:.0f} ms | {r['ovl_wall_ms']} ms "
                    f"| {r['ovl_bridge_ms']} ms | {r['ovl_render_ms']} ms "
                    f"| {r['ovl_rest_ms']} ms | {r['worst_iter_ms']} ms "
                    f"| {r['long_iters_ge_10ms']} |")
        lines.append("")
        if invalid:
            lines += [f"> ⚠️ Not a valid measurement: {', '.join(invalid)}. The replay "
                      "stopped on an unacknowledged request, or the master did not answer "
                      "again afterwards. These rows are excluded from the baseline "
                      "comparison and from `--update-baseline`.", ""]

    transfers = report.get("resource_transfer") or {}
    if transfers:
        lines += ["### Resource transfer (one font-pack slot)", "",
                  "The chunks the host sends when it flashes a bundle at connect, over raw HID "
                  "(one 56-byte report per main-loop pass) and over the bulk pipe "
                  f"({bulk_pipe.FW_CHUNK_MAX}-byte frames, {bulk_pipe.FW_CHUNK_WINDOW} in "
                  "flight). The main loop scans the key matrix once per pass, so **mean pass** "
                  "is the scan interval a user types against during the transfer.", "",
                  "| transport | bytes | host wall | rate | loop passes | mean pass | "
                  "worst pass | passes ≥ 10 ms |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        invalid = []
        for t, r in transfers.items():
            if r.get("skipped"):
                lines.append(f"| {t} | skipped: {r['skipped']} | | | | | | |")
                continue
            mark = ""
            if r.get("valid") is False:
                mark = " ⚠️"
                invalid.append(f"{t} ({r.get('error', 'clipped window')})")
            rate = f"{r['kb_per_s']} KB/s" if r.get("kb_per_s") is not None else "n/a"
            mean = f"{r['mean_iter_ms']} ms" if r.get("mean_iter_ms") is not None else "n/a"
            lines.append(
                f"| {t}{mark} | {r.get('bytes', '?')} | {r.get('host_wall_ms', '?')} ms | {rate} "
                f"| {r.get('iters', '?')} | {mean} | {r.get('worst_iter_ms', '?')} ms "
                f"| {r.get('long_iters_ge_10ms', '?')} |")
        lines.append("")
        if invalid:
            lines += [f"> ⚠️ Not a valid measurement: {'; '.join(invalid)}. These rows are "
                      "excluded from the baseline comparison and from `--update-baseline`.", ""]
        erases = [(t, r["erase"]) for t, r in transfers.items()
                  if isinstance(r, dict) and isinstance(r.get("erase"), dict)]
        if erases:
            lines += ["The slot erase before each transfer (FONTPACK_BEGIN, polled until both "
                      "halves are done). The firmware erases one unit per main-loop pass with "
                      "interrupts off, so **worst pass** is the longest hole in the matrix scan, "
                      "and **passes ≥ 50 ms** counts the erase steps.", "",
                      "| before | wall | loop passes | worst pass | passes ≥ 10 ms | passes ≥ 50 ms |",
                      "|---|---:|---:|---:|---:|---:|"]
            for t, e in erases:
                lines.append(f"| {t} transfer | {e.get('host_wall_ms', '?')} ms | {e.get('iters', '?')} "
                             f"| {e.get('worst_iter_ms', '?')} ms | {e.get('long_iters_ge_10ms', '?')} "
                             f"| {e.get('passes_ge_50ms', '?')} |")
            lines.append("")

    tail = report.get("console_tail") or []
    if tail:
        lines += ["<details><summary>Firmware console (profiler + split link)</summary>",
                  "", "```"] + tail + ["```", "</details>", ""]
    return "\n".join(lines)


class PerfRunner:
    """Owns one end-to-end performance run."""

    def __init__(self, log=print):
        self.log = log
        self._runner = TestRunner(log=log)
        self._console = HIDConsole()
        self._console_lines = []
        self._console_pending = ""   # partial line carried between HID reads

    def _device_info(self) -> dict:
        try:
            resp = self._runner.raw.send(bytes([POLY_CHANNEL, CMD_GET_ID]))
        except Exception as exc:
            self.log(f"[perf] could not read device identity: {exc}")
            return {}
        if not resp or len(resp) < 3:
            return {}
        identity = bytes(resp[3:]).split(b"\x00", 1)[0].decode("ascii", "replace")
        return parse_device_caps(identity) or {}

    def _keep_console_line(self, line: str) -> None:
        """Retain one *complete* console line if it is one we report."""
        line = line.rstrip()
        if line.startswith(CONSOLE_KEEP_PREFIXES):
            self._console_lines.append(line)
            del self._console_lines[:-CONSOLE_TAIL_MAX]

    def _start_console(self) -> bool:
        """Best-effort HID console capture (needs CONSOLE_ENABLE in the firmware).

        Keeps only the profiler/split-link lines.

        ⚠️ A HID console read is a report-sized fragment, **not a line**. Reassemble
        and classify only completed lines; matching raw chunks truncated the first
        rig run's lines (`ovltot wall=0ms b`)."""
        def sink(msg: str) -> None:
            buf = self._console_pending + msg
            parts = buf.split("\n")
            # The trailing element is an unterminated fragment; hold it for the
            # next read rather than treating it as a line.
            self._console_pending = parts.pop()
            for line in parts:
                self._keep_console_line(line)
            self.log(f"[qmk] {msg}")

        try:
            self._console.start(sink)
            return True
        except Exception as exc:
            self.log(f"[perf] HID console unavailable (continuing without it): {exc}")
            return False

    def _flush_console(self) -> None:
        """Classify any trailing fragment the firmware never newline-terminated.

        The final summary line can still be in the buffer when the reader stops."""
        pending, self._console_pending = self._console_pending, ""
        if pending:
            self._keep_console_line(pending)

    def run(self, left_uf2: str = None, right_uf2: str = None, *,
            label: str = "", keys: int = 8, latency_n: int = 100,
            idle_s: float = 3.0, app_switch: bool = True,
            resource_bytes: int = RESOURCE_TRANSFER_BYTES) -> dict:
        timing = {}
        console_started = False
        try:
            if left_uf2 and right_uf2:
                t_flash = time.perf_counter()
                self._runner.flash_halves(left_uf2, right_uf2)
                timing["flash_s"] = round(time.perf_counter() - t_flash, 1)

                self.log("[perf] waiting for keyboard to enumerate...")
                t_boot = time.perf_counter()
                time.sleep(3)
                console_started = self._start_console()
                timing["ready_gate_ok"] = self._runner.wait_for_master_ready()
                timing["boot_to_ready_s"] = round(time.perf_counter() - t_boot, 1)
            else:
                self.log("[perf] --no-flash: measuring the firmware already on the rig")
                console_started = self._start_console()
                timing["ready_gate_ok"] = self._runner.wait_for_master_ready()

            # The HIL suite's sustained-responsiveness gate, so the first workload
            # does not measure the boot busy window. Both gates proceed on timeout,
            # so their verdicts are recorded: a polluted run must not become a
            # baseline.
            t_settle = time.perf_counter()
            timing["settled"] = self._runner.settle_master()
            timing["settle_s"] = round(time.perf_counter() - t_settle, 1)

            self._runner.status = "testing"
            raw = self._runner.raw
            profiler = Profiler(raw, self.log)
            # Fail fast, and precisely. A NACK means the firmware has no profiler;
            # a missing reply means the device is not answering at all. Collapsing
            # the second into the first would send someone off rebuilding firmware
            # that was fine, so let each surface its own message.
            try:
                profiler.reset()
            except ProfilerUnavailable as exc:
                raise ProfilerUnavailable(
                    f"{exc}. Build the HIL images with `-e POLYKYBD_LOOP_PROFILE=yes` "
                    "— a normal build compiles the profiler out entirely."
                ) from exc

            device = self._device_info()
            if device:
                self.log(f"[perf] device: fw {device.get('fw')}, "
                         f"protocol P{device.get('protocol')}")

            report = {
                "schema": REPORT_SCHEMA,
                "label": label,
                "device": device,
                "timing": timing,
                "idle": measure_idle_overhead(raw, profiler, self.log, seconds=idle_s),
                "overlay_plain": measure_overlay_burst(raw, profiler, self.log,
                                                       kind="plain", keys=keys),
                "overlay_compressed": measure_overlay_burst(raw, profiler, self.log,
                                                            kind="compressed", keys=keys),
            }
            # Real app switches after the synthetic bursts, cold before warm: the warm
            # replay is only "warm" in what the host sends, since the pool the cold
            # phase filled is exactly what the warm mapping points at.
            fixtures = load_app_switch_fixtures() if app_switch else {}
            if fixtures:
                report["app_switch"] = {
                    name: {phase: measure_app_switch(raw, profiler, self.log, fx, phase)
                           for phase in ("cold", "warm")}
                    for name, fx in fixtures.items()
                }
            # One font-pack slot over each transport, HID first. A skipped pipe
            # (no CDC port, a firmware without FW_CHUNK) is recorded as such, so the
            # report says why one row is missing. ``resource_bytes`` 0 turns the
            # workload off.
            if resource_bytes > 0:
                transfers = {"hid": measure_resource_transfer(
                    raw, profiler, self.log, "hid", size=resource_bytes)}
                reason = bulk_pipe.fw_chunk_skip_reason()
                if reason:
                    self.log(f"[perf] resource transfer (pipe): skipped: {reason}")
                    transfers["pipe"] = {"skipped": reason}
                else:
                    transfers["pipe"] = measure_resource_transfer(
                        raw, profiler, self.log, "pipe", size=resource_bytes)
                report["resource_transfer"] = transfers
            # Latency last: it is the only workload with no profiler window, and
            # running it after the bursts also samples the post-overlay recovery
            # the host actually experiences on a program switch.
            report["hid_latency"] = measure_hid_latency(raw, self.log, n=latency_n)

            # Leave a human-readable block in the captured console log too, so the
            # raw CI log tells the same story as the JSON.
            profiler.log_to_console()
            time.sleep(1.0)  # let the console reader drain the whole 4-line block
            self._flush_console()

            report["console_tail"] = list(self._console_lines)
            self._runner.status = "idle"
            return report
        finally:
            if console_started:
                self._console.stop()
            self._runner.cleanup()

    def cleanup(self) -> None:
        self._console.stop()
        self._runner.cleanup()


def write_github_summary(markdown: str) -> None:
    """Append the report to the GitHub Actions job summary (no-op locally)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")
    except OSError as exc:
        print(f"[perf] could not write GITHUB_STEP_SUMMARY: {exc}")


def load_baseline(path: str, log=print) -> dict:
    """Load a baseline report, or return {} when there isn't a usable one.

    A missing file is the first-run case. A schema mismatch is refused: same-named
    fields can mean different things across versions."""
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        log(f"[perf] could not read baseline {path}: {exc}")
        return {}
    if data.get("schema") != REPORT_SCHEMA:
        log(f"[perf] baseline {path} has schema {data.get('schema')} != {REPORT_SCHEMA} "
            "— ignoring it; re-record with --update-baseline")
        return {}
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure PolyKybd firmware performance on the HIL rig")
    parser.add_argument("--left",  help="Path to the left-half (master) profiling UF2")
    parser.add_argument("--right", help="Path to the right-half (slave) profiling UF2")
    parser.add_argument("--no-flash", action="store_true",
                        help="Measure the firmware already on the rig (skip flashing)")
    parser.add_argument("--label", default=None,
                        help="Board name for the report title (default: inferred from --left)")
    parser.add_argument("--keys", type=int, default=8,
                        help="Keycodes per overlay burst (default: 8)")
    parser.add_argument("--latency-n", type=int, default=100,
                        help="GET_ID sends in the latency burst (default: 100)")
    parser.add_argument("--idle-seconds", type=float, default=3.0,
                        help="Idle baseline window in seconds (default: 3)")
    parser.add_argument("--resource-kb", type=int, default=RESOURCE_TRANSFER_BYTES // 1024,
                        help="Bytes (in KB) flashed into a font-pack slot over HID and over "
                             f"the bulk pipe (default: {RESOURCE_TRANSFER_BYTES // 1024}; "
                             "0 skips the workload)")
    parser.add_argument("--json", dest="json_path", default=None,
                        help="Write the full report as JSON here")
    parser.add_argument("--markdown", dest="md_path", default=None,
                        help="Write the markdown summary here (also posted to the CI summary)")
    parser.add_argument("--baseline", default=None,
                        help="Report of the last release to compare against "
                             "(default: perf/baselines/<label>.json)")
    parser.add_argument("--baseline-name", default=None,
                        help="Its name in the report (default: the firmware version in it)")
    parser.add_argument("--before", default=None,
                        help="Report measured just before the change, shown next to the release")
    parser.add_argument("--before-name", default="",
                        help="Its name in the report, such as the commit")
    parser.add_argument("--update-baseline", action="store_true",
                        help="Record this run as the new baseline")
    parser.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE_PCT,
                        help=f"Regression tolerance in percent (default: {DEFAULT_TOLERANCE_PCT:g})")
    args = parser.parse_args(argv)
    # Wait for a UI action on the rig to finish, and keep the UI out until
    # this process exits (station/rig_lock.py).
    from . import rig_lock
    rig_lock.acquire_waiting(log=print)

    if not args.no_flash and not (args.left and args.right):
        parser.error("--left and --right are required unless --no-flash is given")

    label = args.label or _derive_label(args.left or "") or "split72"
    baseline_path = args.baseline or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "perf", "baselines", f"{label}.json")

    runner = PerfRunner()
    try:
        report = runner.run(
            None if args.no_flash else args.left,
            None if args.no_flash else args.right,
            label=label, keys=args.keys, latency_n=args.latency_n,
            idle_s=args.idle_seconds, resource_bytes=args.resource_kb * 1024)
    except Exception as exc:
        # A measurement failure is a real failure (wrong build flashed, device
        # dead) — unlike a regression, which is only reported.
        print(f"[perf] FATAL: {exc}")
        markdown = (f"## ⏱️ Firmware performance — {label}\n\n"
                    f"> ❌ **Measurement failed:** `{exc}`\n")
        write_github_summary(markdown)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error title=Perf measurement failed::{exc}")
        return 2
    finally:
        runner.cleanup()

    baseline = load_baseline(baseline_path)
    comparison = compare_to_baseline(report, baseline, args.tolerance) if baseline else []
    notes = resource_size_notes(report, baseline) if baseline else []
    baseline_name = args.baseline_name or dig(baseline, "device.fw") or ""
    before_report = load_baseline(args.before) if args.before else {}
    before = compare_to_baseline(report, before_report, args.tolerance) if before_report else []
    if args.before and not before:
        notes.append("The measurement before this change could not be read, so the "
                     "comparison is against the release only.")
    for note in notes:
        print(f"[perf] {note}")
    markdown = format_markdown(report, comparison, args.tolerance, notes, before,
                               baseline_name, args.before_name)

    print(markdown)
    write_github_summary(markdown)
    if args.md_path:
        with open(args.md_path, "w", encoding="utf-8") as fh:
            fh.write(markdown)
    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
        print(f"[perf] wrote {args.json_path}")

    against = "before" if before else f"release {baseline_name}".rstrip()
    for c in before or comparison:
        if c["verdict"] == "regression" and os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::warning title=Perf regression::{c['label']}: "
                  f"{c['current']}{c['unit']} vs {against} {c['baseline']}{c['unit']} "
                  f"({c['delta_pct']:+.1f}%)")

    if args.update_baseline:
        # `--baseline report.json` has no directory component, and makedirs("")
        # raises — which would throw away a completed measurement at the last step.
        parent = os.path.dirname(baseline_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(baseline_path, "w", encoding="utf-8") as fh:
            json.dump(baseline_safe(report), fh, indent=2, sort_keys=True)
        print(f"[perf] baseline updated: {baseline_path}")

    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # Same reason as test_runner: the native hid / RPi.GPIO libraries can abort
    # the process during interpreter shutdown, which would turn a completed run
    # into an exit-134 CI failure.
    os._exit(code)
