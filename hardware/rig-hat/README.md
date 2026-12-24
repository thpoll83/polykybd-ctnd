# Rig HAT (rev A)

A Raspberry Pi 4 HAT for the HIL rig. It replaces the hand-wired RUN/BOOTSEL
circuit and adds key presses on both keyboard halves, a switched connection to
either half's debug port, and a switched 5 V light.
KiCad 9 project, 4 layers, fully routed: 0 ERC violations, 0 open connections;
DRC reports only the 3 known thermal reliefs on J1 (see *Edit and check*).

| Top | Bottom |
|---|---|
| ![The rig HAT from the top, with the hand-soldered headers fitted](renders/rig_hat_side.png) | ![The rig HAT from below: the Pi area hatch, the GPIO socket and the keycap art](renders/rig_hat_under.png) |

More views in [`renders/`](renders/). Gerbers, drill files, BOM and placement
files: [`Gerber/RigHat_A/`](Gerber/RigHat_A/) (see *Fabrication files*).

## What is on the board

| Circuit | Parts | Pi pins (BCM) |
|---|---|---|
| RUN and BOOTSEL, per half | MMBT2222A low-side switch, 1k base resistor, 82k base pull-down, 100 nF on the pin when its jumper (J8-J11) is fitted. The circuit of [`docs/RIG_HARDWARE.md`](../../docs/RIG_HARDWARE.md) | 17/18 left, 22/23 right (`config.yaml` `gpio:`) |
| Key presses, 40 per half | LTV-247-V-G-HC optocouplers (LCSC C18186217), one channel per matrix position, between the row line (collector) and the column line (emitter). Three held keys at three corners of a rectangle on one half make the fourth corner read as pressed (see *Key presses and ghost keys*) | 10 data, 11 clock, 8 latch (the SPI0 pins, driven as GPIO); 25 output enable |
| LED drive | ten 74HC595BQ (DHVQFN-16, the part on the keyboard, LCSC C730243) in one chain; chip 0-4 = left rows 1-5, chip 5-9 = right rows 1-5, QA-QH = columns 1-8. 330 R per LED (4x0402 arrays, LCSC C43557), about 5.5 mA | |
| Debug port, left or right | two 74CBTLV3257 FET switches connect the Pi to the DBG3 port of one half at a time. The switches pass signals both ways | 21 SCLK, 20 SDIN, 19 D-C, 26 RESET, 5 SR_CLOCK, 6 SR_DATA, 13 SR_LATCH; 16 select (low = left), 24 enable |
| Supply voltages | ADS1115 16-bit ADC, 47k/47k dividers, 100 nF filters: VDD and VSUP of both halves | I2C1: 2 SDA, 3 SCL; address 0x48 |
| Light | AO3400A low-side switch for a 5 V LED strip, three wire pads | 12 (PWM0) |

`SR_OE_N` has a 10k pull-up: the key outputs stay off until the rig has written
zeros and drives BCM 25 low.

The debug switches have a 10k pull-up on their enable line (BCM 24): both halves
stay disconnected from the Pi until the rig drives it low. While a half is
connected, keep the Pi pins as inputs unless the rig drives that signal on
purpose, or the Pi and the keyboard drive the same line.

The debug connectors (1x10, 2.54 mm) have the pinout of the keyboard's DBG3, so a
straight cable fits:

