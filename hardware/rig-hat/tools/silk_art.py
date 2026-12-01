# SPDX-License-Identifier: GPL-2.0-only
"""Silkscreen artwork of the rig board, drawn by gen_pcb.py after the labels:

- the area of the Raspberry Pi 4 under the board as 45 deg stripes, which leave
  out the pads, the parts and the labels
- the PolyKybd logo between the keyboard headers
- the title right of the right keyboard header
- a row of keycaps with a display each in the bottom right corner
- the name of each functional block (key cells, drivers, debug switches, ADC, test pads)
  and a frame around it

The title is in Inter Display (OFL, Debian package fonts-inter). KiCad draws an
outline font only from a board file, so the text is written to a scratch board,
loaded back, and its outline copied as filled polygons: the board file then has
no font dependency. Coordinates are in the Pi frame of gen_pcb.py (mm)."""
import math
import os
import tempfile

import pcbnew
from shapely.geometry import LineString, Polygon, box
from shapely.ops import unary_union

OX, OY = 100.0, 100.0
mm = pcbnew.FromMM
SILK = pcbnew.F_SilkS
LINE = 0.15                       # silk line width


def P(x, y):
    return pcbnew.VECTOR2I(mm(OX + x), mm(OY + y))


def _shape(board, kind, width=LINE, filled=False):
    s = pcbnew.PCB_SHAPE(board)
    s.SetShape(kind)
    s.SetLayer(SILK)
    s.SetWidth(mm(width))
    s.SetFilled(filled)
    board.Add(s)
    return s


def segment(board, a, b, width=LINE):
    s = _shape(board, pcbnew.SHAPE_T_SEGMENT, width)
    s.SetStart(P(*a))
    s.SetEnd(P(*b))


def filled_rect(board, x0, y0, x1, y1):
    s = _shape(board, pcbnew.SHAPE_T_RECT, 0, True)
    s.SetStart(P(x0, y0))
    s.SetEnd(P(x1, y1))


def rounded_rect(board, cx, cy, w, h, r, width=LINE):
    """A rounded rectangle outline, centred on (cx, cy), w x h to the line centre."""
    x0, y0, x1, y1 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
    k = r * (1 - math.sqrt(0.5))
    segment(board, (x0 + r, y0), (x1 - r, y0), width)
    segment(board, (x1, y0 + r), (x1, y1 - r), width)
    segment(board, (x1 - r, y1), (x0 + r, y1), width)
    segment(board, (x0, y1 - r), (x0, y0 + r), width)
    for a, m, b in (((x1 - r, y0), (x1 - k, y0 + k), (x1, y0 + r)),
                    ((x1, y1 - r), (x1 - k, y1 - k), (x1 - r, y1)),
                    ((x0 + r, y1), (x0 + k, y1 - k), (x0, y1 - r)),
                    ((x0, y0 + r), (x0 + k, y0 + k), (x0 + r, y0))):
        s = _shape(board, pcbnew.SHAPE_T_ARC, width)
        s.SetArcGeometry(P(*a), P(*m), P(*b))


def stroke_text(board, s, x, y, size, thickness=None, justify=None, angle=0):
    t = pcbnew.PCB_TEXT(board)
    t.SetText(s)
    t.SetPosition(P(x, y))
    t.SetLayer(SILK)
    t.SetTextAngleDegrees(angle)
    t.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
    t.SetTextThickness(mm(thickness or size * 0.15))
    if justify == "left":
        t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_LEFT)
    elif justify == "right":
        t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_RIGHT)
    board.Add(t)
    return t


_SCRATCH = []                     # scratch boards stay alive: freeing one crashed a later SaveBoard


