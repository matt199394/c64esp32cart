#!/usr/bin/env python3
"""RAI Televideo viewer for an ASCII/ANSI terminal.

This is the PC-side experiment before implementing the Televideo receiver on
the ESP32 + C64 cartridge (c64esp32cart).

It talks to the same undocumented JSON service used by the RaiNews Televideo
web page:

  https://www.rainews.it/atomatic/televideo-service/api/televideo/list
  https://www.rainews.it/atomatic/televideo-service/api/televideo/<region>/list
  https://www.rainews.it/atomatic/televideo-service/api/televideo/<region>/<page>/<sub>

For most pages the service only returns the path of a 644x400 PNG screenshot
of the Televideo page (plus title/body for a few pages).  ``teletext_ocr.py``
decodes the PNG into a 40x25 character + colour grid, which is what a C64
screen (or this terminal viewer) can show.

Tested with Python 3.11+ (standard library + Pillow + requests).

Keys:
  digits + Enter  go to page
  Up/Down, n/p    previous/next page in the region's page list
  Left/Right , .  previous/next subpage
  r               reload current page
  a               toggle auto-refresh (60 s)
  R               switch region
  h / ?           help overlay
  q               quit
"""

from __future__ import annotations

import argparse
import curses
import io
import locale
import os
import sys
import time
from dataclasses import dataclass, field

import requests
from PIL import Image

from teletext_ocr import PALETTE, Cell, Page, clean_page, decode_image

API_BASE = "https://www.rainews.it/atomatic/televideo-service/api/televideo"
WEBSITE_BASE = "https://www.rainews.it"
HTTP_TIMEOUT = 15

# Decoder palette index -> curses colour constant.
# Decoder order: 0 black, 1 blue, 2 red, 3 magenta, 4 green, 5 cyan, 6 yellow, 7 white
PAL_TO_CURSES = [
    curses.COLOR_BLACK,
    curses.COLOR_BLUE,
    curses.COLOR_RED,
    curses.COLOR_MAGENTA,
    curses.COLOR_GREEN,
    curses.COLOR_CYAN,
    curses.COLOR_YELLOW,
    curses.COLOR_WHITE,
]
PAL_NAMES = ["nero", "blu", "rosso", "magenta", "verde", "ciano", "giallo", "bianco"]

# Extra fallback page helper
def make_text_page(title: str, body: str, page_no: int = 0, sub_no: int = 0) -> Page:
    """Build a 40x25 page from plain text (used when the PNG is unavailable)."""
    grid = [[Cell(" ", 7, 0, False, False) for _ in range(40)] for _ in range(25)]
    def put(row: int, col: int, text: str, fg: int = 7, bg: int = 0):
        if not (0 <= row < 25):
            return
        for i, ch in enumerate(text):
            if 0 <= col + i < 40:
                grid[row][col + i] = Cell(ch, fg, bg, True, False)
    head = f"{page_no:03d}/{sub_no + 1}" if page_no else ""
    if head:
        put(0, 1, head, 4)
    if title:
        put(1, 1, title[:39], 6)
    # simple word wrap at 38 columns starting from row 3
    row = 3
    for paragraph in (body or "").splitlines():
        if not paragraph.strip():
            row += 1
            continue
        words = paragraph.split()
        line = ""
        for w in words:
            if not line:
                cand = w
            elif len(line) + 1 + len(w) <= 38:
                cand = line + " " + w
            else:
                put(row, 1, line)
                row += 1
                cand = w
            line = cand
            if row >= 24:
                break
        if row >= 24:
            break
        if line:
            put(row, 1, line)
            row += 1
        if row >= 24:
            break
    return Page(grid, set())


def make_error_page(message: str) -> Page:
    grid = [[Cell(" ", 7, 0, False, False) for _ in range(40)] for _ in range(25)]
    for i, ch in enumerate("RAI TELEVIDEO"):
        grid[10][8 + i] = Cell(ch, 6, 0, True, False)
    for i, ch in enumerate(message[:38]):
        grid[12][1 + i] = Cell(ch, 2, 0, True, False)
    return Page(grid, set())


