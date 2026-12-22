#include "tv_core.h"
#include "televideo_font.h"
#include <string.h>
#include <math.h>
#include <stdio.h>

static const int DEC_TO_C64[8] = { 0, 6, 2, 4, 5, 3, 7, 1 };
static const int W = 644;
static const int H = 400;
static const int COLS = 40;
static const int ROWS = 25;
static const int CELLW = 16;

// Unicode codepoints
static const uint16_t CP_SPACE = 32;
static const uint16_t CP_LINE  = 0x2500; // ─
static const uint16_t CP_BLOCK_FULL = 0x2588; // █
static const uint16_t CP_BLOCK_TOP  = 0x2580; // ▀
static const uint16_t CP_BLOCK_BOT  = 0x2584; // ▄
static const uint16_t CP_BLOCK_LEFT = 0x258C; // ▌
static const uint16_t CP_BLOCK_RIGHT= 0x2590; // ▐
static const uint16_t CP_SHADE_DARK= 0x2593; // ▓
static const uint16_t CP_SHADE_MED = 0x2592; // ▒
static const uint16_t CP_SHADE_LIGHT=0x2591; // ░

static inline int popcount16(uint16_t v) {
  return __builtin_popcount((unsigned)v);
}

static inline int hamming(const uint16_t *a, const uint16_t *b) {
  int d = 0;
  for (int i = 0; i < 16; i++) d += popcount16((uint16_t)(a[i] ^ b[i]));
  return d;
}

static inline uint16_t shiftRow(uint16_t r, int dx) {
  if (dx > 0) return (uint16_t)((r << dx) & 0xFFFF);
  if (dx < 0) return (uint16_t)(r >> (-dx));
  return r;
}

static bool isAlnumCp(uint16_t cp) {
  if ((cp >= '0' && cp <= '9') || (cp >= 'A' && cp <= 'Z') ||
      (cp >= 'a' && cp <= 'z')) return true;
  switch (cp) {
    case 0x00E0: case 0x00E1: case 0x00E8: case 0x00E9:
    case 0x00EC: case 0x00ED: case 0x00F2: case 0x00F3:
    case 0x00F9: case 0x00FA: case 0x00E7: case 0x00F1:
      return true;
    default: return false;
  }
}

TvTelevideoDecoder::TvTelevideoDecoder() { reset(); }

void TvTelevideoDecoder::reset() {
  memset(rawA, 0, sizeof(rawA));
  memset(rawNext, 0, sizeof(rawNext));
  havePending = false;
  pendingR = 0;
  memset(cellGrid, 0, sizeof(cellGrid));
  memset(pageGrid, 0, sizeof(pageGrid));
  memset(cleanGrid, 0, sizeof(cleanGrid));
  rowY = 0;
}

// ---------------------------------------------------------------------------
// Image row -> 16x16 cell grids (same bilinear sampling as the Python OCR)
// ---------------------------------------------------------------------------
void TvTelevideoDecoder::feedRow(int y, const uint8_t *rgb, const uint8_t *prevRgb) {
  if (y < 0 || y >= H || !rgb) return;
  int r = y / 16;
  int yy = y % 16;
  double cw = (double)W / (double)COLS;
  double fy = 0.0;
  bool blendPrev = false;
  if (y == H - 1 && prevRgb) {
    // Python clamp: sy = 398.999 for y=399 -> 0.1% row 398 + 99.9% row 399
    blendPrev = true;
    fy = 0.999;
  }
  for (int c = 0; c < COLS; c++) {
    for (int xx = 0; xx < CELLW; xx++) {
      double sx = (c + (xx + 0.5) / 16.0) * cw - 0.5;
      if (sx < 0.0) sx = 0.0;
      if (sx > W - 1.001) sx = W - 1.001;
      int x0 = (int)sx;
      double fx = sx - x0;
      if (x0 > W - 2) x0 = W - 2;
      for (int k = 0; k < 3; k++) {
        double cur = (double)rgb[x0 * 3 + k] * (1.0 - fx) +
                     (double)rgb[(x0 + 1) * 3 + k] * fx;
        if (blendPrev) {
          double prv = (double)prevRgb[x0 * 3 + k] * (1.0 - fx) +
                       (double)prevRgb[(x0 + 1) * 3 + k] * fx;
          cur = prv * (1.0 - fy) + cur * fy;
        }
        int v = (int)(cur + 0.5);
        if (v < 0) v = 0; else if (v > 255) v = 255;
        cellGrid[c][yy][xx][k] = (uint8_t)v;
      }
    }
  }
  if (yy == CELLW - 1) {
    for (int c = 0; c < COLS; c++) analyzeCell(r, c, rawNext[c]);
    processRow(r, rawNext);
  }
}