| Pin | Keyboard signal | HAT connection | Use |
|---|---|---|---|
| 1 | GND | GND | Common reference for all pins and for RUN/BOOTSEL |
| 2 | SCLK_RAW: display SPI clock, GP6, before the buffers | switch → BCM 21 | Shows display traffic. The bus runs at 10 MHz: the Pi sees activity and levels, not single bits; a logic analyser on the header sees bits |
| 3 | SDIN_RAW: display SPI data, GP7 | switch → BCM 20 | As pin 2 |
| 4 | D-C: data/command select, GP8 | switch → BCM 19 | As pin 2 |
| 5 | RESET: reset of all displays, GP9 | switch → BCM 26 | Read: the reset pulse at boot. Drive high: keeps the master's displays lit in BOOTSEL (the line has no pull-up on the keyboard) |
| 6 | SR_CLOCK: display-select shift registers, GP27 | switch → BCM 5 | With pins 7 and 8: which keycap display is selected |
| 7 | SR_DATA, GP26 | switch → BCM 6 | As pin 6 |
| 8 | SR_LATCH, GP28 | switch → BCM 13 | As pin 6 |
| 9 | VDD: 3.3 V rail | 47k/47k divider → ADS1115 AIN0 (left), AIN2 (right) | Regulator output and brown-outs. Volts = reading x 2 |
| 10 | VSUP: display charge pump and LED supply after the SY6280 current limiter, about 5 V | 47k/47k divider → ADS1115 AIN1 (left), AIN3 (right) | Sag at full LED brightness, the current limiter cutting in. Volts = reading x 2 |

Pins 9 and 10 are not switched: the ADS1115 (I2C1, BCM 2/3, address 0x48)
measures both halves at any time. A divider loads a rail with about 53 µA.

Each keyboard half's matrix connects with a 2x8 2.54 mm header (J3 left, J4
right). The row facing the key cells has the columns in order, COL1 on the
right; the outer row has the rows and three GND pins. Each line of the table is
one pin pair, from left to right as seen from the top side:

| Pin, outer row | Signal | Pin, facing the cells | Signal |
|---|---|---|---|
| 15 | ROW1 | 16 | COL8 |
| 13 | ROW2 | 14 | COL7 |
| 11 | ROW3 | 12 | COL6 |
| 9 | ROW4 | 10 | COL5 |
| 7 | ROW5 | 8 | COL4 |
| 5 | GND | 6 | COL3 |
| 3 | GND | 4 | COL2 |
| 1 | GND | 2 | COL1 |

Columns 1-8 are GP10-GP16 and GP3, rows 1-5 are GP18-GP22. The halves have no
connector for the matrix lines yet: wire them to the RP2040 pins.

RUN and BOOTSEL of both halves are on one 2x3 2.54 mm header (J7), left of the
GPIO socket; the left column is the left half:

| Pins | 1, 2 | 3, 4 | 5, 6 |
|---|---|---|---|
| Left half, right half | RUN | BOOTSEL | GND |

Each RUN and BOOTSEL line has a 100 nF capacitor to GND behind a jumper, on four
1x2 2.54 mm headers right of the ADC (J8 left RUN, J9 left BOOTSEL, J10 right
RUN, J11 right BOOTSEL). Without a jumper the line has no capacitor.

Every header pin has its signal name in the silkscreen.

The light pads (J2, 1.1 mm drills for wires up to 0.5 mm², 0.9 mm conductor) sit between the
RUN/BOOTSEL header J7 and the GPIO socket's 5 V pins, with the switch below them. They take a 5 V LED strip
that limits its own current (one with built-in resistors and no controller):

| Pad | Use |
|---|---|
| 1 +5V | Strip + when it runs from the Pi's 5 V, up to about 0.5 A |
| 2 LED- | Strip -, switched by the AO3400A |
| 3 GND | The - of a separate 5 V supply for a longer strip; its + goes to the strip + directly |

Dim it with hardware PWM on BCM 12 at 25 kHz or more (`dtoverlay=pwm,pin=12,func=4`,
period 40000 ns in `/sys/class/pwm`). The track and the MOSFET carry 1 A.

## Wiring

![Wiring of the rig HAT: J3/J4 to the matrix pins of each half, J5/J6 to DBG3, J7 to RUN and BOOTSEL, J2 to the light](wiring.svg)

[`tools/wiring_svg.py`](tools/wiring_svg.py) draws the diagram from the board
file (`python3 tools/wiring_svg.py`). Each half gets four cables:

