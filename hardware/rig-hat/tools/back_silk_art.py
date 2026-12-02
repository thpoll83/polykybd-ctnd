# SPDX-License-Identifier: GPL-2.0-only
"""Back silkscreen artwork of the rig board, added to the KiCad-edited board in place:

- the area of the Raspberry Pi 4 as 45 deg stripes, on the same lines as the
  front (silk_art.pi_hatch), leaving out the pads and the parts on the back
- the free area above it filled with the keycap "star explosion" of the
  PolyKybd T-shirt (PolyKybd repo, merch/tshirt/polykybd-tee-star-explosion.svg)

Everything this script draws is in one group, "back_silk_art"; a second run
removes that group first. The art is mirrored, so it reads from the back.

    python3 tools/back_silk_art.py rig_hat.kicad_pcb path/to/polykybd-tee-star-explosion.svg

A keycap is kept only if it clears every pad and untented via by 0.25 mm. Keycaps
smaller than MIN_GLYPH are drawn without their glyph (the glyph strokes would
be under the 0.15 mm silk minimum), and keycaps under MIN_TILE are left out."""
import math
import re
import shutil
import sys

import pcbnew
from shapely.geometry import Polygon, box
from shapely.ops import unary_union
from shapely import affinity

GROUP = "back_silk_art"
SILK = pcbnew.B_SilkS
OX, OY = 100.0, 100.0          # the Pi frame's (0, 0) on the board (gen_pcb.py)
HATCH = 3.0                    # stripes: 3 mm silkscreen, 3 mm free, at 45 deg (as the front)
MIN_GLYPH = 2.0                # mm, smallest keycap drawn with its glyph
MIN_TILE = 0.6                 # mm, smallest keycap drawn at all
CLEAR = 0.25                   # mm, from pads and vias
mm = pcbnew.FromMM


def ToMM(v):
    return v / 1e6


# --- SVG path to rings ------------------------------------------------------

