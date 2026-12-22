"""Decoder for RAI Televideo page images.

The RAI web service does not return the Televideo page as structured text:
for each page/subpage it returns a 644x400 PNG screenshot
(``imagePath``) and, only for some pages, a plain text ``body``.

This module turns the PNG back into a 40x25 grid of characters with
foreground/background colours, matching the layout that a C64 screen (or a
terminal) can display.  The font used by the RAI renderer is fixed, so we use
a small table of 16x16 bitmap glyph templates (see ``teletext_font.py``)
extracted from sample pages.

Main entry point::

    page = decode_image("page.png")   # or bytes / file object
    for r, row in enumerate(page.rows):
        print("".join(cell.ch for cell in row))

Colours are indices into ``PALETTE``:

    0 black, 1 blue, 2 red, 3 magenta, 4 green, 5 cyan, 6 yellow, 7 white
"""

from __future__ import annotations

from collections import Counter, namedtuple
import io

from PIL import Image

from teletext_font import load_font

# Palette order used by the decoder.
# (This is NOT the C64 colour order; the viewer maps it to terminal colours.)
PALETTE = [
    (0, 0, 0),        # 0 black
    (0, 0, 255),      # 1 blue
    (255, 0, 0),      # 2 red
    (255, 0, 255),    # 3 magenta
    (0, 255, 0),      # 4 green
    (0, 255, 255),    # 5 cyan
    (255, 255, 0),    # 6 yellow
    (255, 255, 255),  # 7 white
]

COLS = 40
ROWS = 25

# A cell of the decoded teletext page.
#   ch      : character to display (' ' for an empty cell)
#   fg/bg   : palette indices
#   glyph   : True when ch came from the font OCR (not a graphic fallback)
#   double  : True when the cell belongs to a double-height line
Cell = namedtuple("Cell", "ch fg bg glyph double")
Page = namedtuple("Page", "rows double_lines")


def _near(rgb):
    best = 0
    best_d = 10**12
    r, g, b = rgb
    for i, (pr, pg, pb) in enumerate(PALETTE):
        d = (r - pr) * (r - pr) + (g - pg) * (g - pg) + (b - pb) * (b - pb)
        if d < best_d:
            best_d = d
            best = i
    return best


def _bilinear(px, w, h, x, y):
    if x < 0:
        x = 0.0
    elif x > w - 1.001:
        x = w - 1.001
    if y < 0:
        y = 0.0
    elif y > h - 1.001:
        y = h - 1.001
    x0 = int(x)
    y0 = int(y)
    fx = x - x0
    fy = y - y0
    c00 = px[x0, y0]
    c10 = px[x0 + 1, y0]
    c01 = px[x0, y0 + 1]
    c11 = px[x0 + 1, y0 + 1]
    w00 = (1 - fx) * (1 - fy)
    w10 = fx * (1 - fy)
    w01 = (1 - fx) * fy
    w11 = fx * fy
    return (
        c00[0] * w00 + c10[0] * w10 + c01[0] * w01 + c11[0] * w11,
        c00[1] * w00 + c10[1] * w10 + c01[1] * w01 + c11[1] * w11,
        c00[2] * w00 + c10[2] * w10 + c01[2] * w01 + c11[2] * w11,
    )


def _cell_grid(px, w, h, c, r):
    """Sample one character cell as a regular 16x16 RGB grid."""
    cw = w / float(COLS)
    grid = []
    for yy in range(16):
        sy = (r + (yy + 0.5) / 16.0) * 16.0 - 0.5
        row = []
        for xx in range(16):
            sx = (c + (xx + 0.5) / 16.0) * cw - 0.5
            row.append(_bilinear(px, w, h, sx, sy))
        grid.append(row)
    return grid


def _analyze_cell(px, w, h, c, r):
    """Return (bg, fg, rows16) for one cell.

    rows16 is a tuple of 16 16-bit row masks for the foreground ink.
    fg is None when the cell is empty (background only).
    """
    grid = _cell_grid(px, w, h, c, r)
    counts = Counter()
    for row in grid:
        for p in row:
            counts[_near(p)] += 1
    bg = counts.most_common(1)[0][0]
    fg = None
    fn = 0
    for col, n in counts.most_common():
        if col != bg:
            fg = col
            fn = n
            break
    if fg is None or fn < 3:
        return bg, None, (0,) * 16

    bgc = PALETTE[bg]
    fgc = PALETTE[fg]
    rows = []
    for row in grid:
        bits = 0
        for x, p in enumerate(row):
            df = ((p[0] - fgc[0]) ** 2 + (p[1] - fgc[1]) ** 2 + (p[2] - fgc[2]) ** 2)
            db = ((p[0] - bgc[0]) ** 2 + (p[1] - bgc[1]) ** 2 + (p[2] - bgc[2]) ** 2)
            if df < db:
                bits |= 1 << x
        rows.append(bits)
    rows = tuple(rows)
    if not any(rows):
        return bg, None, (0,) * 16
    return bg, fg, rows