1. J3 (left) or J4 (right) to the RP2040 matrix pins, 13 wires and GND, as in the
   table above.
2. J5 (left) or J6 (right) to the half's DBG3 header, with a straight 10-wire cable.
3. J7 to the half's RUN and BOOTSEL pads: pins 1, 3, 5 to the left half, pins 2,
   4, 6 to the right half.
4. The half's USB-C to the Pi's USB hub, on the ports in `config.yaml` `usb:`.

The light strip goes to J2. Plug the HAT onto the Pi with the Pi switched off.

## Software

[`station/rig_hat.py`](../../station/rig_hat.py) drives the HAT.

To bench-test a board on a separate Pi 3 or 4 (Raspberry Pi OS Bookworm or newer),
run this as the normal user, before the HAT is plugged on:

```bash
curl -fsSL https://raw.githubusercontent.com/thpoll83/polykybd-ctnd/main/scripts/hat-bench-setup.sh | bash
```

[`scripts/hat-bench-setup.sh`](../../scripts/hat-bench-setup.sh) clones the repo into
`~/polykybd-ctnd`, installs the packages the driver needs, turns I2C on and sets
`hat: enabled: true`. It does not install the station and refuses to run on the rig.
On a Pi 3 the light is only on or off.

On the rig, enable the HAT by hand:

1. I2C for the ADS1115: `sudo raspi-config nonint do_i2c 0`. It sets
   `dtparam=i2c_arm=on` and loads the `i2c-dev` module, which makes
   `/dev/i2c-1`. To dim the light, add `dtoverlay=pwm,pin=12,func=4` to
   `/boot/firmware/config.txt` (without it the light is only on or off).
   Reboot. `setup.sh` does not do these steps.
2. `config/config.yaml`: `hat: enabled: true`. `hat: max_keys` (default 10)
   limits the keys held at once; each key draws about 6 mA from the Pi's 3.3 V.

A key is `side:row:col`, with row 1-5 and column 1-8 as on the silkscreen
(ROWn, COLn). `from_matrix(row, col)` converts a split72 matrix position (row
0-9, column 0-7) to it.

```bash
python3 -m station.rig_hat check left:5:1 left:4:1 left:5:3   # ghost keys of a key set, no hardware
python3 -m station.rig_hat tap left:5:1 right:4:8 left:5:3 left:2:4 --hold 0.1
python3 -m station.rig_hat release                            # all keys up
python3 -m station.rig_hat supplies                           # VDD and VSUP of both halves
python3 -m station.rig_hat debug left                         # or right, off; prints the line levels
python3 -m station.rig_hat light 0.5
```

`--hold` accepts 0 to 10 seconds. For a longer press, use `press()` and
`release()` in Python.

The commands that drive the HAT take the rig lock (`var/rig.lock`, as the UI and
the CI runners do) and refuse while another process holds it.

In Python:

```python
from station.rig_hat import KeyMatrix, claim, from_matrix

with claim():                   # needs hat.enabled; takes the rig lock or raises HatUnavailable
    m = KeyMatrix()
    m.setup()                   # writes zeros, then turns the outputs on
    try:
        m.tap([from_matrix(4, 0), from_matrix(8, 7), from_matrix(1, 3)])
    finally:
        m.close()               # releases all keys, turns the outputs off
```

If a process is killed while it holds keys, the keys stay pressed until the
next `KeyMatrix.setup()`, which shifts in zeros first. `tap` and `release` call
it; `supplies`, `debug` and `light` do not. To release them, run
`python3 -m station.rig_hat release`.

### Key presses and ghost keys

An optocoupler is not a diode: a phototransistor that is on also conducts a
small current in reverse. The keyboard scans `ROW2COL` and keeps the columns it
does not read as inputs with pull-ups. So when held keys on one half connect a
row to a column through other rows and columns, that key reads as pressed too.
The simplest case: three held keys at three corners of a rectangle (two in one
row, two in one column) make the fourth corner read as pressed.

