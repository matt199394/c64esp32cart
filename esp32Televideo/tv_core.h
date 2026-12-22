#pragma once
#include <stdint.h>
#include <stddef.h>

// Portable Televideo decoder: image rows -> 40x25 chars/colors C64 template.
struct TvCell {
  uint16_t ch;     // Unicode codepoint (ASCII for normal text)
  uint8_t fg;      // decoder palette index 0..7
  uint8_t bg;      // decoder palette index 0..7
  uint8_t glyph;   // 1 = OCR glyph, 0 = space/block
  uint8_t dbl;     // 1 = double-height line
};

class TvTelevideoDecoder {
 public:
  TvTelevideoDecoder();
  void reset();
  // Feed one RGB scanline (644 pixels * 3 bytes), y = 0..399.
  // prevRgb is the previous unfiltered row (needed only for the last row).
  void feedRow(int y, const uint8_t *rgb, const uint8_t *prevRgb = nullptr);
  // Build cleaned page + C64 screen/color arrays. Returns global bg or -1 on error.
  int buildPage(uint16_t pageNo, uint8_t *screenOut, uint8_t *colorsOut);

 private:
  struct RawCell {
    uint8_t bg, fg;   // fg == 0xFF means no ink
    uint16_t rows[16];
    bool ink;
  };
  struct PairScore {
    float ratio;
    uint8_t ok, n;
  };

  // Solo due righe raw alla volta (streaming): la decisione riga singola /
  // doppia altezza viene presa appena arriva la riga successiva.
  RawCell rawA[40];      // riga in attesa (pendingR)
  RawCell rawNext[40];   // riga appena analizzata
  bool havePending;
  int pendingR;
  uint8_t cellGrid[40][16][16][3];
  int rowY;
  TvCell pageGrid[25][40];
  TvCell cleanGrid[25][40];
  TvCell kept[19][40];

  void processRow(int r, const RawCell cur[40]);
  void flushPending();
  void decodeSingle(const RawCell row[40], TvCell out[40]);
  void analyzeCell(int r, int c, RawCell &out);
  uint16_t classify(const uint16_t rows[16], int &dist) const;
  float singleScore(const RawCell row[40], uint8_t *okOut = nullptr, uint8_t *nOut = nullptr);
  PairScore pairScore(const RawCell top[40], const RawCell bot[40]);
  void decodePair(const RawCell top[40], const RawCell bot[40], TvCell out[40]);
  uint16_t blockChar(const uint16_t rows[16]) const;
};

// Utility per il test/host: converte una pagina decodificata in C64 template.
// (usata internamente da buildPage)