def outline_texts(board, items, face, bold=True):
    """Texts in an outline font, as filled silk polygons, left-justified at (x, y).
    items: (text, x, y, size) or (text, x, y, size, angle): with an angle the
    text is turned and centred on (x, y). Returns each text's width (mm). All
    texts go through one scratch board: a second scratch board crashed SaveBoard."""
    d = tempfile.mkdtemp()
    path = os.path.join(d, "t.kicad_pcb")
    tb = pcbnew.BOARD()
    for i, item in enumerate(items):
        s, size = item[0], item[3]
        t = pcbnew.PCB_TEXT(tb)
        t.SetText(s)
        if len(item) > 4:
            t.SetTextAngleDegrees(item[4])
        t.SetLayer(SILK)
        t.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
        t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_LEFT)
        t.SetPosition(pcbnew.VECTOR2I(0, mm(10 * i)))     # apart, to tell them by position
        tb.Add(t)
    if not pcbnew.SaveBoard(path, tb):
        raise SystemExit(f"KiCad could not save the scratch board {path}")
    src = open(path).read()
    assert "(font\n" in src, "unexpected text format in the scratch board"
    src = src.replace("(font\n", f'(font\n(face "{face}") (bold {"yes" if bold else "no"})\n')
    open(path, "w").write(src)
    lb = pcbnew.LoadBoard(path)
    _SCRATCH.extend([tb, lb])
    texts = sorted(lb.GetDrawings(), key=lambda t: t.GetPosition().y)
    widths = []
    for t, item in zip(texts, items):
        x, y = item[1], item[2]
        ps = pcbnew.SHAPE_POLY_SET()
        t.TransformTextToPolySet(ps, 0, mm(0.002), pcbnew.ERROR_INSIDE)
        widths.append(t.GetBoundingBox().GetWidth() / 1e6)
        ps.Simplify()
        ps.Fracture()                  # holes joined to their outline: one contour each
        if len(item) > 4:              # centred on (x, y)
            ps.Move(P(x, y) - ps.BBox().GetCenter())
        else:                          # left end of the baseline box at (x, y)
            ps.Move(P(x, y) - t.GetPosition())
        for i in range(ps.OutlineCount()):
            one = pcbnew.SHAPE_POLY_SET()
            one.AddOutline(ps.Outline(i))
            _shape(board, pcbnew.SHAPE_T_POLY, 0, True).SetPolyShape(one)
    return widths


def keep_out(board, skip=()):
    """Where the Pi outline may not go: pads, labels, part outlines (Pi frame)."""
    def bb(item, grow):
        b = item.GetBoundingBox()
        return box(b.GetX() / 1e6 - OX, b.GetY() / 1e6 - OY,
                   b.GetRight() / 1e6 - OX, b.GetBottom() / 1e6 - OY).buffer(grow)
    geo = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.IsOnLayer(pcbnew.F_Cu) or p.IsOnLayer(pcbnew.F_Mask):
                geo.append(bb(p, 0.25))
        for g in fp.GraphicalItems():
            if g.GetLayer() == SILK:
                if g.GetClass() == "PCB_SHAPE" and g.GetShape() == pcbnew.SHAPE_T_SEGMENT:
                    a, b = g.GetStart(), g.GetEnd()
                    geo.append(LineString([(a.x / 1e6 - OX, a.y / 1e6 - OY),
                                           (b.x / 1e6 - OX, b.y / 1e6 - OY)]).buffer(0.25))
                else:
                    geo.append(bb(g, 0.2))
        for t in (fp.Reference(), fp.Value()):
            if t.GetLayer() == SILK and t.IsVisible():
                geo.append(bb(t, 0.2))
    skip = {t.m_Uuid.AsString() for t in skip}          # a frame's own labels
    for d in board.GetDrawings():
        if d.GetLayer() == SILK and d.m_Uuid.AsString() not in skip:
            geo.append(bb(d, 0.2))
    return unary_union(geo)

HATCH = 3.0                       # the Pi area's stripes: 3 mm silkscreen, 3 mm free, at 45 deg


def pi_hatch(board, board_box, frames):
    """The Raspberry Pi 4 under the board (85 x 56 mm, 3 mm corners, the HAT
    frame's corner at (0, 0)) as 45 deg stripes: HATCH mm of silkscreen, HATCH mm
    without. They leave out the pads, the parts, the labels and the block
    frames. The board does not use the Pi's mounting holes, so the stripes run
    over them."""
    r = 3.0
    pi = box(0, 0, 85, 56).buffer(-r).buffer(r)
    area = pi.intersection(board_box.buffer(-3.0).buffer(3.0).buffer(-0.6))   # the 3 mm board corners
    yards = []
    for fp in board.GetFootprints():
        if not fp.IsFlipped():
            yards.append(box(*courtyard_box(fp)).buffer(0.2))
    area = area.difference(unary_union([keep_out(board), frames.buffer(0.2)] + yards))
    x0, y0, x1, y1 = area.bounds
    stripes = []
    w = HATCH * math.sqrt(2)              # HATCH across the stripe = w along x
    k = math.floor((x0 - y1) / (2 * w)) - 1
    while k * 2 * w < x1 - y0 + 2 * w:
        c = k * 2 * w                     # stripe between x - y = c and x - y = c + w
        stripes.append(Polygon([(c + y0 - 1, y0 - 1), (c + w + y0 - 1, y0 - 1),
                                (c + w + y1 + 1, y1 + 1), (c + y1 + 1, y1 + 1)]))
        k += 1
    hatch = area.intersection(unary_union(stripes))
    for g in getattr(hatch, "geoms", [hatch]):
        if g.geom_type != "Polygon" or g.area < 0.5:
            continue
        g = g.buffer(0)
        ps = pcbnew.SHAPE_POLY_SET()
        ps.NewOutline()
        for x, y in list(g.exterior.coords)[:-1]:
            ps.Append(mm(OX + x), mm(OY + y))
        for h, ring in enumerate(g.interiors):
            ps.NewHole()
            for x, y in list(ring.coords)[:-1]:
                ps.Append(mm(OX + x), mm(OY + y), 0, h)
        ps.Fracture()
        for i in range(ps.OutlineCount()):
            one = pcbnew.SHAPE_POLY_SET()
            one.AddOutline(ps.Outline(i))
            _shape(board, pcbnew.SHAPE_T_POLY, 0, True).SetPolyShape(one)


