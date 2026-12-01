#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Generate rig_hat.kicad_sch (KiCad 8 file format, read by KiCad 9) for the HIL rig's Raspberry Pi 4 HAT.

Each functional block is a group with a frame. Inside a group, the pins of a
net are joined by wires; every named net has one label per group, so a net
that leaves its group continues under the same label elsewhere. After writing,
the script exports the netlist and stops if any pin is not on the net main()
gave it. Run it from anywhere:

    python3 hardware/rig-hat/tools/gen_schematic.py

It reads the symbols from the installed KiCad libraries (/usr/share/kicad/symbols)
and embeds them, as KiCad does when it saves a schematic.

Circuits:
  * RUN and BOOTSEL of each keyboard half: an NPN low-side switch per pin
    (docs/RIG_HARDWARE.md), driven by BCM 17/18 (left) and 22/23 (right).
  * Key presses: per half, 40 optocoupler channels (LTV-247), one per matrix position.
    A channel's phototransistor sits between the row line (collector) and the
    column line (emitter); the matrix is ROW2COL, so it conducts the same way as
    the key's diode and blocks the other way. Ten 74HC595 in one chain on SPI0
    drive the LEDs: chip 0..4 = left rows 1..5, chip 5..9 = right rows 1..5,
    output QA..QH = columns 1..8.
  * A low-side MOSFET switch for an external 5 V light on PWM0 (BCM 12).
"""
import os
import re
import shutil
import tempfile
import uuid

LIB = "/usr/share/kicad/symbols"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rig_hat.kicad_sch")
PROJECT = "rig_hat"


ROOT_UUID = "6f3c2a1e-6c1b-4d55-9a0e-3b2f6d1c0a01"


def snap(v):
    return round(round(v / 1.27) * 1.27, 4)


_NS = uuid.UUID(ROOT_UUID)
_count = [0]


def uid():
    """Deterministic: the same script gives the same file, so a regeneration
    shows only the real changes in a diff."""
    _count[0] += 1
    return str(uuid.uuid5(_NS, str(_count[0])))


# ── library access ──────────────────────────────────────────────────────────

_lib_cache = {}


def _block(text, start):
    depth = 0
    for j in range(start, len(text)):
        if text[j] == "(":
            depth += 1
        elif text[j] == ")":
            depth -= 1
            if depth == 0:
                return text[start:j + 1]
    raise ValueError("unbalanced")


def lib_symbol(lib, name):
    """The symbol's block from the library, with 'extends' flattened."""
    path = os.path.join(LIB, lib + ".kicad_sym")
    if path not in _lib_cache:         # read each library once
        _lib_cache[path] = open(path).read()
    text = _lib_cache[path]
    i = text.find(f'(symbol "{name}"')
    if i < 0:
        raise KeyError(f"{lib}:{name}")
    blk = _block(text, i)
    m = re.search(r'\(extends\s+"([^"]+)"\)', blk)
    if not m:
        return blk
    parent = lib_symbol(lib, m.group(1))
    pname = m.group(1)
    # the parent's body, renamed; the child's properties replace the parent's
    body = parent.replace(f'(symbol "{pname}_', f'(symbol "{name}_')
    body = body.replace(f'(symbol "{pname}"', f'(symbol "{name}"', 1)
    for prop in re.findall(r'\(property "([^"]+)"', blk):
        pi = blk.find(f'(property "{prop}"')
        child_p = _block(blk, pi)
        bi = body.find(f'(property "{prop}"')
        if bi >= 0:
            body = body[:bi] + child_p + body[bi + len(_block(body, bi)):]
        else:
            k = body.find("(property ")
            body = body[:k] + child_p + "\n    " + body[k:]
    return body


def pins_of(blk, name):
    """{unit: [(number, name, x, y, angle)]}; unit 0 pins belong to every unit."""
    out = {}
    for sm in re.finditer(r'\(symbol "' + re.escape(name) + r'_(\d+)_(\d+)"', blk):
        sub = _block(blk, sm.start())
        unit = int(sm.group(1))
        for p in re.finditer(r'\(pin\s+\w+\s+\w+\s+\(at\s+([\d.\-]+)\s+([\d.\-]+)\s+(\d+)\).*?\(name\s+"([^"]*)".*?\(number\s+"([^"]*)"', sub, re.S):
            out.setdefault(unit, []).append((p.group(5), p.group(4), float(p.group(1)),
                                             float(p.group(2)), int(p.group(3))))
    return out


# ── schematic model ─────────────────────────────────────────────────────────
#
# Symbols are placed with a rotation (0/90/180/270) and an optional mirror. A
# connection is recorded per group; write() then joins the pins of each net
# inside a group with wires (explicit paths first, then a small router for the
# rest), gives every named net one label, and frames each group.

GRID = 1.27


def _xf(x, y, rot, mirror, px, py):
    """Library point (y up) -> sheet point (y down) for a symbol at (x, y)."""
    c, s_ = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}[rot]
    rx, ry = px * c - py * s_, px * s_ + py * c
    if mirror == "y":
        rx = -rx
    elif mirror == "x":
        ry = -ry
    return (round(x + rx, 4), round(y - ry, 4))


def _dir(ang, rot, mirror):
    """Unit vector (sheet coordinates) pointing from a pin's end away from the body."""
    a = (ang + 180 + rot) % 360
    c, s_ = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}[a]
    dx, dy = c, -s_
    if mirror == "y":
        dx = -dx
    elif mirror == "x":
        dy = -dy
    return (dx, dy)


def _graphics(blk, name, unit):
    """Body points of a symbol unit (rectangles, polylines, circles, arcs), library coordinates."""
    pts = []
    for sm in re.finditer(r'\(symbol "' + re.escape(name) + r'_(\d+)_(\d+)"', blk):
        if int(sm.group(1)) not in (0, unit):
            continue
        sub = _block(blk, sm.start())
        sub = re.sub(r'\(pin\s.*?\(number\s+"[^"]*".*?\)\s*\)', "", sub, flags=re.S)
        for m in re.finditer(r'\((?:xy|start|end|center|mid)\s+([\d.\-]+)\s+([\d.\-]+)\)', sub):
            pts.append((float(m.group(1)), float(m.group(2))))
        for m in re.finditer(r'\(circle\s+\(center\s+([\d.\-]+)\s+([\d.\-]+)\)\s+\(radius\s+([\d.]+)\)', sub):
            cx, cy, r = map(float, m.groups())
            pts += [(cx - r, cy - r), (cx + r, cy + r)]
    return pts