class ApiError(Exception):
    pass


class TelevideoClient:
    def __init__(self, base_url: str = API_BASE, timeout: float = HTTP_TIMEOUT):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "esp32-televideo-pc-test/0.1",
            "Accept": "application/json,image/png,image/*,*/*",
        })
        self._cache = {}

    def _get(self, url: str, binary: bool = False, timeout: float | None = None):
        r = self.session.get(url, timeout=timeout or self.timeout)
        r.raise_for_status()
        if binary:
            return r.content
        return r.json()

    def regions(self):
        data = self._get(f"{self.base_url}/list")
        if data.get("status") != "OK":
            raise ApiError("elenco regioni non disponibile")
        return data.get("instances", [])

    def page_list(self, region: str):
        data = self._get(f"{self.base_url}/{region}/list")
        if data.get("status") != "OK":
            raise ApiError(f"elenco pagine non disponibile per {region}")
        pages = data.get("instance", {}).get("pages", [])
        return pages

    def page_info(self, region: str, page: int, sub: int):
        key = (region, page, sub)
        if key in self._cache and time.time() - self._cache[key][0] < 2.0:
            return self._cache[key][1]
        data = self._get(f"{self.base_url}/{region}/{page}/{sub}")
        if data.get("status") != "OK" or not data.get("subPage"):
            raise ApiError(f"pagina {page}/{sub} non disponibile")
        self._cache[key] = (time.time(), data["subPage"])
        return data["subPage"]

    def image_bytes(self, subpage: dict):
        path = subpage.get("imagePath")
        if not path:
            raise ApiError("nessuna immagine per questa pagina")
        url = path if path.startswith("http://") or path.startswith("https://") else WEBSITE_BASE + path
        return self._get(url, binary=True)


@dataclass
class AppState:
    client: TelevideoClient
    region: str = "nazionale"
    regions: list = field(default_factory=list)
    pages: list = field(default_factory=list)
    page_no: int = 100
    sub_value: int = 0
    sub_index: int = 0
    page_obj: Page | None = None
    title: str = ""
    body: str = ""
    status: str = ""
    error: str = ""
    input_buf: str = ""
    auto_refresh: bool = True
    last_load: float = 0.0
    last_update: float = 0.0
    blocks: bool = True
    help_visible: bool = False

    # derived helpers -------------------------------------------------
    def current_page_entry(self):
        for p in self.pages:
            if p.get("pageNumber") == self.page_no:
                return p
        return None

    def current_subs(self):
        e = self.current_page_entry()
        if not e:
            return []
        return e.get("subPages", [])

    def sub_display(self):
        subs = self.current_subs()
        n = len(subs)
        if n == 0:
            return 1, 1
        return (self.sub_index + 1), n


def fetch_current(state: AppState, force_refresh: bool = False):
    """Load current page/subpage from the API and decode it."""
    state.error = ""
    state.status = "Caricamento..."
    state.last_load = time.time()
    try:
        if not state.pages:
            state.pages = state.client.page_list(state.region)
        subs = state.current_subs()
        if not subs:
            # page not in list: try sub=0
            subs = [0]
        if state.sub_value not in subs:
            # if the selected value vanished, take the first subpage
            state.sub_value = subs[0]
            state.sub_index = 0
        info = state.client.page_info(state.region, state.page_no, state.sub_value)
        state.title = info.get("title", "")
        state.body = info.get("body", "") or ""
        page_obj = None
        try:
            data = state.client.image_bytes(info)
            im = Image.open(io.BytesIO(data))
            if im.size == (644, 400):
                page_obj = clean_page(decode_image(io.BytesIO(data), blocks=state.blocks),
                                      state.page_no)
            else:
                # banners or other pictures: show the metadata/text instead
                state.status = f"Immagine {im.size[0]}x{im.size[1]} non-Televideo"
        except Exception as img_exc:
            state.error = str(img_exc)
        if page_obj is None:
            if state.body or state.title:
                page_obj = make_text_page(state.title, state.body, state.page_no,
                                          state.sub_value)
            else:
                page_obj = make_error_page(state.error[:36] or "Pagina non disponibile")
        state.page_obj = page_obj
        state.last_update = time.time()
        state.status = ""
    except Exception as exc:
        state.error = str(exc)
        if state.page_obj is None:
            state.page_obj = make_error_page("Errore di rete")
        state.status = ""