def _shift_rows(rows, dx, dy):
    out = []
    for y in range(16):
        sy = y - dy
        r = rows[sy] if 0 <= sy < 16 else 0
        if dx > 0:
            r = (r << dx) & 0xFFFF
        elif dx < 0:
            r = (r >> (-dx)) & 0xFFFF
        out.append(r)
    return tuple(out)


_FONT = load_font()
_FLAT_EXACT = []
_FLAT_SHIFT = []
for _ch, _variants in _FONT.items():
    for _rows in _variants:
        _FLAT_EXACT.append((_ch, _rows))
        for _dy in (-1, 0, 1):
            for _dx in (-1, 0, 1):
                _FLAT_SHIFT.append((_ch, _shift_rows(_rows, _dx, _dy)))

_CLASSIFY_CACHE = {}


def classify(rows):
    """Return (char, distance) for a 16x16 foreground mask."""
    cached = _CLASSIFY_CACHE.get(rows)
    if cached is not None:
        return cached

    best = 999
    best_ch = "?"
    for ch, tr in _FLAT_EXACT:
        d = 0
        for y in range(16):
            d += (rows[y] ^ tr[y]).bit_count()
            if d >= best:
                break
        if d < best:
            best = d
            best_ch = ch
            if best == 0:
                _CLASSIFY_CACHE[rows] = (best_ch, best)
                return best_ch, best

    if best > 4:
        for ch, tr in _FLAT_SHIFT:
            d = 0
            for y in range(16):
                d += (rows[y] ^ tr[y]).bit_count()
                if d >= best:
                    break
            if d < best:
                best = d
                best_ch = ch
                if best == 0:
                    break

    _CLASSIFY_CACHE[rows] = (best_ch, best)
    return best_ch, best


def _has_ink(rows):
    return any(rows)


def _block_char(rows):
    """Approximate an unknown block-graphic cell with a Unicode block."""
    ink = sum(int(r).bit_count() for r in rows)
    if ink == 0:
        return " "
    total = ink / 256.0
    top = sum(int(r).bit_count() for r in rows[:8]) / 128.0
    bot = sum(int(r).bit_count() for r in rows[8:]) / 128.0
    left = sum((r & 0x00FF).bit_count() for r in rows) / 128.0
    right = sum((r >> 8).bit_count() for r in rows) / 128.0

    if total > 0.62:
        return "█"
    if top > 0.30 and bot < 0.12:
        return "▀"
    if bot > 0.30 and top < 0.12:
        return "▄"
    if left > 0.30 and right < 0.12:
        return "▌"
    if right > 0.30 and left < 0.12:
        return "▐"
    if total > 0.25:
        return "▓"
    if total > 0.10:
        return "▒"
    if total > 0.03:
        return "░"
    return " "


def _single_row_score(cells):
    n = 0
    ok = 0
    for cell in cells:
        if not cell["ink"]:
            continue
        n += 1
        _ch, d = classify(cell["rows"])
        if d <= 10:
            ok += 1
    return (ok / n if n else 0.0), ok, n


def _decode_pair(top_cells, bot_cells):
    """Try to read two rows as one double-height text line."""
    result = []
    n = 0
    ok = 0
    for c in range(COLS):
        a = top_cells[c]["rows"]
        b = bot_cells[c]["rows"]
        a_ink = top_cells[c]["ink"]
        b_ink = bot_cells[c]["ink"]
        if not a_ink and not b_ink:
            result.append((" ", 999, None))
            continue
        n += 1
        comb = tuple(a) + tuple(b)
        best = None
        for off in (0, 1):
            st = tuple(comb[off + 2 * i] for i in range(16))
            ch, d = classify(st)
            if best is None or d < best[1]:
                best = (ch, d, st)
        result.append(best)
        if best[1] <= 10:
            ok += 1
    ratio = ok / n if n else 0.0
    return result, ratio, ok, n


