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

Parts marked DNP (the hand-soldered connectors) are left out of the BOM and the
placement files, as the toolkit's "EXCLUDE DNP" does. The board has no LCSC
part numbers yet, so that column is empty."""
import csv
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

import pcbnew

BOARD = "rig_hat.kicad_pcb"
LAYERS = ("F.Cu,In1.Cu,In2.Cu,B.Cu,F.Paste,B.Paste,F.Silkscreen,B.Silkscreen,"
          "F.Mask,B.Mask,Edge.Cuts")


def run(*args):
    r = subprocess.run(["kicad-cli", *args], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(r.stdout + r.stderr)


def main(name):
    out = os.path.join("Gerber", name)
    os.makedirs(out, exist_ok=True)
    with tempfile.TemporaryDirectory() as d:
        g = os.path.join(d, "gerber")
        os.makedirs(g)
        run("pcb", "export", "gerbers", "--layers", LAYERS, "--subtract-soldermask",
            "-o", g + "/", BOARD)
        run("pcb", "export", "drill", "--format", "excellon", "--excellon-separate-th",
            "--generate-map", "--map-format", "gerberx2", "-o", g + "/", BOARD)
        with zipfile.ZipFile(os.path.join(out, name + ".zip"), "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(os.listdir(g)):
                if not f.endswith(".gbrjob"):
                    z.write(os.path.join(g, f), f)
        pos = os.path.join(d, "pos.csv")
        run("pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both",
            "--exclude-dnp", "-o", pos, BOARD)
        run("pcb", "export", "ipcd356", "-o", os.path.join(out, "netlist.ipc"), BOARD)
        rows = list(csv.DictReader(open(pos)))

    with open(os.path.join(out, name + "_positions.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Rotation", "Layer"])
        for r in rows:
            w.writerow([r["Ref"], r["PosX"], r["PosY"], r["Rot"], r["Side"]])

    board = pcbnew.LoadBoard(BOARD)
    groups = {}
    for fp in board.GetFootprints():
        if fp.IsDNP() or fp.IsExcludedFromBOM():
            continue
        fields = {f.GetName(): f.GetText() for f in fp.GetFields()}
        lcsc = next((v for k, v in fields.items() if "lcsc" in k.lower()), "")
        key = (str(fp.GetFPID().GetLibItemName()), fp.GetValue(), lcsc)
        groups.setdefault(key, []).append(fp.GetReference())

    def natural(ref):
        head = ref.rstrip("0123456789")
        return head, int(ref[len(head):] or 0)

    with open(os.path.join(out, name + "_bom.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        w.writerow(["Designator", "Footprint", "Quantity", "Value", "LCSC Part #"])
        for (footprint, value, lcsc), refs in sorted(groups.items(), key=lambda kv: natural(sorted(kv[1], key=natural)[0])):
            refs.sort(key=natural)
            w.writerow([", ".join(refs), footprint, len(refs), value, lcsc])
    with open(os.path.join(out, name + "_designators.csv"), "w", encoding="utf-8-sig") as f:
        for ref in sorted((r for refs in groups.values() for r in refs), key=natural):
            f.write(f"{ref}:1\n")
    print(f"wrote {out}: {sum(len(v) for v in groups.values())} placed parts in {len(groups)} BOM lines")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "RigHat_A")