`KeyMatrix` refuses such a set with a `GhostError` that names the ghost keys, and
`check` lists them. Keys in one row, keys in one column, and keys on different
halves never make a ghost. For a shortcut with several modifiers, take a
modifier from the other half. Example on the split72 default keymap: left Ctrl
(left:5:1), left Shift (left:4:1) and left Alt (left:5:3) make X (left:4:3) read
as pressed. Right Shift (right:4:8) instead of left Shift has no ghost.

### Bench test when the board arrives

1. Without the keyboard: `supplies` reads about 0 V on all four inputs. Run `tap
   left:1:1 --hold 5` with a multimeter in diode mode, red on J3 pin 15 (ROW1),
   black on J3 pin 2 (COL1): it reads a low value while the key is held and open
   after.
2. With both halves wired and the host app showing the matrix
   (`polyctl matrix`, debug mode): tap one key of every row and every column on
   both halves, and check that the right key reads as pressed.
3. The ghost limit: `tap left:5:1 left:4:1 left:5:3 --allow-ghosts --hold 2`.
   Check whether left:4:3 reads as pressed. If it does not, the limit can be
   relaxed.
4. `debug left` and `debug right` with both halves running print the levels of
   the seven debug lines of that half. `debug off` disconnects both.
   `light 0.5` dims the strip.

## Parts and assembly

Every part in the schematic has an `LCSC` field (JLCPCB part number, checked
2026-11-29), so the BOM goes straight to JLC assembly:

```bash
kicad-cli sch export bom --fields 'Reference,Value,Footprint,LCSC,${QUANTITY}' \
  --labels 'Designator,Comment,Footprint,LCSC Part #,Qty' \
  --group-by 'Value,Footprint,LCSC' --exclude-dnp -o bom.csv rig_hat.kicad_sch
```

The resistors, capacitors, MMBT2222A and AO3400A are JLC basic parts. The rest are
extended parts. All assembled parts are on the top side, so the board needs
one-sided assembly only.

All connectors (J1 GPIO socket, J3/J4 keyboard, J5/J6 debug, J7 RUN/BOOTSEL, J8-J11 capacitor jumpers) are through-hole and
marked DNP: they are soldered by hand and are not in the assembly BOM. Their LCSC
numbers stay in the schematic as a reference (J1 C53207429, 2x20 female 8.5 mm;
J3/J4 C5383108, 2x8 2.54 mm; J5/J6 C5383117; J7 C42431837, 2x3 2.54 mm;
J8-J11 C3324910, 1x2 2.54 mm). J1 sits on the bottom side. The light pads J2
and the test pads TP1-TP3 are not parts.
`gen_schematic.py` stops when a part with a footprint has no LCSC number.

## Test points

Three bare 1.5 mm pads on the top side, below "PolyHat", for nets that no
connector reaches:

| Pad | Net | Use |
|---|---|---|
| TP1 | GND | probe ground |
| TP2 | SR_CHAIN5 | the chain link from the left half's last 74HC595 (U5) to the right half's first (U6) |
| TP3 | SR_OUT | the end of the chain (U10 QH'): data clocked through all 80 bits comes out here |

Every Pi signal can also be probed on the GPIO socket's pins, which are
through-hole and open on the top side.

## Mechanics

86.5 x 94 mm with 3 mm corners. In the HAT's frame (0, 0 = the HAT corner next to
GPIO pin 1) it reaches 64.5 mm above the HAT's top edge and 21.5 mm past its left
edge, into the open space beside the Pi, and ends 29.5 mm below the top edge,
above the Pi's flex connector: a connected flex cable passes the bottom edge, so
the board goes on and off without unplugging it. It does not extend past the
HAT's right edge, where the Pi's USB and Ethernet sockets stand higher than the
board. There are no mounting holes: the board sits on the 2x20 socket, which keeps
its HAT position (raspberrypi/hats drawing). There is no HAT ID EEPROM. Copper
keeps 1.5 mm from the board edge.