def decode_image(source, blocks=True, accept_distance=20):
    """Decode a RAI Televideo PNG (path, bytes or file object) to a Page."""
    if isinstance(source, (bytes, bytearray)):
        im = Image.open(io.BytesIO(source))
    elif hasattr(source, "read"):
        im = Image.open(source)
    else:
        im = Image.open(source)
    im = im.convert("RGB")
    px = im.load()
    w, h = im.size

    raw = []
    for r in range(ROWS):
        row = []
        for c in range(COLS):
            bg, fg, rows = _analyze_cell(px, w, h, c, r)
            row.append({
                "bg": bg,
                "fg": fg,
                "rows": rows,
                "ink": bool(fg is not None and _has_ink(rows)),
            })
        raw.append(row)

    singles = [_single_row_score(raw[r]) for r in range(ROWS)]
    pairs = [_decode_pair(raw[r], raw[r + 1]) for r in range(ROWS - 1)]

    out_rows = []
    double_lines = set()
    r = 0
    while r < ROWS:
        use_pair = False
        if r < ROWS - 1:
            _res, ratio, ok, n = pairs[r]
            s1 = singles[r][0]
            s2 = singles[r + 1][0]
            if n >= 3 and ok >= 3 and ratio >= 0.60 and ratio > max(s1, s2) + 0.15:
                use_pair = True

        if use_pair:
            res, _ratio, _ok, _n = pairs[r]
            cells = []
            for c, (ch, d, st) in enumerate(res):
                top = raw[r][c]
                bot = raw[r + 1][c]
                bg = top["bg"]
                fg = top["fg"] if top["fg"] is not None else bot["fg"]
                if top["fg"] is None and bot["fg"] is not None:
                    bg = bot["bg"]
                if d <= accept_distance and ch != " ":
                    cells.append(Cell(ch, fg if fg is not None else bg, bg, True, True))
                elif top["ink"] or bot["ink"]:
                    if blocks and st is not None:
                        bc = _block_char(st)
                        cells.append(Cell(bc, fg if fg is not None else bg, bg, False, True))
                    else:
                        cells.append(Cell(" ", bg, bg, False, True))
                else:
                    cells.append(Cell(" ", bg, bg, False, True))
            out_rows.append(cells)
            double_lines.add(r)
            # The lower row of a double-height line is left blank, keeping
            # the background colour (usually black) to preserve the layout.
            blank = []
            for c in range(COLS):
                bg = raw[r + 1][c]["bg"]
                blank.append(Cell(" ", bg, bg, False, True))
            out_rows.append(blank)
            r += 2
            continue

        cells = []
        for c in range(COLS):
            cell = raw[r][c]
            bg = cell["bg"]
            if not cell["ink"]:
                cells.append(Cell(" ", bg, bg, False, False))
                continue
            ch, d = classify(cell["rows"])
            if d <= accept_distance:
                cells.append(Cell(ch, cell["fg"], bg, True, False))
            else:
                if blocks:
                    bc = _block_char(cell["rows"])
                    cells.append(Cell(bc, cell["fg"], bg, False, False))
                else:
                    cells.append(Cell(" ", bg, bg, False, False))
        out_rows.append(cells)
        r += 1

    return Page(out_rows, double_lines)


def clean_page(page, page_no=None):
    """Build a clean 40x25 page with only page number + readable text.

    Removes the first 5 rows (header/logos/titles), the last row and the
    footer area, drops graphic-only separator rows and replaces leftover
    block-graphic cells with spaces (preserving their background colour).
    Adds a clear "PAGINA nnn" header and a PETSCII/box-drawing separator.
    """
    src = page.rows
    if page_no is None:
        import re
        head = "".join(c.ch for c in src[0])
        m = re.search(r"(\d{1,4})", head)
        page_no = int(m.group(1)) if m else 0

    grid = [[Cell(" ", 0, 0, False, False) for _ in range(COLS)] for _ in range(ROWS)]

    # Header row: page number on the left (the C64 draws date/time on the
    # right of row 0 and a big title on rows 1-2).
    hdr = f"PAGINA {page_no:03d}" if page_no else "PAGINA"
    start = 1
    for i, ch in enumerate(hdr):
        if start + i < COLS:
            grid[0][start + i] = Cell(ch, 6, 0, True, False)  # yellow
    # Separator row at row 3 (rows 1-2 are free for the big title).
    for c in range(COLS):
        grid[3][c] = Cell("─", 5, 0, True, False)  # cyan

    kept = []
    footer_mode = False
    for r in range(5, 24):  # drop first 5 rows (0..4) and last row (24)
        row = src[r]
        texts = "".join(c.ch for c in row).strip()
        alnum = sum(1 for c in row
                    if c.glyph and any(ch.isalnum() for ch in c.ch))
        has_graphics = any((not c.glyph and c.ch.strip()) for c in row)
        is_blank = not texts
        is_separator = (alnum == 0) and (not is_blank) and (
            has_graphics or any(not c.glyph for c in row)
        )

        if is_blank:
            kept.append(row)
            continue

        if alnum == 0:
            # A decorative/bar row.
            if 5 <= r <= 8 and not footer_mode:
                # Header separator (e.g. page 100): discard any leftover
                # header rows collected before it.
                kept = []
                continue
            if r >= 19:
                # Footer area: ignore this and all following rows.
                footer_mode = True
                break
            continue

        low = texts.lower()
        if "www." in low or "servizitelevideo" in low or "http" in low:
            continue

        # Keep the row, but turn non-glyph block cells into plain spaces with
        # the same background colour (coloured boxes stay, graphics disappear).
        clean_row = []
        for cell in row:
            if cell.glyph:
                clean_row.append(cell)
            elif cell.ch == " ":
                # Empty background cell of a coloured box/bar: keep its colour.
                clean_row.append(Cell(" ", cell.bg, cell.bg, False, cell.double))
            else:
                # Non-glyph block graphic: remove it completely.
                clean_row.append(Cell(" ", 0, 0, False, cell.double))
        kept.append(clean_row)

    for i, row in enumerate(kept):
        dst = 4 + i
        if dst >= ROWS:
            break
        grid[dst] = row

    return Page(grid, set())


def page_to_text(page):
    """Plain-text dump (useful for tests/debug)."""
    lines = []
    for row in page.rows:
        lines.append("".join(cell.ch for cell in row).rstrip())
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    for path in sys.argv[1:]:
        print("=" * 40, path)
        print(page_to_text(decode_image(path)))