def _on_seg(p, a, b):
    """p strictly inside segment a-b (axis-parallel segments only)."""
    (px, py), (ax, ay), (bx, by) = p, a, b
    if abs(ax - bx) < 1e-6 and abs(px - ax) < 1e-6:
        return min(ay, by) + 1e-6 < py < max(ay, by) - 1e-6
    if abs(ay - by) < 1e-6 and abs(py - ay) < 1e-6:
        return min(ax, bx) + 1e-6 < px < max(ax, bx) - 1e-6
    return False


def _on_seg_closed(p, a, b):
    return _on_seg(p, a, b) or _same(p, a) or _same(p, b)


def _same(p, q):
    return abs(p[0] - q[0]) < 1e-6 and abs(p[1] - q[1]) < 1e-6


def _overlap(a, b, c, d):
    """Two axis-parallel segments share more than a point."""
    if abs(a[0] - b[0]) < 1e-6 and abs(c[0] - d[0]) < 1e-6 and abs(a[0] - c[0]) < 1e-6:
        lo, hi = max(min(a[1], b[1]), min(c[1], d[1])), min(max(a[1], b[1]), max(c[1], d[1]))
        return hi - lo > 1e-6
    if abs(a[1] - b[1]) < 1e-6 and abs(c[1] - d[1]) < 1e-6 and abs(a[1] - c[1]) < 1e-6:
        lo, hi = max(min(a[0], b[0]), min(c[0], d[0])), min(max(a[0], b[0]), max(c[0], d[0]))
        return hi - lo > 1e-6
    return False


def _seg_hits_box(a, b, box):
    x0, y0, x1, y1 = box
    sx0, sx1 = sorted((a[0], b[0]))
    sy0, sy1 = sorted((a[1], b[1]))
    return sx0 < x1 and sx1 > x0 and sy0 < y1 and sy1 > y0


