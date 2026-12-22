# esp32Televideo — firmware dedicato Televideo RAI

Sketch Arduino separato per una ESP32 dedicata solo al Televideo, senza SD e
senza PC.

## Cosa fa

1. All'avvio tiene la EPROM 8K mappata a `$8000` (bootstrap `c64esp32cart`) e
   resetta la C64.
2. Risponde ai comandi del bootstrap:
   - `112` → alza EXROM (la EPROM sparisce, `$8000-$9FFF` torna RAM)
   - `51` → riceve il nome file (ignorato)
   - `53` → invia il PRG incorporato `televideo.prg` a `$0801`
   - `60` → invia l'entry point `$080D` (SYS 2061)
3. Al comando `120` (dal PRG C64):
   - scarica direttamente da RAI:
     `https://www.rainews.it/tlvd/images/nazionale/16_9_page-<pagina>.png`
   - decodifica il PNG in streaming (ROM `tinfl` + unfilter a bande, senza
     tenere in RAM l'immagine intera);
   - esegue l'OCR 40x25 (82 template in `televideo_font.h`);
   - pulisce la pagina (numero pagina + testo interpretabile);
   - invia al C64 il blocco di 2001 byte a `$A000`: 1000 screen codes +
     1000 color RAM + 1 byte sfondo globale.

Nessun PC, nessuna SD: il PRG C64 è incorporato in `tv_prg.h`.

## Configurazione

Creare `secrets.h` da `secrets.example.h` con SSID e password WiFi:

```cpp
const char *ssid = "...";
const char *password = "...";
```

## Build e upload

```bash
cd /home/matteo/lavoro/c64esp32cart
arduino-cli compile --fqbn esp32:esp32:mhetesp32minikit esp32Televideo
arduino-cli upload  -p /dev/ttyACM0 --fqbn esp32:esp32:mhetesp32minikit esp32Televideo
```

All'avvio della C64 comparirà il menu del bootstrap (`1` o `2`): in entrambi i
casi viene caricato il PRG Televideo.

## Rigenerare gli asset

Se si modifica `../televideo.asm` o `../../esp32televideo/teletext_font.py`:

```bash
cd /home/matteo/lavoro/c64esp32cart/esp32Televideo
python3 make_assets.py
```

Genera:

- `televideo_font.h` — template OCR (82 varianti)
- `tv_prg.h` — PRG C64 incorporato

## Note memoria

- Flash: ~79% dell'app partition di default (1.31 MB).
- RAM statica: ~57 KB (l'OCR, il dizionario tinfl da 32 KB e i buffer PNG
  vengono allocati su heap solo durante la richiesta e liberati subito dopo).
- `miniz.h` è la copia dell'header ROM di Espressif (Apache-2.0) usato per le
  funzioni `tinfl_decompress*` già presenti nella ROM dell'ESP32.