// ---------------------------------------------------------------------------
// Streaming decode: appena arriva una riga si decide se e' singola o parte
// di una riga doppia con la precedente in attesa (stessa logica dell'algoritmo
// batch, ma con solo due righe raw in memoria invece di 25 -> -33 KB).
// ---------------------------------------------------------------------------
void TvTelevideoDecoder::processRow(int r, const RawCell cur[40]) {
  if (!havePending) {
    memcpy(rawA, cur, sizeof(rawA));
    pendingR = r;
    havePending = true;
    if (r == ROWS - 1) flushPending();
    return;
  }
  float s1 = singleScore(rawA);
  float s2 = singleScore(cur);
  PairScore p = pairScore(rawA, cur);
  float mx = s1 > s2 ? s1 : s2;
  bool usePair = (p.n >= 3 && p.ok >= 3 && p.ratio >= 0.60f &&
                  p.ratio > mx + 0.15f);
  if (usePair) {
    decodePair(rawA, cur, pageGrid[pendingR]);
    for (int c = 0; c < COLS; c++) {
      uint8_t bg = cur[c].bg;
      pageGrid[r][c].ch = CP_SPACE;
      pageGrid[r][c].fg = bg;
      pageGrid[r][c].bg = bg;
      pageGrid[r][c].glyph = 0;
      pageGrid[r][c].dbl = 1;
    }
    havePending = false;
  } else {
    decodeSingle(rawA, pageGrid[pendingR]);
    memcpy(rawA, cur, sizeof(rawA));
    pendingR = r;
    if (r == ROWS - 1) flushPending();
  }
}

void TvTelevideoDecoder::flushPending() {
  if (!havePending) return;
  decodeSingle(rawA, pageGrid[pendingR]);
  havePending = false;
}

void TvTelevideoDecoder::decodeSingle(const RawCell row[40], TvCell out[40]) {
  for (int c = 0; c < COLS; c++) {
    const RawCell &cell = row[c];
    TvCell &o = out[c];
    o.dbl = 0;
    if (!cell.ink) {
      o.ch = CP_SPACE; o.fg = cell.bg; o.bg = cell.bg; o.glyph = 0;
      continue;
    }
    int d;
    uint16_t cp = classify(cell.rows, d);
    if (d <= 20) {
      o.ch = cp; o.fg = cell.fg; o.bg = cell.bg; o.glyph = 1;
    } else {
      o.ch = blockChar(cell.rows);
      o.fg = cell.fg; o.bg = cell.bg; o.glyph = 0;
    }
  }
}

