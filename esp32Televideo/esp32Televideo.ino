/*
 * esp32Televideo - firmware dedicato solo al Televideo RAI
 * ---------------------------------------------------------------------------
 * Scheda: MH ET LIVE ESP32MiniKit / ESP32-WROOM-32 (4 MB flash, 520 KB RAM)
 * FQBN:   esp32:esp32:mhetesp32minikit
 *
 * L'ESP32:
 *  - parte con la EPROM 8K mappata a $8000 (bootstrap c64esp32cart);
 *  - risponde ai comandi bootstrap 112, 51, 53, 60 servendo il PRG
 *    televideo.prg incorporato nel firmware (nessuna SD, nessun PC);
 *  - al comando 120 scarica direttamente da RAI il PNG 644x400,
 *    lo decodifica (PNG streaming + OCR 40x25) e invia al C64 il
 *    solito blocco di 2001 byte a $A000 (1000 screen + 1000 colori + bg).
 *
 * Credenziali WiFi in secrets.h (vedi secrets.example.h).
 *
 * Build:
 *   arduino-cli compile --fqbn esp32:esp32:mhetesp32minikit esp32Televideo
 *   arduino-cli upload  -p /dev/ttyACM0 --fqbn esp32:esp32:mhetesp32minikit esp32Televideo
 *
 * Per rigenerare gli asset (font OCR e PRG incorporato):
 *   python3 make_assets.py
 */

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Arduino.h>
#include <string.h>
#include <new>
#include <stdlib.h>
#include <time.h>

#include "miniz.h"

#include "secrets.h"
#include "rai_ca.h"
#include "televideo_font.h"
#include "tv_prg.h"
#include "tv_core.h"

// ---------------------------------------------------------------------------
// Pin hardware cartuccia c64esp32cart
// ---------------------------------------------------------------------------
#define oC64D0 GPIO_NUM_4
#define oC64D1 GPIO_NUM_33
#define oC64D2 GPIO_NUM_14
#define oC64D3 GPIO_NUM_27
#define oC64D4 GPIO_NUM_13
#define oC64D5 GPIO_NUM_22
#define oC64D6 GPIO_NUM_17
#define oC64D7 GPIO_NUM_26

#define oC64RST GPIO_NUM_21
#define oC64NMI GPIO_NUM_32
#define CLED    GPIO_NUM_2
#define sclk    GPIO_NUM_25
#define pload   GPIO_NUM_16

#define resetSwitch GPIO_NUM_15
#define C64IO1      GPIO_NUM_35
#define sdata       GPIO_NUM_34
#define C64IO2      GPIO_NUM_36

static bool invert_Reset = true;
static bool exromMapped = true;
static bool sendFailed = false;
volatile byte ch = 0;
volatile bool dataFromC64 = false;
volatile bool io2 = false;
volatile uint32_t io2cnt = 0;
uint16_t prgEntry = TV_PRG_ENTRY;

static uint8_t tvScreen[1000];
static uint8_t tvColors[1000];

// ---------------------------------------------------------------------------
// Bus C64
// ---------------------------------------------------------------------------
void IRAM_ATTR isr_io1() {
  digitalWrite(oC64D7, LOW);
  ch = 0;
  digitalWrite(pload, HIGH);
  ch = shiftIn(sdata, sclk, MSBFIRST);
  dataFromC64 = true;
  digitalWrite(pload, LOW);
}

void IRAM_ATTR isr_io2() {
  io2cnt++;
  io2 = true;
}

void outByte(byte c) {
  gpio_set_level(oC64D0, bool(c & B00000001));
  gpio_set_level(oC64D1, bool(c & B00000010));
  gpio_set_level(oC64D2, bool(c & B00000100));
  gpio_set_level(oC64D3, bool(c & B00001000));
  gpio_set_level(oC64D4, bool(c & B00010000));
  gpio_set_level(oC64D5, bool(c & B00100000));
  gpio_set_level(oC64D6, bool(c & B01000000));
  gpio_set_level(oC64D7, bool(c & B10000000));
}

