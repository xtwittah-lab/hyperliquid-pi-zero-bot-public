# -*- coding: utf-8 -*-
"""tft_gfx.py - tiny pure-Python RGB565 canvas for the 320x240 TFT (no PIL needed on the Pi).
Text uses the pre-rendered 2-bit DejaVu font in tft_font.py (Greek + Latin), blended against a known bg."""
import array
import struct
import zlib

try:
    from tft_font import FONTS
except Exception:  # pragma: no cover
    FONTS = {}


def rgb565(c):
    r, g, b = c
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def _mix(fg, bg, a):
    return tuple(int(bg[i] + (fg[i] - bg[i]) * a) for i in range(3))


_ROWS = {}
_SPRITES = {}
_TW = {}
_GLYPHS = {}
_PALS = {}
_SEEN = set()


def _row(col, n):
    """cached packed RGB565 run of n pixels (PERF_V1: fill_rect / round_rect are ~25 % of a frame)"""
    k = (col, n)
    r = _ROWS.get(k)
    if r is None:
        if len(_ROWS) > 4000:
            _ROWS.clear()
        r = _ROWS[k] = struct.pack("<H", rgb565(col)) * n
    return r


def _glyph(ch, size, col, bg):
    """one pre-blended glyph: (advance, [(dy, dx, bytes)])"""
    k = (ch, size, col, bg)
    gl = _GLYPHS.get(k)
    if gl is None:
        f = FONTS[size]
        pal = _PALS.get((col, bg))
        if pal is None:
            pal = _PALS[(col, bg)] = [None] + [struct.pack("<H", rgb565(_mix(col, bg, a))) for a in (0.38, 0.7, 1.0)]
        g = f["g"]
        adv, grows = g.get(ch, g.get("?"))
        gl = (adv, [(ry, rx, pal[lv] * n) for (ry, runs) in grows for (rx, n, lv) in runs])
        if len(_GLYPHS) > 8000:
            _GLYPHS.clear()
        _GLYPHS[k] = gl
    return gl