void TvTelevideoDecoder::analyzeCell(int r, int c, RawCell &out) {
  int cnt[8] = {0,0,0,0,0,0,0,0};
  for (int yy = 0; yy < 16; yy++) {
    for (int xx = 0; xx < 16; xx++) {
      const uint8_t *p = cellGrid[c][yy][xx];
      int idx = (p[2] >= 128 ? 1 : 0) | (p[0] >= 128 ? 2 : 0) | (p[1] >= 128 ? 4 : 0);
      cnt[idx]++;
    }
  }
  int bg = 0;
  for (int i = 1; i < 8; i++) if (cnt[i] > cnt[bg]) bg = i;
  int fg = -1, fn = 0;
  for (int i = 0; i < 8; i++) {
    if (i == bg) continue;
    if (cnt[i] > fn) { fn = cnt[i]; fg = i; }
  }
  out.bg = (uint8_t)bg;
  out.ink = false;
  memset(out.rows, 0, sizeof(out.rows));
  if (fg < 0 || fn < 3) {
    out.fg = 0xFF;
    return;
  }
  static const int P[8][3] = {
    {0,0,0},{0,0,255},{255,0,0},{255,0,255},
    {0,255,0},{0,255,255},{255,255,0},{255,255,255}
  };
  int bgc[3] = { P[bg][0], P[bg][1], P[bg][2] };
  int fgc[3] = { P[fg][0], P[fg][1], P[fg][2] };
  for (int yy = 0; yy < 16; yy++) {
    uint16_t bits = 0;
    for (int xx = 0; xx < 16; xx++) {
      const uint8_t *p = cellGrid[c][yy][xx];
      int df = (p[0]-fgc[0])*(p[0]-fgc[0]) + (p[1]-fgc[1])*(p[1]-fgc[1]) + (p[2]-fgc[2])*(p[2]-fgc[2]);
      int db = (p[0]-bgc[0])*(p[0]-bgc[0]) + (p[1]-bgc[1])*(p[1]-bgc[1]) + (p[2]-bgc[2])*(p[2]-bgc[2]);
      if (df < db) bits |= (uint16_t)(1u << xx);
    }
    out.rows[yy] = bits;
    if (bits) out.ink = true;
  }
  out.fg = (uint8_t)fg;
  if (!out.ink) out.fg = 0xFF;
}

// ---------------------------------------------------------------------------
// Glyph classifier (exact + shifted matching)
// ---------------------------------------------------------------------------
uint16_t TvTelevideoDecoder::classify(const uint16_t rows[16], int &dist) const {
  int best = 999;
  uint16_t bc = '?';
  for (int i = 0; i < TV_FONT_COUNT; i++) {
    const uint16_t *tr = TV_FONT[i].rows;
    int d = 0;
    for (int y = 0; y < 16; y++) {
      d += popcount16((uint16_t)(rows[y] ^ tr[y]));
      if (d >= best) break;
    }
    if (d < best) {
      best = d; bc = TV_FONT[i].cp;
      if (best == 0) { dist = 0; return bc; }
    }
  }
  if (best > 4) {
    uint16_t sh[16];
    for (int i = 0; i < TV_FONT_COUNT; i++) {
      const uint16_t *tr = TV_FONT[i].rows;
      for (int dy = -1; dy <= 1; dy++) {
        for (int dx = -1; dx <= 1; dx++) {
          if (dx == 0 && dy == 0) continue;
          for (int y = 0; y < 16; y++) {
            int sy = y - dy;
            uint16_t r = (sy >= 0 && sy < 16) ? tr[sy] : 0;
            sh[y] = shiftRow(r, dx);
          }
          int d = 0;
          for (int y = 0; y < 16; y++) {
            d += popcount16((uint16_t)(rows[y] ^ sh[y]));
            if (d >= best) break;
          }
          if (d < best) {
            best = d; bc = TV_FONT[i].cp;
            if (best == 0) { dist = 0; return bc; }
          }
        }
      }
    }
  }
  dist = best;
  return bc;
}

uint16_t TvTelevideoDecoder::blockChar(const uint16_t rows[16]) const {
  int ink = 0, top = 0, bot = 0, left = 0, right = 0;
  for (int y = 0; y < 16; y++) {
    int c = popcount16(rows[y]);
    ink += c;
    if (y < 8) top += c; else bot += c;
    left += popcount16((uint16_t)(rows[y] & 0x00FF));
    right += popcount16((uint16_t)(rows[y] >> 8));
  }
  if (ink == 0) return CP_SPACE;
  float total = ink / 256.0f;
  float ftop = top / 128.0f, fbot = bot / 128.0f;
  float fleft = left / 128.0f, fright = right / 128.0f;
  if (total > 0.62f) return CP_BLOCK_FULL;
  if (ftop > 0.30f && fbot < 0.12f) return CP_BLOCK_TOP;
  if (fbot > 0.30f && ftop < 0.12f) return CP_BLOCK_BOT;
  if (fleft > 0.30f && fright < 0.12f) return CP_BLOCK_LEFT;
  if (fright > 0.30f && fleft < 0.12f) return CP_BLOCK_RIGHT;
  if (total > 0.25f) return CP_SHADE_DARK;
  if (total > 0.10f) return CP_SHADE_MED;
  if (total > 0.03f) return CP_SHADE_LIGHT;
  return CP_SPACE;
}