# the PolyKybd logo: 6 x 6 squares in a rounded frame (1 = square)
LOGO = ["111111",
        "100111",
        "101111",
        "111101",
        "111001",
        "111111"]


def logo(board, cx, cy, size=8.9):
    k = size / 8.9                      # the original is 8.9 mm
    rounded_rect(board, cx, cy, 8.75 * k, 8.75 * k, 0.8 * k, 0.15 * k)
    x0, y0 = cx - 4.45 * k + 0.825 * k, cy - 4.45 * k + 0.825 * k
    for r, row in enumerate(LOGO):
        for c, on in enumerate(row):
            if on == "1":
                x, y = x0 + 1.25 * k * c, y0 + 1.25 * k * r
                filled_rect(board, x, y, x + 1.0 * k, y + 1.0 * k)


def keycaps(board, x, y, glyphs, pitch=3.4):
    """A row of keycaps, each with its display and a glyph, from (x, y) = the
    first key's centre."""
    for i, g in enumerate(glyphs):
        cx = x + pitch * i
        rounded_rect(board, cx, y, 3.0, 3.0, 0.5)
        rounded_rect(board, cx, y - 0.15, 2.1, 1.7, 0.2, 0.12)
        stroke_text(board, g, cx, y - 0.15, 1.0, 0.15)


def frame_path(x0, y0, x1, y1, r):
    """A closed rounded rectangle as a point list."""
    pts = []
    for cx, cy, a0 in ((x1 - r, y0 + r, -90), (x1 - r, y1 - r, 0), (x0 + r, y1 - r, 90), (x0 + r, y0 + r, 180)):
        pts += [(cx + r * math.cos(math.radians(a0 + 90 * k / 6)), cy + r * math.sin(math.radians(a0 + 90 * k / 6)))
                for k in range(7)]
    return pts + [pts[0]]


def solid(board, pts, keep, area):
    """A polyline through pts, without the parts inside keep or outside area."""
    piece = LineString(pts).intersection(area).difference(keep)
    for g in getattr(piece, "geoms", [piece]):
        if g.geom_type == "LineString" and g.length > 0.3:
            c = list(g.coords)
            for a, b in zip(c, c[1:]):
                segment(board, a, b)


def courtyard_box(fp):
    ps = fp.GetCourtyard(pcbnew.F_CrtYd)
    b = ps.BBox() if ps.OutlineCount() else fp.GetBoundingBox(False)
    return (b.GetX() / 1e6 - OX, b.GetY() / 1e6 - OY, b.GetRight() / 1e6 - OX, b.GetBottom() / 1e6 - OY)


def block_frames(board, blocks, labels, board_box, margin=0.2):
    """A frame around each block: a rounded rectangle around its parts'
    courtyards and its labels, grown by margin. Where that rectangle would
    cover another part, the frame is the outline of the parts' rectangle and
    the labels' rectangle instead. Where a frame would touch an earlier one, it
    stops short."""
    fps = {f.GetReference(): f for f in board.GetFootprints()}
    keep = keep_out(board, skip=[t for ts in labels for t in ts])
    area = board_box.buffer(-0.6)
    inside = []
    mine = {r for refs in blocks for r in refs}
    for refs, texts in zip(blocks, labels):
        parts = box(*unary_union([box(*courtyard_box(fps[r])) for r in refs]).bounds)
        tb = []
        for t in texts:
            b = t.GetBoundingBox()
            tb.append(box(b.GetX() / 1e6 - OX, b.GetY() / 1e6 - OY, b.GetRight() / 1e6 - OX, b.GetBottom() / 1e6 - OY))
        g = box(*unary_union([parts] + tb).bounds).buffer(margin, join_style=2)
        others = [box(*courtyard_box(f)) for r, f in fps.items()
                  if r not in refs and r in mine and not f.IsFlipped()]
        if any(g.intersects(o) for o in others):          # step around the other parts
            g = unary_union([parts.buffer(margin, join_style=2)] +
                            ([box(*unary_union(tb).bounds).buffer(margin, join_style=2)] if tb else []))
            g = g.buffer(1.2, join_style=2).buffer(-1.2, join_style=2)
        g = g.buffer(-0.6, join_style=2).buffer(0.6)       # round the outer corners
        path = list(g.exterior.coords)
        solid(board, path, keep, area)
        keep = keep.union(LineString(path).buffer(0.35))   # the next frame stops short of this one
        inside.append(Polygon(path))
    return unary_union(inside)


