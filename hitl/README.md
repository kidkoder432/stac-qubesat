# HITL: the same scenario on the simulator and on the PyCubed

`run.py` plays a scripted scenario (boot, deploy, science, a ground command, a brown-out, a reboot,
"jump to day 14") **twice**: once on the simulator, once on the real board, and compares what each one did.
The clock is fake on both sides and this program drives it, so hours of mission time pass in about
a minute and both runs see exactly the same inputs.

**Real on the board:** the flight code, the CircuitPython interpreter and heap, the SD card, float32 maths.
**Fake on the board:** clock, burn wire (nothing is ever energised), payload (a clean ODMR curve), radio
(in memory: packets it "sends" are recorded, ground commands are injected), battery and temperature.

**What is compared:** state, mission time, sweep progress, science credit, last commanded state, burn count,
errors, number of science files and rows (a snapshot after each `snap` step); every packet the satellite
sent (sweep chunks decoded and compared with a small tolerance, the rest byte for byte); every science row
that reached the SD card. It also prints the lowest free heap it saw on the board.

## Bench session

1. Copy `hitl/hitl_board.py` to the board next to the NewCode files (and `lib/`). `protocol.py` must be there too.
2. `pip install pyserial`, plug the board in, find its port: `ls /dev/cu.usbmodem*`
3. `python3 hitl/run.py both short --port /dev/cu.usbmodem1101` first (a few minutes), then `basic`, then `digipeater`.

What it changes on the board: the NVM bytes (saved at the start, put back at the end) and the folder `/sd/hitl`
(emptied at the start and the end). Nothing else on the SD card is touched. If a run is killed in the middle,
the NVM is left as the test set it (deploy flag included). On a bench board that is harmless, but a reset
and a look at `status` is a good idea.

Without a board: `python3 hitl/run.py local basic` runs the same harness on the laptop against the simulator.
`python3 hitl/test_hitl.py` tests the tooling itself, including the serial link against an emulated board.

## Reading the result

* "The runs agree": same states, packets and science data.
* A difference prints where it first shows up (snapshot number and time, packet number, row number).
  The first difference matters; later ones usually follow from it.
* Differences that mean something: a different state or credit means the schedule behaves differently on
  the board; fewer packets or rows usually means the board ran out of time or memory (watch the heap lines);
  an error from the board comes with its traceback.
* Not covered: real SPI/RF, the real payload, the burn wire, power, timing of real blocking calls, a command
  built on a laptop with real AES (the board builds its own commands here, with its own AES).

## Adding a scenario

Add a list of steps to `SCENARIOS` in `run.py`: `("advance", s)`, `("snap",)`, `("state", code)`,
`("battery", v)`, `("temperature", c)`, `("mission_time", s)`, `("reboot",)`.