def init_colors():
    """Initialise curses colour pairs: pair = 1 + fg*8 + bg."""
    if not curses.has_colors():
        return False
    curses.start_color()
    try:
        curses.use_default_colors()
    except curses.error:
        pass
    for fg in range(8):
        for bg in range(8):
            pair = 1 + fg * 8 + bg
            try:
                curses.init_pair(pair, PAL_TO_CURSES[fg], PAL_TO_CURSES[bg])
            except curses.error:
                pass
    return True


def color_pair_for(fg: int, bg: int, use_colors: bool):
    if not use_colors:
        return curses.A_REVERSE if bg != 0 else curses.A_NORMAL
    return curses.color_pair(1 + (fg & 7) * 8 + (bg & 7))


def draw_help(stdscr, state):
    max_y, max_x = stdscr.getmaxyx()
    lines = [
        "RAI TELEVIDEO - aiuto",
        "",
        " 0-9 Invio   vai alla pagina",
        " Su/Giu n p  pagina precedente / successiva",
        " Sx/Dx , .   sottopagina precedente / successiva",
        " r           ricarica la pagina corrente",
        " a           attiva/disattiva aggiornamento (60 s)",
        " R           cambia regione",
        " h ?         chiudi questo aiuto",
        " q           esci",
        "",
        f"Regione: {state.region}   Pagina: {state.page_no}/{state.sub_display()[0]}",
        f"Titolo: {state.title[:60]}",
        "Premi un tasto per tornare alla pagina.",
    ]
    stdscr.erase()
    for i, line in enumerate(lines):
        if i < max_y:
            attr = curses.A_BOLD if i == 0 else curses.A_NORMAL
            stdscr.addstr(i, 0, line[:max_x - 1], attr)
    stdscr.refresh()
    stdscr.nodelay(False)
    stdscr.getch()
    stdscr.nodelay(True)


def draw_screen(stdscr, state, use_colors):
    max_y, max_x = stdscr.getmaxyx()
    stdscr.erase()
    if max_x < 40 or max_y < 26:
        msg = f"Terminale troppo piccolo: serve almeno 40x26 (ora {max_x}x{max_y}). Premi q."
        try:
            stdscr.addstr(0, 0, msg[:max_x - 1])
        except curses.error:
            pass
        stdscr.refresh()
        return

    page = state.page_obj
    if page is not None:
        for r in range(25):
            row = page.rows[r]
            line_parts = []
            for c in range(40):
                cell = row[c]
                attr = color_pair_for(cell.fg, cell.bg, use_colors)
                if cell.double:
                    attr |= curses.A_BOLD
                ch = cell.ch
                if ch == "":
                    ch = " "
                try:
                    stdscr.addstr(r, c, ch, attr)
                except curses.error:
                    # Non-ASCII block char on some terminal / bottom-right cell
                    try:
                        stdscr.addstr(r, c, "?", attr)
                    except curses.error:
                        pass

    # status line row 25
    subs_n = state.sub_display()[1]
    sub_cur = state.sub_display()[0]
    ts = time.strftime("%H:%M:%S", time.localtime(state.last_update)) if state.last_update else "--:--:--"
    region_label = state.region
    if state.input_buf:
        status_left = f"Pagina: {state.input_buf}_  Invio=OK Esc=annulla"
    elif state.error:
        status_left = f"Errore: {state.error}"
    elif state.status:
        status_left = state.status
    else:
        status_left = f"{region_label} {state.page_no:03d}/{sub_cur} ({subs_n})  {ts}"
    auto = "auto" if state.auto_refresh else "man"
    status_left = f"{status_left}  [{auto}]"
    status_right = " ^v pag  <> sub  r reload  R regione  h aiuto  q esci"
    line = status_left
    if len(line) + len(status_right) < max_x:
        line = line + " " * (max_x - len(line) - len(status_right)) + status_right
    try:
        stdscr.addstr(25, 0, line[:max_x - 1], curses.A_REVERSE | curses.A_BOLD)
    except curses.error:
        pass

    if max_y >= 27:
        extra = ""
        if state.title:
            extra = " " + state.title
        if state.last_load and state.auto_refresh:
            left = 60 - int((time.time() - state.last_load) % 60)
            extra += f"   refresh tra {left}s"
        try:
            stdscr.addstr(26, 0, extra[:max_x - 1])
        except curses.error:
            pass
    stdscr.refresh()


