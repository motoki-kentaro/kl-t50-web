"""KL-T50 Web label editor — Phase 1 server (runs on the Pi).

Stdlib HTTP server + PIL rendering. USB work is delegated to printer.py
running under the ble-venv python with sudo (pyusb needs root here).

  GET  /                editor page
  GET  /api/fonts       fonts installed on the Pi (curated scan)
  GET  /api/cassette    loaded tape cassette via GET_TAPE_SIZE probe
  GET  /api/docs        saved documents
  GET  /api/docs/<name> load one
  POST /api/docs/<name> save one (body = document JSON)
  DELETE /api/docs/<name>
  POST /api/preview     body = document JSON -> PNG preview
  POST /api/print       body = document JSON -> print result JSON
"""
import base64
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

import numpy as np
from PIL import Image, ImageDraw, ImageFont

try:
    import qrcode
    import qrcode.constants

    QR_EC = {
        "L": qrcode.constants.ERROR_CORRECT_L,
        "M": qrcode.constants.ERROR_CORRECT_M,
        "Q": qrcode.constants.ERROR_CORRECT_Q,
        "H": qrcode.constants.ERROR_CORRECT_H,
    }
except Exception:  # pragma: no cover - qrcode installed via apt on the Pi
    qrcode = None
    QR_EC = {}

BASE = os.path.dirname(os.path.abspath(__file__))
DOCS_DIR = os.path.join(BASE, "docs")
PRINTER_PY = os.path.join(BASE, "printer.py")