def blocks(n_rows):
    """The functional blocks, as lists of references (the numbering of gen_pcb.layout)."""
    out = []
    for side in (0, 1):
        for r in range(n_rows):
            out.append([f"U{11 + 10 * side + 2 * r}", f"U{12 + 10 * side + 2 * r}",
                        f"RN{1 + 10 * side + 2 * r}", f"RN{2 + 10 * side + 2 * r}",
                        f"U{1 + 5 * side + r}", f"C{6 + 5 * side + r}"])
    out.append([f"R{i}" for i in range(1, 9)] + [f"Q{i}" for i in range(1, 5)])   # RUN/BOOTSEL drivers
    out.append(["R9", "R10", "Q5"])                                               # light switch
    out.append(["U31", "C16"])                                                    # debug switch, left
    out.append(["U32", "C17", "R12"])                                             # debug switch, right
    out.append(["U33", "C22"] + [f"C{i}" for i in range(18, 22)] + [f"R{i}" for i in range(13, 21)])  # ADC
    out.append([f"J{i}" for i in range(8, 12)] + [f"C{i}" for i in range(2, 6)])  # capacitor jumpers
    out.append(["TP1", "TP2", "TP3"])                                             # test points
    return out


def block_labels(board, cell_y):
    """The name of each functional block beside its parts. Returns the labels
    of each block, in the order of blocks()."""
    def lab(text, x, y, angle=0, justify=None):
        return stroke_text(board, text, x, y, 0.8, 0.15, justify=justify, angle=angle)
    cells_l = [[lab(f"ROW{r + 1} KEYS", -20.0, cy, 90)] for r, cy in enumerate(cell_y)]
    cells_r = [[lab(f"ROW{r + 1} KEYS", 19.3, cy, 90)] for r, cy in enumerate(cell_y)]
    drivers = [lab("RUN/BOOT DRIVERS", 7.0, 7.7, justify="left")]
    light = []
    bus_l = [lab("BUS SWITCH", -12.2, 16.4, 90)]
    bus_r = [lab("BUS SWITCH", 14.1, 16.4, 90)]
    adc = [lab("SUPPLY ADC", 40.0, 12.6)]
    # the capacitor jumpers: each one's name left of it
    cap = [lab("CAP", 57.77, 7.0)] + [lab(n, 55.0, 9.0 + 3.6 * i, justify="right")
                                       for i, n in enumerate(("L RUN", "L BOOT", "R RUN", "R BOOT"))]
    test = [lab(n, 59.6, -8.0 + 2.5 * i, justify="right") for i, n in enumerate(("GND", "CHAIN5", "SR OUT"))]
    return cells_l + cells_r + [drivers, light, bus_l, bus_r, adc, cap, test]


def draw(board, board_box, cell_x, cell_y):
    labels = block_labels(board, cell_y)
    frames = block_frames(board, blocks(len(cell_y)), labels, board_box)
    logo(board, 15.4, -58.6)
    # the title in the free corner right of the right keyboard header, and the
    # board's name turned along the right edge, beside the right half's cells
    cy = (cell_y[0] + cell_y[-1]) / 2
    w, _, _ = outline_texts(board, [("PolyKybd", 49.5, -61.0, 2.0), ("rig HAT", 49.5, -58.3, 1.4),
                                    ("PolyHat", 58.6, cy - 2.0, 6.5, 90)], "Inter Display", bold=True)
    stroke_text(board, "rev A", 49.5 + w, -56.3, 0.8, 0.15, justify="right")   # under the title's end
    keycaps(board, 51.9, 25.8, ["A", "Ж", "Ω", "あ"])
    pi_hatch(board, board_box, frames)   # last: it gives way to everything else
