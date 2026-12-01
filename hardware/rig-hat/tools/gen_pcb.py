#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Generate rig_hat.kicad_pcb (KiCad 9, 4 layers) from rig_hat.kicad_sch: outline,
footprints with their nets and positions, all copper inside the key cells, the
lanes and buses between them, the GND fan-out and the GND plane on In1.Cu. The
copper drawn here is locked; route_board.py routes the rest.

    python3 hardware/rig-hat/tools/gen_pcb.py

Mechanics: the GPIO socket and the flex slot sit where the HAT drawing
(raspberrypi/hats, hat-board-mechanical.pdf) puts them: the socket centred 32.5 mm
from the HAT's left edge and 3.5 mm from its top, the 2 mm slot at x = 45 mm (here
open to the bottom edge, when the board reaches it). The board (86.5 x 94 mm, 3 mm
corner radius) reaches 64.5 mm above the HAT's top edge and 21.5 mm past its left
edge, and ends 29.5 mm below the top edge, above the flex connector, so it has no
slot. It has no mounting holes; it sits on the GPIO socket.

Placement: every part on the top side except the GPIO socket. The ten key cells
stand above the socket in two columns, one per keyboard half, the keyboard
headers on the top edge; a band below the socket holds the drivers, the light
switch, the debug switches and headers, and the ADC.
"""
import os
import re
import sys
import subprocess
import json
import shutil
import math
import tempfile

import pcbnew

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import silk_art  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SCH = os.path.join(HERE, "..", "rig_hat.kicad_sch")
PCB = os.path.join(HERE, "..", "rig_hat.kicad_pcb")
PRO = os.path.join(HERE, "..", "rig_hat.kicad_pro")
# gen_pcb.py writes the unrouted board here (git-ignored); route_board.py reads
# it and replaces PCB only with a routed board that passes DRC
BUILD = os.path.join(HERE, "..", "build")
UNROUTED = os.path.join(BUILD, "rig_hat.kicad_pcb")
FPLIB = "/usr/share/kicad/footprints"

# Coordinates are in the Raspberry Pi's frame: (0, 0) is the corner of a standard
# HAT next to GPIO pin 1, so the socket and the flex slot keep their HAT positions.
# The board extends past that HAT outline to the left and top (into open space
# beside the Pi) and a little to the bottom; not to the right, where the Pi's
# USB and Ethernet sockets stand higher than the board.
X0, Y0, X1, Y1 = -21.5, -64.5, 65.0, 29.5
SLOT_X, SLOT_Y = 45.0, 56.0 - 11.5 - 17.0      # flex slot: HAT position, open to the bottom edge
HAS_SLOT = False                               # the board ends above the flex connector: no slot
OX, OY = 100.0, 100.0          # Pi frame origin on the KiCad page
mm = pcbnew.FromMM


def P(x, y):
    return pcbnew.VECTOR2I(mm(OX + x), mm(OY + y))


def netlist():
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "n.net")
        subprocess.run(["kicad-cli", "sch", "export", "netlist", "-o", out, SCH],
                       check=True, capture_output=True)
        s = open(out).read()
    comps = {}
    for m in re.finditer(r'\(comp \(ref "([^"]+)"\)\s*\(value "([^"]*)"\)\s*\(footprint "([^"]*)"\)'
                         r'.*?\(sheetpath \(names "[^"]*"\) \(tstamps "([^"]*)"\)\)\s*\(tstamps "([^"]+)"[^)]*\)', s, re.S):
        comps[m.group(1)] = {"value": m.group(2), "fp": m.group(3),
                             "path": m.group(4) + m.group(5),
                             "dnp": '(property (name "dnp")' in m.group(0)}
    nets = {}
    for m in re.finditer(r'\(net \(code "\d+"\) \(name "([^"]*)"\)(.*?)\)\s*(?=\(net |\)\s*\)\s*$)', s, re.S):
        for ref, pin in re.findall(r'\(node \(ref "([^"]+)"\) \(pin "([^"]+)"', m.group(2)):
            nets[(ref, pin)] = m.group(1)
    return comps, nets


def edge(board, shape):
    shape.SetLayer(pcbnew.Edge_Cuts)
    shape.SetWidth(mm(0.1))
    board.Add(shape)


def seg(board, a, b):
    s = pcbnew.PCB_SHAPE(board)
    s.SetShape(pcbnew.SHAPE_T_SEGMENT)
    s.SetStart(P(*a))
    s.SetEnd(P(*b))
    edge(board, s)


def arc(board, a, mid, b):
    s = pcbnew.PCB_SHAPE(board)
    s.SetShape(pcbnew.SHAPE_T_ARC)
    s.SetArcGeometry(P(*a), P(*mid), P(*b))
    edge(board, s)


def outline(board):
    r = 3.0
    k = r * (1 - 0.70710678)
    x = SLOT_X
    seg(board, (X0 + r, Y0), (X1 - r, Y0))
    arc(board, (X1 - r, Y0), (X1 - k, Y0 + k), (X1, Y0 + r))
    seg(board, (X1, Y0 + r), (X1, Y1 - r))
    arc(board, (X1, Y1 - r), (X1 - k, Y1 - k), (X1 - r, Y1))
    if HAS_SLOT:
        # flex slot: 2 mm wide, from its HAT position open to the bottom edge, so
        # the board slides over a connected ribbon cable
        seg(board, (X1 - r, Y1), (x + 1, Y1))
        seg(board, (x + 1, Y1), (x + 1, SLOT_Y + 1))
        arc(board, (x + 1, SLOT_Y + 1), (x, SLOT_Y), (x - 1, SLOT_Y + 1))
        seg(board, (x - 1, SLOT_Y + 1), (x - 1, Y1))
        seg(board, (x - 1, Y1), (X0 + r, Y1))
    else:
        # the board ends above the flex connector: the cable passes the bottom edge
        seg(board, (X1 - r, Y1), (X0 + r, Y1))
    arc(board, (X0 + r, Y1), (X0 + k, Y1 - k), (X0, Y1 - r))
    seg(board, (X0, Y1 - r), (X0, Y0 + r))
    arc(board, (X0, Y0 + r), (X0 + k, Y0 + k), (X0 + r, Y0))

def text(board, s, x, y, layer=pcbnew.F_SilkS, size=1.0, angle=0, justify=None, thickness=None):
    t = pcbnew.PCB_TEXT(board)
    t.SetText(s)
    t.SetPosition(P(x, y))
    t.SetLayer(layer)
    t.SetTextAngleDegrees(angle)
    t.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
    t.SetTextThickness(mm(thickness if thickness else size * 0.15))
    if justify == "left":
        t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_LEFT)
    elif justify == "right":
        t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_RIGHT)
    if layer == pcbnew.B_SilkS:
        t.SetMirrored(True)
    board.Add(t)


def load(fpid):
    lib, name = fpid.split(":")
    fp = pcbnew.FootprintLoad(os.path.join(FPLIB, lib + ".pretty"), name)
    if fp is None:
        raise SystemExit(f"footprint {fpid} not found")
    fp.SetFPID(pcbnew.LIB_ID(lib, name))   # the library name the symbol gives
    return fp


def pad_pos(fp, num):
    for p in fp.Pads():
        if p.GetNumber() == num:
            v = p.GetPosition()
            return (pcbnew.ToMM(v.x) - OX, pcbnew.ToMM(v.y) - OY)
    raise KeyError(num)


def place(fp, x, y, rot=0.0, bottom=False):
    fp.SetPosition(P(x, y))
    fp.SetOrientationDegrees(rot)
    if bottom and not fp.IsFlipped():
        fp.Flip(fp.GetPosition(), False)


def place_pi_socket(fp):
    """Pad 1 at (8.37, 4.77), pad 2 on the board edge side, pad 3 to the right."""
    want1, want2, want3 = (8.37, 4.77), (8.37, 2.23), (10.91, 4.77)
    for bottom in (True,):
        for rot in (0, 90, 180, 270):
            place(fp, 0, 0, rot, bottom)
            p1 = pad_pos(fp, "1")
            fp.Move(P(want1[0] - p1[0] - 0, want1[1] - p1[1] - 0) - P(0, 0))
            p2, p3 = pad_pos(fp, "2"), pad_pos(fp, "3")
            if abs(p2[0] - want2[0]) < 0.01 and abs(p2[1] - want2[1]) < 0.01 and \
               abs(p3[0] - want3[0]) < 0.01 and abs(p3[1] - want3[1]) < 0.01:
                return
            if fp.IsFlipped():
                fp.Flip(fp.GetPosition(), False)
    raise SystemExit("no orientation puts the GPIO socket's pads where the HAT needs them")


# Key cells: one matrix row of one keyboard half each, all ten the same, all
# parts on the top side. Each half's five cells stand in a column, so a column
# line is a straight bus down to that half's connector at the bottom edge.
CELL_X = {"L": -7.0, "R": 32.0}              # centre of the optocoupler pair per half
CELL_Y = [-48.5 + 11.0 * r for r in range(5)]  # cell centre y per row: row 1 next to the connectors
CELL_H = 11.0                                # cell pitch = cell height
OPTO_DX = 6.0                                # optocouplers at -6 and +6, 1 mm apart
STRIP_DX = 12.5                              # the parts strip right of the pair: +12.5 .. +21.5
VIA_ROW_DY = -1.85                           # vias of the anode/cathode pins, under the body
EMIT_DY = 4.29                               # emitter vias, just outside the pad row
ROW_DY = 1.9                                 # the row line, under the body
# In2 lanes of rows 1-5 up to the connector, at the
# midpoints between the via-row vias, so they pass every cell straight (x from
# the cell centre)
ROW_LANES = [-8.54, -6.0, -3.46, 0.0, 3.46]      # rows 1-5
# B.Cu lanes right of the shift register: its shared lines, and the data chain in
# pieces from one chip's QH' (below the chip) down to the next chip's SER
CTRL_LANES = {"/SR_OE_N": 22.5, "/SR_LATCH": 23.25, "/SR_CLK": 24.0, "+3V3": 24.8}
CHAIN_LANE = 26.1
# the shift register's right-hand pins fan out to a 0.8 mm pitch (y from the cell
# centre), each to a via: QA's goes under the chip to its resistor, SER's on the
# chain lane, the others on their lanes; QH' leaves below the chip at QH_Y
SR_FAN = {"15": -1.9, "14": -1.1, "13": -0.3, "12": 0.5, "11": 1.3, "10": 2.1}
QA_VIA_X, QA_BOTTOM_Y, QB_Y, QH_Y = 21.7, -2.9, -2.35, 2.9
# the anode lines: from each anode pad down under the body to its level, across
# to the strip, then fanned out to its resistor (levels from the cell centre;
# the anode nearest the strip takes the top level, so no two lines cross)
ANODE_TOP, ANODE_PITCH = -1.3, 0.37
FAN_X0, FAN_X1 = 11.0, 14.0
SR_ROT, RN_ROT = 0, 180                      # outputs QC-QH face the arrays, anode pads face left


def layout():
    """ref -> (x, y, rotation, bottom); every part on the top side.

    A cell is 33 x 11 mm: the two LTV-247 side by side, 1 mm apart, turned so
    pins 1-8 (anodes and cathodes) face up, then a 9 mm strip with the two
    resistor arrays, the 74HC595BQ and the chip's capacitor. Chips 0-4 are the left
    half's rows 1-5, chips 5-9 the right half's. The cells stand above the GPIO
    socket, the keyboard headers on the top edge; the HAT area below holds the
    debug ports, the ADC, the RUN/BOOTSEL drivers and the light switch."""
    pos = {}
    for side, half in enumerate("LR"):
        cx = CELL_X[half]
        sx = cx + STRIP_DX
        for r, cy in enumerate(CELL_Y):
            # columns 1-4 next to the strip, columns 5-8 outside
            pos[f"U{11 + 10 * side + 2 * r}"] = (cx + OPTO_DX, cy, 270, False)
            pos[f"U{12 + 10 * side + 2 * r}"] = (cx - OPTO_DX, cy, 270, False)
            pos[f"RN{1 + 10 * side + 2 * r}"] = (sx + 2.5, cy - 1.25, RN_ROT, False)
            pos[f"RN{2 + 10 * side + 2 * r}"] = (sx + 2.5, cy + 1.25, RN_ROT, False)
            pos[f"U{1 + 5 * side + r}"] = (sx + 6.3, cy, SR_ROT, False)
            pos[f"C{6 + 5 * side + r}"] = (sx + 6.3, cy - 3.75, 180, False)   # +3V3 pad right
    # in a band under the GPIO socket, three rows: the RUN/BOOTSEL drivers (Q1-Q4,
    # R1-R8, C2-C5), C1, the SR_OE_N pull-up R11 and the light switch; the debug
    # switches and the ADC; the debug headers along the bottom edge
    for i in range(4):
        bx, by = -16.5 + 9.5 * i, 10.5
        pos[f"R{2 * i + 1}"] = (bx, by, 90, False)
        pos[f"R{2 * i + 2}"] = (bx + 1.7, by, 90, False)
        pos[f"Q{i + 1}"] = (bx + 4.4, by, 0, False)
    # the capacitor jumpers J8-J11 right of the ADC, each with its capacitor
    # (C2-C5) on the jumper's pin 2 side
    for i in range(4):
        jy = 9.0 + 3.6 * i
        pos[f"J{8 + i}"] = (56.5, jy, 90, False)
        pos[f"C{i + 2}"] = (62.0, jy, 90, False)
    # test pads in the free strip right of the right half's row 5 cell
    for i in range(3):
        pos[f"TP{i + 1}"] = (61.0, -8.0 + 2.5 * i, 0, False)
    pos["C1"] = (25.0, 10.5, 0, False)
    pos["R11"] = (28.5, 10.5, 0, False)
    # the light switch below its pads, at the GPIO socket's 5 V end
    pos["R9"] = (0.5, 5.8, 0, False)
    pos["R10"] = (0.5, 7.5, 0, False)
    pos["Q5"] = (4.5, 6.6, 0, False)
    pos["U31"] = (-8.0, 16.2, 90, False)
    pos["C16"] = (-1.5, 16.2, 90, False)
    pos["U32"] = (18.0, 16.2, 90, False)
    pos["C17"] = (24.5, 16.2, 90, False)
    pos["R12"] = (27.0, 16.2, 90, False)
    pos["U33"] = (40.0, 15.5, 0, False)
    pos["C22"] = (44.5, 15.5, 0, False)
    for i in range(4):
        pos[f"C{18 + i}"] = (35.5 + 3.4 * i, 19.0, 0, False)
    for i in range(8):
        pos[f"R{13 + i}"] = (36.0 + 1.8 * i, 22.3, 90, False)
    return pos

def save(path, board):
    """pcbnew.SaveBoard, stopping when KiCad reports a failed write."""
    if not pcbnew.SaveBoard(path, board):
        raise SystemExit(f"KiCad could not save {path}")


def project_rules(path=None):
    """SaveBoard rewrites rig_hat.kicad_pro: put the rules and net classes back.
    A standard 2-layer process (JLCPCB): 0.2 mm tracks, 0.15 mm clearance,
    0.6/0.3 mm vias; GND, +3V3, +5V and the light current get 0.4 mm."""
    path = path or PRO
    pro = json.load(open(path))
    rules = pro.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
    rules.update({"min_clearance": 0.15, "min_track_width": 0.15, "min_via_diameter": 0.5,
                  "min_through_hole_diameter": 0.3, "min_copper_edge_clearance": EDGE_CLEAR,
                  "min_hole_to_hole": 0.25})
    ns = pro.setdefault("net_settings", {})
    base = next((c for c in ns.get("classes", []) if c.get("name") == "Default"), {})
    default = dict(base, name="Default", clearance=0.15, track_width=0.2,
                   via_diameter=0.6, via_drill=0.3)
    power = dict(default, name="Power", track_width=0.4, via_diameter=0.8, via_drill=0.4,
                 priority=0)
    ns["classes"] = [default, power]
    ns["netclass_patterns"] = [{"netclass": "Power", "pattern": n}
                               for n in ("GND", "+3V3", "+5V", "/LIGHT_K")]
    json.dump(pro, open(path, "w"), indent=2)


def _children(text, start):
    """(start, end) of each top-level child of the list that opens at text[start]."""
    out, depth, i, quoted, begin = [], 0, start, False, None
    while i < len(text):
        ch = text[i]
        if quoted:
            if ch == "\\":
                i += 1
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted = True
        elif ch == "(":
            depth += 1
            if depth == 2:
                begin = i
        elif ch == ")":
            depth -= 1
            if depth == 1:
                out.append((begin, i + 1))
            if depth == 0:
                return out, i
        i += 1
    raise ValueError("unbalanced")


def stable_uuids(path=None):
    """KiCad gives every board item a random uuid and saves the items ordered by
    it. Order the footprints by reference and the drawings by their text, then
    number the uuids, so the same script writes the same file. The footprints'
    links to the schematic are (path ...) entries and stay as they are."""
    import uuid
    path = path or PCB
    ns = uuid.UUID("6f3c2a1e-6c1b-4d55-9a0e-3b2f6d1c0a02")
    text_ = open(path).read()
    kids, close = _children(text_, text_.index("("))
    items = [text_[a:b] for a, b in kids]
    strip = lambda t: re.sub(r'\(uuid "[0-9a-f-]{36}"\)', "", t)

    def key(t):
        head = re.match(r"\((\w+)", t).group(1)
        if head == "footprint":
            ref = re.search(r'\(property "Reference" "([^"]+)"', t).group(1)
            m = re.match(r"([A-Z]+)(\d+)$", ref)
            return (1, "footprint", m.group(1) if m else ref, int(m.group(2)) if m else 0, "")
        if head.startswith("gr_") or head in ("segment", "via", "arc"):
            return (2, head, "", 0, strip(t))
        return (0, "", "", 0, "")      # header items keep their order (stable sort)
    items.sort(key=key)
    n = [0]

    def repl(m):
        n[0] += 1
        return f'(uuid "{uuid.uuid5(ns, str(n[0]))}")'
    body = "\n\t".join(re.sub(r'\(uuid "[0-9a-f-]{36}"\)', repl, t) for t in items)
    open(path, "w").write(text_[:kids[0][0]] + body + "\n" + text_[close:])

VIA_D, VIA_DRILL, FAN_W = 0.6, 0.3, 0.3     # fan-out via and track, mm
CLEAR = 0.2                                  # a little above the 0.15 mm rule
EDGE_CLEAR = 1.5                             # copper to board edge (rule and fan-out)


def _in_board(x, y, margin):
    """True when (x, y) keeps margin from the outline, the corners and the slot."""
    if not (X0 + margin <= x <= X1 - margin and Y0 + margin <= y <= Y1 - margin):
        return False
    for cx, cy in ((X0 + 3, Y0 + 3), (X1 - 3, Y0 + 3), (X0 + 3, Y1 - 3), (X1 - 3, Y1 - 3)):
        outside_x = x < cx if cx < (X0 + X1) / 2 else x > cx
        outside_y = y < cy if cy < (Y0 + Y1) / 2 else y > cy
        if outside_x and outside_y and math.dist((x, y), (cx, cy)) > 3.0 - margin:
            return False
    if HAS_SLOT and SLOT_X - 1 - margin < x < SLOT_X + 1 + margin and y > SLOT_Y - margin:
        return False
    return True

def _track(board, a, b, net, layer, w):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(P(*a))
    t.SetEnd(P(*b))
    t.SetWidth(mm(w))
    t.SetLayer(layer)
    t.SetNet(net)
    board.Add(t)


def _via(board, c, net):
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(P(*c))
    v.SetWidth(mm(VIA_D))
    v.SetDrill(mm(VIA_DRILL))
    v.SetNet(net)
    board.Add(v)


def _pads(fp):
    out = {}
    for p in fp.Pads():
        v = p.GetPosition()
        out[p.GetNetname()] = (pcbnew.ToMM(v.x) - OX, pcbnew.ToMM(v.y) - OY, p)
    return out


def strip_lines(board, fps, side, r, cx, cy, anodes, done):
    """The LED lines of one cell, all on F.Cu: each anode down under the
    optocoupler body to its level, across to the strip and stepped at 45 deg to its
    resistor; the shift register's outputs QC-QH straight across to the arrays
    (a short step where the pads do not line up), QB over the top of the chip,
    QA under it on B.Cu; the chip's right-hand pins to their lanes, QH' to the
    chain lane, VCC to the capacitor and the +3V3 lane."""
    arrays = {**_pads(fps[f"RN{1 + 10 * side + 2 * r}"]), **_pads(fps[f"RN{2 + 10 * side + 2 * r}"])}
    lines = []
    for k, (x, y, net) in enumerate(sorted(anodes, key=lambda a: -a[0])):
        px, py, pad = arrays[net.GetNetname()]
        lines.append((k, x, y, net, cy + ANODE_TOP + ANODE_PITCH * k, px, py, pad))
    # each line steps to its pad's height at 45 deg; the steps are staggered so a
    # line steps only after its neighbour on that side has finished: the lines
    # going up from the top line down, the lines going down from the bottom line up
    start = {}
    for group in (sorted([l for l in lines if l[6] < l[4]], key=lambda l: l[0]),
                  sorted([l for l in lines if l[6] >= l[4]], key=lambda l: -l[0])):
        sx = cx + FAN_X0
        for l in group:
            start[l[0]] = sx
            sx += abs(l[6] - l[4]) + 0.15
            assert sx < l[5] - 0.3, "anode fan does not fit"
    for k, x, y, net, lvl, px, py, pad in lines:
        s0 = start[k]
        pts = [(x, y), (x, lvl), (s0, lvl), (s0 + abs(py - lvl), py), (px, py)]
        for a, b in zip(pts, pts[1:]):
            if a != b:
                _track(board, a, b, net, pcbnew.F_Cu, 0.2)
        done.add((pad.GetParentFootprint().GetReference(), pad.GetNumber()))
    sr = _pads(fps[f"U{1 + 5 * side + r}"])
    for name, (qx, qy, qpad) in sr.items():
        m = re.match(r"/Q_[LR]\d_(\d)$", name)
        if not m or int(m.group(1)) < 3:
            continue
        px, py, pad = arrays[name]
        pts = [(qx, qy), (qx - 0.45, qy), (qx - 0.45 - abs(py - qy), py), (px, py)]
        for a, b in zip(pts, pts[1:]):
            if a != b:
                _track(board, a, b, pad.GetNet(), pcbnew.F_Cu, 0.2)

    def line(pts, net, layer=pcbnew.F_Cu, w=0.2):
        for a, b in zip(pts, pts[1:]):
            if a != b:
                _track(board, a, b, net, layer, w)

    pin = {p.GetNumber(): (pcbnew.ToMM(p.GetPosition().x) - OX, pcbnew.ToMM(p.GetPosition().y) - OY, p)
           for p in fps[f"U{1 + 5 * side + r}"].Pads()}
    dest = {"15": cx + QA_VIA_X, "14": cx + CHAIN_LANE, "13": cx + CTRL_LANES["/SR_OE_N"],
            "12": cx + CTRL_LANES["/SR_LATCH"], "11": cx + CTRL_LANES["/SR_CLK"],
            "10": cx + CTRL_LANES["+3V3"]}
    for num, fy in SR_FAN.items():
        x, y, p = pin[num]
        line([(x, y), (x + 0.5, y), (x + 0.5 + abs(cy + fy - y), cy + fy), (dest[num], cy + fy)], p.GetNet())
        _via(board, (dest[num], cy + fy), p.GetNet())
    # QA: under the chip on B.Cu to a via above its resistor
    x, y, p = pin["15"]
    qx, qy, qpad = arrays[p.GetNetname()]
    line([(cx + QA_VIA_X, cy + SR_FAN["15"]), (cx + QA_VIA_X - 1.0, cy + QA_BOTTOM_Y),
          (qx, cy + QA_BOTTOM_Y)], p.GetNet(), pcbnew.B_Cu)
    _via(board, (qx, cy + QA_BOTTOM_Y), p.GetNet())
    line([(qx, cy + QA_BOTTOM_Y), (qx, qy)], p.GetNet())
    # QB: over the top of the chip
    x, y, p = pin["1"]
    qx, qy, qpad = arrays[p.GetNetname()]
    line([(x, y), (x, cy + QB_Y), (qx + 0.5 + abs(qy - cy - QB_Y), cy + QB_Y), (qx + 0.5, qy), (qx, qy)], p.GetNet())
    # QH': below the chip to the chain lane (the last chip's QH' is not used)
    x, y, p = pin["9"]
    if not p.GetNetname().startswith("unconnected"):
        line([(x, y), (x, cy + QH_Y - 0.85), (x + 0.85, cy + QH_Y), (cx + CHAIN_LANE, cy + QH_Y)], p.GetNet())
        _via(board, (cx + CHAIN_LANE, cy + QH_Y), p.GetNet())
    # VCC: to the capacitor, and the capacitor to the +3V3 lane
    x, y, p = pin["16"]
    cap = {q.GetNetname(): q for q in fps[f"C{6 + 5 * side + r}"].Pads()}["+3V3"]
    kx, ky = pcbnew.ToMM(cap.GetPosition().x) - OX, pcbnew.ToMM(cap.GetPosition().y) - OY
    line([(x, y), (x, ky + 0.6 + abs(kx - x)), (kx, ky + 0.6), (kx, ky)], p.GetNet(), w=0.3)
    line([(kx, ky), (cx + CTRL_LANES["+3V3"], ky)], p.GetNet(), w=0.3)
    _via(board, (cx + CTRL_LANES["+3V3"], ky), p.GetNet())


def cell_copper(board, netobj):
    """The copper that is the same in every key cell, drawn from the pad positions:
    a via under the body for each cathode (to the In1 plane), the anode and
    output lines of strip_lines(), a via outside the
    pad row for each emitter, the collectors joined by the row line under the
    body, every row taken up to the connector end on an In2 lane, and the column
    buses on In2 from the connector end to row 5's emitter, stepping around
    every via row.
    Returns the (ref, pad) of the pads it connected."""
    done = set()
    fps = {f.GetReference(): f for f in board.GetFootprints()}
    gnd = netobj["GND"]
    # row 1 is next to the connectors (top); the data chain runs down from row 1
    assert CELL_Y[-1] > CELL_Y[0]
    conn_end = CELL_Y[0] - CELL_H / 2                   # the column's connector end
    lane_end = CELL_Y[-1] + CELL_H / 2                  # the column's far end
    for side, half in enumerate("LR"):
        cx = CELL_X[half]
        emitters = {}                                   # x -> (net, [y of each row's via])
        for r, cy in enumerate(CELL_Y):
            row_x = []
            row_net = None
            anodes = []
            for k in (0, 1):
                fp = fps[f"U{11 + 10 * side + 2 * r + k}"]
                for p in fp.Pads():
                    v = p.GetPosition()
                    x, y = pcbnew.ToMM(v.x) - OX, pcbnew.ToMM(v.y) - OY
                    net = p.GetNet()
                    name = net.GetNetname()
                    if y < cy and net.GetNetCode() != gnd.GetNetCode():
                        anodes.append((x, y, net))
                    elif y < cy:                        # cathode: a via to the In1 plane
                        _track(board, (x, y), (x, cy + VIA_ROW_DY), net, pcbnew.F_Cu, FAN_W)
                        _via(board, (x, cy + VIA_ROW_DY), net)
                    elif "_COL" in name:                # emitter
                        _track(board, (x, y), (x, cy + EMIT_DY), net, pcbnew.F_Cu, 0.2)
                        _via(board, (x, cy + EMIT_DY), net)
                        emitters.setdefault(round(x - cx, 3), (net, []))[1].append(cy + EMIT_DY)
                    else:                               # collector
                        _track(board, (x, y), (x, cy + ROW_DY), net, pcbnew.F_Cu, 0.2)
                        row_x.append(x)
                        row_net = net
                    done.add((fp.GetReference(), p.GetNumber()))
            left = min(row_x)
            lx = cx + ROW_LANES[r]                      # a lane up to the connector
            left = min(left, lx)
            _via(board, (lx, cy + ROW_DY), row_net)
            _track(board, (lx, cy + ROW_DY), (lx, conn_end), row_net, pcbnew.In2_Cu, 0.2)
            _track(board, (left, cy + ROW_DY), (max(row_x), cy + ROW_DY), row_net, pcbnew.F_Cu, 0.2)
            strip_lines(board, fps, side, r, cx, cy, anodes, done)
        lo, hi = min(CELL_Y) - CELL_H / 2, max(CELL_Y) + CELL_H / 2
        for name, dx in CTRL_LANES.items():
            _track(board, (cx + dx, lo), (cx + dx, hi), netobj[name], pcbnew.B_Cu,
                   0.3 if name == "+3V3" else 0.2)
        x = cx + CHAIN_LANE
        for r, cy in enumerate(CELL_Y):
            sr = fps[f"U{1 + 5 * side + r}"]
            pin = {p.GetNumber(): p.GetNet() for p in sr.Pads()}
            if r == 0:                                  # SER of the column's first chip
                _track(board, (x, conn_end), (x, cy + SR_FAN["14"]), pin["14"], pcbnew.B_Cu, 0.2)
            if r + 1 < len(CELL_Y):                     # QH' down to the next chip's SER
                _track(board, (x, cy + QH_Y), (x, CELL_Y[r + 1] + SR_FAN["14"]), pin["9"], pcbnew.B_Cu, 0.2)
        for dx, (net, ys) in sorted(emitters.items()):
            x = cx + dx
            ys = [conn_end] + sorted(ys)                # from the connector end to row 5
            pts = [(x, ys[0])]
            for ya, yb in zip(ys, ys[1:]):
                # the anode/cathode vias of the row in between: step half a pin
                vy = next(cy + VIA_ROW_DY for cy in CELL_Y if ya < cy + VIA_ROW_DY < yb)
                pts += [(x, vy - 1.5), (x + 0.635, vy - 0.865), (x + 0.635, vy + 0.865), (x, vy + 1.5), (x, yb)]
            for a, b in zip(pts, pts[1:]):
                if a != b:
                    _track(board, a, b, net, pcbnew.In2_Cu, 0.2)
    return done


def gnd_fanout(board, gnd, done=frozenset()):
    """A short track and a via to the In1 GND plane for every SMD pad on GND.
    Each via is placed where it clears the copper of other nets on both sides,
    the other vias and the board edge; the first free spot wins: outward from
    the footprint first, then inward (under SOP bodies there is room), then
    sideways. Returns the pads that found no spot."""
    obstacles = []          # (x0, y0, x1, y1, netcode, layers) of every pad
    for fp in board.GetFootprints():
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            obstacles.append((pcbnew.ToMM(bb.GetX()) - OX, pcbnew.ToMM(bb.GetY()) - OY,
                              pcbnew.ToMM(bb.GetRight()) - OX, pcbnew.ToMM(bb.GetBottom()) - OY,
                              p.GetNetCode(), p))
    vias, missed = [], []
    # the cell copper already on the board: its tracks (by bounding box) and vias
    for t in board.GetTracks():
        bb = t.GetBoundingBox()
        obstacles.append((pcbnew.ToMM(bb.GetX()) - OX, pcbnew.ToMM(bb.GetY()) - OY,
                          pcbnew.ToMM(bb.GetRight()) - OX, pcbnew.ToMM(bb.GetBottom()) - OY,
                          t.GetNetCode(), t))
        if t.GetClass() == "PCB_VIA":
            vias.append((pcbnew.ToMM(t.GetPosition().x) - OX, pcbnew.ToMM(t.GetPosition().y) - OY))

    def clear_point(x, y, r, net, layer=None):
        for x0, y0, x1, y1, nc, pad in obstacles:
            if nc == net:
                continue
            if layer is not None and not pad.IsOnLayer(layer):
                continue
            dx = max(x0 - x, 0, x - x1)
            dy = max(y0 - y, 0, y - y1)
            if math.hypot(dx, dy) < r:
                return False
        return True

    for fp in sorted(board.GetFootprints(), key=lambda f: f.GetReference()):
        fc = fp.GetPosition()
        fx, fy = pcbnew.ToMM(fc.x) - OX, pcbnew.ToMM(fc.y) - OY
        for p in sorted(fp.Pads(), key=lambda q: q.GetNumber()):
            if p.GetNetCode() != gnd.GetNetCode() or p.GetAttribute() != pcbnew.PAD_ATTRIB_SMD:
                continue
            if (fp.GetReference(), p.GetNumber()) in done:
                continue
            pc = p.GetPosition()
            px, py = pcbnew.ToMM(pc.x) - OX, pcbnew.ToMM(pc.y) - OY
            layer = pcbnew.B_Cu if p.IsOnLayer(pcbnew.B_Cu) else pcbnew.F_Cu
            bb = p.GetBoundingBox()
            half = max(pcbnew.ToMM(bb.GetWidth()), pcbnew.ToMM(bb.GetHeight())) / 2
            ox, oy = px - fx, py - fy
            n = math.hypot(ox, oy) or 1.0
            ux, uy = ox / n, oy / n
            # snap the outward direction to the nearest axis: tracks stay straight
            ux, uy = (math.copysign(1, ux), 0.0) if abs(ux) >= abs(uy) else (0.0, math.copysign(1, uy))
            dirs = [(ux, uy), (-ux, -uy), (uy, ux), (-uy, -ux)]
            placed = False
            for dx, dy in dirs:
                for k in range(8):
                    d = half + VIA_D / 2 + CLEAR + 0.25 * k
                    vx, vy = px + dx * d, py + dy * d
                    if not _in_board(vx, vy, VIA_D / 2 + EDGE_CLEAR + 0.05):
                        continue
                    if any(math.dist((vx, vy), v) < VIA_D + 0.3 for v in vias):
                        continue
                    if not clear_point(vx, vy, VIA_D / 2 + CLEAR, gnd.GetNetCode()):
                        continue
                    steps = [(px + (vx - px) * t / 6, py + (vy - py) * t / 6) for t in range(1, 6)]
                    if not all(clear_point(sx, sy, FAN_W / 2 + CLEAR, gnd.GetNetCode(), layer)
                               for sx, sy in steps):
                        continue
                    t = pcbnew.PCB_TRACK(board)
                    t.SetStart(P(px, py))
                    t.SetEnd(P(vx, vy))
                    t.SetWidth(mm(FAN_W))
                    t.SetLayer(layer)
                    t.SetNet(gnd)
                    board.Add(t)
                    v = pcbnew.PCB_VIA(board)
                    v.SetPosition(P(vx, vy))
                    v.SetWidth(mm(VIA_D))
                    v.SetDrill(mm(VIA_DRILL))
                    v.SetNet(gnd)
                    board.Add(v)
                    vias.append((vx, vy))
                    placed = True
                    break
                if placed:
                    break
            if not placed:
                missed.append((fp, p, px, py, layer))
    # fallback: a short track to the nearest GND pad on the same side that has
    # its via (the QFN shift registers' pin 8 reaches their capacitor this way)
    left = []
    gpads = [(q, pcbnew.ToMM(q.GetPosition().x) - OX, pcbnew.ToMM(q.GetPosition().y) - OY,
              (f.GetReference(), q.GetNumber()))
             for f in board.GetFootprints() for q in f.Pads()
             if q.GetNetCode() == gnd.GetNetCode() and q.GetAttribute() == pcbnew.PAD_ATTRIB_SMD]
    fanned = {(m[0].GetReference(), m[1].GetNumber()) for m in missed}
    for fp, p, px, py, layer in missed:
        # an L-shaped 0.2 mm track: straight out of the pad first (between its
        # neighbours), then over to the target pad
        w, cl = 0.2, 0.16
        fc = fp.GetPosition()
        ox, oy = px - (pcbnew.ToMM(fc.x) - OX), py - (pcbnew.ToMM(fc.y) - OY)
        ux, uy = (math.copysign(1, ox), 0.0) if abs(ox) >= abs(oy) else (0.0, math.copysign(1, oy))
        path = None
        for q, qx, qy, key in sorted(gpads, key=lambda g: math.dist((px, py), (g[1], g[2]))):
            # a pad that has its own via, on the same side, within 3 mm
            if key in fanned or not q.IsOnLayer(layer) or math.dist((px, py), (qx, qy)) > 3.0:
                continue
            for out in (0.5, 0.7, 0.9, 1.1):
                cx, cy = px + ux * out, py + uy * out
                pts = [(px + (cx - px) * t / 6, py + (cy - py) * t / 6) for t in range(2, 7)] + \
                      [(cx + (qx - cx) * t / 10, cy + (qy - cy) * t / 10) for t in range(1, 9)]
                if all(clear_point(sx, sy, w / 2 + cl, gnd.GetNetCode(), layer) for sx, sy in pts):
                    path = [(px, py), (cx, cy), (qx, qy)]
                    break
            if path:
                break
        if path is None:
            left.append(f"{fp.GetReference()}.{p.GetNumber()}")
            continue
        for a, b in zip(path, path[1:]):
            t = pcbnew.PCB_TRACK(board)
            t.SetStart(P(*a))
            t.SetEnd(P(*b))
            t.SetWidth(mm(w))
            t.SetLayer(layer)
            t.SetNet(gnd)
            board.Add(t)
    return len(vias), left


def gnd_plane(board, gnd):
    """A GND zone over the whole board on In1.Cu, filled. The slot and the
    board edge keep their clearance through the zone's edge-clearance rule."""
    z = pcbnew.ZONE(board)
    z.SetLayer(pcbnew.In1_Cu)
    z.SetNet(gnd)
    z.SetZoneName("GND plane")
    ol = z.Outline()
    ol.NewOutline()
    for x, y in ((X0, Y0), (X1, Y0), (X1, Y1), (X0, Y1)):
        ol.Append(mm(OX + x), mm(OY + y))
    z.SetMinThickness(mm(0.2))
    z.SetLocalClearance(mm(0.3))
    # narrow thermal reliefs: the GPIO socket's GND pins sit 2.54 mm from their
    # neighbours, too close for the default spokes; reliefs keep them hand-solderable
    z.SetThermalReliefGap(mm(0.25))
    z.SetThermalReliefSpokeWidth(mm(0.3))
    board.Add(z)