void triggerNMI() {
  digitalWrite(oC64NMI, HIGH);
  delayMicroseconds(150);
  digitalWrite(oC64NMI, LOW);
}

void sendByte(byte b) {
  if (sendFailed) return;
  outByte(b);
  io2 = false;
  triggerNMI();
  uint32_t t0 = micros();
  while (io2 == false) {
    if ((micros() - t0) > 50000) {
      sendFailed = true;
      Serial.println("tx: timeout dal C64");
      return;
    }
    delayMicroseconds(10);
  }
  io2 = false;
}

void sendZeroBlock() {
  sendByte(0); sendByte(0); sendByte(0); sendByte(0);
}

static void pollResetButton() {
  static bool holdSeen = false;
  static uint32_t holdAt = 0;
  bool low = (digitalRead(resetSwitch) == LOW);
  if (!low) { holdSeen = false; return; }
  if (!holdSeen) { holdSeen = true; holdAt = millis(); return; }
  if (millis() - holdAt < 40) return;
  Serial.println("RESET: pulsante cartuccia");
  Serial.flush();
  digitalWrite(oC64RST, !invert_Reset);
  delay(50);
  ESP.restart();
}

// ---------------------------------------------------------------------------
// WiFi + NTP
// ---------------------------------------------------------------------------
static bool ntpConfigured = false;

static bool timeIsValid() {
  return time(nullptr) > 1700000000;  // > nov 2023
}

static void ensureTime() {
  if (timeIsValid()) return;
  if (!ntpConfigured) {
    // Ora locale italiana con DST (CET/CEST) via SNTP.
    configTzTime("CET-1CEST,M3.5.0,M10.5.0/3",
                 "pool.ntp.org", "time.google.com");
    ntpConfigured = true;
  }
  Serial.print("NTP: ");
  uint32_t t0 = millis();
  while (!timeIsValid() && millis() - t0 < 10000) {
    delay(200);
    Serial.print(".");
  }
  Serial.println();
  if (timeIsValid()) {
    time_t now = time(nullptr);
    struct tm t;
    localtime_r(&now, &t);
    Serial.printf("NTP OK: %02d:%02d:%02d\n", t.tm_hour, t.tm_min, t.tm_sec);
  } else {
    Serial.println("NTP: nessuna sincronizzazione");
  }
}

// Converte l'ora locale in 4 byte BCD per il TOD CIA2 del C64:
// hour (formato 12h + bit7 PM), min, sec, decimi (0).
// Se dateOut != nullptr scrive anche la data "Ve 18 dic" (9 char ASCII).
static bool buildTod(uint8_t out[4], char *dateOut = nullptr) {
  time_t now = time(nullptr);
  if (now < 1700000000) return false;
  struct tm t;
  localtime_r(&now, &t);
  int h = t.tm_hour;
  int h12;
  bool pm;
  if (h == 0) { h12 = 12; pm = false; }
  else if (h < 12) { h12 = h; pm = false; }
  else if (h == 12) { h12 = 12; pm = true; }
  else { h12 = h - 12; pm = true; }
  auto bcd = [](int v) -> uint8_t {
    return (uint8_t)(((v / 10) << 4) | (v % 10));
  };
  out[0] = (uint8_t)(bcd(h12) | (pm ? 0x80 : 0x00));
  out[1] = bcd(t.tm_min);
  out[2] = bcd(t.tm_sec);
  out[3] = 0;
  if (dateOut) {
    static const char *wd[7] = { "Do", "Lu", "Ma", "Me", "Gi", "Ve", "Sa" };
    static const char *mo[12] = { "gen", "feb", "mar", "apr", "mag", "giu",
                                  "lug", "ago", "set", "ott", "nov", "dic" };
    snprintf(dateOut, 10, "%s %02d %s", wd[t.tm_wday], t.tm_mday,
             mo[t.tm_mon]);
  }
  return true;
}

