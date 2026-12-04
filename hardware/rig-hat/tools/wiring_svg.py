# SPDX-License-Identifier: GPL-2.0-only
"""Wiring diagram of the rig HAT: which HAT pin goes to which keyboard pin.

    python3 tools/wiring_svg.py [rig_hat.kicad_pcb] [wiring.svg]   (run in hardware/rig-hat)

The board outline and the connector pads (position, pin number, net) are read
from the KiCad board, so the drawing follows the board. The keyboard side (the
RP2040 pins of the matrix, the DBG3 pinout) is in KEYBOARD below and in the
README tables."""
import sys
from html import escape

import pcbnew

S = 5.0                     # px per mm
BX, BY = 400, 150           # board top left on the page
W, H = 1240, 960

COLORS = {                  # one color per cable
    "matrix": "#1f6fd1",
    "debug": "#1e9e4a",
    "runboot": "#d9730d",
    "light": "#b8a000",
    "gnd": "#333333",
}

# J3/J4 pin -> keyboard pin (split72 config: columns GP10-GP16, GP3; rows GP18-GP22)
KEYBOARD = {
    "COL1": "GP10", "COL2": "GP11", "COL3": "GP12", "COL4": "GP13",
    "COL5": "GP14", "COL6": "GP15", "COL7": "GP16", "COL8": "GP3",
    "ROW1": "GP18", "ROW2": "GP19", "ROW3": "GP20", "ROW4": "GP21", "ROW5": "GP22",
}

CONNECTORS = {              # reference -> (cable, label)
    "J3": ("matrix", "J3 matrix, left"),
    "J4": ("matrix", "J4 matrix, right"),
    "J5": ("debug", "J5 DBG3, left"),
    "J6": ("debug", "J6 DBG3, right"),
    "J7": ("runboot", "J7 RUN/BOOTSEL"),
    "J2": ("light", "J2 light"),
}


def pads(board):
    out = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if ref in CONNECTORS or ref in ("J8", "J9", "J10", "J11"):
            out[ref] = [(p.GetNumber(), pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y),
                         p.GetNetname().lstrip("/")) for p in fp.Pads()]
    return out


