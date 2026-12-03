# SPDX-License-Identifier: GPL-2.0-only
"""Fabrication output of the rig board, in the layout the PolyKybd boards use
(JLC fabrication toolkit, PolyKybd repo poly_kybd/Gerber/PCB/<board>-v<rev>/):

    Gerber/<NAME>/<NAME>.zip                 gerbers (4 copper layers, mask, paste,
                                             silkscreen, edge) and drill files with maps
    Gerber/<NAME>/<NAME>_bom.csv             Designator, Footprint, Quantity, Value, LCSC Part #
    Gerber/<NAME>/<NAME>_designators.csv     one line per placed part: <ref>:1
    Gerber/<NAME>/<NAME>_positions.csv       Designator, Mid X, Mid Y, Rotation, Layer
    Gerber/<NAME>/netlist.ipc                IPC-D-356 netlist for the electrical test

    python3 tools/export_fab.py [NAME]       (default RigHat_A, run in hardware/rig-hat)

NAME names the output folder and files (one per board revision); the board is
always rig_hat.kicad_pcb in the current folder.

Parts marked DNP (the hand-soldered connectors) are left out of the BOM and the
placement files, as the toolkit's "EXCLUDE DNP" does; so are footprints marked
"exclude from BOM / position files" (J2, the light's wire pads). The LCSC part
numbers come from the footprints' LCSC fields. The export stops if the board and
the schematic disagree on a part's reference, value or LCSC number; nothing is
written then. Every file is made in a staging folder in Gerber/, which then
replaces the output folder by a rename; the previous output is restored if that fails."""
import csv
import hashlib
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
import sys
import tempfile
import zipfile

import pcbnew

BOARD = "rig_hat.kicad_pcb"
SCHEMATIC = "rig_hat.kicad_sch"
LAYERS = ("F.Cu,In1.Cu,In2.Cu,B.Cu,F.Paste,B.Paste,F.Silkscreen,B.Silkscreen,"
          "F.Mask,B.Mask,Edge.Cuts")


def run(*args):
    r = subprocess.run(["kicad-cli", *args], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(r.stdout + r.stderr)


def natural(ref):
    head = ref.rstrip("0123456789")
    return head, int(ref[len(head):] or 0)


def digest(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def check(board, sch):
    """The board and the schematic have the same references, values and LCSC numbers,
    and every part the fab places has one. Returns the BOM groups."""
    on_board = {fp.GetReference(): fp for fp in board.GetFootprints()}
    missing = sorted(set(sch) - set(on_board), key=natural)
    extra = sorted(set(on_board) - set(sch), key=natural)
    if missing or extra:
        sys.exit(f"board and schematic differ: only in the schematic {missing}, "
                 f"only on the board {extra}: update the board first")
    groups = {}
    for ref, fp in on_board.items():
        if sch[ref][0] != fp.GetValue():
            sys.exit(f"{ref}: board value {fp.GetValue()!r}, schematic {sch[ref][0]!r}: update the board first")
        lcsc = fp.GetFieldText("LCSC") if fp.HasFieldByName("LCSC") else ""
        if lcsc != sch[ref][1]:
            sys.exit(f"{ref}: board LCSC {lcsc!r}, schematic {sch[ref][1]!r}: update the board first")
        if fp.IsDNP() or fp.IsExcludedFromBOM():
            continue
        if not lcsc:
            sys.exit(f"{ref}: no LCSC number")
        groups.setdefault((str(fp.GetFPID().GetLibItemName()), fp.GetValue(), lcsc), []).append(ref)
    return groups


def main(name):
    out = os.path.join("Gerber", name)
    # each kicad-cli call reads the board file again: a save during the run would mix two
    # versions of the board in one export, so the file must be unchanged at the end
    board_sha = digest(BOARD)
    with tempfile.TemporaryDirectory() as d:
        # first the checks: nothing is written while the board and schematic disagree
        net = os.path.join(d, "net.xml")
        run("sch", "export", "netlist", "--format", "kicadxml", "-o", net, SCHEMATIC)
        sch = {}
        for c in ET.parse(net).getroot().iter("comp"):
            fields = {f.get("name"): (f.text or "") for f in c.iter("field")}
            sch[c.get("ref")] = (c.findtext("value") or "", fields.get("LCSC", ""))
        groups = check(pcbnew.LoadBoard(BOARD), sch)

        # then every file in a staging folder beside the output folder, which replaces it
        # at the end by a rename (the same file system, so no copy that can stop halfway)
        os.makedirs("Gerber", exist_ok=True)
        stage = tempfile.mkdtemp(prefix=f".{name}.new-", dir="Gerber")
        os.chmod(stage, 0o755)
        try:
            write_all(d, stage, name, groups)
            if digest(BOARD) != board_sha:
                sys.exit(f"{BOARD} was saved during the export: run it again")
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
    # the previous export is kept until the new one is in place
    old = None
    if os.path.isdir(out):
        old = os.path.join("Gerber", f".{name}.old")
        shutil.rmtree(old, ignore_errors=True)
        os.rename(out, old)
    try:
        os.rename(stage, out)
    except BaseException:
        if old:
            os.rename(old, out)
        shutil.rmtree(stage, ignore_errors=True)
        raise
    if old:
        shutil.rmtree(old)
    print(f"wrote {out}: {sum(len(v) for v in groups.values())} placed parts in {len(groups)} BOM lines")


def write_all(d, stage, name, groups):
    """Every fabrication file of the board into the folder stage (d: scratch folder)."""
    g = os.path.join(d, "gerber")
    os.makedirs(g)
    run("pcb", "export", "gerbers", "--layers", LAYERS, "--subtract-soldermask",
        "-o", g + "/", BOARD)
    run("pcb", "export", "drill", "--format", "excellon", "--excellon-separate-th",
        "--generate-map", "--map-format", "gerberx2", "-o", g + "/", BOARD)
    with zipfile.ZipFile(os.path.join(stage, name + ".zip"), "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(os.listdir(g)):
            if not f.endswith(".gbrjob"):
                z.write(os.path.join(g, f), f)
    pos = os.path.join(d, "pos.csv")
    run("pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both",
        "--exclude-dnp", "-o", pos, BOARD)
    run("pcb", "export", "ipcd356", "-o", os.path.join(stage, "netlist.ipc"), BOARD)

    with open(os.path.join(stage, name + "_positions.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Rotation", "Layer"])
        for r in csv.DictReader(open(pos)):
            w.writerow([r["Ref"], r["PosX"], r["PosY"], r["Rot"], r["Side"]])
    with open(os.path.join(stage, name + "_bom.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        w.writerow(["Designator", "Footprint", "Quantity", "Value", "LCSC Part #"])
        for (footprint, value, lcsc), refs in sorted(groups.items(), key=lambda kv: natural(sorted(kv[1], key=natural)[0])):
            refs.sort(key=natural)
            w.writerow([", ".join(refs), footprint, len(refs), value, lcsc])
    with open(os.path.join(stage, name + "_designators.csv"), "w", encoding="utf-8-sig") as f:
        for ref in sorted((r for refs in groups.values() for r in refs), key=natural):
            f.write(f"{ref}:1\n")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "RigHat_A")