def fill_zones(path=None):
    """Fill the zones on the saved board: the filler needs a board loaded from
    disk with its project and connectivity (it crashes on a board built in memory)."""
    path = path or PCB
    b = pcbnew.LoadBoard(path)
    b.BuildConnectivity()
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    save(path, b)


def main():
    comps, nets = netlist()
    board = pcbnew.BOARD()
    # 4 layers: F.Cu and B.Cu carry the parts and signals, In1.Cu is a solid GND
    # plane, In2.Cu carries signals and the +3V3 tracks
    board.SetCopperLayerCount(4)
    board.SetLayerName(pcbnew.In1_Cu, "In1.GND")
    board.SetLayerType(pcbnew.In1_Cu, pcbnew.LT_POWER)
    board.SetLayerName(pcbnew.In2_Cu, "In2.Sig")
    outline(board)
    # the design rules and net classes are in rig_hat.kicad_pro

    netobj = {}
    for name in sorted(set(nets.values())):
        n = pcbnew.NETINFO_ITEM(board, name)
        board.Add(n)
        netobj[name] = n

    pos = layout()
    # connectors, centred on their pads: the keyboard headers below their half's
    # cells, the debug headers along the bottom edge, the light connector at the top
    centred = {"J3": (CELL_X["L"], -58.3, 270), "J4": (CELL_X["R"], -58.3, 270),
               "J5": (-4.8, 24.8, 90), "J6": (21.95, 24.8, 90), "J2": (-1.2, 2.23, 180),
               "J7": (-13.0, 4.3, 0)}   # the light pads J2 centred between J7 and J1
    holes = {}

    for ref, c in sorted(comps.items()):
        if not c["fp"]:
            continue
        fp = load(c["fp"])
        fp.SetReference(ref)
        fp.SetValue(c["value"])
        fp.SetPath(pcbnew.KIID_PATH(c["path"]))
        fp.SetDNP(c["dnp"])
        board.Add(fp)
        for pad in fp.Pads():
            net = nets.get((ref, pad.GetNumber()))
            if net and net in netobj:
                pad.SetNet(netobj[net])
        if ref == "J1":
            place_pi_socket(fp)
            fp.Reference().SetPosition(P(32.5, 7.4))   # clear of the light pads
        elif ref in centred:
            x, y, rot = centred[ref]
            place(fp, x, y, rot)
            pts = [p.GetPosition() for p in fp.Pads()]
            cx = sum(v.x for v in pts) / len(pts)
            cy = sum(v.y for v in pts) / len(pts)
            fp.Move(pcbnew.VECTOR2I(int(mm(OX + x) - cx), int(mm(OY + y) - cy)))
        elif ref in holes:
            place(fp, *holes[ref])
        elif ref in pos:
            x, y, rot, bottom = pos[ref]
            place(fp, x, y, rot, bottom)
        else:
            raise SystemExit(f"no position for {ref}")

    # the board is too dense for readable designators: they go to the fab layer,
    # except on the GPIO socket and the keyboard connectors
    for fp in board.GetFootprints():
        if fp.GetReference() not in ("J1", "J3", "J4"):
            fp.Reference().SetLayer(pcbnew.B_Fab if fp.IsFlipped() else pcbnew.F_Fab)
    # the half's name left of its keyboard header, read from the left side
    text(board, "LEFT", CELL_X["L"] - 11.1, -58.3, size=0.8, angle=90)
    text(board, "RIGHT", CELL_X["R"] - 11.1, -58.3, size=0.8, angle=90)
    # the light pads: each pad's use below it
    fp = next(f for f in board.GetFootprints() if f.GetReference() == "J2")
    for p in fp.Pads():
        name = {"+5V": "+5V", "GND": "GND"}.get(p.GetNetname(), "LED-")
        x, y = pcbnew.ToMM(p.GetPosition().x) - OX, pcbnew.ToMM(p.GetPosition().y) - OY
        text(board, name, x, y + 1.8, size=0.8, thickness=0.15)
    # the keyboard headers: each pin's signal next to it, read from its net (the
    # row facing the cells below it, the outer row above it)
    for ref in ("J3", "J4"):
        fp = next(f for f in board.GetFootprints() if f.GetReference() == ref)
        ys = sorted({round(pcbnew.ToMM(p.GetPosition().y), 3) for p in fp.Pads()})
        for p in fp.Pads():
            name = p.GetNetname().lstrip("/")
            name = re.sub(r"^[LR]_", "", name).replace("BOOTSEL", "BOOT")
            if not name or name.startswith("unconnected"):
                name = "NC"
            x, y = pcbnew.ToMM(p.GetPosition().x) - OX, pcbnew.ToMM(p.GetPosition().y) - OY
            outer = round(y + OY, 3) == ys[0]
            text(board, name, x, y + (-1.35 if outer else 1.35), size=0.8, angle=90,
                 justify="left" if outer else "right", thickness=0.15)
    text(board, "DEBUG LEFT", -4.8, 27.3, size=0.8)
    text(board, "DEBUG RIGHT", 21.95, 27.3, size=0.8)
    # the RUN/BOOTSEL header (left column = left half): the left pins' signals
    # left of them, only "R" right of the right half's RUN and BOOTSEL, so the
    # space right of the header stays free for the light pads
    fp = next(f for f in board.GetFootprints() if f.GetReference() == "J7")
    pads = [(pcbnew.ToMM(p.GetPosition().x) - OX, pcbnew.ToMM(p.GetPosition().y) - OY, p) for p in fp.Pads()]
    xl = min(x for x, _y, _p in pads)
    for x, y, p in pads:
        net = p.GetNetname().lstrip("/")
        if abs(x - xl) < 0.01:
            text(board, net.replace("BOOTSEL", "BOOT").replace("_", " "), x - 1.35, y, size=0.8,
                 justify="right", thickness=0.15)
        elif net != "GND":
            text(board, "R", x + 1.35, y, size=0.8, justify="left", thickness=0.15)
    # the capacitor jumpers' names: silk_art.block_labels
    # the debug headers: each pin's signal above it (the keyboard's DBG3 names)
    short = {"RESET": "RST", "SR_CLOCK": "SRCK", "SR_DATA": "SRDA", "SR_LATCH": "SRLA"}
    for ref in ("J5", "J6"):
        fp = next(f for f in board.GetFootprints() if f.GetReference() == ref)
        for p in fp.Pads():
            name = re.sub(r"^/(DBG[LR]_|[LR]_)", "", p.GetNetname()).replace("_IN", "")
            name = short.get(name, name)
            x, y = pcbnew.ToMM(p.GetPosition().x) - OX, pcbnew.ToMM(p.GetPosition().y) - OY
            text(board, name, x, y - 1.35, size=0.8, angle=90, justify="left", thickness=0.15)
    # the Pi outline, the logo, keycaps and the title (after the labels: the
    # outline gives way to them)
    from shapely.geometry import box
    silk_art.draw(board, box(X0, Y0, X1, Y1), CELL_X, CELL_Y)
    done = cell_copper(board, netobj)
    nvias, missed = gnd_fanout(board, netobj["GND"], done)
    print(f"GND fan-out: {nvias} vias in all; no spot for {len(missed)} pads {missed[:12]}")
    if missed:   # a GND pad with neither a via nor a track to the plane
        raise SystemExit(f"GND pads not joined to the plane: {missed}")
    gnd_plane(board, netobj["GND"])
    # all copper drawn here is fixed: a router may connect to it, not move it
    for t in board.GetTracks():
        t.SetLocked(True)
    # the unrouted board goes to build/, so a failed routing run leaves the
    # committed, routed board in place
    os.makedirs(BUILD, exist_ok=True)
    pro = UNROUTED[:-len("kicad_pcb")] + "kicad_pro"
    shutil.copy(PRO, pro)
    save(UNROUTED, board)
    project_rules(pro)
    fill_zones(UNROUTED)
    stable_uuids(UNROUTED)
    project_rules(pro)   # SaveBoard rewrote the project file again
    print("wrote", os.path.abspath(UNROUTED), "(unrouted; route_board.py routes it into rig_hat.kicad_pcb)")


if __name__ == "__main__":
    main()
