#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Route the board-level nets of rig_hat.kicad_pcb, after gen_pcb.py.

    python3 hardware/rig-hat/tools/route_board.py /path/to/KiCadRoutingTools

gen_pcb.py draws and locks all copper inside the key cells, the lanes and
buses between them, and the GND fan-out. This script routes everything else
(the GPIO socket, the connectors, the drivers, the debug switches, the ADC and
the light switch) with KiCadRoutingTools
(https://github.com/drandyhaas/KiCadRoutingTools, py_router/route.py) at the
project's rules, without lowering them and without moving locked copper. Then
it shortens every track end that connects to nothing back to its last
connection (the router joins a lane in the middle), fills the In1 plane and
numbers the uuids, so the same input gives the same file.

The result replaces rig_hat.kicad_pcb.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pcbnew

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gen_pcb  # noqa: E402

RULES = ["--layers", "F.Cu", "In2.Cu", "B.Cu", "--track-width", "0.2", "--clearance", "0.15",
         "--via-size", "0.6", "--via-drill", "0.3",
         "--power-nets", "+3V3", "+5V", "/LIGHT_K", "--power-nets-widths", "0.3", "0.5", "0.5",
         "--escalation", "off", "--fab-tier", "standard", "--max-ripup", "6", "--max-iterations", "600000"]
TOL = 1000                                 # nm: a track shorter than this is removed


def _on_segment(p, a, b, slack):
    """(on, t): whether point p lies on segment a-b within slack, and where (0..1)."""
    (ax, ay), (bx, by), (px, py) = a, b, p
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    qx, qy = ax + t * dx, ay + t * dy
    return (px - qx) ** 2 + (py - qy) ** 2 <= slack * slack, t


def trim_dangling(board):
    """Shorten each track end that touches no pad, via or other track of its
    net back to the last point where something joins it; delete a track that
    nothing joins, and a via that joins copper on one layer only. Works on copies of the coordinates and applies the edits
    after each pass, until a pass changes nothing. Returns the number of edits.

    Locked copper from gen_pcb.py is treated the same way: a locked track end
    that joins nothing is shortened, a locked track that joins nothing at all
    is deleted, and so is a locked non-GND via with copper on one layer only.
    In practice this shortens the lanes and buses, which run the full height
    of a cell column, past the last pin that uses them. Locked copper is never
    moved, widened or rerouted."""
    from collections import defaultdict
    pads = defaultdict(list)
    for f in board.GetFootprints():
        for p in f.Pads():
            pads[p.GetNetCode()].append(p)
    edits = 0
    while True:
        tr, vi = defaultdict(list), defaultdict(list)
        for t in board.GetTracks():
            if t.GetClass() == "PCB_VIA":
                v = t.GetPosition()
                vi[t.GetNetCode()].append(((v.x, v.y), t.GetWidth(pcbnew.F_Cu) // 2, t))
            else:
                a, b = t.GetStart(), t.GetEnd()
                tr[t.GetNetCode()].append((t, (a.x, a.y), (b.x, b.y), t.GetLayer(), t.GetWidth() // 2))
        todo = []
        for net in sorted(tr):
            if net == 0:
                continue
            for i, (t, a, b, layer, hw) in enumerate(tr[net]):
                # copper joins where it overlaps: a via within its radius plus
                # half the width of the centre line, another track's end within
                # both half widths
                joins = []
                for v, vr, _ in vi[net]:
                    on, s = _on_segment(v, a, b, vr + hw)
                    if on:
                        joins.append(s)
                for j, (_, oa, ob, ol, ohw) in enumerate(tr[net]):
                    if j == i or ol != layer:
                        continue
                    for q in (oa, ob):
                        on, s = _on_segment(q, a, b, hw + ohw)
                        if on:
                            joins.append(s)
                    for q, s in ((a, 0.0), (b, 1.0)):    # this end on the other's body
                        if _on_segment(q, oa, ob, hw + ohw)[0]:
                            joins.append(s)
                for p in pads[net]:
                    if p.IsOnLayer(layer):
                        # a pad joins where it overlaps the track: at an end, or
                        # anywhere along the body (the point nearest its centre)
                        c = p.GetPosition()
                        _on, sc = _on_segment((c.x, c.y), a, b, 0)
                        qc = (round(a[0] + sc * (b[0] - a[0])), round(a[1] + sc * (b[1] - a[1])))
                        for q, s in ((a, 0.0), (b, 1.0), (qc, sc)):
                            if p.HitTest(pcbnew.VECTOR2I(*q), hw):
                                joins.append(s)
                if not joins:
                    todo.append((t, None))
                    continue
                lo, hi = min(joins), max(joins)
                if lo > 1e-6 or hi < 1 - 1e-6:
                    na = (int(a[0] + lo * (b[0] - a[0])), int(a[1] + lo * (b[1] - a[1])))
                    nb = (int(a[0] + hi * (b[0] - a[0])), int(a[1] + hi * (b[1] - a[1])))
                    todo.append((t, (na, nb)))
        # a via that joins copper on one layer only joins nothing (the planes
        # are GND, which has its own fan-out vias)
        for net in sorted(vi):
            if net == 0 or board.FindNet(net).GetNetname() == "GND":
                continue
            for v, vr, via in vi[net]:
                layers = set()
                for _, a, b, layer, hw in tr[net]:
                    if _on_segment(v, a, b, vr + hw)[0]:
                        layers.add(layer)
                for p in pads[net]:
                    if p.HitTest(pcbnew.VECTOR2I(*v), vr):
                        layers.update(p.GetLayerSet().CuStack())
                if len(layers) < 2:
                    todo.append((via, None))
        if not todo:
            return edits
        for t, ends in todo:
            if ends is None or (ends[0][0] - ends[1][0]) ** 2 + (ends[0][1] - ends[1][1]) ** 2 < TOL * TOL:
                board.Delete(t)
            else:
                t.SetStart(pcbnew.VECTOR2I(*ends[0]))
                t.SetEnd(pcbnew.VECTOR2I(*ends[1]))
            edits += 1


def pull_tight(board, clearance=0.15, edge=1.5):
    """Straighten the router's tracks: in every chain of unlocked segments
    between branch points (a pad, a via, a junction), replace as many segments as
    possible with one straight segment, or a 45 deg and a straight one, that keeps
    the clearance to the copper of every other net and the edge distance. Locked copper is not touched. Returns
    (segments before, segments after)."""
    from collections import defaultdict
    from shapely.geometry import LineString, Point, Polygon
    from shapely.strtree import STRtree
    from shapely.validation import make_valid

    nm = 1e6
    layers = (pcbnew.F_Cu, pcbnew.In2_Cu, pcbnew.B_Cu)

    def poly(ps):
        out = []
        for i in range(ps.OutlineCount()):
            c = ps.Outline(i)
            pts = [(c.CPoint(k).x / nm, c.CPoint(k).y / nm) for k in range(c.PointCount())]
            if len(pts) >= 3:
                out.append(make_valid(Polygon(pts)))
        return out

    outline = pcbnew.SHAPE_POLY_SET()
    board.GetBoardPolygonOutlines(outline)
    allowed = poly(outline)[0].buffer(-edge)
    # copper of every net, per layer: (geometry, netcode)
    copper = {L: [] for L in layers}
    pad_copper = defaultdict(list)    # (layer, net) -> pad shapes
    for f in board.GetFootprints():
        for p in f.Pads():
            for L in layers:
                if p.IsOnLayer(L):
                    ps = pcbnew.SHAPE_POLY_SET()
                    p.TransformShapeToPolygon(ps, L, 0, pcbnew.FromMM(0.005))
                    for g in poly(ps):
                        copper[L].append((g, p.GetNetCode()))
                        pad_copper[(L, p.GetNetCode())].append(g)
    track_geom = {}                   # by (net, layer, ends): wrapper ids are not stable

    def tkey(t):
        return (t.GetNetCode(), t.GetLayer(), t.GetStart().x, t.GetStart().y, t.GetEnd().x, t.GetEnd().y)
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            g = Point(t.GetPosition().x / nm, t.GetPosition().y / nm).buffer(t.GetWidth(pcbnew.F_Cu) / nm / 2)
            for L in layers:
                copper[L].append((g, t.GetNetCode()))
        elif t.GetLayer() in layers:
            g = LineString([(t.GetStart().x / nm, t.GetStart().y / nm),
                            (t.GetEnd().x / nm, t.GetEnd().y / nm)]).buffer(t.GetWidth() / nm / 2)
            track_geom[tkey(t)] = g
            copper[t.GetLayer()].append((g, t.GetNetCode()))

    def key(v):
        return (round(v.x / nm, 4), round(v.y / nm, 4))

    before = after = 0
    replaced = []                     # (net, layer, width, old point lists, new point list)
    nets = sorted({t.GetNetCode() for t in board.GetTracks() if t.GetClass() != "PCB_VIA"})
    for net in nets:
        if net == 0:
            continue
        for L in layers:
            mine = [t for t in board.GetTracks()
                    if t.GetClass() != "PCB_VIA" and t.GetNetCode() == net and t.GetLayer() == L]
            free = [t for t in mine if not t.IsLocked()]
            if not free:
                continue
            others = [(g, n) for g, n in copper[L] if n != net]
            tree = STRtree([g for g, _ in others])
            via_r = {key(t.GetPosition()): t.GetWidth(pcbnew.F_Cu) / nm / 2 for t in board.GetTracks()
                     if t.GetClass() == "PCB_VIA" and t.GetNetCode() == net}
            vias = set(via_r)
            pads = [p for f in board.GetFootprints() for p in f.Pads()
                    if p.GetNetCode() == net and p.IsOnLayer(L)]
            pad_geoms = pad_copper[(L, net)]
            ends = defaultdict(list)
            for t in mine:
                ends[key(t.GetStart())].append(t)
                ends[key(t.GetEnd())].append(t)

            def inner(k):
                ts = ends[k]
                if len(ts) != 2 or k in vias or any(t.IsLocked() for t in ts):
                    return False
                if ts[0].GetWidth() != ts[1].GetWidth():
                    return False
                q = pcbnew.VECTOR2I(int(k[0] * nm), int(k[1] * nm))
                # a bend whose copper touches a pad of the net joins it
                return not any(p.HitTest(q, ts[0].GetWidth() // 2 + 1000) for p in pads)

            seen, chains = set(), []
            for t0 in free:
                if id(t0) in seen:
                    continue
                # walk to one end of the chain, then collect it in order
                t, k = t0, key(t0.GetStart())
                guard = 0
                while inner(k) and guard < 10000:
                    nxt = [o for o in ends[k] if o is not t][0]
                    k = key(nxt.GetEnd()) if key(nxt.GetStart()) == k else key(nxt.GetStart())
                    t = nxt
                    guard += 1
                chain, pts = [], [k]
                cur = t
                while True:
                    seen.add(id(cur))
                    chain.append(cur)
                    k = key(cur.GetEnd()) if key(cur.GetStart()) == pts[-1] else key(cur.GetStart())
                    pts.append(k)
                    if not inner(k):
                        break
                    cur = [o for o in ends[k] if o is not cur][0]
                    if id(cur) in seen:
                        break
                if len(chain) >= 2:
                    chains.append((chain, pts))
            mine_pts = [(id(o), key(o.GetStart()), key(o.GetEnd()), o.GetWidth() / nm / 2) for o in mine]
            for chain, pts in chains:
                w = chain[0].GetWidth() / nm
                ids = {id(c) for c in chain}
                # a segment that something of the net joins in its middle stays as it is
                # (joins = the copper overlaps, as trim_dangling counts it)
                fixed = {0, len(pts) - 1}
                for i, c in enumerate(chain):
                    seg = LineString([pts[i], pts[i + 1]])
                    for oid, qa, qb, ohw in mine_pts:
                        if oid in ids:
                            continue
                        for q in (qa, qb):
                            if seg.distance(Point(q)) < w / 2 + ohw and q not in (pts[i], pts[i + 1]):
                                fixed.update((i, i + 1))
                    for v, vr in via_r.items():
                        if seg.distance(Point(v)) < w / 2 + vr and v not in (pts[i], pts[i + 1]):
                            fixed.update((i, i + 1))
                    for g in pad_geoms:              # the segment touches a pad of the net
                        if not seg.buffer(w / 2 + 0.001).intersects(g):
                            continue
                        at_end = ((i == 0 and Point(pts[0]).distance(g) < w / 2 + 0.001) or
                                  (i == len(chain) - 1 and Point(pts[-1]).distance(g) < w / 2 + 0.001))
                        if not at_end:            # the pad the chain ends at does not count
                            fixed.update((i, i + 1))

                def clear(a, b):
                    g = LineString([a, b]).buffer(w / 2)
                    if not g.within(allowed):
                        return False
                    probe = g.buffer(clearance + 0.01)
                    return not any(probe.intersects(others[i][0]) for i in tree.query(probe))

                def octo(a, b):
                    dx, dy = b[0] - a[0], b[1] - a[1]
                    return abs(dx) < 1e-4 or abs(dy) < 1e-4 or abs(abs(dx) - abs(dy)) < 1e-4

                def shortcut(a, b):
                    """a to b with horizontal, vertical and 45 deg segments only:
                    straight when b lies on such a line, else a 45 deg segment and a
                    straight one, in either order. None when nothing keeps clear."""
                    if octo(a, b):
                        return [b] if clear(a, b) else None
                    dx, dy = b[0] - a[0], b[1] - a[1]
                    m = min(abs(dx), abs(dy))
                    sx, sy = (1 if dx > 0 else -1), (1 if dy > 0 else -1)
                    for c in ((a[0] + sx * m, a[1] + sy * m), (b[0] - sx * m, b[1] - sy * m)):
                        c = (round(c[0], 4), round(c[1], 4))
                        if clear(a, c) and clear(c, b):
                            return [c, b]
                    return None

                new = [pts[0]]
                i = 0
                while i < len(pts) - 1:
                    stop = min([f for f in fixed if f > i] or [len(pts) - 1])
                    step = [pts[i + 1]]
                    j = i + 1
                    for cand in range(stop, i + 1, -1):
                        path = shortcut(pts[i], pts[cand])
                        if path:
                            step, j = path, cand
                            break
                    new += step
                    i = j
                before += len(chain)
                after += min(len(new) - 1, len(chain))
                if len(new) - 1 >= len(chain):
                    continue
                replaced.append((net, L, int(w * nm),
                                 [((c.GetStart().x, c.GetStart().y), (c.GetEnd().x, c.GetEnd().y)) for c in chain],
                                 list(new)))
                for c in chain:
                    g = track_geom.pop(tkey(c), None)
                    copper[L] = [(gg, n) for gg, n in copper[L] if gg is not g]
                    board.Delete(c)
                for a, b in zip(new, new[1:]):
                    nt = pcbnew.PCB_TRACK(board)
                    nt.SetStart(pcbnew.VECTOR2I(int(a[0] * nm), int(a[1] * nm)))
                    nt.SetEnd(pcbnew.VECTOR2I(int(b[0] * nm), int(b[1] * nm)))
                    nt.SetWidth(int(w * nm))
                    nt.SetLayer(L)
                    nt.SetNet(board.FindNet(net))
                    board.Add(nt)
                    copper[L].append((LineString([a, b]).buffer(w / 2), net))
    reverted = _check_and_revert(board, replaced, clearance)
    return before, after, reverted


def _check_and_revert(board, replaced, clearance):
    """Check every segment pull_tight() drew against the final copper of all other
    nets on its layer; put back the original segments of any chain that comes
    too close. Returns the number of chains put back."""
    from shapely.geometry import LineString, Point
    from shapely.strtree import STRtree
    nm = 1e6
    reverted = 0
    for net, L, w, old, new in replaced:
        geoms = []
        for f in board.GetFootprints():
            for p in f.Pads():
                if p.GetNetCode() != net and p.IsOnLayer(L):
                    ps = pcbnew.SHAPE_POLY_SET()
                    p.TransformShapeToPolygon(ps, L, 0, pcbnew.FromMM(0.005))
                    for i in range(ps.OutlineCount()):
                        c = ps.Outline(i)
                        pts = [(c.CPoint(k).x / nm, c.CPoint(k).y / nm) for k in range(c.PointCount())]
                        if len(pts) >= 3:
                            from shapely.geometry import Polygon
                            geoms.append(Polygon(pts).buffer(0))
        for t in board.GetTracks():
            if t.GetNetCode() == net:
                continue
            if t.GetClass() == "PCB_VIA":
                geoms.append(Point(t.GetPosition().x / nm, t.GetPosition().y / nm)
                             .buffer(t.GetWidth(pcbnew.F_Cu) / nm / 2))
            elif t.GetLayer() == L:
                geoms.append(LineString([(t.GetStart().x / nm, t.GetStart().y / nm),
                                         (t.GetEnd().x / nm, t.GetEnd().y / nm)]).buffer(t.GetWidth() / nm / 2))
        tree = STRtree(geoms)
        bad = False
        # a segment the chain kept as it was is the router's and passed its rules
        kept = {frozenset((pa, pb)) for pa, pb in old}
        for a, b in zip(new, new[1:]):
            ia, ib = (int(a[0] * nm), int(a[1] * nm)), (int(b[0] * nm), int(b[1] * nm))
            if frozenset((ia, ib)) in kept:
                continue
            probe = LineString([a, b]).buffer(w / nm / 2 + clearance + 0.01)
            if any(probe.intersects(geoms[i]) for i in tree.query(probe)):
                bad = True
                break
        if not bad:
            continue
        # delete exactly one track per segment drawn: another chain can have drawn
        # an identical one, which must stay
        from collections import Counter
        mine = Counter(((int(a[0] * nm), int(a[1] * nm)), (int(b[0] * nm), int(b[1] * nm)))
                       for a, b in zip(new, new[1:]))
        for t in list(board.GetTracks()):
            if t.GetClass() != "PCB_VIA" and t.GetNetCode() == net and t.GetLayer() == L:
                k = ((t.GetStart().x, t.GetStart().y), (t.GetEnd().x, t.GetEnd().y))
                if mine[k] > 0:
                    mine[k] -= 1
                    board.Delete(t)
        for a, b in old:
            nt = pcbnew.PCB_TRACK(board)
            nt.SetStart(pcbnew.VECTOR2I(*a))
            nt.SetEnd(pcbnew.VECTOR2I(*b))
            nt.SetWidth(w)
            nt.SetLayer(L)
            nt.SetNet(board.FindNet(net))
            board.Add(nt)
        reverted += 1
    return reverted


def main():
    krt = os.path.abspath(sys.argv[1])
    with tempfile.TemporaryDirectory() as d:
        src, out = os.path.join(d, "board.kicad_pcb"), os.path.join(d, "routed.kicad_pcb")
        # the router reads board-level graphics: route without the silkscreen
        # artwork, so it cannot change the routing, and put it back afterwards
        if not os.path.exists(gen_pcb.UNROUTED):
            raise SystemExit(f"{gen_pcb.UNROUTED} is missing: run gen_pcb.py first")
        art = pcbnew.LoadBoard(gen_pcb.UNROUTED)
        bare = pcbnew.LoadBoard(gen_pcb.UNROUTED)
        for d in list(bare.GetDrawings()):
            if d.GetLayer() == pcbnew.F_SilkS and d.GetClass() == "PCB_SHAPE":
                bare.Delete(d)
        gen_pcb.save(src, bare)
        for f in (src, out):
            shutil.copy(gen_pcb.PRO, f[:-len("kicad_pcb")] + "kicad_pro")
        r = subprocess.run(["python3", "py_router/route.py", src, out, "--nets", "*", "!GND", *RULES],
                           cwd=krt, capture_output=True, text=True,
                           env=dict(os.environ, KICAD_RIP_PREEXISTING="0"))
        log = r.stdout + r.stderr
        for pat in (r"Single-ended:[^\n]*", r"Multi-point:[^\n]*"):
            m = re.search(pat, log)
            print(m.group(0) if m else log[-2000:])
        # keep the old board unless the router finished and routed every net
        if r.returncode != 0:
            raise SystemExit(f"router exited with {r.returncode}; rig_hat.kicad_pcb not changed")
        for pat in (r"Single-ended:\s*(\d+)/(\d+) routed", r"Multi-point:\s*(\d+)/(\d+) pads connected"):
            m = re.search(pat, log)
            if not m or m.group(1) != m.group(2):
                raise SystemExit("not every net routed; rig_hat.kicad_pcb not changed")
        board = pcbnew.LoadBoard(out)
    for d in art.GetDrawings():
        if d.GetLayer() == pcbnew.F_SilkS and d.GetClass() == "PCB_SHAPE":
            board.Add(d.Duplicate().Cast())
    print("trimmed", trim_dangling(board), "track ends")
    # a straightened chain can free the space another chain needs: repeat until
    # a pass changes nothing
    def segments():
        return sum(1 for t in board.GetTracks() if t.GetClass() != "PCB_VIA")
    for n in range(1, 9):   # at most 8 passes
        before = segments()
        b4, af, rv = pull_tight(board)
        after = segments()   # counted on the board, after the final clearance check
        print(f"pull tight pass {n}: {before} -> {after} track segments; {rv} chains put back after the final check")
        if after >= before:
            break
        trim_dangling(board)
    publish(board)


def publish(board):
    """Finish the board in a staging folder beside rig_hat.kicad_pcb (rules,
    zone fill, uuids), check it with DRC against the schematic, and only then
    move it over rig_hat.kicad_pcb with an atomic rename: a failed or
    interrupted run leaves the old board."""
    pcb, pro = gen_pcb.PCB, gen_pcb.PRO
    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(pcb)), prefix=".stage-") as d:
        stage = os.path.join(d, os.path.basename(pcb))
        stage_pro = stage[:-len("kicad_pcb")] + "kicad_pro"
        shutil.copy(pro, stage_pro)
        shutil.copy(gen_pcb.SCH, stage[:-len("kicad_pcb")] + "kicad_sch")
        gen_pcb.save(stage, board)
        gen_pcb.project_rules(stage_pro)
        gen_pcb.fill_zones(stage)
        gen_pcb.stable_uuids(stage)
        gen_pcb.project_rules(stage_pro)
        report = os.path.join(d, "drc.txt")
        r = subprocess.run(["kicad-cli", "pcb", "drc", "--severity-all", "--schematic-parity",
                            "-o", report, stage], capture_output=True, text=True)
        out = r.stdout + r.stderr
        found = re.findall(r"Found (\d+) (violations|unconnected items|schematic parity issues)", out)
        if r.returncode != 0 or len(found) != 3 or any(n != "0" for n, _ in found):
            print(out[-2000:])
            raise SystemExit("DRC of the routed board is not clean; rig_hat.kicad_pcb not changed")
        os.replace(stage, pcb)
        os.replace(stage_pro, pro)
    print("wrote", os.path.abspath(pcb), "(DRC 0, parity 0, 0 unconnected)")

if __name__ == "__main__":
    main()