def _load_dotenv():
    """Minimal .env loader (stdlib only): KEY=VALUE lines next to this file.
    Real environment variables win; .env only fills in the gaps."""
    path = os.path.join(BASE, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
    except FileNotFoundError:
        pass


_load_dotenv()
# The printer subprocess needs pyusb. Point KLT50_BLE_PYTHON at a
# Python that can import usb (e.g. a venv) — via the environment
# or a .env file next to this script (see .env.sample).
BLE_PYTHON = os.environ.get("KLT50_BLE_PYTHON", "python3")
PORT = 8937

HEAD_DOTS = 128
# Per-width parameters. 9/12/18mm are calibrated on the real printer
# (2026-12-03); uncalibrated widths render previews with provisional
# content heights and are refused at print time.
# Built-in fallback for the tape calibration table; tapes.json next to this
# file (when present and valid) overrides it per width. Protocol bytes are
# written as hex strings in the JSON to match the published KL-M20 table.
DEFAULT_TAPES = {
    6: {"sig": 0x81, "payload2": 0x00, "width_mode": 0x00, "content_h": 44, "y_off": 42, "calibrated": False},
    9: {"sig": 0x85, "payload2": 0x00, "width_mode": 0x01, "content_h": 64, "y_off": -2, "transfer_h": 64, "frame_top": 2, "frame_bottom": 62, "calibrated": True},
    12: {"sig": 0x83, "payload2": 0x01, "width_mode": 0x00, "content_h": 96, "y_off": 14, "frame_top": 17, "frame_bottom": 108, "calibrated": True},
    18: {"sig": 0x87, "payload2": 0x03, "width_mode": 0x00, "content_h": 120, "y_off": -4, "frame_top": 4, "frame_bottom": 120, "calibrated": True},
    24: {"sig": 0x86, "payload2": 0x00, "width_mode": 0x00, "content_h": 120, "y_off": 4, "calibrated": False},
}


def _load_tapes():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tapes.json")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        tapes = {}
        for key, spec in raw.items():
            entry = dict(DEFAULT_TAPES.get(int(key), {}))
            entry.update(spec)
            for field in ("sig", "payload2", "width_mode"):
                if isinstance(entry.get(field), str):
                    entry[field] = int(entry[field], 0)
            tapes[int(key)] = entry
        return tapes or dict(DEFAULT_TAPES)
    except Exception:
        return dict(DEFAULT_TAPES)


TAPES = _load_tapes()
MARGIN = 28
FEED_TRAILER_COLS = 100  # blank paper-feed after the image (see do_print)
GAP = 28
MAX_COLUMNS = 4000
MAX_BODY_BYTES = 8_000_000  # must exceed sanitize_doc's 5.5M-char image cap + JSON overhead
ROTATE_IN_VERTICAL = set("ー―")

FONT_CANDIDATES = [
    ("Noto Sans JP 太字", "/usr/share/fonts/downloadfont/NotoSansJP-Bold.ttf", 0),
    ("Noto Sans JP 標準", "/usr/share/fonts/downloadfont/NotoSansJP-Regular.ttf", 0),
    ("Noto Sans JP 中太", "/usr/share/fonts/downloadfont/NotoSansJP-Medium.ttf", 0),
    ("Noto Sans JP 細字", "/usr/share/fonts/downloadfont/NotoSansJP-Light.ttf", 0),
    ("Noto Sans CJK JP 太字", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
    ("Noto Sans CJK JP 標準", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("Noto Serif CJK JP 太字", "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc", 0),
    ("Noto Serif CJK JP 標準", "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc", 0),
    ("BIZ UDGothic 太字", "/usr/share/fonts/downloadfont/BIZUDGothic-Bold.ttf", 0),
    ("BIZ UDGothic 標準", "/usr/share/fonts/downloadfont/BIZUDGothic-Regular.ttf", 0),
    ("IPAゴシック", "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf", 0),
    ("IPA Pゴシック", "/usr/share/fonts/opentype/ipafont-gothic/ipagp.ttf", 0),
    ("IPA明朝", "/usr/share/fonts/opentype/ipafont-mincho/ipam.ttf", 0),
    ("IPA P明朝", "/usr/share/fonts/opentype/ipafont-mincho/ipamp.ttf", 0),
]


def _font_id(path, index):
    return "fc-" + hashlib.sha1(f"{path}|{index}".encode()).hexdigest()[:10]


_CJK_REGION_SUFFIXES = (" HK", " KR", " SC", " TC")
_STYLE_RANK = {"Regular": 0, "Bold": 1, "Medium": 2, "SemiBold": 3,
               "ExtraBold": 4, "Black": 5, "Light": 6, "ExtraLight": 7, "Thin": 8}
_FAMILY_ORDER = ["Noto Sans JP", "Noto Sans CJK JP", "Noto Serif CJK JP",
                 "Noto Sans Mono CJK JP", "BIZ UDGothic"]


def _enumerate_fc_fonts():
    """All Japanese-capable fonts installed on the host, via fontconfig.

    Ids are stable hashes of (path, index) so saved documents keep pointing
    at the same font across restarts and list changes. The JP variant of
    each CJK family is kept (the TTCs carry HK/KR/SC/TC faces at other
    indices); variable-font named instances are skipped (not addressable
    through PIL's index parameter); (family, style) duplicates collapse.
    Returns [] when fontconfig is unavailable.
    """
    try:
        out = subprocess.run(
            ["fc-list", ":lang=ja", "-f", "%{family}|%{style}|%{file}|%{index}\n"],
            capture_output=True, text=True, timeout=20)
        lines = out.stdout.splitlines()
    except Exception:
        return []
    entries = []
    for line in lines:
        parts = line.split("|")
        if len(parts) != 4:
            continue
        family = parts[0].split(",")[0].strip()
        style = parts[1].split(",")[0].strip() or "Regular"
        path = parts[2].strip()
        try:
            index = int(parts[3] or 0)
        except ValueError:
            continue
        if not family or not os.path.exists(path):
            continue
        if "VariableFont" in os.path.basename(path):
            continue
        if family.endswith(_CJK_REGION_SUFFIXES):
            continue
        entries.append((family, style, path, index))
    entries.sort(key=lambda e: (e[2], e[3]))
    fonts, alias = [], {}
    seen = {}
    for family, style, path, index in entries:
        key = (family, style)
        if key not in seen:
            label = family if style == "Regular" else f"{family} {style}"
            seen[key] = {"id": _font_id(path, index), "label": label,
                         "path": path, "index": index,
                         "_family": family, "_style": style}
            fonts.append(seen[key])
        alias[(path, index)] = seen[key]["id"]

    def sort_key(f):
        fam = (_FAMILY_ORDER.index(f["_family"]) if f["_family"] in _FAMILY_ORDER
               else len(_FAMILY_ORDER))
        return (fam, f["_family"], _STYLE_RANK.get(f["_style"], 9), f["label"])

    fonts.sort(key=sort_key)
    # Keep the historical default first (pre-enumeration FONTS[0] was
    # Noto Sans JP Bold); the frontend uses FONTS[0] for new blocks.
    for i, f in enumerate(fonts):
        if f["_family"] == "Noto Sans JP" and f["_style"] == "Bold":
            fonts.insert(0, fonts.pop(i))
            break
    for f in fonts:
        del f["_family"], f["_style"]
    return fonts, alias


def discover_fonts():
    """Enumerated fonts + a (path, index) -> id alias map (covers files that
    were deduplicated out of the display list). Falls back to the curated
    candidates when fontconfig yields nothing."""
    fonts, alias = _enumerate_fc_fonts()
    if fonts:
        return fonts, alias
    fonts = [{"id": _font_id(path, index), "label": label, "path": path, "index": index}
             for label, path, index in FONT_CANDIDATES if os.path.exists(path)]
    return fonts, {(f["path"], f["index"]): f["id"] for f in fonts}


FONTS, _FONT_ALIAS = discover_fonts()
FONT_BY_ID = {f["id"]: f for f in FONTS}

# Documents saved before font enumeration store legacy ids (f0, f1, ... in
# FONT_CANDIDATES order, existing files only — the old numbering). Map them
# to the enumerated fonts by file so old documents render unchanged.
LEGACY_FONT_MAP = {}
_n = 0
for _label, _path, _index in FONT_CANDIDATES:
    if os.path.exists(_path):
        if (_path, _index) in _FONT_ALIAS:
            LEGACY_FONT_MAP[f"f{_n}"] = _FONT_ALIAS[(_path, _index)]
        _n += 1
_font_cache = {}


def get_font(font_id, size):
    spec = FONT_BY_ID.get(font_id) or FONTS[0]
    key = (spec["path"], spec["index"], size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(spec["path"], size, index=spec["index"])
    return _font_cache[key]


# ---------------- rendering ----------------

def render_horizontal(block, content_h):
    font = get_font(block["font"], block["size"])
    lines = block["text"].split("\n")
    probe = ImageDraw.Draw(Image.new("L", (8, 8)))
    widths = []
    for line in lines:
        bb = probe.textbbox((0, 0), line, font=font)
        widths.append(bb[2] - bb[0])
    pad = max(6, block["size"] // 4)
    block_w = (max(widths) if widths else 0) + pad * 2
    img = Image.new("L", (max(block_w, 1), content_h), 0)
    d = ImageDraw.Draw(img)
    line_h = round(block["size"] * 1.15)
    total_h = line_h * len(lines)
    y = (content_h - total_h) // 2
    for line, w in zip(lines, widths):
        bb = d.textbbox((0, 0), line, font=font)
        x = (block_w - w) // 2 - bb[0]
        d.text((x, y - bb[1]), line, font=font, fill=255)
        y += line_h
    return img


def render_vertical(block, content_h):
    font = get_font(block["font"], block["size"])
    size = block["size"]
    columns = block["text"].split("\n")
    ncols = max(1, len(columns))
    col_w = content_h // ncols
    advance = round(size * 1.12)
    pad = round(size * 0.25)
    max_len = max(len(c) for c in columns) if columns else 0
    col_h = pad * 2 + advance * max_len
    reading = Image.new("L", (col_w * ncols, max(col_h, 1)), 0)
    for ci, column in enumerate(columns):
        x_base = (ncols - 1 - ci) * col_w
        for gi, ch in enumerate(column):
            tile = Image.new("L", (col_w, advance), 0)
            td = ImageDraw.Draw(tile)
            bb = td.textbbox((0, 0), ch, font=font)
            w, h = bb[2] - bb[0], bb[3] - bb[1]
            td.text(((col_w - w) / 2 - bb[0], (advance - h) / 2 - bb[1]), ch, font=font, fill=255)
            cell_y = pad + gi * advance
            if ch in ROTATE_IN_VERTICAL:
                tile = tile.transpose(Image.Transpose.ROTATE_90)
                a = np.array(tile) > 128
                ys, xs = np.where(a)
                if len(xs):
                    ink_cx = (xs.min() + xs.max()) / 2
                    ink_cy = (ys.min() + ys.max()) / 2
                    reading.paste(
                        tile,
                        (x_base + round(col_w / 2 - ink_cx), cell_y + round(advance / 2 - ink_cy)),
                    )
                    continue
            reading.paste(tile, (x_base, cell_y))
    return reading.transpose(Image.Transpose.ROTATE_90)


def render_image(block, content_h):
    """Uploaded image -> ink fragment (255 = ink on 0), height = block size."""
    raw = base64.b64decode(block["data"])
    src = Image.open(io.BytesIO(raw)).convert("L")
    target_h = max(8, min(content_h, int(block["size"])))
    target_w = max(1, round(src.width * target_h / src.height))
    src = src.resize((target_w, target_h), Image.Resampling.LANCZOS)
    if block["binarize"] == "dither":
        bw = np.array(src.convert("1").convert("L"))
        ink = np.where(bw < 128, 255, 0).astype(np.uint8)
    else:
        gray = np.array(src)
        ink = np.where(gray < int(block["threshold"]), 255, 0).astype(np.uint8)
    if block.get("invert"):
        ink = 255 - ink
    return Image.fromarray(ink, "L")


def render_qr(block, content_h):
    """Text -> QR fragment (ink = modules), snapped to whole modules."""
    if qrcode is None:
        raise ValueError("QRライブラリが利用できません")
    qr = qrcode.QRCode(error_correction=QR_EC[block["ec"]], border=2, box_size=1)
    qr.add_data(block["text"])
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("L")
    modules = img.width
    target_h = max(8, min(content_h, int(block["size"])))
    scale = max(1, target_h // modules)
    if modules * scale <= content_h and scale > 1:
        img = img.resize((modules * scale, modules * scale), Image.Resampling.NEAREST)
    elif img.height > content_h:
        img = img.resize((content_h, content_h), Image.Resampling.NEAREST)
    ink = np.where(np.array(img) < 128, 255, 0).astype(np.uint8)
    return Image.fromarray(ink, "L")


# ---------------- frame presets (Phase 3) ----------------

FRAME_PRESETS = {
    "solid-thin": {"label": "実線（細）", "style": "solid", "width": 2, "radius": 0, "pad": 6},
    "solid-bold": {"label": "実線（太）", "style": "solid", "width": 5, "radius": 0, "pad": 8},
    "solid-round": {"label": "角丸実線", "style": "solid", "width": 3, "radius": 14, "pad": 8},
    "double": {"label": "二重線", "style": "double", "width": 2, "radius": 0, "pad": 8},
    "double-round": {"label": "二重線・角丸", "style": "double", "width": 2, "radius": 14, "pad": 10},
    "dotted": {"label": "点線", "style": "dotted", "width": 3, "radius": 8, "pad": 8},
    "dashed": {"label": "破線", "style": "dashed", "width": 3, "radius": 8, "pad": 8},
    "wavy": {"label": "波線", "style": "wavy", "width": 2, "radius": 0, "pad": 9, "amp": 3, "wave": 14},
}


def frame_extent(p):
    """Vertical dots the frame band itself occupies (excluding pad)."""
    if p["style"] == "double":
        return p["width"] * 3
    if p["style"] == "wavy":
        return p["width"] + 2 * p.get("amp", 3)
    return p["width"]


def _perimeter(x0, y0, x1, y1, r):
    if r <= 0:
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]

    def arc(cx, cy, a0, a1):
        steps = max(6, int(r * abs(a1 - a0) / 90 * 4))
        return [
            (
                cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / steps)),
                cy + r * math.sin(math.radians(a0 + (a1 - a0) * i / steps)),
            )
            for i in range(steps + 1)
        ]

    pts = [(x0 + r, y0), (x1 - r, y0)]
    pts += arc(x1 - r, y0 + r, -90, 0)
    pts.append((x1, y1 - r))
    pts += arc(x1 - r, y1 - r, 0, 90)
    pts.append((x0 + r, y1))
    pts += arc(x0 + r, y1 - r, 90, 180)
    pts.append((x0, y0 + r))
    pts += arc(x0 + r, y0 + r, 180, 270)
    return pts


def _walk(pts, step):
    out = []
    acc = 0.0
    next_at = 0.0
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        seg = math.hypot(bx - ax, by - ay)
        while next_at <= acc + seg:
            t = (next_at - acc) / seg if seg else 0.0
            out.append((ax + (bx - ax) * t, ay + (by - ay) * t))
            next_at += step
        acc += seg
    return out


def draw_frame(img, x0, y0, x1, y1, p):
    d = ImageDraw.Draw(img)
    style, w, r = p["style"], p["width"], p["radius"]
    if style == "solid":
        d.rounded_rectangle([x0, y0, x1, y1], radius=r, outline=255, width=w)
    elif style == "double":
        d.rounded_rectangle([x0, y0, x1, y1], radius=r, outline=255, width=w)
        inset = w * 2
        d.rounded_rectangle(
            [x0 + inset, y0 + inset, x1 - inset, y1 - inset],
            radius=max(0, r - inset),
            outline=255,
            width=w,
        )
    elif style == "dotted":
        pts = _perimeter(x0 + w / 2, y0 + w / 2, x1 - w / 2, y1 - w / 2, max(0, r - w / 2))
        rad = w / 2
        for x, y in _walk(pts, w * 3):
            d.ellipse([x - rad, y - rad, x + rad, y + rad], fill=255)
    elif style == "dashed":
        pts = _perimeter(x0 + w / 2, y0 + w / 2, x1 - w / 2, y1 - w / 2, max(0, r - w / 2))
        on, off = w * 4, w * 2.5
        cycle = on + off
        pos = 0.0
        seg_pts = [pts[0]]
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            seg = math.hypot(bx - ax, by - ay)
            n = max(1, int(seg))
            for i in range(1, n + 1):
                t = i / n
                cur = (ax + (bx - ax) * t, ay + (by - ay) * t)
                pos += seg / n
                if pos % cycle < on:
                    seg_pts.append(cur)
                else:
                    if len(seg_pts) > 1:
                        d.line(seg_pts, fill=255, width=w)
                    seg_pts = [cur]
        if len(seg_pts) > 1:
            d.line(seg_pts, fill=255, width=w)
    elif style == "wavy":
        amp, wl = p.get("amp", 3), p.get("wave", 14)
        edges = [
            ((x0, y0 + amp), (x1, y0 + amp)),
            ((x1 - amp, y0), (x1 - amp, y1)),
            ((x0, y1 - amp), (x1, y1 - amp)),
            ((x0 + amp, y0), (x0 + amp, y1)),
        ]
        for (ax, ay), (bx, by) in edges:
            length = math.hypot(bx - ax, by - ay)
            cycles = max(1, round(length / wl))
            steps = int(length)
            line = []
            for i in range(steps + 1):
                t = i / steps if steps else 0
                off = amp * math.sin(2 * math.pi * cycles * t)
                px, py = -(by - ay) / length, (bx - ax) / length
                line.append((ax + (bx - ax) * t + px * off, ay + (by - ay) * t + py * off))
            d.line(line, fill=255, width=w)


def compose(doc):
    """Document -> full printer canvas (width x transfer height), ink=255 on 0."""
    tape = TAPES[doc["tape_mm"]]
    content_h, y_off = tape["content_h"], tape["y_off"]
    head = tape.get("transfer_h", HEAD_DOTS)
    frame = FRAME_PRESETS.get(doc.get("frame", "none"))
    if frame:
        ext = frame_extent(frame)
        band = ext + frame["pad"]
        # Frame box placement is calibrated on the real printer (canvas
        # rows, vernier-checked by eye): the box's outer edge spans
        # [frame_top, frame_bottom] so its margins to the tape edges match.
        box_top = tape.get("frame_top", max(0, y_off))
        box_bot = tape.get("frame_bottom", min(head, y_off + content_h))
        frame_h = box_bot - box_top
        inner_h = max(16, frame_h - 2 * band)
    else:
        ext, band, inner_h, frame_h, box_top = 0, 0, content_h, content_h, y_off
    fragments = []  # (image, is_vertical)
    for block in doc["blocks"]:
        btype = block["type"]
        if btype == "text":
            if not block["text"].strip():
                continue
            if block["vertical"]:
                frag = render_vertical(block, inner_h)
            else:
                frag = render_horizontal(block, inner_h)
            fragments.append((frag, block["vertical"]))
        elif btype == "image":
            if not block.get("data"):
                continue
            fragments.append((render_image(block, inner_h), False))
        elif btype == "qr":
            if not block["text"].strip():
                continue
            fragments.append((render_qr(block, inner_h), False))
    if not fragments:
        raise ValueError("内容が空です")
    # Physical calibration (verified 2026-12-03 with an "R" test print):
    # the printer maps the canvas to the tape rotated, so horizontal
    # fragments must be pre-rotated 180 degrees to read correctly when
    # the label is held naturally. With only horizontal blocks, also
    # reverse block order (= rotating the composed content 180).
    if all(not v for _, v in fragments):
        fragments = [
            (img.transpose(Image.Transpose.ROTATE_180), v) for img, v in reversed(fragments)
        ]
    else:
        fragments = [
            (img if v else img.transpose(Image.Transpose.ROTATE_180), v) for img, v in fragments
        ]
    total_w = MARGIN * 2 + sum(f.width for f, _ in fragments) + GAP * (len(fragments) - 1)
    if total_w + 2 * band > MAX_COLUMNS:
        raise ValueError(f"ラベルが長すぎます（{total_w + 2 * band} ドット > {MAX_COLUMNS}）")
    inner = Image.new("L", (total_w, inner_h), 0)
    x = MARGIN
    for frag, _v in fragments:
        inner.paste(frag, (x, (inner_h - frag.height) // 2))
        x += frag.width + GAP
    if frame:
        content = Image.new("L", (total_w + 2 * band, frame_h), 0)
        content.paste(inner, (band, band))
        draw_frame(
            content,
            0,
            0,
            content.width - 1,
            frame_h - 1,
            frame,
        )
    else:
        content = inner
    if doc["direction"] == "across":
        rotated = content.transpose(Image.Transpose.ROTATE_90)
        if rotated.height > content_h:
            raise ValueError("幅方向ではこの長さは印刷できません（内容を短くしてください）")
        content = rotated
    canvas = Image.new("L", (content.width, head), 0)
    if frame and doc["direction"] == "along":
        # framed content's height is exactly the calibrated box height
        canvas.paste(content, (0, box_top))
    else:
        canvas.paste(content, (0, y_off + (content_h - content.height) // 2))
    if doc["tape_mm"] == 9 and canvas.width == 540:
        # KL-T50 quirk (found 2026-12-03): in the 9mm 64-dot transfer mode
        # a raster of exactly 540 columns (4320 bytes) loses its tail on
        # the real printer, reproducibly, while 536/544/600/720 columns
        # print fully. Pad with blank columns to step off the boundary.
        padded = Image.new("L", (canvas.width + 8, head), 0)
        padded.paste(canvas, (0, 0))
        canvas = padded
    return canvas


def encode(canvas):
    bits = canvas.point(lambda p: 255 if p > 128 else 0).convert("1")
    bit_reverse = bytes(int(f"{v:08b}"[::-1], 2) for v in range(256))
    return bits.transpose(Image.Transpose.TRANSPOSE).tobytes().translate(bit_reverse)


def preview_png(doc):
    canvas = compose(doc)

    def block_present(b):
        if b["type"] == "image":
            return bool(b.get("data"))
        return bool(b["text"].strip())

    has_v = any(b["type"] == "text" and b["vertical"] and block_present(b) for b in doc["blocks"])
    has_h = any(
        (b["type"] in ("image", "qr") or (b["type"] == "text" and not b["vertical"])) and block_present(b)
        for b in doc["blocks"]
    )
    view = canvas
    if doc["direction"] == "along":
        if has_h:
            # natural reading view for horizontal labels (see compose())
            view = canvas.transpose(Image.Transpose.ROTATE_180)
        elif has_v:
            view = canvas.transpose(Image.Transpose.ROTATE_270)
    img = (255 - np.array(view)).astype(np.uint8)
    pil = Image.fromarray(img, "L").convert("RGB")
    pil = pil.resize((pil.width * 3, pil.height * 3), Image.Resampling.NEAREST)
    buf = io.BytesIO()
    pil.save(buf, "PNG")
    return buf.getvalue()


# ---------------- printer subprocess ----------------

# The USB device is a single shared resource: concurrent cassette probes
# (e.g. UI polling plus a manual check) interleave writes/reads and can
# pick up each other's response frames. Serialize all printer access.
PRINTER_LOCK = threading.Lock()


def run_printer(args, timeout):
    proc = subprocess.run(
        ["sudo", "-n", BLE_PYTHON, PRINTER_PY] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def cassette_info():
    try:
        with PRINTER_LOCK:
            rc, out, err = run_printer(["cassette"], timeout=30)
        for line in reversed(out.strip().splitlines()):
            try:
                return json.loads(line)
            except Exception:
                continue
        return {"connected": False, "signature": None, "tape_mm": None, "error": (err or out)[-200:]}
    except Exception as e:
        return {"connected": False, "signature": None, "tape_mm": None, "error": str(e)}


def do_print(doc):
    tape = TAPES[doc["tape_mm"]]
    if not tape["calibrated"]:
        return {"ok": False, "error": f"{doc['tape_mm']}mm は未校正のため印刷できません（Phase 3 で対応）"}
    canvas = compose(doc)
    # Blank feed trailer (the official software's paper feed): without a
    # blank run after the image, the image tail does not reach the cutter
    # before the cut — the tail stays inside the printer and shows up at
    # the next label's leading edge (photo-verified 2026-12-03). Pad the
    # raster with blank columns so the whole image exits before the cut.
    padded = Image.new("L", (canvas.width + FEED_TRAILER_COLS, canvas.height), 0)
    padded.paste(canvas, (0, 0))
    raster = encode(padded)
    path = "/tmp/klt50_raster.bin"
    with open(path, "wb") as f:
        f.write(raster)
    with PRINTER_LOCK:
        rc, out, err = run_printer(
            ["print", path, f"0x{tape['sig']:02x}", f"0x{tape['payload2']:02x}", f"0x{tape['width_mode']:02x}"],
            timeout=180,
        )
    return {"ok": rc == 0 and "sequence complete" in out, "log": (out + err)[-1500:]}


# ---------------- documents ----------------

def sanitize_doc(raw):
    if not isinstance(raw, dict):
        raise ValueError("document must be an object")
    tape_mm = int(raw.get("tape_mm", 18))
    if tape_mm not in TAPES:
        raise ValueError("unsupported tape width")
    direction = raw.get("direction", "along")
    if direction not in ("along", "across"):
        raise ValueError("unsupported direction")
    blocks = []
    for b in (raw.get("blocks") or [])[:20]:
        if not isinstance(b, dict):
            continue
        btype = b.get("type", "text")
        size = max(16, min(120, int(b.get("size", 64))))
        if btype == "image":
            data = str(b.get("data", ""))
            if "," in data and data.split(",", 1)[0].startswith("data:"):
                data = data.split(",", 1)[1]
            data = data.strip()
            if len(data) > 5_500_000:  # ~4 MB of image bytes as base64
                raise ValueError("画像が大きすぎます")
            if data:
                try:
                    base64.b64decode(data, validate=True)
                except Exception:
                    raise ValueError("画像データが不正です")
            binarize = b.get("binarize", "threshold")
            if binarize not in ("threshold", "dither"):
                binarize = "threshold"
            threshold = max(1, min(254, int(b.get("threshold", 128))))
            blocks.append(
                {
                    "type": "image",
                    "data": data,
                    "size": size,
                    "binarize": binarize,
                    "threshold": threshold,
                    "invert": bool(b.get("invert", False)),
                }
            )
        elif btype == "qr":
            ec = str(b.get("ec", "M")).upper()
            if ec not in ("L", "M", "Q", "H"):
                ec = "M"
            blocks.append(
                {"type": "qr", "text": str(b.get("text", ""))[:500], "size": size, "ec": ec}
            )
        else:
            text = str(b.get("text", ""))[:200]
            font = str(b.get("font", ""))
            font = LEGACY_FONT_MAP.get(font, font)
            if font not in FONT_BY_ID:
                font = FONTS[0]["id"] if FONTS else ""
            blocks.append({"type": "text", "text": text, "font": font, "size": size, "vertical": bool(b.get("vertical", False))})
    if not blocks:
        blocks = [{"type": "text", "text": "", "font": FONTS[0]["id"] if FONTS else "", "size": 64, "vertical": False}]
    name = str(raw.get("name", "無題"))[:60]
    frame = str(raw.get("frame", "none"))
    if frame != "none" and frame not in FRAME_PRESETS:
        frame = "none"
    return {"name": name, "tape_mm": tape_mm, "direction": direction, "blocks": blocks, "frame": frame}


def valid_name(name):
    return (
        name
        and len(name) <= 60
        and "/" not in name
        and "\\" not in name
        and ".." not in name
        and name not in (".",)
    )


def doc_path(name):
    return os.path.join(DOCS_DIR, name + ".json")


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_BODY_BYTES:
            # Drain the upload before answering: if we respond while the
            # client is still sending, the connection resets and the
            # browser only sees an opaque "Failed to fetch".
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(1 << 16, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise ValueError("body too large")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/":
                with open(os.path.join(BASE, "index.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/fonts":
                self.send_json({"fonts": FONTS})
            elif path == "/api/frames":
                self.send_json(
                    {"frames": [{"id": k, "label": v["label"]} for k, v in FRAME_PRESETS.items()]}
                )
            elif path == "/api/tapes":
                self.send_json(
                    {"tapes": [{"mm": mm, "calibrated": TAPES[mm]["calibrated"]} for mm in sorted(TAPES)]}
                )
            elif path == "/api/cassette":
                self.send_json(cassette_info())
            elif path == "/api/docs":
                os.makedirs(DOCS_DIR, exist_ok=True)
                docs = []
                for fn in sorted(os.listdir(DOCS_DIR)):
                    if fn.endswith(".json"):
                        try:
                            with open(os.path.join(DOCS_DIR, fn), encoding="utf-8") as f:
                                d = json.load(f)
                            docs.append(
                                {
                                    "name": fn[:-5],
                                    "tape_mm": d.get("tape_mm"),
                                    "direction": d.get("direction"),
                                    "saved_at": d.get("saved_at"),
                                }
                            )
                        except Exception:
                            continue
                self.send_json({"docs": docs})
            elif path.startswith("/api/docs/"):
                name = unquote(path[len("/api/docs/"):])
                if not valid_name(name) or not os.path.exists(doc_path(name)):
                    self.send_json({"error": "not found"}, 404)
                    return
                with open(doc_path(name), encoding="utf-8") as f:
                    self.send_json(json.load(f))
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/preview":
                doc = sanitize_doc(self.read_json())
                png = preview_png(doc)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
            elif path == "/api/print":
                doc = sanitize_doc(self.read_json())
                self.send_json(do_print(doc))
            elif path.startswith("/api/docs/"):
                name = unquote(path[len("/api/docs/"):])
                if not valid_name(name):
                    self.send_json({"error": "invalid name"}, 400)
                    return
                doc = sanitize_doc(self.read_json())
                doc["name"] = name
                doc["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                os.makedirs(DOCS_DIR, exist_ok=True)
                with open(doc_path(name), "w", encoding="utf-8") as f:
                    json.dump(doc, f, ensure_ascii=False, indent=1)
                self.send_json({"ok": True, "name": name})
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 400)

    def do_DELETE(self):
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/docs/"):
                name = unquote(path[len("/api/docs/"):])
                if valid_name(name) and os.path.exists(doc_path(name)):
                    os.remove(doc_path(name))
                    self.send_json({"ok": True})
                    return
                self.send_json({"error": "not found"}, 404)
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)


if __name__ == "__main__":
    os.makedirs(DOCS_DIR, exist_ok=True)
    print(f"klt50-web on :{PORT}, fonts: {len(FONTS)}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