static bool wifiConnect(uint32_t timeoutMs) {
  if (strlen(ssid) == 0 || strcmp(ssid, "YOUR_WIFI_SSID") == 0) return false;
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.mode(WIFI_STA);
  WiFi.begin(ssid, password);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < timeoutMs) {
    delay(250);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("WiFi OK, IP ");
    Serial.println(WiFi.localIP());
    return true;
  }
  Serial.println("WiFi non connesso");
  return false;
}

// ---------------------------------------------------------------------------
// PNG streaming: ROM tinfl + unfilter + RGB rows -> TvTelevideoDecoder
// ---------------------------------------------------------------------------
static uint8_t *pngDict = nullptr;
static tinfl_decompressor *pngDecomp = nullptr;
static uint8_t pngRowBuf[1 + 644 * 3];
static uint8_t pngCurRow[644 * 3];
static uint8_t pngPrevRow[644 * 3];
static int pngRowFill = 0;
static int pngImgRow = 0;
static bool pngRowError = false;
// Istanza statica: ~89 KB che altrimenti non trovano un blocco contiguo
// nell'heap dopo la sessione TLS (vedi 'memoria insufficiente per OCR').
static TvTelevideoDecoder tvDecoderInstance;
static TvTelevideoDecoder *tvDecoder = &tvDecoderInstance;