// ---------------------------------------------------------------------------
// Double-height detection + page decode
// ---------------------------------------------------------------------------
float TvTelevideoDecoder::singleScore(const RawCell row[40], uint8_t *okOut, uint8_t *nOut) {
  int n = 0, ok = 0;
  for (int c = 0; c < COLS; c++) {
    if (!row[c].ink) continue;
    n++;
    int d;
    classify(row[c].rows, d);
    if (d <= 10) ok++;
  }
  if (okOut) *okOut = (uint8_t)ok;
  if (nOut) *nOut = (uint8_t)n;
  return n ? (float)ok / (float)n : 0.0f;
}

TvTelevideoDecoder::PairScore TvTelevideoDecoder::pairScore(const RawCell top[40], const RawCell bot[40]) {
  PairScore ps = { 0.0f, 0, 0 };
  int n = 0, ok = 0;
  for (int c = 0; c < COLS; c++) {
    const RawCell &a = top[c];
    const RawCell &b = bot[c];
    if (!a.ink && !b.ink) continue;
    n++;
    uint16_t comb[32];
    memcpy(comb, a.rows, sizeof(a.rows));
    memcpy(comb + 16, b.rows, sizeof(b.rows));
    int best = 999;
    for (int off = 0; off < 2; off++) {
      uint16_t st[16];
      for (int i = 0; i < 16; i++) st[i] = comb[off + 2 * i];
      int d;
      classify(st, d);
      if (d < best) best = d;
    }
    if (best <= 10) ok++;
  }
  ps.n = (uint8_t)n;
  ps.ok = (uint8_t)ok;
  ps.ratio = n ? (float)ok / (float)n : 0.0f;
  return ps;
}

void TvTelevideoDecoder::decodePair(const RawCell topRow[40], const RawCell botRow[40], TvCell out[40]) {
  for (int c = 0; c < COLS; c++) {
    const RawCell &top = topRow[c];
    const RawCell &bot = botRow[c];
    out[c].glyph = 0;
    out[c].dbl = 1;
    if (!top.ink && !bot.ink) {
      out[c].ch = CP_SPACE; out[c].fg = top.bg; out[c].bg = top.bg;
      continue;
    }
    uint16_t comb[32];
    memcpy(comb, top.rows, sizeof(top.rows));
    memcpy(comb + 16, bot.rows, sizeof(bot.rows));
    int bestD = 999;
    uint16_t bestCp = '?';
    uint16_t bestSt[16];
    memset(bestSt, 0, sizeof(bestSt));
    for (int off = 0; off < 2; off++) {
      uint16_t st[16];
      for (int i = 0; i < 16; i++) st[i] = comb[off + 2 * i];
      int d;
      uint16_t cp = classify(st, d);
      if (d < bestD) {
        bestD = d; bestCp = cp;
        memcpy(bestSt, st, sizeof(bestSt));
      }
    }
    uint8_t bg = top.bg;
    uint8_t fg = (top.fg != 0xFF) ? top.fg : bot.fg;
    if (top.fg == 0xFF && bot.fg != 0xFF) bg = bot.bg;
    if (bestD <= 20 && bestCp != CP_SPACE) {
      out[c].ch = bestCp; out[c].fg = fg == 0xFF ? bg : fg;
      out[c].bg = bg; out[c].glyph = 1;
    } else if (top.ink || bot.ink) {
      uint16_t bc = blockChar(bestSt);
      out[c].ch = bc;
      out[c].fg = fg == 0xFF ? bg : fg;
      out[c].bg = bg; out[c].glyph = 0;
    } else {
      out[c].ch = CP_SPACE; out[c].fg = bg; out[c].bg = bg;
    }
  }
}