def set_page(state: AppState, page_no: int, sub_value: int | None = None) -> bool:
    entry = None
    for p in state.pages:
        if p.get("pageNumber") == page_no:
            entry = p
            break
    if entry is None:
        state.error = f"pagina {page_no} non in elenco"
        return False
    subs = entry.get("subPages", [])
    if not subs:
        subs = [0]
    if sub_value is None or sub_value not in subs:
        sub_value = subs[0]
    state.page_no = page_no
    state.sub_value = sub_value
    state.sub_index = subs.index(sub_value)
    state.input_buf = ""
    fetch_current(state)
    return True


def change_page(state: AppState, delta: int):
    if not state.pages:
        return
    idx = 0
    for i, p in enumerate(state.pages):
        if p.get("pageNumber") == state.page_no:
            idx = i
            break
    idx = max(0, min(len(state.pages) - 1, idx + delta))
    p = state.pages[idx]
    subs = p.get("subPages", [0]) or [0]
    state.page_no = p.get("pageNumber")
    state.sub_value = subs[0]
    state.sub_index = 0
    state.input_buf = ""
    fetch_current(state)


def change_subpage(state: AppState, delta: int):
    subs = state.current_subs()
    if len(subs) <= 1:
        return
    idx = state.sub_index
    if idx < 0 or idx >= len(subs):
        idx = 0
    idx = (idx + delta) % len(subs)
    state.sub_index = idx
    state.sub_value = subs[idx]
    fetch_current(state)


def cycle_region(state: AppState):
    if not state.regions:
        try:
            state.regions = state.client.regions()
        except Exception as exc:
            state.error = str(exc)
            return
    names = [r.get("name") for r in state.regions if r.get("name")]
    if state.region not in names:
        names = [state.region] + names
    idx = names.index(state.region)
    state.region = names[(idx + 1) % len(names)]
    state.pages = []
    state.sub_index = 0
    state.sub_value = 0
    try:
        pages = state.client.page_list(state.region)
        state.pages = pages
    except Exception as exc:
        state.error = str(exc)
        return
    # choose national 100 or regional 300, otherwise first page
    want = 100 if state.region == "nazionale" else 300
    nums = [p.get("pageNumber") for p in state.pages]
    if want in nums:
        state.page_no = want
    elif state.pages:
        state.page_no = state.pages[0].get("pageNumber")
    set_page(state, state.page_no)


