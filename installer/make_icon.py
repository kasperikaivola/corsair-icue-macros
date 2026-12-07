"""Draws the program icon and writes daemon/assets/gkeys.ico (all sizes Windows asks for).

    daemon\\.venv\\Scripts\\python installer\\make_icon.py [--preview out.png]

A G-key keycap: dark cap, lighter top face, a blue "G", and an RGB light strip along the
front edge. Small sizes drop the face and strip so the letter stays readable. The .ico is
checked in; run this again only to change the art.
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QFont, QGuiApplication, QImage, QLinearGradient, QPainter,
                           QPainterPath, QPen)

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "daemon" / "assets" / "gkeys.ico"
SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def draw(size: int) -> QImage:
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    s = float(size)
    small = size <= 24

    # the cap
    m = s * (0.02 if small else 0.04)
    cap = QRectF(m, m, s - 2 * m, s - 2 * m)
    g = QLinearGradient(cap.topLeft(), cap.bottomLeft())
    g.setColorAt(0, QColor("#343c4f"))
    g.setColorAt(1, QColor("#141821"))
    p.setPen(QPen(QColor("#07080c"), max(1.0, s / 64)))
    p.setBrush(g)
    p.drawRoundedRect(cap, s * 0.2, s * 0.2)

    # the top face, a little up from the middle like a real keycap
    face = QRectF(s * 0.15, s * 0.11, s * 0.70, s * 0.66) if not small else cap
    if not small:
        fg = QLinearGradient(face.topLeft(), face.bottomLeft())
        fg.setColorAt(0, QColor("#4a5570"))
        fg.setColorAt(1, QColor("#2a3142"))
        p.setPen(QPen(QColor(0, 0, 0, 90), max(1.0, s / 96)))
        p.setBrush(fg)
        p.drawRoundedRect(face, s * 0.14, s * 0.14)

    # the RGB strip along the front edge
    if size >= 32:
        strip = QRectF(s * 0.2, s * 0.835, s * 0.6, max(2.0, s * 0.06))
        lg = QLinearGradient(strip.topLeft(), strip.topRight())
        for at, c in ((0, "#ff3d6e"), (0.35, "#ffb020"), (0.65, "#22e08a"), (1, "#2a9dff")):
            lg.setColorAt(at, QColor(c))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(lg)
        p.drawRoundedRect(strip, strip.height() / 2, strip.height() / 2)

    # the letter, as a path so it is centred on its real outline
    font = QFont("Segoe UI", 10)
    font.setWeight(QFont.Weight.Black if small else QFont.Weight.Bold)
    path = QPainterPath()
    path.addText(QPointF(0, 0), font, "G")
    box = path.boundingRect()
    target_h = face.height() * (0.78 if small else 0.64)
    k = target_h / box.height()
    p.translate(face.center().x() - box.center().x() * k, face.center().y() - box.center().y() * k)
    p.scale(k, k)
    tg = QLinearGradient(box.topLeft(), box.bottomLeft())
    tg.setColorAt(0, QColor("#7fe0ff"))
    tg.setColorAt(1, QColor("#1a7dff"))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(tg)
    p.drawPath(path)
    p.end()
    return img


def dib(img: QImage) -> bytes:
    """A 32-bit icon bitmap: header with doubled height, BGRA rows bottom-up, empty AND mask."""
    img = img.convertToFormat(QImage.Format.Format_ARGB32)  # little endian: B, G, R, A
    w, h = img.width(), img.height()
    header = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    rows = [bytes(img.constScanLine(y))[: w * 4] for y in range(h)]
    mask_row = b"\0" * (((w + 31) // 32) * 4)
    return header + b"".join(reversed(rows)) + mask_row * h


def png(img: QImage) -> bytes:
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(data)


def ico(images: list[QImage]) -> bytes:
    """Classic bitmaps up to 64 px (every loader reads them), PNG above (Vista+)."""
    blobs = [dib(i) if i.width() <= 64 else png(i) for i in images]
    out = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    for img, blob in zip(images, blobs):
        side = img.width() if img.width() < 256 else 0
        out += struct.pack("<BBBBHHII", side, side, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    return out + b"".join(blobs)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview", help="also write a PNG strip of all sizes")
    args = ap.parse_args()
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])  # noqa: F841 - fonts
    images = [draw(n) for n in SIZES]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(ico(images))
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
    if args.preview:
        width = sum(i.width() for i in images) + 10 * len(images)
        strip = QImage(width, 256, QImage.Format.Format_ARGB32_Premultiplied)
        for bg, top in (("#f3f3f3", 0),):
            strip.fill(QColor(bg))
        p = QPainter(strip)
        x = 5
        for i in images:
            p.drawImage(x, 256 - i.height(), i)
            x += i.width() + 10
        p.end()
        strip.save(args.preview)


if __name__ == "__main__":
    main()