The ten key cells stand above the GPIO socket, one column per keyboard half, row 1
next to the keyboard headers on the top edge. A cell is 33 x 11 mm: the two
optocouplers side by side, then a strip with the two resistor arrays, the
74HC595BQ and its capacitor. All ten cells have the same placement and the same
copper. Left of the GPIO socket sit the RUN/BOOTSEL header J7 and the light pads
with their switch; a band below the socket holds the RUN/BOOTSEL drivers, the
debug switches, the ADC with the capacitor jumpers to its right, and the debug
headers along the bottom edge.

The top silkscreen names each functional block and draws a rounded rectangle
around its parts and its name: the ten key cells (ROW1-ROW5 KEYS per half), the
RUN/BOOTSEL drivers, the light switch, the two debug bus switches, the supply ADC
and the capacitor jumpers. "PolyHat" stands turned along the right edge. The
area of the Raspberry Pi 4 under the board has 45 deg stripes, 3 mm of
silkscreen and 3 mm without; they leave out the pads, the parts and the labels.

## Layers

| Layer | Use |
|---|---|
| F.Cu | all parts except J1; inside each cell the anode lines (under the optocoupler bodies) and the shift register's outputs; signals |
| In1.Cu | solid GND plane (thermal reliefs 0.25 mm gap, 0.3 mm spokes) |
| In2.Cu | the column buses (one per matrix column, straight through a half's five cells) and the row lanes; signals |
| B.Cu | J1; the shift registers' shared lanes (OE, LATCH, CLK, +3V3) and the data chain beside each column; signals |

## Edit and check

The KiCad files are the source. Rev A was generated by the scripts in `tools/`
(next section); since PR #195 the schematic and the board are edited in KiCad.
Do not run `gen_schematic.py`, `gen_pcb.py` or `route_board.py` over the
committed files: they would replace those edits. After an edit, refill the
zones, save, and check with the project file next to the board:

```bash
kicad-cli sch erc --severity-all --exit-code-violations rig_hat.kicad_sch
kicad-cli pcb drc --severity-all --schematic-parity --exit-code-violations rig_hat.kicad_pcb
```

The 3 `starved_thermal` reports on J1 pins 9 and 20 (GND) are known: both pins
reach GND through the In1.Cu plane.

## Fabrication files

`tools/export_fab.py` writes the files for the fab into `Gerber/<name>/`, in the
layout of the PolyKybd boards (JLC fabrication toolkit):

| File | Content |
|---|---|
| `RigHat_A.zip` | gerbers of the 4 copper layers, mask, paste, silkscreen and edge, the PTH and NPTH drill files and their maps |
| `RigHat_A_bom.csv` | Designator, Footprint, Quantity, Value, LCSC Part # |
| `RigHat_A_designators.csv` | one line per placed part |
| `RigHat_A_positions.csv` | Designator, Mid X, Mid Y, Rotation, Layer |
| `netlist.ipc` | IPC-D-356 netlist for the electrical test |

The hand-soldered connectors (J1, J3-J11, marked DNP) and the light's wire pads
(J2, marked "exclude from BOM" and "exclude from position files") are not in the
BOM and the placement file. The LCSC part numbers come from the footprints' LCSC
fields, which "Update PCB from Schematic" copies from the symbols; the export stops
if the board and the schematic disagree on a part's reference, value or LCSC number.
Run after every board change, from this folder:

```bash
python3 tools/export_fab.py RigHat_A
```

## How rev A was generated

The scripts need the Python that imports `pcbnew` (KiCad's own) with Shapely 2
installed in it (Ubuntu 24.04: `apt install python3-shapely`, version 2.0;
Shapely 1.8 does not work). Run the steps in a subshell that stops at the first
failure, so a rejected schematic is not built on:

```bash
(
  set -e
  python3 tools/gen_schematic.py   # rig_hat.kicad_sch; replaced only if every pin is on its net
  python3 tools/gen_pcb.py         # build/rig_hat.kicad_pcb: placement, cell copper, lanes, GND plane (unrouted)
  python3 tools/route_board.py /path/to/KiCadRoutingTools   # routes it; replaces rig_hat.kicad_pcb only if its DRC is clean
  kicad-cli sch erc --severity-all --exit-code-violations rig_hat.kicad_sch
  kicad-cli pcb drc --severity-all --schematic-parity --exit-code-violations rig_hat.kicad_pcb
)
```

`gen_pcb.py` writes to the git-ignored `build/` folder, so the committed board
stays routed until `route_board.py` replaces it with one that passes DRC.

The schematic is one A1 sheet with a framed group per functional block. Inside
a group the pins of a net are joined by wires; a net that leaves its group has a
label with the same name in each group it reaches.

The title on the silkscreen is in Inter Display (OFL, Debian package
`fonts-inter`). `tools/silk_art.py` copies its outline into the board as filled
polygons, so the board file needs no font, but regenerating it does.
`route_board.py` routes a copy without the silkscreen shapes, because the router
reads board graphics, and copies them back onto the routed board.

The back silkscreen is added to the finished board in place by
`tools/back_silk_art.py`: the Pi area as 45° stripes on the same lines as the
front, and above it the keycap star explosion of the PolyKybd T-shirt
(`merch/tshirt/polykybd-tee-star-explosion.svg` in the PolyKybd repo), mirrored
to read from the back. Keycaps that would touch a pad are left out. Its shapes
are in the group `back_silk_art`, which a second run replaces:

```bash
python3 tools/back_silk_art.py rig_hat.kicad_pcb /path/to/PolyKybd/merch/tshirt/polykybd-tee-star-explosion.svg
```

Made with KiCad 9.0.9 with the 8.0.9 footprint and symbol libraries (Ubuntu
packages kicad-footprints and kicad-symbols 8.0.9). The 9.0.9 libraries
differ, for example in J2's drill (1.15 mm instead of 1.1 mm), so regenerate
with the same libraries to get the same files. Also used: [KiCadRoutingTools](https://github.com/drandyhaas/KiCadRoutingTools)
0.24.2 (commit be713c5; `python3 build_router.py` builds its router). The same
input gives the same files.

## Routing

`gen_pcb.py` draws and locks the copper that repeats: in every cell a via under
the optocoupler body for each cathode (to the In1 plane), the anode lines on
F.Cu in eight levels under the bodies, ordered so no two cross, with staggered
45 deg steps to the resistor pads, the shift
register's outputs to the resistor arrays, its other pins to their B.Cu lanes,
a via outside the pad row for each emitter and the row line under the bodies.
Between the cells it draws the column buses and row lanes on In2, the shift
register lanes and the data chain on B.Cu, and a short track and via to the In1
plane for every other SMD pad on GND.

`route_board.py` routes the remaining 85 nets (GPIO socket, connectors, drivers,
debug switches, ADC, light) with KiCadRoutingTools at the project's rules: 0.2 mm
tracks, 0.15 mm clearance, 1.5 mm to the board edge, 0.6/0.3 mm vias, 0.3 mm for
+3V3 and 0.5 mm for the light current. It lowers no rule (`--escalation off`) and moves no locked copper; the
cleanup shortens or deletes copper, locked or not, only where it joins nothing
(in practice the ends of the locked lanes and buses past their last pin).
Then it shortens every track end that joins nothing and pulls the router's
tracks tight: each chain of segments between two branch points becomes as few
horizontal, vertical and 45 deg segments as the clearances allow. It repeats
this until a pass changes nothing, because a straightened chain can free the
space another chain needs. The copper `gen_pcb.py` draws uses the same angles.
