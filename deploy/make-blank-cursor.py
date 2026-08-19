#!/usr/bin/env python3
"""Generate a fully transparent Xcursor theme.

cage draws a default pointer until a client sets its own cursor, so an
untouched panel shows a stray arrow. CSS cursor:none only applies after
chromium handles a pointer event, which never happens on a panel nobody has
touched.

STATUS: this does not currently suppress the arrow on cage 0.10 / wlroots on
a Pi 5. The theme is installed and XCURSOR_THEME is set, and the file matches
the Xcursor spec, but the compositor still draws its built-in pointer. Kept
because it is harmless, costs nothing, and works on compositors that do honour
the theme. See the known issues section of the README.

Xcursor format: an 'Xcur' header, a table of contents, then one image chunk of
ARGB pixels.
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

MAGIC = b"Xcur"
HEADER_SIZE = 16
VERSION = 0x00010000
CHUNK_HEADER_SIZE = 36
IMAGE_TYPE = 0xFFFD0002

# Cursor names a compositor or toolkit may ask for. All resolve to the same
# transparent image.
NAMES = [
    "left_ptr", "default", "arrow", "top_left_arrow", "pointer",
    "hand1", "hand2", "xterm", "text", "watch", "wait", "progress",
    "crosshair", "cell", "not-allowed", "grab", "grabbing",
    "sb_h_double_arrow", "sb_v_double_arrow", "move", "all-scroll",
]

# Sizes a theme is normally expected to provide.
SIZES = (16, 24, 32, 48, 64)


def build() -> bytes:
    """One 1x1 fully transparent image registered at every nominal size."""
    toc = b""
    images = b""
    # Header + one TOC entry (12 bytes) per size.
    offset = HEADER_SIZE + 12 * len(SIZES)

    for size in SIZES:
        image = struct.pack(
            "<IIIIIIIII",
            CHUNK_HEADER_SIZE,  # header size
            IMAGE_TYPE,         # chunk type
            size,               # subtype: nominal size
            1,                  # version
            1,                  # width
            1,                  # height
            0,                  # xhot
            0,                  # yhot
            0,                  # delay ms
        ) + struct.pack("<I", 0x00000000)  # one transparent ARGB pixel
        toc += struct.pack("<III", IMAGE_TYPE, size, offset)
        images += image
        offset += len(image)

    header = struct.pack("<4sIII", MAGIC, HEADER_SIZE, VERSION, len(SIZES))
    return header + toc + images


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else "/usr/local/share/icons/blank")
    cursors = root / "cursors"
    cursors.mkdir(parents=True, exist_ok=True)

    blob = build()
    primary = cursors / NAMES[0]
    primary.write_bytes(blob)

    for name in NAMES[1:]:
        target = cursors / name
        if target.exists() or target.is_symlink():
            target.unlink()
        # Symlink so the theme stays a few hundred bytes total.
        target.symlink_to(NAMES[0])

    (root / "index.theme").write_text(
        "[Icon Theme]\nName=blank\nComment=Fully transparent cursors for kiosk panels\n",
        encoding="utf-8",
    )
    print("wrote {0} ({1} names, {2} bytes each)".format(root, len(NAMES), len(blob)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
