#!/usr/bin/env python3
"""Local HTTP gateway: RAI Televideo -> ESP32 / C64.

The ESP32 does not need HTTPS, JSON parsing or OCR: it just asks this PC
server on the local network for a page already decoded to a 40x25 text+colour
grid.

Run on the PC (same Wi-Fi/LAN as the ESP32):

    python3 televideo_server.py --port 8080

Endpoints
---------

  GET /televideo/ping
      -> "OK TTX1\n"

  GET /televideo/list[?format=json|txt]
      -> regions

  GET /televideo/<regione>/list[?format=json|txt]
      -> pages and their subpages

  GET /televideo/<regione>/<pagina>[/<sub>][?format=ttx1|json|txt]
      default format is ttx1 (compact binary for ESP32/C64)

  GET /televideo/<regione>/<pagina>/idx/<indice>[?format=ttx1|json|txt]
      subpage by 0-based index in the page's subPages list (holes allowed),
      like the dedicated esp32Televideo firmware; the response includes
      sub index/count for the C64 "n/m" indicator.

Binary ttx1 format (little-endian)
----------------------------------

  offset  size  field
  0       4     magic "TTX1"
  4       2     uint16 page number
  6       2     uint16 subpage value (API value, usually 0)
  8       1     cols = 40
  9       1     rows = 25
  10      1     flags (bit 0: page contains double-height lines)
  11      1     region_len
  12      N     region name (ASCII)
  12+N    1000  characters, row-major 25x40, ASCII (accented/block chars
                transliterated: a/e/i/o/u, #, -, >, ?)
  1012+N  1000  foreground colours (C64 VIC colour codes 0..7)
  2012+N  1000  background colours (C64 VIC colour codes 0..7)
  3012+N  4     TOD for C64 CIA2 (12h BCD + bit7 PM, min BCD, sec BCD, 0)
  3016+N  9     date ASCII "Ve 18 dic"
  3025+N  1     current subpage index (0..count-1)
  3026+N  1     subpage count (>=1)
  3027+N  1     clock flags: bit0 = TOD valid, bit1 = date valid
  flags bit7 in header means the 16-byte time/subpage tail is present.

C64 colour codes: 0 black, 1 white, 2 red, 3 cyan, 4 purple, 5 green,
6 blue, 7 yellow.  The server converts from the decoder palette to C64 codes.

Query parameters: ?refresh=1 bypasses the short-lived cache.
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from PIL import Image
import io

from teletext_ocr import clean_page, decode_image, page_to_text
from televideo_tty import ApiError, TelevideoClient, make_error_page, make_text_page

# Decoder palette index -> C64 VIC-II colour code.
# Decoder: 0 black, 1 blue, 2 red, 3 magenta, 4 green, 5 cyan, 6 yellow, 7 white
# C64:     0 black, 1 white, 2 red, 3 cyan, 4 purple, 5 green, 6 blue, 7 yellow
DECODER_TO_C64 = [0, 6, 2, 4, 5, 3, 7, 1]

ACCENTS = {
    "à": "a", "á": "a", "â": "a", "ä": "a",
    "è": "e", "é": "e", "ê": "e", "ë": "e",
    "ì": "i", "í": "i", "î": "i", "ï": "i",
    "ò": "o", "ó": "o", "ô": "o", "ö": "o",
    "ù": "u", "ú": "u", "û": "u", "ü": "u",
    "ç": "c", "ñ": "n", "°": "o",
    "→": ">", "←": "<", "↑": "^", "↓": "v",
    "─": "-", "│": "|", "┼": "+",
    "█": "#", "▓": "#", "▒": "#", "░": "#",
    "▀": "-", "▄": "-", "▌": "|", "▐": "|",
}


def ascii_cell(ch: str) -> str:
    """One-byte ASCII fallback suitable for the C64 screen."""
    if not ch:
        return " "
    if ch in ACCENTS:
        return ACCENTS[ch]
    o = ord(ch)
    if 32 <= o < 127:
        return ch
    # Try base character if it is a combining/weird form
    if len(ch) == 1 and ch.isalpha():
        import unicodedata
        base = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode()
        if base:
            return base[0]
    return ""


IT_WEEKDAYS = ["Do", "Lu", "Ma", "Me", "Gi", "Ve", "Sa"]
IT_MONTHS = ["gen", "feb", "mar", "apr", "mag", "giu",
             "lug", "ago", "set", "ott", "nov", "dic"]


def now_tod_date():
    """Local time as C64 CIA2 TOD (4 bytes) + 9-char Italian date."""
    t = time.localtime()
    h = t.tm_hour
    if h == 0:
        h12, pm = 12, False
    elif h < 12:
        h12, pm = h, False
    elif h == 12:
        h12, pm = 12, True
    else:
        h12, pm = h - 12, True
    def bcd(v):
        return ((v // 10) << 4) | (v % 10)
    tod = bytes([bcd(h12) | (0x80 if pm else 0),
                 bcd(t.tm_min), bcd(t.tm_sec), 0])
    date = f"{IT_WEEKDAYS[t.tm_wday]} {t.tm_mday:02d} {IT_MONTHS[t.tm_mon - 1]}"
    return tod, date.encode("ascii")


class TelevideoStore:
    def __init__(self, blocks=True, cache_ttl=10.0, list_ttl=60.0):
        self.client = TelevideoClient()
        self.blocks = blocks
        self.cache_ttl = cache_ttl
        self.list_ttl = list_ttl
        self.lock = threading.Lock()
        self.cache = {}       # key -> (timestamp, value)

    def _cached(self, key, ttl, refresh, producer):
        with self.lock:
            item = self.cache.get(key)
            if not refresh and item is not None and time.time() - item[0] < ttl:
                return item[1]
        value = producer()
        with self.lock:
            self.cache[key] = (time.time(), value)
        return value

    def regions(self, refresh=False):
        return self._cached(("regions",), self.list_ttl, refresh,
                            lambda: self.client.regions())

    def pages(self, region, refresh=False):
        return self._cached(("pages", region), self.list_ttl, refresh,
                            lambda: self.client.page_list(region))

    def page(self, region, page_no, sub_value, refresh=False):
        key = ("page", region, page_no, sub_value)
        def producer():
            with self.lock:
                pass
            info = self.client.page_info(region, page_no, sub_value)
            title = info.get("title", "") or ""
            body = info.get("body", "") or ""
            page_obj = None
            decode_error = ""
            try:
                data = self.client.image_bytes(info)
                im = Image.open(io.BytesIO(data))
                if im.size == (644, 400):
                    page_obj = clean_page(decode_image(io.BytesIO(data), blocks=self.blocks),
                                          page_no)
                else:
                    decode_error = f"immagine {im.size[0]}x{im.size[1]} non 644x400"
            except Exception as exc:
                decode_error = str(exc)
            if page_obj is None:
                if body or title:
                    page_obj = make_text_page(title, body, page_no, sub_value)
                else:
                    page_obj = make_error_page("Pagina non disponibile")
            return {
                "region": region,
                "page": page_no,
                "sub": sub_value,
                "title": title,
                "body": body,
                "page_obj": page_obj,
                "warning": decode_error,
            }
        return self._cached(key, self.cache_ttl, refresh, producer)

    def page_index(self, region, page_no, sub_idx, refresh=False):
        """Fetch a page by 0-based subpage index (same mapping as ESP32)."""
        pages = self.pages(region, refresh=refresh)
        entry = None
        for p in pages:
            if p.get("pageNumber") == page_no:
                entry = p
                break
        subs = entry.get("subPages", []) if entry else []
        # Come esp32Televideo: solo le pagine con piu' di una sottopagina
        # usano la lista; le altre hanno sempre indice 0 / valore API 0.
        if len(subs) <= 1:
            subs = [0]
        sub_count = len(subs)
        idx = sub_idx % sub_count if sub_count else 0
        api_sub = subs[idx]
        data = dict(self.page(region, page_no, api_sub, refresh=refresh))
        data["api_sub"] = api_sub
        data["sub_idx"] = idx
        data["sub_count"] = sub_count
        return data


def build_ttx1(data):
    page_obj = data["page_obj"]
    region = data["region"].encode("ascii", "ignore")[:255]
    chars = bytearray()
    fgs = bytearray()
    bgs = bytearray()
    for row in page_obj.rows:
        for cell in row:
            c = ascii_cell(cell.ch)
            chars.append(ord(c[0]) if c else 32)
            fgs.append(DECODER_TO_C64[cell.fg & 7])
            bgs.append(DECODER_TO_C64[cell.bg & 7])
    tod, date = now_tod_date()
    sub_idx = int(data.get("sub_idx", 0)) & 0xFF
    sub_count = int(data.get("sub_count", 1))
    if sub_count < 1:
        sub_count = 1
    sub_count &= 0xFF
    flags = (1 if page_obj.double_lines else 0) | 0x80
    header = struct.pack("<4sHHBBBB", b"TTX1", data["page"] & 0xFFFF,
                         data["sub"] & 0xFFFF, 40, 25, flags, len(region))
    tail = tod + date + bytes([sub_idx, sub_count, 0x03])
    return bytes(header + region + chars + fgs + bgs + tail)


def page_json(data):
    page_obj = data["page_obj"]
    text_rows = ["".join(c.ch for c in row).rstrip() for row in page_obj.rows]
    chars = []
    fgs = []
    bgs = []
    for row in page_obj.rows:
        for cell in row:
            c = ascii_cell(cell.ch) or " "
            chars.append(c[0])
            fgs.append(DECODER_TO_C64[cell.fg & 7])
            bgs.append(DECODER_TO_C64[cell.bg & 7])
    return {
        "status": "OK",
        "format": "json",
        "region": data["region"],
        "page": data["page"],
        "sub": data["sub"],
        "subIdx": data.get("sub_idx", 0),
        "subCount": data.get("sub_count", 1),
        "apiSub": data.get("api_sub", data["sub"]),
        "date": now_tod_date()[1].decode("ascii"),
        "tod": list(now_tod_date()[0]),
        "clockFlags": 3,
        "title": data["title"],
        "body": data["body"],
        "warning": data["warning"],
        "cols": 40,
        "rows": 25,
        "doubleRows": sorted(data["page_obj"].double_lines),
        "text": text_rows,
        "chars": "".join(chars),
        "fg": fgs,
        "bg": bgs,
        "colorSpace": "c64-index",
    }


class Handler(BaseHTTPRequestHandler):
    store: TelevideoStore = None  # set in main

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, code, body, content_type="text/plain; charset=utf-8",
              extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False),
                   "application/json; charset=utf-8")

    def _send_page(self, data, fmt):
        if fmt == "txt":
            self._send(200, page_to_text(data["page_obj"]) + "\n")
        elif fmt == "json":
            self._json(200, page_json(data))
        else:
            self._send(200, build_ttx1(data), "application/octet-stream")

    def do_GET(self):
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.split("/") if p]
        qs = parse_qs(parsed.query)
        fmt = (qs.get("format", [""])[0] or "").lower()
        refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")

        try:
            if parsed.path in ("/", ""):
                self._send(200, (
                    "RAI Televideo LAN gateway (TTX1)\n\n"
                    "/televideo/ping\n"
                    "/televideo/list\n"
                    "/televideo/<region>/list\n"
                    "/televideo/<region>/<page>[/<sub>]  (default format=ttx1)\n"
                    "/televideo/<region>/<page>/idx/<subIdx> (0-based index)\n"
                    "  ?format=ttx1|json|txt  ?refresh=1\n"))
                return

            if parts == ["televideo", "ping"]:
                self._send(200, "OK TTX1\n")
                return

            if parts == ["televideo", "list"]:
                regions = self.store.regions(refresh=refresh)
                if fmt == "txt":
                    lines = []
                    for r in regions:
                        lines.append(f"{r.get('order','')} {r.get('name','')} {r.get('label','')}")
                    self._send(200, "\n".join(lines) + "\n")
                else:
                    self._json(200, {"status": "OK", "instances": regions})
                return

            if len(parts) == 3 and parts[0] == "televideo" and parts[2] == "list":
                region = parts[1]
                pages = self.store.pages(region, refresh=refresh)
                if fmt == "txt":
                    lines = []
                    for p in pages:
                        subs = ",".join(str(s) for s in p.get("subPages", []))
                        lines.append(f"{p.get('pageNumber')} {subs}")
                    self._send(200, "\n".join(lines) + "\n")
                else:
                    self._json(200, {"status": "OK", "region": region, "pages": pages})
                return

            if len(parts) == 5 and parts[0] == "televideo" and parts[3] == "idx":
                region = parts[1]
                try:
                    page_no = int(parts[2])
                    sub_idx = int(parts[4])
                except ValueError:
                    self._json(400, {"status": "ERROR", "error": "page/subIdx non numerici"})
                    return
                data = self.store.page_index(region, page_no, sub_idx, refresh=refresh)
                self._send_page(data, fmt)
                return

            if len(parts) in (3, 4) and parts[0] == "televideo":
                region = parts[1]
                try:
                    page_no = int(parts[2])
                    sub = int(parts[3]) if len(parts) == 4 else 0
                except ValueError:
                    self._json(400, {"status": "ERROR", "error": "page/sub non numerici"})
                    return
                data = self.store.page(region, page_no, sub, refresh=refresh)
                self._send_page(data, fmt)
                return

            self._json(404, {"status": "ERROR", "error": "endpoint non trovato"})
        except ApiError as exc:
            self._json(502, {"status": "ERROR", "error": str(exc)})
        except Exception as exc:
            self._json(500, {"status": "ERROR", "error": str(exc)})


def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Gateway LAN Televideo per ESP32/C64")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--blocks", action="store_true", default=True,
                    help="usa blocchi Unicode in decodifica (default)")
    ap.add_argument("--no-blocks", action="store_true",
                    help="disattiva blocchi Unicode nella decodifica")
    ap.add_argument("--cache-ttl", type=float, default=10.0,
                    help="secondi di cache per una pagina (default 10)")
    args = ap.parse_args(argv)

    store = TelevideoStore(blocks=not args.no_blocks,
                           cache_ttl=args.cache_ttl)
    Handler.store = store
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Televideo LAN server in ascolto su {args.host}:{args.port}", flush=True)
    ips = local_ips()
    if ips:
        for ip in ips:
            print(f"  http://{ip}:{args.port}/televideo/nazionale/101/0", flush=True)
    print(f"  http://127.0.0.1:{args.port}/televideo/ping", flush=True)
    print("Ctrl+C per fermare.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nArresto server...", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