class Sch:
    def __init__(self):
        self.libs = {}       # lib_id -> block
        self.items = []
        self.pwr = 0
        self.points = {}     # pin connection point -> reference, to catch overlaps
        self.group_name = None
        self.groups = []     # [name, title, [boxes]]
        self.conns = []      # (group, net, (x, y), outward, ref)
        self.pins = {}       # (x, y) -> net of every pin end (for the router's checks)
        self.bodies = []     # (box, ref)
        self.wires = []      # (a, b, net)
        self.wire_group = []  # the group each wire belongs to
        self.labels = {}     # (x, y) -> net
        self.expected = {}   # (ref, pin) -> net, checked against the netlist

    # groups
    def group(self, title):
        self.groups.append([title, []])
        self.group_name = len(self.groups) - 1

    def _extend(self, box):
        if self.group_name is not None:
            self.groups[self.group_name][1].append(box)

    def use(self, lib_id):
        lib, name = lib_id.split(":")
        if lib_id not in self.libs:
            blk = lib_symbol(lib, name)
            self.libs[lib_id] = blk.replace(f'(symbol "{name}"', f'(symbol "{lib_id}"', 1)
        return pins_of(lib_symbol(lib, name), name)

    def place(self, lib_id, ref, value, x, y, unit=1, footprint="", dnp=False, hidden_ref=False,
              in_bom=True, fields=None, rot=0, mirror=None, hide_value=False, text_side="above"):
        x, y = snap(x), snap(y)   # pins sit on the 1.27 mm connection grid
        lcsc = LCSC.get((value, footprint)) or LCSC_BY_FP.get(footprint)
        if lcsc:
            fields = dict(fields or {}, LCSC=lcsc)
        elif footprint and not footprint.startswith(("MountingHole", "Connector_Wire", "TestPoint")):
            raise SystemExit(f"no LCSC number for {ref} ({value}, {footprint})")
        lib, name = lib_id.split(":")
        pins = self.use(lib_id)
        upins = pins.get(0, []) + pins.get(unit, [])
        gp = [_xf(x, y, rot, mirror, px, py) for px, py in _graphics(lib_symbol(lib, name), name, unit)]
        if not gp:
            gp = [(x, y)]
        bx0, by0 = min(p[0] for p in gp), min(p[1] for p in gp)
        bx1, by1 = max(p[0] for p in gp), max(p[1] for p in gp)
        eff = "(effects (font (size 1.27 1.27)){})"
        if text_side == "right":
            rpos, vpos = (bx1 + 1.27, (by0 + by1) / 2 - 1.27), (bx1 + 1.27, (by0 + by1) / 2 + 1.27)
            just = " (justify left)"
        elif text_side == "left":
            rpos, vpos = (bx0 - 1.27, (by0 + by1) / 2 - 1.27), (bx0 - 1.27, (by0 + by1) / 2 + 1.27)
            just = " (justify right)"
        else:   # reference above the body, value below
            rpos, vpos = ((bx0 + bx1) / 2, by0 - 1.27), ((bx0 + bx1) / 2, by1 + 1.27)
            just = ""
            if text_side == "above2":   # both above: the value right of the reference
                rpos, vpos = ((bx0 + bx1) / 2 - 1.0, by0 - 1.27), ((bx0 + bx1) / 2 + 1.0, by0 - 1.27)
        rj = just if text_side != "above2" else " (justify right)"
        vj = just if text_side != "above2" else " (justify left)"
        props = [
            f'(property "Reference" "{ref}" (at {rpos[0]:.2f} {rpos[1]:.2f} 0) '
            + eff.format(" hide" if hidden_ref else rj) + ")",
            f'(property "Value" "{value}" (at {vpos[0]:.2f} {vpos[1]:.2f} 0) '
            + eff.format(" hide" if hide_value or hidden_ref else vj) + ")",
            f'(property "Footprint" "{footprint}" (at {x:.2f} {y:.2f} 0) ' + eff.format(" hide") + ")",
            f'(property "Datasheet" "~" (at {x:.2f} {y:.2f} 0) ' + eff.format(" hide") + ")",
        ] + [f'(property "{k}" "{v}" (at {x:.2f} {y:.2f} 0) ' + eff.format(" hide") + ")"
             for k, v in (fields or {}).items()]
        pin_lines = "".join(f'\n    (pin "{n}" (uuid "{uid()}"))' for n, *_ in upins)
        mir = f" (mirror {mirror})" if mirror else ""
        self.items.append(
            f'  (symbol (lib_id "{lib_id}") (at {x:.2f} {y:.2f} {rot}){mir} (unit {unit})\n'
            f'    (in_bom {"no" if ref.startswith("#") or not in_bom else "yes"}) (on_board {"no" if ref.startswith("#") else "yes"}) (dnp {"yes" if dnp else "no"})\n'
            f'    (uuid "{uid()}")\n    ' + "\n    ".join(props) + pin_lines +
            f'\n    (instances (project "{PROJECT}" (path "/{ROOT_UUID}" (reference "{ref}") (unit {unit}))))\n  )')
        pts = {}
        for n, pname, px, py, ang in upins:
            ex, ey = _xf(x, y, rot, mirror, px, py)
            pts[n] = (ex, ey, _dir(ang, rot, mirror), pname)
        if not ref.startswith("#"):   # power symbols sit on pins on purpose
            for pt in pts.values():
                key = (round(pt[0], 2), round(pt[1], 2))
                other = self.points.setdefault(key, ref)
                if other != ref:
                    raise SystemExit(f"pins of {other} and {ref} meet at {key}: move one")
            self.bodies.append(((bx0, by0, bx1, by1), ref))
            tb = [rpos, vpos] if not hidden_ref else []
            allx = [bx0, bx1] + [p[0] for p in pts.values()] + [t[0] for t in tb]
            ally = [by0, by1] + [p[1] for p in pts.values()] + [t[1] for t in tb]
            self._extend((min(allx), min(ally), max(allx), max(ally)))
        self._ref = ref
        return {n: dict(pt=(p[0], p[1]), out=p[2], name=p[3], ref=ref) for n, p in pts.items()}

    def nc(self, pt):
        self.items.append(f'  (no_connect (at {pt[0]:.2f} {pt[1]:.2f}) (uuid "{uid()}"))')

    def power(self, kind, pin):
        """A power symbol on a pin, turned to point away from the body."""
        self.pwr += 1
        dx, dy = pin["out"]
        down = kind == "GND"
        # GND hangs below its point, +3V3/+5V stand above it: turn them with the pin
        if down:
            rot = {(0, 1): 0, (0, -1): 180, (1, 0): 90, (-1, 0): 270}[(dx, dy)]
        else:
            rot = {(0, -1): 0, (0, 1): 180, (1, 0): 270, (-1, 0): 90}[(dx, dy)]
        x, y = pin["pt"]
        self.place(f"power:{kind}", f"#PWR{self.pwr:03d}", kind, x, y, hidden_ref=True, rot=rot)
        self.pins[(round(x, 4), round(y, 4))] = kind
        self._extend((x - 2.5 + 2.5 * dx, y - 2.5 + 2.5 * dy, x + 2.5 + 2.5 * dx, y + 2.5 + 2.5 * dy))

    def text(self, s, x, y, size=1.5):
        s = s.replace('"', "'")
        self.items.append(f'  (text "{s}" (at {x:.2f} {y:.2f} 0)\n'
                          f'    (effects (font (size {size} {size})) (justify left bottom))\n'
                          f'    (uuid "{uid()}"))')
        self._extend((x, y - size, x + 0.6 * size * len(s), y))

    def connect(self, pins, mapping):
        """mapping: pin number -> net name, 'GND'/'+3V3'/'+5V' (power) or None (no connect)."""
        for num, pin in pins.items():
            net = mapping.get(num, None)
            ref = pin["ref"]
            self.expected[(ref, num)] = net
            key = (round(pin["pt"][0], 4), round(pin["pt"][1], 4))
            if net is None:
                self.nc(pin["pt"])
            elif net in ("GND", "+3V3", "+5V"):
                self.power(net, pin)
            else:
                self.pins[key] = net
                self.conns.append((self.group_name, net, key, pin["out"], ref))

    def path(self, net, pts):
        """An explicit wire through pts (sheet coordinates)."""
        pts = [(round(snap(x), 4), round(snap(y), 4)) for x, y in pts]
        for a, b in zip(pts, pts[1:]):
            if not _same(a, b):
                self._wire(a, b, net)

    def _wire(self, a, b, net):
        self.wires.append((a, b, net))
        self.wire_group.append(self.group_name)
        self._extend((min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])))

    # ── the router ──
    def _free(self, segs, net, own_refs):
        """True when the segments touch no other net. Returns (ok, body hits)."""
        hits = 0
        for a, b in segs:
            for p, n in self.pins.items():
                if n != net and _on_seg_closed(p, a, b):
                    return False, 0
            for p, n in self.labels.items():
                if n != net and _on_seg_closed(p, a, b):
                    return False, 0
            for c, d, n in self.wires:
                if n == net:
                    continue
                if _overlap(a, b, c, d) or _on_seg_closed(a, c, d) or _on_seg_closed(b, c, d) \
                        or _on_seg_closed(c, a, b) or _on_seg_closed(d, a, b):
                    return False, 0
            for box, ref in self.bodies:
                x0, y0, x1, y1 = box
                if _seg_hits_box(a, b, (x0 + 0.3, y0 + 0.3, x1 - 0.3, y1 - 0.3)):
                    hits += 1
        return True, hits

    def _route(self, a, da, b, db, net):
        """The cheapest wire from pin end a to pin end b that touches no other net."""
        cands = []
        if abs(a[0] - b[0]) < 1e-6 or abs(a[1] - b[1]) < 1e-6:
            cands.append([a, b])
        cands += [[a, (b[0], a[1]), b], [a, (a[0], b[1]), b]]
        for k in range(1, 9):
            for base in (a[0], b[0]):
                for sg in (1, -1):
                    m = base + sg * k * 2 * GRID
                    cands.append([a, (m, a[1]), (m, b[1]), b])
            for base in (a[1], b[1]):
                for sg in (1, -1):
                    m = base + sg * k * 2 * GRID
                    cands.append([a, (a[0], m), (b[0], m), b])
        best = None
        for c in cands:
            c = [(round(x, 4), round(y, 4)) for x, y in c]
            c = [p for i, p in enumerate(c) if i == 0 or not _same(p, c[i - 1])]
            if len(c) < 2:
                continue
            segs = list(zip(c, c[1:]))
            if any(not (abs(p[0] - q[0]) < 1e-6 or abs(p[1] - q[1]) < 1e-6) for p, q in segs):
                continue
            ok, hits = self._free(segs, net, ())
            if not ok:
                continue
            length = sum(abs(p[0] - q[0]) + abs(p[1] - q[1]) for p, q in segs)
            cost = length + 6 * (len(segs) - 1) + 200 * hits

            def dirv(p, q):
                return ((q[0] > p[0]) - (q[0] < p[0]), (q[1] > p[1]) - (q[1] < p[1]))
            first, last = dirv(*segs[0]), dirv(segs[-1][1], segs[-1][0])
            for d, want in ((first, da), (last, db)):
                dot = d[0] * want[0] + d[1] * want[1]
                cost += 0 if dot > 0 else (40 if dot == 0 else 400)
            if best is None or cost < best[0]:
                best = (cost, segs)
        return best[1] if best else None

    def _label_at(self, net, p, horizontal=True, outward=None):
        size = 1.0 if net in self.local else 1.27
        lang = 0
        if outward is not None:
            lang = {(1, 0): 0, (-1, 0): 180, (0, -1): 90, (0, 1): 270}[outward]
        elif not horizontal:
            lang = 90
        just = "right" if lang in (180, 270) else "left"
        self.items.append(f'  (label "{net}" (at {p[0]:.2f} {p[1]:.2f} {lang}) (fields_autoplaced)\n'
                          f'    (effects (font (size {size} {size})) (justify {just} bottom))\n'
                          f'    (uuid "{uid()}"))')
        self.labels[(round(p[0], 4), round(p[1], 4))] = net
        w = 1.0 * len(net) + 1
        dx, dy = {0: (1, 0), 180: (-1, 0), 90: (0, -1), 270: (0, 1)}[lang]
        q = (p[0] + dx * w, p[1] + dy * w)
        self._extend((min(p[0], q[0]) - 1, min(p[1], q[1]) - 1.5, max(p[0], q[0]) + 1, max(p[1], q[1]) + 1.5))

    def finish(self):
        """Wire every net inside its group, label it once, frame the groups."""
        from collections import defaultdict
        groups_of = defaultdict(set)
        for g, net, *_ in self.conns:
            groups_of[net].add(g)
        self.local = {n for n, gs in groups_of.items() if len(gs) == 1}
        by = defaultdict(list)
        for g, net, key, out, ref in self.conns:
            by[(g, net)].append((key, out))
        for (g, net), pins in sorted(by.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            self.group_name = g
            # pins already joined by explicit wires form one part
            mine = [(a, b) for (a, b, n), wg in zip(self.wires, self.wire_group) if n == net and wg == g]
            parts = self._parts([k for k, _o in pins], mine)
            outs = {key: out for key, out in pins}
            unlinked = []
            while len(parts) > 1:
                best = None
                for p in parts[1:]:
                    for a in parts[0]:
                        for b in p:
                            d = abs(a[0] - b[0]) + abs(a[1] - b[1])
                            if best is None or d < best[0]:
                                best = (d, a, b, p)
                _d, a, b, p = best
                segs = self._route(a, outs.get(a, (0, 0)), b, outs.get(b, (0, 0)), net)
                if segs:
                    for s1, s2 in segs:
                        self._wire(s1, s2, net)
                    mine += segs
                else:
                    unlinked.append(b)
                parts[0] |= p
                parts.remove(p)
            # one label per net and group: on its longest wire, else on a stub
            placed = False
            if mine:
                a, b = max(mine, key=lambda s_: abs(s_[0][0] - s_[1][0]) + abs(s_[0][1] - s_[1][1]))
                hor = abs(a[1] - b[1]) < 1e-6
                m = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
                m = (snap(m[0]), snap(m[1])) if hor else (snap(m[0]), snap(m[1]))
                if hor:
                    m = (min(max(m[0], min(a[0], b[0])), max(a[0], b[0])), a[1])
                else:
                    m = (a[0], min(max(m[1], min(a[1], b[1])), max(a[1], b[1])))
                ok, _ = self._free([(m, m)], net, ())
                if ok:
                    self._label_at(net, m, horizontal=hor)
                    placed = True
            for key in ([] if placed else [pins[0][0]]) + unlinked:
                out = outs[key]
                stub = (round(key[0] + 2 * GRID * out[0], 4), round(key[1] + 2 * GRID * out[1], 4))
                ok, _ = self._free([(key, stub)], net, ())
                if ok:
                    self._wire(key, stub, net)
                    self._label_at(net, stub, outward=out)
                else:
                    self._label_at(net, key, outward=out)
        # split every wire where a wire end, a pin or a label of its net lies on it,
        # so each connection is end to end (kicad-cli joins a T only at one junction)
        stops = defaultdict(set)
        for a, b, n in self.wires:
            stops[n] |= {a, b}
        for p, n in list(self.pins.items()) + list(self.labels.items()):
            stops[n].add(p)
        split, spans = [], set()
        for a, b, n in self.wires:
            inner = sorted((p for p in stops[n] if _on_seg(p, a, b)),
                           key=lambda p: abs(p[0] - a[0]) + abs(p[1] - a[1]))
            pts = [a] + inner + [b]
            for p, q in zip(pts, pts[1:]):
                key = (n, frozenset((p, q)))     # each span once, in either direction
                if key not in spans:
                    spans.add(key)
                    split.append((p, q, n))
        self.wires = split
        # junctions where three or more ends meet (after the split and the dedupe,
        # so a span written twice does not count twice)
        cnt = defaultdict(int)
        nets_at = {}
        for a, b, n in self.wires:
            for p in (a, b):
                cnt[p] += 1
                nets_at[p] = n
        for p, n in self.pins.items():
            if p in cnt:
                cnt[p] += 1
        for p in list(cnt):
            for a, b, n in self.wires:
                if n == nets_at[p] and _on_seg(p, a, b):
                    cnt[p] += 2
        for p, c in cnt.items():
            if c >= 3:
                self.items.append(f'  (junction (at {p[0]:.2f} {p[1]:.2f}) (diameter 0) (color 0 0 0 0) (uuid "{uid()}"))')
        for a, b, n in self.wires:
            self.items.append(f'  (wire (pts (xy {a[0]:.2f} {a[1]:.2f}) (xy {b[0]:.2f} {b[1]:.2f}))\n'
                              f'    (stroke (width 0) (type default)) (uuid "{uid()}"))')
        for title, boxes in self.groups:
            if not boxes:
                continue
            x0 = min(b[0] for b in boxes) - 3.81
            y0 = min(b[1] for b in boxes) - 3.81
            x1 = max(b[2] for b in boxes) + 3.81
            y1 = max(b[3] for b in boxes) + 3.81
            self.items.append(
                f'  (rectangle (start {x0:.2f} {y0 - 3:.2f}) (end {x1:.2f} {y1:.2f})\n'
                f'    (stroke (width 0.3) (type dash) (color 0 90 160 1)) (fill (type none)) (uuid "{uid()}"))')
            self.items.append(f'  (text "{title}" (at {x0 + 1.5:.2f} {y0 - 0.8:.2f} 0)\n'
                              f'    (effects (font (size 2.5 2.5) (thickness 0.5) bold) (justify left bottom))\n'
                              f'    (uuid "{uid()}"))')

    @staticmethod
    def _parts(keys, segs):
        """Groups of pin ends that the wires segs already join."""
        parent = {}

        def find(p):
            parent.setdefault(p, p)
            while parent[p] != p:
                parent[p] = parent[parent[p]]
                p = parent[p]
            return p

        def union(p, q):
            parent[find(p)] = find(q)
        ends = [e for sg in segs for e in sg]
        for a, b in segs:
            union(a, b)
        for p in keys + ends:
            for a, b in segs:
                if _on_seg_closed(p, a, b):
                    union(p, a)
        out = {}
        for k in keys:
            out.setdefault(find(k), set()).add(k)
        return list(out.values())

    def write(self, path):
        self.finish()
        libs = "\n".join("    " + b.replace("\n", "\n    ") for b in self.libs.values())
        body = "\n".join(self.items)
        open(path, "w").write(
            f'(kicad_sch (version 20231120) (generator "eeschema") (generator_version "8.0")\n\n  (uuid "{ROOT_UUID}")\n\n'
            f'  (paper "A1")\n\n  (title_block\n    (title "PolyKybd HIL rig HAT")\n'
            f'    (date "{DATE}")\n    (rev "A")\n    (company "PolyKybd (www.polykybd.org)")\n'
            f'    (comment 1 "HIL test rig HAT for the Raspberry Pi 4")\n'
            f'    (comment 2 "Generated by tools/gen_schematic.py: edit the script")\n'
            f'    (comment 3 "github.com/thpoll83/polykybd-ctnd")\n'
            f'    (comment 4 "License: GPL-2.0-only")\n  )\n\n'
            f'  (lib_symbols\n{libs}\n  )\n\n{body}\n\n'
            f'  (sheet_instances\n    (path "/" (page "1"))\n  )\n)\n')


DATE = "2026-12-01"


FP_R = "Resistor_SMD:R_0603_1608Metric"
FP_C = "Capacitor_SMD:C_0603_1608Metric"
FP_C_BULK = "Capacitor_SMD:C_0805_2012Metric"
FP_SOT23 = "Package_TO_SOT_SMD:SOT-23"
FP_SR = "Package_DFN_QFN:DHVQFN-16-1EP_2.5x3.5mm_P0.5mm_EP1x2mm"   # as on the keyboard
FP_MUX = "Package_SO:TSSOP-16_4.4x5mm_P0.65mm"
FP_ADC = "Package_SO:TSSOP-10_3x3mm_P0.5mm"
FP_DBG = "Connector_PinHeader_2.54mm:PinHeader_1x10_P2.54mm_Vertical"   # as DBG3 on the keyboard
FP_OPTO = "Package_SO:SOP-16_4.55x10.3mm_P1.27mm"
FP_RN = "Resistor_SMD:R_Array_Convex_4x0402"
FP_PI = "Connector_PinSocket_2.54mm:PinSocket_2x20_P2.54mm_Vertical"
FP_HALF = "Connector_PinHeader_2.54mm:PinHeader_2x08_P2.54mm_Vertical"
FP_JMP = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
FP_CTRL = "Connector_PinHeader_2.54mm:PinHeader_2x03_P2.54mm_Vertical"
FP_LIGHT = "Connector_Wire:SolderWire-0.5sqmm_1x03_P4.6mm_D0.9mm_OD2.1mm"   # wire pads, no part
FP_HOLE = "MountingHole:MountingHole_2.7mm_M2.5"
FP_TP = "TestPoint:TestPoint_Pad_D1.5mm"   # bare pad, no part

# JLCPCB / LCSC part numbers, by (value, footprint). Checked 2026-11-29: the
# passives, MMBT2222A and AO3400A are JLC basic parts; the rest are extended parts.
LCSC = {
    ("1k", FP_R): "C21190", ("82k", FP_R): "C23254", ("100", FP_R): "C22775",
    ("100k", FP_R): "C25803", ("10k", FP_R): "C25804", ("47k", FP_R): "C25819",
    ("100nF", FP_C): "C14663", ("10uF", FP_C_BULK): "C15850",
    ("MMBT2222A", FP_SOT23): "C8512", ("AO3400A", FP_SOT23): "C20917",
    ("LTV-247-V-G-HC", FP_OPTO): "C18186217", ("74HC595BQ", FP_SR): "C730243",
    ("74CBTLV3257", FP_MUX): "C48997714", ("ADS1115IDGS", FP_ADC): "C37593",
    ("4x330", FP_RN): "C43557",
}
# The connectors (J1-J6) are through-hole and DNP: they are soldered by hand, so
# they are not in the assembly BOM. Their LCSC numbers stay as a reference.
LCSC_BY_FP = {   # connectors: one part per footprint
    FP_PI: "C53207429",     # 2x20 female, 8.5 mm high
    FP_HALF: "C5383108",    # 2x8 2.54 mm male
    FP_JMP: "C3324910",     # 1x2 2.54 mm male (jumper)
    FP_CTRL: "C42431837",   # 2x3 2.54 mm male
    FP_DBG: "C5383117",     # 1x10 2.54 mm male
}

HALVES = (("L", "left"), ("R", "right"))


def main():
    s = Sch()
    ref = {"R": 0, "C": 0, "Q": 0, "U": 0, "RN": 0, "J": 0, "H": 0}

    def nxt(p):
        ref[p] += 1
        return f"{p}{ref[p]}"

    # ── Raspberry Pi header ──
    s.group("Raspberry Pi 4 GPIO socket (J1, bottom side)")
    pi = s.place("Connector:Raspberry_Pi_2_3", nxt("J"), "Raspberry Pi 40-pin (socket, bottom)",
                 740, 105, footprint=FP_PI, dnp=True)
    gpio = {
        "11": "L_RUN_DRV", "12": "L_BOOT_DRV", "15": "R_RUN_DRV", "16": "R_BOOT_DRV",
        "19": "SR_DATA", "23": "SR_CLK", "24": "SR_LATCH", "22": "SR_OE_N", "32": "LIGHT_PWM",
        "40": "DBG_SCLK", "38": "DBG_SDIN", "35": "DBG_DC", "37": "DBG_RESET",
        "29": "DBG_SR_CLOCK", "31": "DBG_SR_DATA", "33": "DBG_SR_LATCH",
        "36": "DBG_SEL", "18": "DBG_OE_N",
        "3": "I2C_SDA", "5": "I2C_SCL",
    }
    pin_map = dict(gpio)
    for n, pin in pi.items():
        pin_map.setdefault(n, {"GND": "GND", "3V3": "+3V3", "5V": "+5V"}.get(pin["name"]))
    # stacked power pins share one point: one symbol per point is enough
    seen = {}
    for n, pin in pi.items():
        net = pin_map.get(n)
        key = (round(pin["pt"][0], 2), round(pin["pt"][1], 2))
        if net in ("GND", "+3V3", "+5V"):
            s.expected[(pin["ref"], n)] = net
            if key in seen:
                continue
            seen[key] = net
            s.power(net, pin)
        else:
            s.connect({n: pin}, {n: net})
    s.text("BCM 17/18 = left RUN/BOOTSEL, 22/23 = right RUN/BOOTSEL (config.yaml gpio:)", 645, 160)
    s.text("SPI0: BCM 10 = SR_DATA, 11 = SR_CLK, 8 (CE0) = SR_LATCH; BCM 25 = SR_OE_N; BCM 12 (PWM0) = LIGHT_PWM", 645, 164)
    s.text("Debug port: BCM 21 SCLK, 20 SDIN, 19 D-C, 26 RESET, 5 SR_CLOCK, 6 SR_DATA, 13 SR_LATCH; 16 = select, 24 = enable", 645, 168)
    s.text("I2C1 (BCM 2/3): ADS1115 at 0x48. No HAT ID EEPROM: ID_SD/ID_SC (pins 27/28) are not connected.", 645, 172)

    # power flags and bulk capacitor
    s.group("Power")
    for i, net in enumerate(("GND", "+3V3", "+5V")):
        f = s.place("power:PWR_FLAG", f"#FLG{900 + i}", "PWR_FLAG", 655 + 15 * i, 200, hidden_ref=True)
        s.connect(f, {"1": net})
    cb = s.place("Device:C", nxt("C"), "10uF", 712, 205, footprint=FP_C_BULK, text_side="right")
    s.connect(cb, {"1": "+3V3", "2": "GND"})
    s.text("C1: bulk capacitor on +3V3 (the Pi's 3.3 V rail).", 650, 222)

    # ── RUN / BOOTSEL drivers, the capacitor jumpers and the RUN / BOOTSEL header ──
    s.group("RUN / BOOTSEL drivers")
    drv = [("L_RUN_DRV", "L_RUN"), ("L_BOOT_DRV", "L_BOOTSEL"),
           ("R_RUN_DRV", "R_RUN"), ("R_BOOT_DRV", "R_BOOTSEL")]
    caps = []
    for i, (din, out) in enumerate(drv):
        x0, y0 = 40 + 62 * i, 380
        base = f"{out}_B"
        r1 = s.place("Device:R", nxt("R"), "1k", x0, y0, footprint=FP_R, rot=90)
        s.connect(r1, {"1": din, "2": base})
        r2 = s.place("Device:R", nxt("R"), "82k", x0 + 6.35, y0 + 10.16, footprint=FP_R, text_side="left")
        s.connect(r2, {"1": base, "2": "GND"})
        q = s.place("Device:Q_NPN_BEC", nxt("Q"), "MMBT2222A", x0 + 13.97, y0, footprint=FP_SOT23,
                    text_side="right")
        s.connect(q, {"1": base, "2": "GND", "3": out})
        # optional filter: the capacitor is on the pin only with its jumper fitted
        c = s.place("Device:C", nxt("C"), "100nF", x0 + 33.02, y0 + 10.16, footprint=FP_C, text_side="right")
        s.connect(c, {"1": f"{out}_C", "2": "GND"})
        caps.append((x0, y0, out))
    s.text("Low-side switch per pin: GPIO high = transistor saturated = pin asserted (docs/RIG_HARDWARE.md).", 30, 348)
    s.text("Each 100 nF capacitor is on its pin only with its jumper (J8-J11) fitted.", 30, 352)

    # ── light ──
    s.group("Light switch")
    rg = s.place("Device:R", nxt("R"), "100", 375, 385, footprint=FP_R, rot=90)
    s.connect(rg, {"1": "LIGHT_PWM", "2": "LIGHT_G"})
    rp = s.place("Device:R", nxt("R"), "100k", 381.35, 395.16, footprint=FP_R, text_side="left")
    s.connect(rp, {"1": "LIGHT_G", "2": "GND"})
    m = s.place("Transistor_FET:AO3400A", nxt("Q"), "AO3400A", 388.97, 385, footprint=FP_SOT23,
                text_side="right")
    s.connect(m, {n: {"G": "LIGHT_G", "S": "GND", "D": "LIGHT_K"}[pin["name"]] for n, pin in m.items()})
    jl = s.place("Connector_Generic:Conn_01x03", nxt("J"), "Light pads", 425, 372.3, footprint=FP_LIGHT,
                 in_bom=False, mirror="y", text_side="right")
    s.connect(jl, {"1": "+5V", "2": "LIGHT_K", "3": "GND"})
    s.text("A 5 V LED strip with its own resistors, switched low-side; PWM on BCM 12 (25 kHz, no banding).", 360, 412)
    s.text("Strip + to pad 1 (+5V from the Pi, up to about 0.5 A), strip - to pad 2. A longer strip:", 360, 416)
    s.text("its + to a separate 5 V supply, the supply's - to pad 3 (GND).", 360, 420)

    # ── keyboard half connectors ──
    s.group("Keyboard matrix connectors")
    for i, (h, name) in enumerate(HALVES):
        j = s.place("Connector_Generic:Conn_02x08_Odd_Even", nxt("J"), f"Keyboard {name}",
                    530 + 60 * i, 385, footprint=FP_HALF, dnp=True)
        # even pins (facing the key cells): pin 2n = COLn; odd pins (outer row):
        # ROW1-ROW5 on pins 15-7, GND on pins 5, 3 and 1
        mp = {str(2 * n): f"{h}_COL{n}" for n in range(1, 9)}
        mp.update({str(17 - 2 * r): f"{h}_ROW{r}" for r in range(1, 6)})
        mp.update({"5": "GND", "3": "GND", "1": "GND"})
        s.connect(j, mp)
    s.text("Even pins 2, 4, ... 16 = COL1-COL8; odd pins 15, 13, 11, 9, 7 = ROW1-ROW5; pins 5, 3, 1 = GND.", 500, 412)
    s.text("Columns 1-8 = GP10-GP16, GP3; rows 1-5 = GP18-GP22.", 500, 416)

    # ── shift register control ──
    s.group("Shift register enable")
    oe_pu = s.place("Device:R", nxt("R"), "10k", 770, 205, footprint=FP_R, text_side="right")
    s.connect(oe_pu, {"1": "+3V3", "2": "SR_OE_N"})
    s.text("All key outputs stay off until the rig", 755, 222)
    s.text("drives BCM 25 low after writing zeros.", 755, 226)

    # ── key cells: one 74HC595, two resistor arrays and two optocouplers each ──
    pitch = 12.7
    for chip in range(10):
        h = HALVES[chip // 5][0]
        row = chip % 5 + 1
        X = 45 + 122 * (chip % 5)
        Y = 60 + 148 * (chip // 5)
        s.group(f"Key cell: {('left', 'right')[chip // 5]} row {row} (U{chip + 1})")
        u = s.place("74xx:74HC595", f"U{chip + 1}", "74HC595BQ", X, Y, footprint=FP_SR,
                    fields={"MPN": "74HC595BQ,115"}, text_side="above")
        mp = {"10": "+3V3", "11": "SR_CLK", "12": "SR_LATCH", "13": "SR_OE_N",
              "14": "SR_DATA" if chip == 0 else f"SR_CHAIN{chip}",
              "9": f"SR_CHAIN{chip + 1}" if chip < 9 else "SR_OUT",
              "16": "+3V3", "8": "GND"}
        outs = ["15", "1", "2", "3", "4", "5", "6", "7"]   # QA..QH
        for c, pn in enumerate(outs):
            mp[pn] = f"Q_{h}{row}_{c + 1}"
        s.connect(u, mp)
        cd = s.place("Device:C", nxt("C"), "100nF", X - 22.86, Y - 20.32, footprint=FP_C, text_side="left")
        s.connect(cd, {"1": "+3V3", "2": "GND"})
        xo = X + 57.15                    # the optocoupler units' centre
        xbus = xo + 27.94                 # the row line
        anodes = []
        for g in range(2):   # two resistor arrays and two optocouplers per row
            # array g: Q on pin 4-k, anode on pin 5+k (the board turns the arrays
            # 180 deg, so the anode pads run A1..A4 from top to bottom). Array 1
            # sits 2.54 mm lower than straight across, so the two do not touch
            qy0 = Y - 10.16 + 10.16 * g
            ry = qy0 + 2.54 + 2.54 * g
            rn = s.place("Device:R_Pack04", nxt("RN"), "4x330", X + 21.59, ry, footprint=FP_RN,
                         rot=90, mirror="y", text_side="above")
            mp = {}
            for k in range(4):
                c = 4 * g + k + 1
                mp[str(4 - k)] = f"Q_{h}{row}_{c}"
                mp[str(5 + k)] = f"A_{h}{row}_{c}"
                q = u[outs[c - 1]]["pt"]
                r = rn[str(4 - k)]["pt"]
                if abs(q[1] - r[1]) < 1e-6:
                    s.path(f"Q_{h}{row}_{c}", [q, r])
                else:   # a jog, staggered so no two touch
                    xm = q[0] + 1.27 * (5 - k)
                    s.path(f"Q_{h}{row}_{c}", [q, (xm, q[1]), (xm, r[1]), r])
                anodes.append((c, rn[str(5 + k)]["pt"]))
            s.connect(rn, mp)
            uref = f"U{11 + 2 * chip + g}"
            for k in range(4):
                c = 4 * g + k + 1
                yk = Y - 7.62 + pitch * (c - 1)
                o = s.place("Isolator:LTV-247", uref, "LTV-247-V-G-HC", xo, yk, unit=k + 1,
                            footprint=FP_OPTO, hide_value=k > 0, text_side="above2" if k == 0 else "above")
                # left: LED anode (upper, odd pin) and cathode; right: collector (upper)
                # and emitter (lower). The footprint is the TLP29x-4 one: the LTV-247
                # has the same leads (1.27 mm pitch, 7.0 mm span), and its pads cover
                # Lite-On's recommended land pattern
                mp = {}
                for n, pin in o.items():
                    right = pin["pt"][0] > xo
                    upper = pin["pt"][1] < yk
                    if not right:
                        mp[n] = f"A_{h}{row}_{c}" if upper else "GND"
                        if upper:
                            an = pin["pt"]
                    else:
                        mp[n] = f"{h}_ROW{row}" if upper else f"{h}_COL{c}"
                        if upper:
                            s.path(f"{h}_ROW{row}", [pin["pt"], (xbus, pin["pt"][1])])
                s.connect(o, mp)
                # the anode line: across, down the staircase, across
                rp_ = dict(anodes)[c]
                if abs(rp_[1] - an[1]) < 1e-6:
                    s.path(f"A_{h}{row}_{c}", [rp_, an])
                else:
                    xs = rp_[0] + 2.54 * (9 - c)
                    s.path(f"A_{h}{row}_{c}", [rp_, (xs, rp_[1]), (xs, an[1]), an])
        s.path(f"{h}_ROW{row}", [(xbus, Y - 10.16), (xbus, Y - 10.16 + pitch * 7)])
    s.group_name = None
    s.text("Optocoupler output: collector on the row, emitter on the column (ROW2COL): it conducts like the key's diode.", 30, 318)
    s.text("LED current about 6 mA: (3.3 V - 1.2 V - 0.2 V) / 330 R. Each 74HC595 sources at most 8 x 6 mA = 48 mA.", 30, 322)
    s.text("Chain: SR_DATA -> U1 ... U10 -> SR_OUT (test point TP3). U1-U5 = left rows 1-5, U6-U10 = right rows 1-5; QA-QH = columns 1-8.", 30, 326)

    # ── keyboard debug ports, switched between the halves ──
    s.group("Debug ports and bus switches")
    sigs = ["SCLK", "SDIN", "DC", "RESET", "SR_CLOCK", "SR_DATA", "SR_LATCH"]
    for i, (h, name) in enumerate(HALVES):
        j = s.place("Connector_Generic:Conn_01x10", nxt("J"), f"Keyboard {name} debug (DBG3)",
                    140 + 55 * i, 490, footprint=FP_DBG, dnp=True, text_side="above")
        mp = {"1": "GND", "9": f"{h}_VDD_IN", "10": f"{h}_VSUP_IN"}
        mp.update({str(2 + k): f"DBG{h}_{sig}" for k, sig in enumerate(sigs)})
        s.connect(j, mp)
    s.text("Debug connector = the keyboard's DBG3: 1 GND, 2 SCLK_RAW, 3 SDIN_RAW, 4 D-C, 5 RESET,", 30, 438)
    s.text("6 SR_CLOCK, 7 SR_DATA, 8 SR_LATCH, 9 VDD and 10 VSUP (measured by the ADC, not switched).", 30, 442)
    s.text("74CBTLV3257: DBG_SEL low = left (B1), high = right (B2). DBG_OE_N pull-up: both halves are", 30, 446)
    s.text("disconnected from the Pi until the rig drives BCM 24 low.", 30, 450)
    ch = 0
    for chip in range(2):
        uref = f"U{31 + chip}"
        for unit in range(1, 5):
            x0, uy = 70, 462 + 12.7 * (4 * chip + unit - 1)
            o = s.place("74xx:74CBTLV3257", uref, "74CBTLV3257", x0, uy, unit=unit,
                        footprint=FP_MUX, hide_value=unit > 1, text_side="left")
            mp = {}
            for n, pin in o.items():
                left = pin["pt"][0] < x0
                upper = pin["pt"][1] < snap(uy)
                if ch < len(sigs):
                    sig = sigs[ch]
                    mp[n] = f"DBG_{sig}" if left else (f"DBGL_{sig}" if upper else f"DBGR_{sig}")
                else:
                    mp[n] = None
            s.connect(o, mp)
            ch += 1
        pw = s.place("74xx:74CBTLV3257", uref, "74CBTLV3257", 250 + 40 * chip, 500, unit=5, footprint=FP_MUX,
                     hide_value=True, text_side="right")
        s.connect(pw, {n: {"S": "DBG_SEL", "~{OE}": "DBG_OE_N", "VCC": "+3V3", "GND": "GND"}[pin["name"]]
                       for n, pin in pw.items()})
        cm = s.place("Device:C", nxt("C"), "100nF", 250 + 40 * chip, 530, footprint=FP_C, text_side="right")
        s.connect(cm, {"1": "+3V3", "2": "GND"})
        if chip == 0:
            dpu = s.place("Device:R", nxt("R"), "10k", 235, 480, footprint=FP_R, text_side="left")
            s.connect(dpu, {"1": "+3V3", "2": "DBG_OE_N"})

    # ── supply voltages of both halves: ADS1115 on I2C1 (address 0x48) ──
    s.group("Supply ADC (ADS1115, I2C1, address 0x48)")
    s.text("Measured: VDD (3.3 V) and VSUP (display and LED supply, about 5 V) of each half, from the debug", 350, 438)
    s.text("connectors pins 9 and 10. 47k/47k dividers (ratio 0.5) and 100 nF; AIN0 L VDD, AIN1 L VSUP, AIN2 R VDD, AIN3 R VSUP.", 350, 442)
    ain = []
    for i, (h, _name) in enumerate(HALVES):
        for k, rail in enumerate(("VDD", "VSUP")):
            x0 = 370 + 30.48 * (2 * i + k)
            rt = s.place("Device:R", nxt("R"), "47k", x0, 463, footprint=FP_R, text_side="left")
            s.connect(rt, {"1": f"{h}_{rail}_IN", "2": f"{h}_{rail}_ADC"})
            rb = s.place("Device:R", nxt("R"), "47k", x0, 480.78, footprint=FP_R, text_side="left")
            s.connect(rb, {"1": f"{h}_{rail}_ADC", "2": "GND"})
            cf = s.place("Device:C", nxt("C"), "100nF", x0 + 10.16, 480.78, footprint=FP_C, text_side="right")
            s.connect(cf, {"1": f"{h}_{rail}_ADC", "2": "GND"})
            ain.append(f"{h}_{rail}_ADC")
    adc_u = s.place("Analog_ADC:ADS1115IDGS", "U33", "ADS1115IDGS", 540, 473, footprint=FP_ADC,
                    text_side="above")
    s.connect(adc_u, {n: {"ADDR": "GND", "ALERT/RDY": None, "GND": "GND", "VDD": "+3V3", "SDA": "I2C_SDA",
                          "SCL": "I2C_SCL", "AIN0": ain[0], "AIN1": ain[1], "AIN2": ain[2], "AIN3": ain[3]}[pin["name"]]
                      for n, pin in adc_u.items()})
    ca = s.place("Device:C", nxt("C"), "100nF", 565, 468, footprint=FP_C, text_side="right")
    s.connect(ca, {"1": "+3V3", "2": "GND"})

    # RUN, BOOTSEL and GND of both halves on one header (left column = left half)
    s.group_name = 2   # with the drivers
    jc = s.place("Connector_Generic:Conn_02x03_Odd_Even", nxt("J"), "RUN / BOOTSEL", 310, 375,
                 footprint=FP_CTRL, dnp=True, text_side="above")
    s.connect(jc, {"1": "L_RUN", "2": "R_RUN", "3": "L_BOOTSEL", "4": "R_BOOTSEL", "5": "GND", "6": "GND"})
    s.text("J7: 1 left RUN, 2 right RUN, 3 left BOOTSEL, 4 right BOOTSEL, 5 and 6 GND.", 30, 356)

    # jumpers for the RUN/BOOTSEL capacitors (C2-C5): fitted = capacitor on the pin
    for i, (out, label) in enumerate((("L_RUN", "L RUN"), ("L_BOOTSEL", "L BOOT"),
                                      ("R_RUN", "R RUN"), ("R_BOOTSEL", "R BOOT"))):
        x0, y0, _o = caps[i]
        jj = s.place("Connector_Generic:Conn_01x02", nxt("J"), f"{label} cap", x0 + 38.1, y0 - 2.54,
                     footprint=FP_JMP, dnp=True, text_side="right")
        s.connect(jj, {"1": out, "2": f"{out}_C"})

    # ── test points: bare pads for a probe ──
    s.group("Test points")
    for i, (net, what) in enumerate((("GND", "probe ground"), ("SR_CHAIN5", "left -> right chain link"),
                                     ("SR_OUT", "end of the chain (U10 QH')"))):
        tp = s.place("Connector:TestPoint", f"TP{i + 1}", what, 660, 252 + 10.16 * i, footprint=FP_TP,
                     in_bom=False, text_side="right")
        s.connect(tp, {"1": net})
    s.text("Bare 1.5 mm pads on the top side. All Pi signals can also be probed on the GPIO socket's pins.", 650, 288)

    # no mounting holes: the board sits on the GPIO socket

    # write beside OUT, check the netlist, and only then replace OUT
    # a staging folder of its own beside OUT, so the same file is written,
    # checked and moved
    d = tempfile.mkdtemp(dir=os.path.dirname(os.path.abspath(OUT)), prefix=".stage-")
    try:
        tmp = os.path.join(d, os.path.basename(OUT))
        s.write(tmp)
        check_netlist(s, tmp)
        os.replace(tmp, OUT)
    finally:   # a failed check, or kicad-cli failing, leaves OUT as it was
        shutil.rmtree(d, ignore_errors=True)
    print("wrote", os.path.abspath(OUT))


def check_netlist(s, path):
    """The written schematic must connect exactly the pins main() asked for."""
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "n.net")
        subprocess.run(["kicad-cli", "sch", "export", "netlist", "-o", out, path], check=True,
                       capture_output=True)
        text = open(out).read()
    got = {}
    for m in re.finditer(r'\(net \(code "\d+"\) \(name "([^"]*)"\)(.*?)\)\s*(?=\(net |\)\s*\)\s*$)', text, re.S):
        for r, pn in re.findall(r'\(node \(ref "([^"]+)"\) \(pin "([^"]+)"', m.group(2)):
            got[(r, pn)] = m.group(1)
    bad = []
    for (r, pn), net in s.expected.items():
        if r.startswith("#"):
            continue
        g = got.get((r, pn), "")
        want = "unconnected" if net is None else ("/" + net if net not in ("GND", "+3V3", "+5V") else net)
        if net is None:
            if g and not g.startswith("unconnected"):
                bad.append((r, pn, want, g))
        elif g != want:
            bad.append((r, pn, want, g))
    if bad:
        for b_ in bad[:30]:
            print("netlist mismatch:", b_)
        raise SystemExit(f"{len(bad)} pins are not on their net")


if __name__ == "__main__":
    main()
