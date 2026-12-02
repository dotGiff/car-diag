#!/usr/bin/env python3
"""Convert a photo or screenshot (HEIC from an iPhone, PNG, JPEG, ...) to a JPEG small enough to read.

  ./diag run photo <in> <out.jpg> [--max 1400]       # longest side in pixels (default 1400)
  (Windows cmd/PowerShell: .\\diag.cmd run photo ...)

Uses `sips` on macOS. Elsewhere: Pillow (+ pillow-heif for HEIC; `pip install -r requirements-optional.txt`),
then ImageMagick (`magick`/`convert`) if it's on PATH. Never touches the car or the adapter.
The JPEG it writes carries no EXIF (GPS, camera, dates), XMP, IPTC or comments: `strip_jpeg_metadata` keeps
only the pixels, the color profile and the orientation, so a photo is safe to keep in a public folder.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path


# APPn segments kept: APP0 (JFIF header), APP2 only when it's an ICC color profile, APP14 (Adobe color transform).
# Everything else that can carry personal data is dropped: APP1 (Exif with GPS, XMP), APP3–APP13, APP15, COM.
_KEEP_APP = {0xE0: None, 0xE2: b"ICC_PROFILE\0", 0xEE: b"Adobe"}


def _orientation(tiff):
    """EXIF orientation (1–8) from a TIFF block (the bytes after 'Exif\\0\\0'), or None."""
    try:
        end = {b"II": "little", b"MM": "big"}[bytes(tiff[:2])]
        ifd = int.from_bytes(tiff[4:8], end)
        n = int.from_bytes(tiff[ifd:ifd + 2], end)
        for k in range(n):
            e = ifd + 2 + 12 * k
            if int.from_bytes(tiff[e:e + 2], end) == 0x0112:
                v = int.from_bytes(tiff[e + 8:e + 10], end)
                return v if 1 <= v <= 8 else None
    except (KeyError, IndexError, ValueError):
        return None
    return None


def _orientation_app1(v):
    """A minimal APP1 Exif segment holding only the orientation tag (big-endian TIFF, one IFD entry)."""
    tiff = b"MM\0*" + (8).to_bytes(4, "big") + (1).to_bytes(2, "big") + bytes.fromhex("01120003") \
        + (1).to_bytes(4, "big") + v.to_bytes(2, "big") + b"\0\0" + (0).to_bytes(4, "big")
    body = b"Exif\0\0" + tiff
    return b"\xff\xe1" + (len(body) + 2).to_bytes(2, "big") + body


def strip_jpeg_metadata(data):
    """JPEG bytes → the same image with no EXIF/GPS, XMP, IPTC, comments or data after the end marker.

    Keeps the image data, quantization/Huffman tables, the JFIF header, an ICC profile and the orientation
    (rewritten as a one-tag EXIF block, so a sideways phone photo still shows upright). Stdlib only.
    Raises ValueError if `data` isn't a JPEG."""
    data = bytes(data)
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG (no FFD8 start marker)")
    out, i, orient, n = [b"\xff\xd8"], 2, None, len(data)
    while i < n:
        if data[i] != 0xFF:
            raise ValueError(f"bad JPEG marker at byte {i}")
        while i + 1 < n and data[i + 1] == 0xFF:  # fill bytes
            i += 1
        if i + 1 >= n:
            break
        m = data[i + 1]
        if m == 0xD9:  # end of image: anything after it (MPF thumbnails, motion-photo data) is dropped
            out.append(b"\xff\xd9")
            break
        if 0xD0 <= m <= 0xD7 or m == 0x01:
            out.append(data[i:i + 2])
            i += 2
            continue
        ln = int.from_bytes(data[i + 2:i + 4], "big")
        seg = data[i:i + 2 + ln]
        i += 2 + ln
        if m == 0xE1 and seg[4:10] == b"Exif\0\0":
            orient = _orientation(seg[10:]) or orient
            continue
        if 0xE0 <= m <= 0xEF:
            if m in _KEEP_APP and (_KEEP_APP[m] is None or seg[4:4 + len(_KEEP_APP[m])] == _KEEP_APP[m]):
                out.append(seg)
            continue
        if m == 0xFE:  # comment
            continue
        out.append(seg)
        if m == 0xDA:  # start of scan: copy the entropy-coded data up to the next real marker
            j = i
            while j + 1 < n and not (data[j] == 0xFF and data[j + 1] not in (0x00, *range(0xD0, 0xD8))):
                j += 1
            out.append(data[i:j])
            i = j
    if orient and orient != 1:
        k = 2 + (len(out[1]) if len(out) > 1 and out[1][:2] == b"\xff\xe0" else 0)
        joined = b"".join(out)
        return joined[:k] + _orientation_app1(orient) + joined[k:]
    return b"".join(out)


def strip_file(path):
    """Rewrite a JPEG file in place without its metadata (see strip_jpeg_metadata)."""
    p = Path(path)
    p.write_bytes(strip_jpeg_metadata(p.read_bytes()))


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
            strip_file(dst)  # sips and ImageMagick copy the EXIF block (GPS included) into the JPEG
            print(dst)
            return
    sys.exit("Can't convert images here. Install the optional packages into the venv:\n"
             "  pip install -r requirements-optional.txt   (Pillow + pillow-heif)\n"
             "or ImageMagick. Or export the photo as JPEG on the phone (iPhone: Settings > Camera > Formats > "
             "Most Compatible) and read it directly.")


if __name__ == "__main__":
    main()
