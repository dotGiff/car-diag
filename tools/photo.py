#!/usr/bin/env python3
"""Convert a photo or screenshot (HEIC from an iPhone, PNG, JPEG, ...) to a JPEG small enough to read.

  ./diag run photo <in> <out.jpg> [--max 1400]       # longest side in pixels (default 1400)
  (Windows cmd/PowerShell: .\\diag.cmd run photo ...)

Uses `sips` on macOS. Elsewhere: Pillow (+ pillow-heif for HEIC; `pip install -r requirements-optional.txt`),
then ImageMagick (`magick`/`convert`) if it's on PATH. Never touches the car or the adapter.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path


def with_sips(src, dst, mx):
    if sys.platform != "darwin" or not shutil.which("sips"):
        return False
    r = subprocess.run(["sips", "-s", "format", "jpeg", "-Z", str(mx), str(src), "--out", str(dst)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"sips failed: {r.stderr.strip() or r.stdout.strip()}", file=sys.stderr)
        return False
    return True


def with_pillow(src, dst, mx):
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return False
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:
        if src.suffix.lower() in (".heic", ".heif"):
            print("Pillow is installed but pillow-heif isn't, so HEIC can't be read with it.", file=sys.stderr)
            return False
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail((mx, mx))
        im.convert("RGB").save(dst, "JPEG", quality=85)
    return True


def with_magick(src, dst, mx):
    exe = shutil.which("magick") or (shutil.which("convert") if sys.platform != "win32" else None)
    if not exe:  # on Windows `convert` is a system disk tool, never ImageMagick
        return False
    r = subprocess.run([exe, str(src), "-auto-orient", "-resize", f"{mx}x{mx}>", "-quality", "85", str(dst)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"ImageMagick failed: {r.stderr.strip()}", file=sys.stderr)
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--max", type=int, default=1400, help="longest side in pixels")
    a = ap.parse_args()
    src, dst = Path(a.src).expanduser(), Path(a.dst).expanduser()
    if not src.is_file():
        sys.exit(f"no such file: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    for fn in (with_sips, with_pillow, with_magick):
        if fn(src, dst, a.max):
            print(dst)
            return
    sys.exit("Can't convert images here. Install the optional packages into the venv:\n"
             "  pip install -r requirements-optional.txt   (Pillow + pillow-heif)\n"
             "or ImageMagick. Or export the photo as JPEG on the phone (iPhone: Settings > Camera > Formats > "
             "Most Compatible) and read it directly.")


if __name__ == "__main__":
    main()