def _sprite(s, size, col, bg, W=320):
    """PERF_V1: pre-blended text runs, cached per (text, font, colour, bg); built from cached glyphs, so a new
    string (e.g. a changed price) costs little more than drawing it. -> (width, runs, bbox, linear runs)"""
    k = (s, size, col, bg, W)
    sp = _SPRITES.get(k)
    if sp is not None:
        return sp
    out = []
    cx = 0
    for ch in s:
        adv, runs = _glyph(ch, size, col, bg)
        if cx:
            out.extend([(dy, dx + cx, b) for (dy, dx, b) in runs])
        else:
            out.extend(runs)
        cx += adv
    if len(out) > 1:  # merge pixel-contiguous runs of a row into one slice copy
        out.sort(key=lambda t: (t[0], t[1]))
        mg = [out[0]]
        for (dy, dx, b) in out[1:]:
            pdy, pdx, pb = mg[-1]
            if dy == pdy and dx == pdx + len(pb) // 2:
                mg[-1] = (pdy, pdx, pb + b)
            else:
                mg.append((dy, dx, b))
        out = mg
    if out:
        bb = (min(o[1] for o in out), max(o[1] + len(o[2]) // 2 for o in out),
              min(o[0] for o in out), max(o[0] for o in out) + 1)
    else:
        bb = (0, 0, 0, 0)
    lin = [((dy * W + dx) * 2, b, len(b)) for (dy, dx, b) in out]
    sp = (cx, out, bb, lin)
    if len(_SPRITES) > 2500:
        _SPRITES.clear()
    _SPRITES[k] = sp
    return sp


_RR = {}


def _rr_sprite(w, h, col, r, outline):
    """rows of a round_rect as [(dy, dx, bytes)] (one contiguous run per row), same pixels as _round_rect_slow"""
    if w <= 0 or h <= 0:
        return []
    r = min(r, h // 2, w // 2)
    pc = struct.pack("<H", rgb565(col))
    po = struct.pack("<H", rgb565(outline)) if outline is not None else None
    out = []
    for i in range(h):
        if i < r:
            d = r - int(round((r * r - (r - i - 0.5) ** 2) ** 0.5))
        elif i >= h - r:
            j = h - 1 - i
            d = r - int(round((r * r - (r - j - 0.5) ** 2) ** 0.5))
        else:
            d = 0
        if i < r or i >= h - r:
            if w - 2 * r <= 0:
                # only the corner pieces exist on this row: [d, r) and [w-r, w-d)
                segs = [(d, r), (w - r, w - d)]
            else:
                segs = [(d, w - d)]
        else:
            segs = [(0, w)] if r > 0 or w - 2 * r > 0 else []
        for (x0, x1) in segs:
            if x1 <= x0:
                continue
            row = bytearray(pc * (x1 - x0))
            if po is not None:
                if i == 0 or i == h - 1:
                    a0, a1 = max(x0, r), min(x1, w - r)
                    if a1 > a0:
                        row[(a0 - x0) * 2:(a1 - x0) * 2] = po * (a1 - a0)
                if r <= i < h - r:
                    for xx in (0, w - 1):
                        if x0 <= xx < x1:
                            row[(xx - x0) * 2:(xx - x0) * 2 + 2] = po
            out.append((i, x0, bytes(row)))
    return out


class Canvas(object):
    def __init__(self, w=320, h=240, bg=(0, 0, 0)):
        self.w, self.h = w, h
        v = rgb565(bg)
        self.buf = bytearray(struct.pack("<H", v) * (w * h))

    # --- primitives (row slices -> fast enough in CPython on a Pi Zero) ---
    def fill_rect(self, x, y, w, h, col):
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(self.w, int(x + w)), min(self.h, int(y + h))
        if x1 <= x0 or y1 <= y0:
            return
        row = _row(col, x1 - x0)
        W = self.w
        for yy in range(y0, y1):
            i = (yy * W + x0) * 2
            self.buf[i:i + len(row)] = row

    def px(self, x, y, col):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 2
            self.buf[i:i + 2] = struct.pack("<H", rgb565(col))

    def rect(self, x, y, w, h, col, t=1):
        self.fill_rect(x, y, w, t, col)
        self.fill_rect(x, y + h - t, w, t, col)
        self.fill_rect(x, y, t, h, col)
        self.fill_rect(x + w - t, y, t, h, col)

    def round_rect(self, x, y, w, h, col, r=4, outline=None):
        """PERF_V1: the shape (rows of runs) is computed once per (w, h, r, colours) and then slice-copied."""
        x, y, w, h = int(x), int(y), int(w), int(h)
        k = (w, h, col, r, outline)
        sp = _RR.get(k)
        if sp is None:
            sp = _RR[k] = _rr_sprite(w, h, col, r, outline)
            if len(_RR) > 600:
                _RR.clear()
                _RR[k] = sp
        W, H = self.w, self.h
        buf = self.buf
        for (dy, dx, b) in sp:
            yy = y + dy
            if yy < 0 or yy >= H:
                continue
            xx = x + dx
            n = len(b) // 2
            o = 0
            if xx < 0:
                o = -xx
                xx = 0
            if xx + (n - o) > W:
                n = W - xx + o
            if n - o <= 0:
                continue
            i = (yy * W + xx) * 2
            buf[i:i + 2 * (n - o)] = b[2 * o:2 * n]

    def _round_rect_slow(self, x, y, w, h, col, r=4, outline=None):
        r = min(r, h // 2, w // 2)
        self.fill_rect(x + r, y, w - 2 * r, h, col)
        for i in range(r):
            # quarter-circle insets
            d = r - int(round((r * r - (r - i - 0.5) ** 2) ** 0.5))
            self.fill_rect(x + d, y + i, r - d, 1, col)
            self.fill_rect(x + w - r, y + i, r - d, 1, col)
            self.fill_rect(x + d, y + h - 1 - i, r - d, 1, col)
            self.fill_rect(x + w - r, y + h - 1 - i, r - d, 1, col)
        self.fill_rect(x, y + r, r, h - 2 * r, col)
        self.fill_rect(x + w - r, y + r, r, h - 2 * r, col)
        if outline is not None:
            self.fill_rect(x + r, y, w - 2 * r, 1, outline)
            self.fill_rect(x + r, y + h - 1, w - 2 * r, 1, outline)
            self.fill_rect(x, y + r, 1, h - 2 * r, outline)
            self.fill_rect(x + w - 1, y + r, 1, h - 2 * r, outline)

    def line(self, x0, y0, x1, y1, col, t=1):
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err = dx + dy
        while True:
            if t == 1:
                self.px(x0, y0, col)
            else:
                self.fill_rect(x0 - t // 2, y0 - t // 2, t, t, col)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    def circle(self, cx, cy, r, col):
        for dy in range(-r, r + 1):
            dx = int((r * r - dy * dy) ** 0.5)
            self.fill_rect(cx - dx, cy + dy, 2 * dx + 1, 1, col)

    def tri(self, pts, col):
        """filled triangle (scanline)"""
        (xa, ya), (xb, yb), (xc, yc) = sorted(pts, key=lambda p: p[1])
        def edge(y, p, q):
            if q[1] == p[1]:
                return p[0]
            return p[0] + (q[0] - p[0]) * (y - p[1]) / float(q[1] - p[1])
        for y in range(int(ya), int(yc) + 1):
            x1 = edge(y, (xa, ya), (xc, yc))
            x2 = edge(y, (xa, ya), (xb, yb)) if y < yb else edge(y, (xb, yb), (xc, yc))
            if x1 > x2:
                x1, x2 = x2, x1
            self.fill_rect(int(x1), y, int(x2 - x1) + 1, 1, col)

    # --- text ---
    @staticmethod
    def text_w(s, size="m"):
        k = (s, size)
        w = _TW.get(k)
        if w is not None:
            return w
        f = FONTS.get(size)
        if not f:
            return 6 * len(s)
        g = f["g"]
        q = g.get("?", (6, ()))
        w = sum(g.get(ch, q)[0] for ch in s)
        if len(_TW) > 6000:
            _TW.clear()
        _TW[k] = w
        return w

    @staticmethod
    def line_h(size="m"):
        f = FONTS.get(size)
        return f["h"] if f else 8

    def text(self, x, y, s, col=(255, 255, 255), bg=(0, 0, 0), size="m", align="l", maxw=None):
        f = FONTS.get(size)
        if not f:
            return 0
        s = str(s)
        if maxw is not None and self.text_w(s, size) > maxw:
            while s and self.text_w(s + "…", size) > maxw:
                s = s[:-1]
            s += "…"
        tw = self.text_w(s, size)
        if align == "r":
            x -= tw
        elif align == "c":
            x -= tw // 2
        col, bg = tuple(col), tuple(bg)
        W, H = self.w, self.h
        buf = self.buf
        x = int(x)
        y = int(y)
        k = (s, size, col, bg, W)
        if k not in _SPRITES and k not in _SEEN:
            # first sighting (e.g. a changing price): draw glyph by glyph, build a string sprite only on reuse
            if len(_SEEN) > 5000:
                _SEEN.clear()
            _SEEN.add(k)
            cx = x
            for ch in s:
                adv, runs = _glyph(ch, size, col, bg)
                for (dy, dx, b) in runs:
                    yy = y + dy
                    if yy < 0 or yy >= H:
                        continue
                    xx = cx + dx
                    n = len(b) // 2
                    o = 0
                    if xx < 0:
                        o = -xx
                        xx = 0
                    if xx + (n - o) > W:
                        n = W - xx + o
                    if n - o <= 0:
                        continue
                    i = (yy * W + xx) * 2
                    buf[i:i + 2 * (n - o)] = b[2 * o:2 * n]
                cx += adv
            return tw
        _tw, runs, (bx0, bx1, by0, by1), lin = _sprite(s, size, col, bg, W)
        if x + bx0 >= 0 and y + by0 >= 0 and x + bx1 <= W and y + by1 <= H:
            base = (y * W + x) * 2
            for (o, b, n) in lin:  # fast path: fully on screen -> pure slice copies
                i = base + o
                buf[i:i + n] = b
            return tw
        for (dy, dx, b) in runs:
            yy = y + dy
            if yy < 0 or yy >= H:
                continue
            xx = x + dx
            n = len(b) // 2
            o = 0
            if xx < 0:
                o = -xx
                xx = 0
            if xx + (n - o) > W:
                n = W - xx + o
            if n - o <= 0:
                continue
            i = (yy * W + xx) * 2
            buf[i:i + 2 * (n - o)] = b[2 * o:2 * n]
        return tw

    @classmethod
    def wrap(cls, s, size, maxw):
        out = []
        for para in str(s).split("\n"):
            words = para.split(" ")
            cur = ""
            for wd in words:
                t = (cur + " " + wd) if cur else wd
                if cls.text_w(t, size) <= maxw:
                    cur = t
                else:
                    if cur:
                        out.append(cur)
                    while cls.text_w(wd, size) > maxw and len(wd) > 1:  # very long token
                        k = len(wd)
                        while k > 1 and cls.text_w(wd[:k], size) > maxw:
                            k -= 1
                        out.append(wd[:k])
                        wd = wd[k:]
                    cur = wd
            out.append(cur)
        return out

    # --- output ---
    def to_fb(self, bpp=16):
        if bpp == 16:
            return bytes(self.buf)
        out = bytearray(self.w * self.h * 4)
        mv = memoryview(self.buf)
        for i in range(self.w * self.h):
            v = mv[2 * i] | (mv[2 * i + 1] << 8)
            out[4 * i] = (v & 0x1F) << 3
            out[4 * i + 1] = ((v >> 5) & 0x3F) << 2
            out[4 * i + 2] = (v >> 11) << 3
        return bytes(out)

    def rotated180(self):
        """PERF_V1: reverse the 16-bit pixel array in C (was a 76800-step Python loop, ~1.4 s on the Pi Zero)"""
        c = Canvas(self.w, self.h)
        a = array.array("H")
        a.frombytes(bytes(self.buf))
        a.reverse()
        c.buf = bytearray(a.tobytes())
        return c

    def save_png(self, path):
        raw = bytearray()
        for y in range(self.h):
            raw.append(0)
            for x in range(self.w):
                i = (y * self.w + x) * 2
                v = self.buf[i] | (self.buf[i + 1] << 8)
                raw += bytes((((v >> 11) & 0x1F) * 255 // 31, ((v >> 5) & 0x3F) * 255 // 63, (v & 0x1F) * 255 // 31))

        def chunk(t, d):
            c = struct.pack(">I", len(d)) + t + d
            return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
        png += chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")
        with open(path, "wb") as f:
            f.write(png)