def main(argv):
    pcb = argv[1] if len(argv) > 1 else "rig_hat.kicad_pcb"
    out = argv[2] if len(argv) > 2 else "wiring.svg"
    board = pcbnew.LoadBoard(pcb)
    bb = board.GetBoardEdgesBoundingBox()
    ox, oy = pcbnew.ToMM(bb.GetX()), pcbnew.ToMM(bb.GetY())
    bw, bh = pcbnew.ToMM(bb.GetWidth()), pcbnew.ToMM(bb.GetHeight())

    def xy(x, y):
        return BX + (x - ox) * S, BY + (y - oy) * S

    e = []

    def text(x, y, s, size=14, anchor="start", weight="normal", color="#111"):
        e.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" text-anchor="{anchor}" '
                 f'font-weight="{weight}" fill="{color}">{escape(s)}</text>')

    def rect(x, y, w, h, fill="none", stroke="#111", sw=1.5, rx=0):
        e.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" '
                 f'fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>')

    def line(points, color, sw=4):
        p = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
        e.append(f'<polyline points="{p}" fill="none" stroke="{color}" stroke-width="{sw}" '
                 f'stroke-linejoin="round" stroke-linecap="round"/>')

    text(W / 2, 40, "Rig HAT rev A: wiring", 26, "middle", "bold")
    text(W / 2, 66, "HAT seen from the top, on the Pi's GPIO socket. Each colour is one cable; "
         "the tables give each wire.", 15, "middle")

    # board
    by2 = BY + bh * S
    rect(BX, BY, bw * S, bh * S, "#eef3ea", "#2d5a27", 2.5, 8)
    text(BX + bw * S / 2, by2 + 80, "Rig HAT (Pi GPIO socket J1 on the bottom side)", 14, "middle")

    p = pads(board)
    centers = {}
    for ref, plist in p.items():
        cable = CONNECTORS.get(ref, ("runboot", ""))[0]
        xs = [xy(x, y) for _, x, y, _ in plist]
        x0, x1 = min(a for a, _ in xs) - 8, max(a for a, _ in xs) + 8
        y0, y1 = min(b for _, b in xs) - 8, max(b for _, b in xs) + 8
        rect(x0, y0, x1 - x0, y1 - y0, "#ffffff", COLORS[cable], 2, 3)
        for num, x, y, net in plist:
            px, py = xy(x, y)
            square = num == "1"
            col = COLORS["gnd"] if net == "GND" else COLORS[cable]
            if square:
                rect(px - 4, py - 4, 8, 8, col, col, 1)
            else:
                e.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" fill="{col}"/>')
        centers[ref] = (x0, y0, x1, y1)
        if ref in CONNECTORS:
            lab = CONNECTORS[ref][1]
            ly = y1 + 16 if ref in ("J3", "J4", "J2") else y0 - 8
            text((x0 + x1) / 2, ly, lab, 13, "middle", "bold", COLORS[cable])

    # the halves
    halves = {"left": (20, 150, 330, 700), "right": (W - 330 - 20, 150, 330, 700)}
    for side, (hx, hy, hw, hh) in halves.items():
        rect(hx, hy, hw, hh, "#f7f7f7", "#888", 1.5, 10)
        text(hx + hw / 2, hy + 28, f"{side.capitalize()} keyboard half", 18, "middle", "bold")
    left_edge = halves["left"][0] + halves["left"][2]
    right_edge = halves["right"][0]

    def mid(ref):
        x0, y0, x1, y1 = centers[ref]
        return (x0 + x1) / 2, (y0 + y1) / 2

    # matrix: sideways out of the header
    x0, y0, x1, y1 = centers["J3"]
    line([(x0, mid("J3")[1]), (left_edge, mid("J3")[1])], COLORS["matrix"])
    x0, y0, x1, y1 = centers["J4"]
    line([(x1, mid("J4")[1]), (right_edge, mid("J4")[1])], COLORS["matrix"])
    # debug: down out of the board
    dy = by2 + 45
    x0, y0, x1, y1 = centers["J5"]
    line([(mid("J5")[0], y1), (mid("J5")[0], dy), (left_edge, dy)], COLORS["debug"])
    x0, y0, x1, y1 = centers["J6"]
    line([(mid("J6")[0], y1), (mid("J6")[0], dy), (right_edge, dy)], COLORS["debug"])
    # RUN/BOOTSEL: one wire group to each half
    x0, y0, x1, y1 = centers["J7"]
    jy = mid("J7")[1]
    line([(x0, jy), (left_edge, jy)], COLORS["runboot"])
    j8 = centers["J8"]
    ry = centers["J11"][3] + 16
    line([(mid("J7")[0], y1), (mid("J7")[0], y1 + 30), (j8[0] - 20, y1 + 30),
          (j8[0] - 20, ry), (right_edge, ry)], COLORS["runboot"])
    text(j8[0] + 14, j8[1] - 8, "J8-J11", 13, "middle", "bold", COLORS["runboot"])
    # light: up through the free middle of the board to the strip
    x0, y0, x1, y1 = centers["J2"]
    gap = (centers["J3"][2] + centers["J4"][0]) / 2
    sy = BY - 20
    line([(mid("J2")[0], y0), (mid("J2")[0], y0 - 40), (gap, y0 - 40), (gap, sy)], COLORS["light"])
    rect(gap - 140, sy - 40, 280, 40, "#fffbe0", COLORS["light"], 2, 6)
    text(gap, sy - 15, "5 V LED strip (built-in resistors)", 13, "middle")

    # per-half wire tables
    def table(hx, y, title, rows, color):
        text(hx + 14, y, title, 14, "start", "bold", color)
        y += 6
        for a, b in rows:
            y += 19
            text(hx + 22, y, a, 13)
            text(hx + 150, y, b, 13)
        return y + 14

    matrix_rows = []
    for num, _, _, net in sorted(p["J3"], key=lambda r: int(r[0])):
        sig = net.split("_", 1)[1] if net != "GND" else "GND"
        matrix_rows.append((f"pin {num}  {sig}", KEYBOARD.get(sig, "GND")))
    for side, (hx, hy, hw, hh) in halves.items():
        j = "J3" if side == "left" else "J4"
        d = "J5" if side == "left" else "J6"
        pin_run, pin_boot = ("1", "3") if side == "left" else ("2", "4")
        pin_gnd = "5" if side == "left" else "6"
        y = hy + 70
        y = table(hx, y, f"{j} (2x8) to the RP2040 pins", [("HAT", "RP2040 pin")] + matrix_rows,
                  COLORS["matrix"])
        y = table(hx, max(y, BY + 0) + 60, f"{d} (1x10) to DBG3", [("pins 1-10", "DBG3 pins 1-10"),
                                                       ("", "straight 10-wire cable")], COLORS["debug"])
        y = table(hx, y + 10, "J7 (2x3) to the RUN and BOOTSEL pads",
                  [(f"pin {pin_run}", "RUN"), (f"pin {pin_boot}", "BOOTSEL"), (f"pin {pin_gnd}", "GND")],
                  COLORS["runboot"])
        table(hx, y + 10, "USB", [("USB-C", "Pi USB hub port"), ("", "(config.yaml usb:)")], "#555")

    # light pad table under the board
    y = by2 + 125
    text(BX, y, "J2 light pads", 14, "start", "bold", COLORS["light"])
    for i, (a, b) in enumerate([("1  +5V", "strip +, when it runs from the Pi's 5 V (up to 0.5 A)"),
                                ("2  LED-", "strip -"),
                                ("3  GND", "- of a separate 5 V supply (its + goes to the strip +)")]):
        text(BX + 8, y + 22 + 19 * i, a, 13)
        text(BX + 90, y + 22 + 19 * i, b, 13)
    y += 100
    text(BX, y, "J8-J11 (right edge): fit a jumper to add 100 nF on", 13)
    text(BX, y + 19, "left RUN, left BOOTSEL, right RUN, right BOOTSEL.", 13)
    text(BX, y + 50, "Keyboard pins: COL1-8 = GP10-GP16, GP3; ROW1-5 = GP18-GP22.", 13)
    text(BX, y + 69, "Each half needs its own cables; GND of every cable is common.", 13)
    text(BX, y + 88, "Square pad = pin 1. Dark pads are GND.", 13)

    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
           f'font-family="DejaVu Sans, Arial, sans-serif">\n'
           f'<rect width="{W}" height="{H}" fill="#ffffff"/>\n' + "\n".join(e) + "\n</svg>\n")
    with open(out, "w") as f:
        f.write(svg)
    print(f"wrote {out}")


if __name__ == "__main__":
    main(sys.argv)