// ---------------------------------------------------------------------------
// clean_page + C64 template conversion
// ---------------------------------------------------------------------------
static bool rowIsBlank(const TvCell row[40]) {
  for (int c = 0; c < 40; c++) if (row[c].ch != CP_SPACE && row[c].ch != 0) return false;
  return true;
}
static int rowAlnum(const TvCell row[40]) {
  int n = 0;
  for (int c = 0; c < 40; c++) if (row[c].glyph && isAlnumCp(row[c].ch)) n++;
  return n;
}
static bool rowHasGraphics(const TvCell row[40]) {
  for (int c = 0; c < 40; c++)
    if (!row[c].glyph && row[c].ch != CP_SPACE && row[c].ch != 0) return true;
  return false;
}
static void rowTextASCII(const TvCell row[40], char *out) {
  int p = 0;
  for (int c = 0; c < 40; c++) {
    uint16_t cp = row[c].ch;
    if (cp >= 32 && cp < 127) out[p++] = (char)cp;
    else if (cp >= 0x00C0) out[p++] = '?';
    else if (cp == CP_SPACE) out[p++] = ' ';
    else out[p++] = '?';
  }
  out[p] = 0;
}
static bool containsCI(const char *hay, const char *needle) {
  char h[64], n[32];
  int i = 0;
  for (; hay[i] && i < 63; i++) h[i] = (char)((hay[i] >= 'A' && hay[i] <= 'Z') ? hay[i] + 32 : hay[i]);
  h[i] = 0;
  int j = 0;
  for (; needle[j] && j < 31; j++) n[j] = (char)((needle[j] >= 'A' && needle[j] <= 'Z') ? needle[j] + 32 : needle[j]);
  n[j] = 0;
  return strstr(h, n) != nullptr;
}

static char asciiFromCp(uint16_t cp) {
  if (cp == CP_SPACE) return ' ';
  switch (cp) {
    case 0x00E0: case 0x00E1: case 0x00E2: case 0x00E4: return 'a';
    case 0x00E8: case 0x00E9: case 0x00EA: case 0x00EB: return 'e';
    case 0x00EC: case 0x00ED: case 0x00EE: case 0x00EF: return 'i';
    case 0x00F2: case 0x00F3: case 0x00F4: case 0x00F6: return 'o';
    case 0x00F9: case 0x00FA: case 0x00FB: case 0x00FC: return 'u';
    case 0x00E7: return 'c';
    case 0x00F1: return 'n';
    case 0x00B0: return 'o';
    case 0x2192: return '>';
    case 0x2190: return '<';
    case 0x2191: return '^';
    case 0x2193: return 'v';
    case 0x2500: return '-';
    case 0x2502: return '|';
    case 0x253C: return '+';
    case CP_BLOCK_FULL: case CP_SHADE_DARK: case CP_SHADE_MED: case CP_SHADE_LIGHT: return '#';
    case CP_BLOCK_TOP: case CP_BLOCK_BOT: return '-';
    case CP_BLOCK_LEFT: case CP_BLOCK_RIGHT: return '|';
    default: break;
  }
  if (cp >= 32 && cp < 127) return (char)cp;
  return ' ';
}

static uint8_t c64ScreenCode(char ch) {
  if (ch == ' ') return 32;
  if (ch == '@') return 0;
  if (ch >= 'A' && ch <= 'Z') return (uint8_t)ch;
  if (ch >= 'a' && ch <= 'z') return (uint8_t)(ch - 'a' + 1);
  if (ch == '[') return 27;
  if (ch == 0xA3) return 30; // £ not ASCII here
  if (ch == ']') return 29;
  if (ch >= 32 && ch <= 63) return (uint8_t)ch;
  return 32;
}