def interactive(state: AppState):
    locale.setlocale(locale.LC_ALL, "")
    stdscr = curses.initscr()
    curses.noecho()
    curses.cbreak()
    stdscr.keypad(True)
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.nodelay(True)
    stdscr.timeout(100)
    use_colors = init_colors()
    try:
        if state.page_obj is None:
            fetch_current(state)
        need_redraw = True
        while True:
            now = time.time()
            if state.auto_refresh and state.page_obj is not None and now - state.last_load >= 60.0:
                fetch_current(state, force_refresh=True)
                need_redraw = True

            if need_redraw:
                draw_screen(stdscr, state, use_colors)
                need_redraw = False

            try:
                ch = stdscr.getch()
            except KeyboardInterrupt:
                break
            if ch == -1:
                continue
            # keys
            if ch in (ord("q"), ord("Q")):
                break
            if state.help_visible:
                state.help_visible = False
                need_redraw = True
                continue
            if ch in (ord("h"), ord("?")):
                draw_help(stdscr, state)
                need_redraw = True
                continue
            if ch in (ord("r"),):
                fetch_current(state, force_refresh=True)
                need_redraw = True
                continue
            if ch in (ord("a"),):
                state.auto_refresh = not state.auto_refresh
                need_redraw = True
                continue
            if ch in (ord("R"),):
                cycle_region(state)
                need_redraw = True
                continue
            if ch in (curses.KEY_UP, ord("k")):
                change_page(state, -1)
                need_redraw = True
                continue
            if ch in (curses.KEY_DOWN, ord("n")):
                change_page(state, +1)
                need_redraw = True
                continue
            if ch in (curses.KEY_LEFT, ord(",")):
                change_subpage(state, -1)
                need_redraw = True
                continue
            if ch in (curses.KEY_RIGHT, ord(".")):
                change_subpage(state, +1)
                need_redraw = True
                continue
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                state.input_buf = state.input_buf[:-1]
                state.error = ""
                need_redraw = True
                continue
            if ch == 27:  # Escape
                state.input_buf = ""
                state.error = ""
                need_redraw = True
                continue
            if ch in (10, 13, curses.KEY_ENTER):
                if state.input_buf:
                    try:
                        pno = int(state.input_buf)
                    except ValueError:
                        pno = -1
                    state.input_buf = ""
                    if pno < 0:
                        state.error = "numero pagina non valido"
                    else:
                        if not set_page(state, pno):
                            pass
                else:
                    fetch_current(state, force_refresh=True)
                need_redraw = True
                continue
            if ord("0") <= ch <= ord("9"):
                if len(state.input_buf) < 4:
                    state.input_buf += chr(ch)
                    state.error = ""
                    need_redraw = True
                continue
            if ch == curses.KEY_RESIZE:
                need_redraw = True
                continue
    finally:
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        stdscr.keypad(False)
        curses.nocbreak()
        curses.echo()
        curses.endwin()


def main(argv=None):
    ap = argparse.ArgumentParser(description="RAI Televideo su terminale ASCII/ANSI + OCR")
    ap.add_argument("--region", default="nazionale", help="regione Televideo (default nazionale)")
    ap.add_argument("--page", type=int, default=100, help="numero pagina iniziale (default 100)")
    ap.add_argument("--subpage", type=int, default=0, help="valore subPage API (default 0)")
    ap.add_argument("--image", help="mostra un PNG locale invece di scaricare da RAI (solo dump o viewer)")
    ap.add_argument("--dump", action="store_true", help="stampa il testo 40x25 e termina (non interattivo)")
    ap.add_argument("--no-blocks", action="store_true", help="non usare caratteri blocco Unicode per la grafica")
    ap.add_argument("--no-auto-refresh", action="store_true", help="disattiva auto-refresh")
    args = ap.parse_args(argv)

    state = AppState(client=TelevideoClient(), region=args.region, page_no=args.page,
                     sub_value=args.subpage, auto_refresh=not args.no_auto_refresh,
                     blocks=not args.no_blocks)

    if args.image:
        try:
            state.page_obj = clean_page(decode_image(args.image, blocks=state.blocks))
            state.last_update = state.last_load = time.time()
            state.title = os.path.basename(args.image)
        except Exception as exc:
            print("Errore decodifica immagine:", exc, file=sys.stderr)
            return 1
        if args.dump:
            from teletext_ocr import page_to_text
            print(page_to_text(state.page_obj))
            return 0
        interactive(state)
        return 0

    try:
        state.pages = state.client.page_list(state.region)
    except Exception as exc:
        print("Errore elenco pagine:", exc, file=sys.stderr)
        return 1
    # validate requested page; if missing, keep page list but show error later
    if not set_page(state, args.page, args.subpage):
        # try default 100 / 300
        nums = [p.get("pageNumber") for p in state.pages]
        default = 100 if args.region == "nazionale" else 300
        if default in nums:
            set_page(state, default)
        elif state.pages:
            set_page(state, state.pages[0].get("pageNumber"))

    if args.dump:
        from teletext_ocr import page_to_text
        if state.page_obj:
            print(page_to_text(state.page_obj))
        if state.error:
            print("Errore:", state.error, file=sys.stderr)
        return 0

    interactive(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
