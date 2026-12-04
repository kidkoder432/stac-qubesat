#!/bin/sh
# Compile the board files to .mpy (only the ones that changed) and copy only what differs onto the
# CIRCUITPY drive. Nothing on the board is deleted.
# Usage: ./deploy_to_board.sh [/path/to/CIRCUITPY]     (default /Volumes/PYCUBED)

cd "$(dirname "$0")" || exit 1
python3 tools/build_mpy.py || exit 1

SRC="$(pwd)/build/board/"          # the trailing slash matters: copy the CONTENTS, not a folder called board
DEST="${1:-/Volumes/PYCUBED}"

if [ ! -d "$DEST" ]; then
    echo "CIRCUITPY is not mounted at $DEST (pass the path as an argument if it is elsewhere)." >&2
    exit 1
fi

# -c compares checksums, so a file that was rebuilt but is byte-for-byte the same is skipped (the board
# is FAT with 2 s timestamps, so timestamps alone are unreliable). The board reloads after every write,
# so fewer writes also means fewer reloads.
rsync -rc --no-perms --no-owner --no-group --itemize-changes \
    --exclude '__pycache__/' --exclude '.DS_Store' --exclude '._*' \
    "$SRC" "$DEST/" | grep -v '^\.d' || true

sync
echo "Done. Eject before unplugging (the board reloads on its own after a write)."