int TvTelevideoDecoder::buildPage(uint16_t pageNo, uint8_t *screenOut, uint8_t *colorsOut) {
  // pageGrid e' gia' stata decodificata in streaming durante feedRow()

  // 2) clean_page
  for (int y = 0; y < 25; y++)
    for (int c = 0; c < 40; c++) {
      cleanGrid[y][c].ch = CP_SPACE;
      cleanGrid[y][c].fg = 0;
      cleanGrid[y][c].bg = 0;
      cleanGrid[y][c].glyph = 0;
      cleanGrid[y][c].dbl = 0;
    }
  char hdr[16];
  snprintf(hdr, sizeof(hdr), "PAGINA %03u", (unsigned)pageNo);
  // Riga 0: intestazione a sinistra (a destra il C64 disegna data/ora).
  int start = 1;
  for (int i = 0; hdr[i] && start + i < 40; i++) {
    cleanGrid[0][start + i].ch = (uint16_t)(uint8_t)hdr[i];
    cleanGrid[0][start + i].fg = 6;
    cleanGrid[0][start + i].bg = 0;
    cleanGrid[0][start + i].glyph = 1;
  }
  // Righe 1-2 libere per il titolo grande disegnato dal C64; riga 3 separatore.
  for (int c = 0; c < 40; c++) {
    cleanGrid[3][c].ch = CP_LINE;
    cleanGrid[3][c].fg = 5;
    cleanGrid[3][c].bg = 0;
    cleanGrid[3][c].glyph = 1;
  }

  int keptCount = 0;
  bool footerMode = false;
  for (int sr = 5; sr < 24; sr++) {
    TvCell *row = pageGrid[sr];
    bool blank = rowIsBlank(row);
    int alnum = rowAlnum(row);
    bool hasGfx = rowHasGraphics(row);
    if (blank) {
      if (keptCount < 19) memcpy(kept[keptCount++], row, sizeof(TvCell) * 40);
      continue;
    }
    if (alnum == 0) {
      if (sr >= 5 && sr <= 8 && !footerMode) {
        keptCount = 0;
        continue;
      }
      if (sr >= 19) {
        footerMode = true;
        break;
      }
      continue;
    }
    (void)hasGfx;
    char txt[41];
    rowTextASCII(row, txt);
    if (containsCI(txt, "www.") || containsCI(txt, "servizitelevideo") ||
        containsCI(txt, "http")) {
      continue;
    }
    if (keptCount < 19) {
      TvCell *dst = kept[keptCount];
      for (int c = 0; c < 40; c++) {
        if (row[c].glyph) dst[c] = row[c];
        else if (row[c].ch == CP_SPACE) {
          dst[c].ch = CP_SPACE;
          dst[c].fg = row[c].bg;
          dst[c].bg = row[c].bg;
          dst[c].glyph = 0;
          dst[c].dbl = row[c].dbl;
        } else {
          dst[c].ch = CP_SPACE;
          dst[c].fg = 0;
          dst[c].bg = 0;
          dst[c].glyph = 0;
          dst[c].dbl = row[c].dbl;
        }
      }
      keptCount++;
    }
  }
  for (int i = 0; i < keptCount && 4 + i < 25; i++)
    memcpy(cleanGrid[4 + i], kept[i], sizeof(TvCell) * 40);

  // 3) C64 template conversion (same policy as the PC server/ESP32 gateway)
  int counts[8] = {0,0,0,0,0,0,0,0};
  for (int y = 0; y < 25; y++)
    for (int c = 0; c < 40; c++) {
      int bg = DEC_TO_C64[cleanGrid[y][c].bg & 7];
      counts[bg]++;
    }
  int gbg = 0;
  for (int i = 1; i < 8; i++) if (counts[i] > counts[gbg]) gbg = i;

  for (int i = 0; i < 1000; i++) {
    int y = i / 40, c = i % 40;
    const TvCell &cell = cleanGrid[y][c];
    char ch = asciiFromCp(cell.ch);
    uint8_t fg = (uint8_t)DEC_TO_C64[cell.fg & 7];
    uint8_t bg = (uint8_t)DEC_TO_C64[cell.bg & 7];
    uint8_t code = c64ScreenCode(ch);
    uint8_t sc = code, col = fg;
    if (ch == ' ') {
      if (bg == gbg) { sc = 32; col = 0; }
      else { sc = 160; col = bg; }
    } else if (bg == gbg) {
      sc = code; col = fg;
    } else if (fg == gbg) {
      sc = code + 128; col = bg;
    } else if (bg == 1 || bg == 3 || bg == 5 || bg == 7) {
      sc = code + 128; col = bg;
    } else {
      sc = code; col = fg;
    }
    screenOut[i] = sc;
    colorsOut[i] = col;
  }
  return gbg;
}