def svg_rings(d, step=0.25):
    """The subpaths of an SVG path (M L H V C Q Z, absolute or relative) as
    point lists; curves are flattened to segments of about `step` (SVG units)."""
    tok = re.findall(r"[MmLlHhVvCcQqZz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", d)
    rings, cur, i, cmd = [], [], 0, None
    x = y = sx = sy = 0.0

    def num():
        nonlocal i
        v = float(tok[i])
        i += 1
        return v

    while i < len(tok):
        if re.match(r"[A-Za-z]", tok[i]):
            cmd = tok[i]
            i += 1
            if cmd in "Zz":
                if len(cur) > 2:
                    rings.append(cur)
                cur, x, y = [], sx, sy
                continue
        rel = cmd.islower()
        c = cmd.upper()
        if c == "M":
            nx, ny = num(), num()
            x, y = (x + nx, y + ny) if rel else (nx, ny)
            if len(cur) > 2:
                rings.append(cur)
            cur, sx, sy = [(x, y)], x, y
            cmd = "l" if rel else "L"        # following pairs are line-tos
        elif c == "L":
            nx, ny = num(), num()
            x, y = (x + nx, y + ny) if rel else (nx, ny)
            cur.append((x, y))
        elif c == "H":
            v = num()
            x = x + v if rel else v
            cur.append((x, y))
        elif c == "V":
            v = num()
            y = y + v if rel else v
            cur.append((x, y))
        elif c in "CQ":
            n = 3 if c == "C" else 2
            pts = []
            for _ in range(n):
                px, py = num(), num()
                pts.append((x + px, y + py) if rel else (px, py))
            ctrl = [(x, y)] + pts
            length = sum(math.dist(a, b) for a, b in zip(ctrl, ctrl[1:]))
            k = max(2, int(length / step))
            for j in range(1, k + 1):
                t = j / k
                if c == "C":
                    p0, p1, p2, p3 = ctrl
                    px = (1 - t) ** 3 * p0[0] + 3 * (1 - t) ** 2 * t * p1[0] + 3 * (1 - t) * t * t * p2[0] + t ** 3 * p3[0]
                    py = (1 - t) ** 3 * p0[1] + 3 * (1 - t) ** 2 * t * p1[1] + 3 * (1 - t) * t * t * p2[1] + t ** 3 * p3[1]
                else:
                    p0, p1, p2 = ctrl
                    px = (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t * t * p2[0]
                    py = (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t * t * p2[1]
                cur.append((px, py))
            x, y = pts[-1]
        else:
            raise SystemExit(f"unsupported SVG path command {cmd}")
    if len(cur) > 2:
        rings.append(cur)
    return rings


def keycaps(svg_path):
    """Each keycap of the SVG as (outline polygon, keycap with its glyph knocked out)."""
    src = open(svg_path).read()
    rings = [Polygon(r).buffer(0) for d in re.findall(r'\sd="([^"]+)"', src) for r in svg_rings(d)]
    rings = [r for r in rings if r.area > 1e-4]
    rings.sort(key=lambda r: -r.area)
    tiles = []                        # [outline, [inner rings]]
    for r in rings:
        p = r.representative_point()
        for t in tiles:
            if t[0].contains(p):
                t[1].append(r)
                break
        else:
            tiles.append([r, []])
    out = []
    for outline, inner in tiles:
        g = outline
        for r in inner:               # even-odd: glyph holes, and islands in them
            g = g.symmetric_difference(r)
        out.append((outline, g.buffer(0)))
    return out


# --- board ------------------------------------------------------------------

def remove_old(board):
    for g in list(board.Groups()):
        if g.GetName() == GROUP:
            for item in list(g.GetItems()):
                board.Delete(item)
            board.Delete(g)


def keep_out(board):
    """Pads and vias on the back, and the parts mounted on the back (board mm)."""
    def bb(item, grow):
        b = item.GetBoundingBox()
        return box(ToMM(b.GetX()), ToMM(b.GetY()), ToMM(b.GetRight()), ToMM(b.GetBottom())).buffer(grow)
    geo = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.IsOnLayer(pcbnew.B_Cu) or p.IsOnLayer(pcbnew.B_Mask):
                geo.append(bb(p, CLEAR))
        if fp.IsFlipped():
            c = fp.GetCourtyard(pcbnew.B_CrtYd)
            geo.append(bb(fp, 0.2) if c.OutlineCount() == 0 else
                       box(ToMM(c.BBox().GetX()), ToMM(c.BBox().GetY()),
                           ToMM(c.BBox().GetRight()), ToMM(c.BBox().GetBottom())).buffer(0.2))
            for g in fp.GraphicalItems():
                if g.GetLayer() == SILK:
                    geo.append(bb(g, 0.2))
        for t in (fp.Reference(), fp.Value()):
            if t.GetLayer() == SILK and t.IsVisible():
                geo.append(bb(t, 0.3))
    for t in board.GetTracks():            # a tented via is under mask: silk may cover it
        if t.GetClass() == "PCB_VIA" and not t.IsTented(pcbnew.B_Mask):
            geo.append(bb(t, CLEAR))
    for d in board.GetDrawings():
        if d.GetLayer() == SILK:
            geo.append(bb(d, 0.2))
    return unary_union(geo)


def add_poly(board, group, g):
    """A shapely polygon (board mm) as filled silk polygons."""
    for part in getattr(g, "geoms", [g]):
        if part.geom_type != "Polygon" or part.area < 0.02:
            continue
        ps = pcbnew.SHAPE_POLY_SET()
        ps.NewOutline()
        for x, y in list(part.exterior.coords)[:-1]:
            ps.Append(mm(x), mm(y))
        for h, ring in enumerate(part.interiors):
            ps.NewHole()
            for x, y in list(ring.coords)[:-1]:
                ps.Append(mm(x), mm(y), 0, h)
        ps.Fracture()
        for i in range(ps.OutlineCount()):
            one = pcbnew.SHAPE_POLY_SET()
            one.AddOutline(ps.Outline(i))
            s = pcbnew.PCB_SHAPE(board)
            s.SetShape(pcbnew.SHAPE_T_POLY)
            s.SetLayer(SILK)
            s.SetWidth(0)
            s.SetFilled(True)
            s.SetPolyShape(one)
            board.Add(s)
            group.AddItem(s)


def stripes(area):
    """45 deg stripes on the lines of the front: x - y = k * 2w ... k * 2w + w."""
    x0, y0, x1, y1 = area.bounds
    w = HATCH * math.sqrt(2)
    out = []
    k = math.floor((x0 - y1) / (2 * w)) - 1
    while k * 2 * w < x1 - y0 + 2 * w:
        c = k * 2 * w
        out.append(Polygon([(c + y0 - 1, y0 - 1), (c + w + y0 - 1, y0 - 1),
                            (c + w + y1 + 1, y1 + 1), (c + y1 + 1, y1 + 1)]))
        k += 1
    return area.intersection(unary_union(out))


def main(board_path, svg_path):
    pro = board_path[:-len("kicad_pcb")] + "kicad_pro"
    shutil.copy(pro, pro + ".keep")          # SaveBoard rewrites the project file
    board = pcbnew.LoadBoard(board_path)
    remove_old(board)
    group = pcbnew.PCB_GROUP(board)
    group.SetName(GROUP)
    board.Add(group)

    e = board.GetBoardEdgesBoundingBox()
    edge = box(ToMM(e.GetX()), ToMM(e.GetY()), ToMM(e.GetRight()), ToMM(e.GetBottom()))
    inside = edge.buffer(-3.0).buffer(3.0).buffer(-0.6)       # 3 mm corners, 0.6 mm from the edge
    keep = keep_out(board)

    # the Pi area: as on the front
    pi = box(OX, OY, OX + 85, OY + 56).buffer(-3.0).buffer(3.0)
    hatch_area = pi.intersection(inside).difference(keep)
    add_poly(board, group, stripes(hatch_area).buffer(-0.25).buffer(0.25))   # no slivers under 0.5 mm

    # the free area above the Pi: the star explosion, scaled to cover it
    free = inside.difference(pi.buffer(1.0)).buffer(-0.4)
    fx0, fy0, fx1, fy1 = free.bounds
    s = max(fx1 - fx0, fy1 - fy0) / 300.0
    cx, cy = (fx0 + fx1) / 2, (fy0 + fy1) / 2
    ok = free.difference(keep)
    n_glyph = n_tile = 0
    for outline, tile in keycaps(svg_path):
        # SVG (0..300) to board mm, mirrored in x so it reads from the back
        def place(g):
            g = affinity.translate(g, -150, -150)
            g = affinity.scale(g, -s, s, origin=(0, 0))
            return affinity.translate(g, cx, cy)
        o = place(outline)
        size = math.sqrt(o.area)
        if size < MIN_TILE or not ok.contains(o):
            continue
        if size >= MIN_GLYPH:
            add_poly(board, group, place(tile))
            n_glyph += 1
        else:
            add_poly(board, group, o)
            n_tile += 1
    if not pcbnew.SaveBoard(board_path, board):
        raise SystemExit(f"KiCad could not save {board_path}")
    shutil.move(pro + ".keep", pro)
    print(f"scale {s:.4f}: {n_glyph} keycaps with glyph, {n_tile} without; Pi hatch on {SILK}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