static inline uint32_t readBE32(const uint8_t *p) {
  return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
         ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static inline uint8_t paeth(int a, int b, int c) {
  int p = a + b - c;
  int pa = abs(p - a), pb = abs(p - b), pc = abs(p - c);
  if (pa <= pb && pa <= pc) return (uint8_t)a;
  if (pb <= pc) return (uint8_t)b;
  return (uint8_t)c;
}

static void processPngRow() {
  if (pngImgRow >= 400) { pngRowError = true; return; }
  int filter = pngRowBuf[0];
  const uint8_t *src = pngRowBuf + 1;
  int bpp = 3;
  int rowBytes = 644 * 3;
  for (int i = 0; i < rowBytes; i++) {
    int a = (i >= bpp) ? pngCurRow[i - bpp] : 0;
    int b = pngPrevRow[i];
    int c = (i >= bpp) ? pngPrevRow[i - bpp] : 0;
    int x = src[i];
    switch (filter) {
      case 0: break;
      case 1: x += a; break;
      case 2: x += b; break;
      case 3: x += ((a + b) >> 1); break;
      case 4: x += paeth(a, b, c); break;
      default: pngRowError = true; return;
    }
    pngCurRow[i] = (uint8_t)x;
  }
  if (tvDecoder) tvDecoder->feedRow(pngImgRow, pngCurRow, pngImgRow > 0 ? pngPrevRow : nullptr);
  memcpy(pngPrevRow, pngCurRow, rowBytes);
  pngImgRow++;
}

static bool feedInflated(const uint8_t *buf, size_t len) {
  const size_t rowSize = sizeof(pngRowBuf);
  size_t i = 0;
  while (i < len) {
    size_t take = rowSize - pngRowFill;
    if (take > len - i) take = len - i;
    memcpy(pngRowBuf + pngRowFill, buf + i, take);
    pngRowFill += (int)take;
    i += take;
    if (pngRowFill == (int)rowSize) {
      processPngRow();
      if (pngRowError) return false;
      pngRowFill = 0;
    }
  }
  return true;
}

static bool inflatePngToRows(const uint8_t *z, size_t zlen) {
  if (!pngDecomp || !pngDict) return false;
  tinfl_init(pngDecomp);
  size_t inPos = 0;
  size_t outPos = 0;
  pngRowFill = 0;
  pngImgRow = 0;
  pngRowError = false;
  memset(pngPrevRow, 0, sizeof(pngPrevRow));
  while (true) {
    size_t inAvail = zlen - inPos;
    size_t outAvail = TINFL_LZ_DICT_SIZE - outPos;
    uint32_t flags = TINFL_FLAG_PARSE_ZLIB_HEADER;
    tinfl_status st = tinfl_decompress(pngDecomp, z + inPos, &inAvail,
                                       pngDict, pngDict + outPos, &outAvail, flags);
    inPos += inAvail;
    if (outAvail > 0) {
      if (!feedInflated(pngDict + outPos, outAvail)) return false;
    }
    outPos += outAvail;
    if (outPos == TINFL_LZ_DICT_SIZE) outPos = 0;
    if (st == TINFL_STATUS_DONE) break;
    if (st < 0) {
      Serial.printf("PNG inflate errore %d\n", (int)st);
      return false;
    }
    if (st == TINFL_STATUS_NEEDS_MORE_INPUT && inPos >= zlen) return false;
    if (outAvail == 0 && inAvail == 0) return false;
  }
  return pngImgRow == 400 && pngRowFill == 0 && !pngRowError;
}

static bool pngExtractZlib(const uint8_t *png, size_t len,
                           uint8_t **zOut, size_t *zLenOut) {
  static const uint8_t sig[8] = { 0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a };
  if (len < 8 || memcmp(png, sig, 8) != 0) return false;
  size_t pos = 8;
  bool haveIHDR = false;
  size_t idatTotal = 0;
  while (pos + 8 <= len) {
    uint32_t clen = readBE32(png + pos);
    const uint8_t *type = png + pos + 4;
    pos += 8;
    if (pos + clen + 4 > len) return false;
    if (memcmp(type, "IHDR", 4) == 0) {
      if (clen < 13) return false;
      uint32_t w = readBE32(png + pos);
      uint32_t h = readBE32(png + pos + 4);
      uint8_t depth = png[pos + 8];
      uint8_t ctype = png[pos + 9];
      uint8_t inter = png[pos + 12];
      if (w != 644 || h != 400 || depth != 8 || ctype != 2 || inter != 0) {
        Serial.printf("PNG non supportato: %ux%u d%u c%u i%u\n", w, h, depth, ctype, inter);
        return false;
      }
      haveIHDR = true;
    } else if (memcmp(type, "IDAT", 4) == 0) {
      idatTotal += clen;
    } else if (memcmp(type, "IEND", 4) == 0) {
      break;
    }
    pos += clen + 4;
  }
  if (!haveIHDR || idatTotal == 0) return false;
  uint8_t *z = (uint8_t *)malloc(idatTotal);
  if (!z) return false;
  pos = 8;
  size_t out = 0;
  while (pos + 8 <= len) {
    uint32_t clen = readBE32(png + pos);
    const uint8_t *type = png + pos + 4;
    pos += 8;
    if (pos + clen + 4 > len) break;
    if (memcmp(type, "IDAT", 4) == 0) {
      memcpy(z + out, png + pos, clen);
      out += clen;
    }
    if (memcmp(type, "IEND", 4) == 0) break;
    pos += clen + 4;
  }
  if (out != idatTotal) { free(z); return false; }
  *zOut = z;
  *zLenOut = out;
  return true;
}

static bool downloadPng(uint16_t pageNo, uint8_t **outBuf, size_t *outLen) {
  if (!wifiConnect(8000)) return false;
  ensureTime();
  String url = String("https://www.rainews.it/tlvd/images/nazionale/16_9_page-") +
               String(pageNo) + ".png";
  Serial.printf("TV: GET %s\n", url.c_str());
  WiFiClientSecure client;
  client.setCACert(RAI_ROOT_CA);
  client.setTimeout(10000);
  HTTPClient http;
  http.setTimeout(15000);
  if (!http.begin(client, url)) {
    Serial.println("TV: begin() fallito");
    return false;
  }
  int code = http.GET();
  if (code != HTTP_CODE_OK) {
    char err[128] = "";
    int e = client.lastError(err, sizeof(err));
    Serial.printf("TV: HTTP/TLS errore %d (%s) tls=%d %s\n",
                  code, http.errorToString(code).c_str(), e, err);
    http.end();
    client.stop();
    return false;
  }
  int size = http.getSize();
  if (size <= 1000 || size > 200000) {
    Serial.printf("TV: dimensione PNG inattesa %d\n", size);
    http.end();
    client.stop();
    return false;
  }
  uint8_t *buf = (uint8_t *)malloc((size_t)size);
  if (!buf) {
    Serial.println("TV: malloc PNG fallito");
    http.end();
    client.stop();
    return false;
  }
  WiFiClient *stream = http.getStreamPtr();
  int got = 0;
  uint32_t t0 = millis();
  while (got < size) {
    int avail = stream->available();
    if (avail > 0) {
      int want = size - got;
      if (avail < want) want = avail;
      int n = stream->read(buf + got, want);
      if (n > 0) { got += n; t0 = millis(); }
    } else if (!stream->connected() && stream->available() == 0) {
      break;
    }
    if (millis() - t0 > 12000) break;
    delay(1);
  }
  http.end();
  client.stop();
  if (got != size) {
    Serial.printf("TV: PNG troncato %d/%d\n", got, size);
    free(buf);
    return false;
  }
  *outBuf = buf;
  *outLen = (size_t)size;
  return true;
}

static bool fetchAndBuildPage(uint16_t pageNo, uint8_t *bgOut) {
  uint8_t *png = nullptr;
  size_t pngLen = 0;
  if (!downloadPng(pageNo, &png, &pngLen)) return false;
  uint8_t *z = nullptr;
  size_t zlen = 0;
  bool ok = pngExtractZlib(png, pngLen, &z, &zlen);
  free(png);
  if (!ok) {
    Serial.println("TV: chunk PNG non validi");
    return false;
  }
  pngDict = (uint8_t *)malloc(TINFL_LZ_DICT_SIZE);
  pngDecomp = (tinfl_decompressor *)malloc(sizeof(tinfl_decompressor));
  if (!pngDict || !pngDecomp) {
    Serial.printf("TV: memoria insufficiente per OCR (free=%u max=%u)\n",
                  (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());
    free(z);
    if (pngDict) { free(pngDict); pngDict = nullptr; }
    if (pngDecomp) { free(pngDecomp); pngDecomp = nullptr; }
    return false;
  }
  tvDecoder->reset();
  ok = inflatePngToRows(z, zlen);
  free(z);
  int bg = -1;
  if (ok) bg = tvDecoder->buildPage(pageNo, tvScreen, tvColors);
  free(pngDict); pngDict = nullptr;
  free(pngDecomp); pngDecomp = nullptr;
  if (!ok || bg < 0) {
    Serial.println("TV: decodifica PNG/OCR fallita");
    return false;
  }
  *bgOut = (uint8_t)bg;
  Serial.printf("TV: pagina %u pronta (bg %d)\n", pageNo, bg);
  return true;
}

// ---------------------------------------------------------------------------
// Template error screen + invio al C64
// ---------------------------------------------------------------------------
static uint8_t asciiScreen(char c) {
  if (c >= 'a' && c <= 'z') return (uint8_t)(c - 'a' + 1);
  if (c >= 'A' && c <= 'Z') return (uint8_t)c;
  if (c >= 32 && c <= 63) return (uint8_t)c;
  return 32;
}

static void tvPut(int x, int y, uint8_t code, uint8_t color) {
  if (x < 0 || x >= 40 || y < 0 || y >= 25) return;
  int i = y * 40 + x;
  tvScreen[i] = code;
  tvColors[i] = color;
}

static void tvText(int x, int y, const char *s, uint8_t color) {
  for (int i = 0; s[i] && x + i < 40; i++) tvPut(x + i, y, asciiScreen(s[i]), color);
}

static void tvCenter(int y, const char *s, uint8_t color) {
  int n = strlen(s);
  int x = (40 - n) / 2;
  if (x < 0) x = 0;
  tvText(x, y, s, color);
}

static void buildErrorTemplate(const char *l1, const char *l2) {
  for (int i = 0; i < 1000; i++) { tvScreen[i] = 32; tvColors[i] = 1; }
  for (int x = 1; x < 39; x++) { tvPut(x, 0, 64, 14); tvPut(x, 24, 64, 14); }
  for (int y = 1; y < 24; y++) { tvPut(0, y, 93, 14); tvPut(39, y, 93, 14); }
  tvPut(0, 0, 43, 14); tvPut(39, 0, 43, 14);
  tvPut(0, 24, 43, 14); tvPut(39, 24, 43, 14);
  tvCenter(2, "RAI TELEVIDEO", 7);
  if (l1) tvCenter(6, l1, 1);
  if (l2) tvCenter(7, l2, 3);
  tvCenter(10, "CHECK WIFI / RAI", 3);
  tvCenter(20, "PREMI R PER RIPROVARE", 15);
}

static void sendTvTemplate(uint8_t bgColor, const uint8_t *tod,
                           const char *date) {
  const unsigned int len = tod ? (date ? 2014 : 2005) : 2001;
  sendByte((byte)len);
  sendByte((byte)(len >> 8));
  sendByte(0x00);
  sendByte(0xA0);
  for (unsigned int i = 0; i < 1000; i++) sendByte(tvScreen[i]);
  for (unsigned int i = 0; i < 1000; i++) sendByte(tvColors[i]);
  sendByte(bgColor);
  if (tod) {
    for (int i = 0; i < 4; i++) sendByte(tod[i]);
    if (date) {
      for (int i = 0; i < 9; i++) sendByte((uint8_t)date[i]);
    }
  }
}

// ---------------------------------------------------------------------------
// Comandi bootstrap / C64
// ---------------------------------------------------------------------------
static int readByteC64(uint32_t timeoutMs = 2500) {
  gpio_set_level(oC64D7, HIGH);
  uint32_t t0 = millis();
  while (!dataFromC64) {
    if (millis() - t0 > timeoutMs) {
      gpio_set_level(oC64D7, LOW);
      return -1;
    }
    delayMicroseconds(2);
  }
  gpio_set_level(oC64D7, LOW);
  dataFromC64 = false;
  return (byte)ch;
}

static void cmdReceiveFilename() {
  char name[200];
  int i = 0;
  while (i < 199) {
    int b = readByteC64(1500);
    if (b < 0 || b == 128) break;
    name[i++] = (char)b;
  }
  name[i] = 0;
  Serial.printf("BOOT: filename '%s'\n", name);
}

static void cmdSendPrg() {
  if (TV_PRG_SIZE < 3) { sendZeroBlock(); return; }
  uint16_t loadAddr = (uint16_t)TV_PRG[0] | ((uint16_t)TV_PRG[1] << 8);
  uint32_t dataLen = TV_PRG_SIZE - 2;
  prgEntry = TV_PRG_ENTRY;
  sendByte((byte)dataLen);
  sendByte((byte)(dataLen >> 8));
  sendByte((byte)loadAddr);
  sendByte((byte)(loadAddr >> 8));
  for (uint32_t i = 2; i < TV_PRG_SIZE; i++) sendByte(TV_PRG[i]);
  Serial.printf("BOOT: PRG %lu byte, load $%04X, entry $%04X\n",
                (unsigned long)dataLen, loadAddr, prgEntry);
}

static void cmdSendEntry() {
  sendByte(2);
  sendByte(0);
  sendByte(0x39);
  sendByte(0x03);
  sendByte((byte)prgEntry);
  sendByte((byte)(prgEntry >> 8));
}

static void handleTvPage() {
  int lo = readByteC64(2500);
  int hi = (lo < 0) ? -1 : readByteC64(2500);
  uint16_t pageNo = 0;
  uint8_t bg = 0;
  bool ok = false;
  if (lo >= 0 && hi >= 0) {
    pageNo = (uint16_t)lo | ((uint16_t)hi << 8);
    Serial.printf("TV: richiesta pagina %u\n", pageNo);
    ok = fetchAndBuildPage(pageNo, &bg);
  }
  if (!ok) {
    if (pageNo) buildErrorTemplate("PAGINA NON DISPONIBILE", "CONTROLLA WIFI / RAI");
    else buildErrorTemplate("ERRORE COMANDO", "PARAMETRI MANCANTI");
    bg = 0;
  }
  uint8_t tod[4];
  char date[10] = "";
  bool hasTod = buildTod(tod, date);
  sendTvTemplate(bg, hasTod ? tod : nullptr, hasTod ? date : nullptr);
}

// ---------------------------------------------------------------------------
// Setup / loop
// ---------------------------------------------------------------------------
void setup() {
  pinMode(sdata, INPUT);
  pinMode(C64IO1, INPUT);
  pinMode(C64IO2, INPUT);
  pinMode(resetSwitch, INPUT_PULLUP);
  attachInterrupt(C64IO1, isr_io1, RISING);
  attachInterrupt(C64IO2, isr_io2, FALLING);

  pinMode(CLED, OUTPUT);
  digitalWrite(CLED, HIGH);       // EXROM basso: EPROM bootstrap mappata
  exromMapped = true;
  pinMode(oC64D0, OUTPUT);
  pinMode(oC64D1, OUTPUT);
  pinMode(oC64D2, OUTPUT);
  pinMode(oC64D3, OUTPUT);
  pinMode(oC64D4, OUTPUT);
  pinMode(oC64D5, OUTPUT);
  pinMode(oC64D6, OUTPUT);
  pinMode(oC64D7, OUTPUT);
  digitalWrite(oC64D7, LOW);
  pinMode(oC64RST, OUTPUT);
  digitalWrite(oC64RST, invert_Reset);
  pinMode(oC64NMI, OUTPUT);
  digitalWrite(oC64NMI, LOW);
  pinMode(pload, OUTPUT);
  digitalWrite(pload, LOW);
  pinMode(sclk, OUTPUT);
  digitalWrite(sclk, LOW);

  // Reset C64: fa partire il bootstrap dalla EPROM
  digitalWrite(oC64RST, !invert_Reset);
  delay(250);
  digitalWrite(oC64RST, invert_Reset);

  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println("=== esp32Televideo (RAI Televideo diretto) ===");
  Serial.printf("PRG incorporato: %u byte, entry $%04X\n",
                TV_PRG_SIZE, TV_PRG_ENTRY);

  Serial.print("WiFi: ");
  if (wifiConnect(15000)) ensureTime();
  Serial.println("EXROM basso: attendo il bootstrap (comando 112)");
}

void loop() {
  pollResetButton();

  if (dataFromC64) {
    byte cmd = ch;
    dataFromC64 = false;
    sendFailed = false;
    gpio_set_level(oC64D7, LOW);
    Serial.printf("CMD %d\n", (int)cmd);

    switch (cmd) {
      case 112: { // bootstrap: EXROM alto, EPROM via
        digitalWrite(CLED, LOW);
        exromMapped = false;
        sendZeroBlock();
        break;
      }
      case 113: // variante SAM richiesta dal bootstrap: ignorata
        break;
      case 51:
        cmdReceiveFilename();
        break;
      case 53:
        cmdSendPrg();
        break;
      case 60:
        cmdSendEntry();
        break;
      case 120:
        handleTvPage();
        break;
      default:
        break;
    }
  } else {
    // 0xFF = pronto per un comando
    outByte(0xFF);
  }
}
