"""
Compile the board files to .mpy (CircuitPython 8.2.10) so they fit in the board's RAM.

The PyCubed's heap is small. Importing QubeSatFSM.py (52 KB) and Comms.py (30 KB) from source makes the
board compile them on the spot, which can fail with "MemoryError: memory allocation failed" (it did, in the
first HITL run). A .mpy is already compiled and takes far less RAM to import.

    python3 tools/build_mpy.py           writes build/board/*.mpy  (and lib/ underneath); only changed files
    python3 tools/build_mpy.py --force   recompile everything

Copy the contents of build/board/ to CIRCUITPY. DELETE the .py copies of the same modules from the board
first (code.py / main.py stay as .py). Keep hitl_board.mpy next to them for the HITL test.
Uses the same mpy-cross as tools/check_circuitpython.py (downloaded on first use).
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_circuitpython as C  # noqa: E402

OUT = os.path.join(C.ROOT, "build", "board")
NEVER = {"code.py", "main.py", "boot.py"}  # the board needs these as source


def _not_for_board(src, name):
    """Tests run on the laptop; on the board they only cost flash and copy time."""
    return name.startswith("test_") or os.sep + "test" + os.sep in src


FORCE = "--force" in sys.argv  # recompile everything


def main():
    cross = C.find_mpy_cross()
    if cross is None and C.download():
        cross = C.find_mpy_cross()
    if cross is None:
        print("mpy-cross not found; see tools/check_circuitpython.py")
        return 1
    compiled = skipped = 0
    for src in C.board_files():
        name = os.path.basename(src)
        if name in NEVER or _not_for_board(src, name):
            continue
        if os.path.dirname(src) == C.BOARD_DIR:
            rel = name
        elif os.path.basename(os.path.dirname(src)) == "hitl":
            rel = name
        else:
            rel = os.path.relpath(src, C.BOARD_DIR)
        dst = os.path.join(OUT, rel[:-3] + ".mpy")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src) and not FORCE:
            skipped += 1  # unchanged since the last build
            continue
        r = subprocess.run([cross, src, "-o", dst], capture_output=True, text=True)
        if r.returncode:
            print("FAILED", rel, r.stderr)
            return 1
        compiled += 1
        print("%-34s %7d -> %7d bytes" % (rel, os.path.getsize(src), os.path.getsize(dst)))
    print("compiled %d file(s), %d unchanged, into %s" % (compiled, skipped, OUT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
