# Televideo RAI via ESP32 + gateway sul PC

Il C64 non scarica direttamente da RAI: l'ESP32 riceve la richiesta dal C64 e
scarica la pagina già decodificata dal gateway HTTP sul PC
(`tools/televideo_server.py` in questo repository).

## 1. Server sul PC

Sulla stessa rete Wi-Fi/LAN dell'ESP32:

```bash
pip install -r tools/requirements-televideo.txt
tools/televideo_server.sh          # oppure: python3 tools/televideo_server.py --port 8080
```

Il server stampa il proprio IP (es. `192.168.1.163`). Se l'IP del PC cambia,
aggiornare in `c64esp32Cart/secrets.h`:

```c
const char *televideoHost = "192.168.1.163";
const unsigned int televideoPort = 8080;
```

Aprire la porta 8080 nel firewall del PC se necessario.

Il gateway PC e' allineato a `esp32Televideo`:
- usa lo stesso OCR/`clean_page` (intestazione `PAGINA nnn`, righe 1-2 libere
  per il titolo grande, separatore riga 3, testo da riga 4);
- `/televideo/nazionale/<pagina>/idx/<indice>` mappa l'indice 0-based delle
  sottopagine (anche con buchi nei valori API) e restituisce `subIdx/subCount`;
- il binario `TTX1` include in coda 4 byte TOD CIA2 + 9 byte data
  (`"Lu 22 dic"`) + `subIdx`, `subCount`, `clockFlags`: l'ora e la data
  vengono prese dall'orologio del PC.

## 2. Firmware ESP32

```bash
cd /home/matteo/lavoro/c64esp32cart
arduino-cli compile --fqbn esp32:esp32:mhetesp32minikit c64esp32Cart
arduino-cli upload  -p /dev/ttyACM0 --fqbn esp32:esp32:mhetesp32minikit c64esp32Cart
```

Comando C64→ESP32 **120**:

- C64 invia `120`, poi `page_lo`, `page_hi`, `subIdx` (indice 0-based, con flow
  control D7 su `$DF00`);
- l'ESP32 fa
  `GET http://<PC>:8080/televideo/nazionale/<pagina>/idx/<subIdx>?format=ttx1`;
- l'ESP32 converte la pagina in screen codes + color RAM e la invia al C64
  come blocco di **2020 byte** a `$A000`:
  - 1000 byte screen codes (`$A000`)
  - 1000 byte color RAM (`$A3E8`)
  - 1 byte colore di sfondo globale (`$A7D0` → `$D021`)
  - 4 byte TOD CIA2 (`$A7D1-$A7D4`: 12h BCD+PM, min, sec, 0)
  - 9 byte data ASCII (`$A7D5-$A7DD`, es. `Lu 22 dic`)
  - 1 byte `subIdx` + 1 byte `subCount` + 1 byte `clockFlags` (`$A7DE-$A7E0`)
  - 3 byte di riempimento
- il C64 mostra `PAGINA nnn` e `n/m` (sottopagine) in riga 0, data e ora
  (aggiornata ogni secondo dal TOD CIA2, `:` lampeggianti), titolo grande
  nelle righe 1-2 e testo da riga 4;
- in caso di errore rete/server l'ESP32 invia comunque una schermata di errore
  (blocco 2020 con metadati vuoti).

## 3. PRG C64

Build reale (per l'ESP32):

```bash
cd /home/matteo/lavoro/c64esp32cart
acme televideo.asm            # -> televideo.prg
```

Build mock per VICE (pagine incorporate, senza ESP32):

```bash
acme -DMOCK=1 televideo.asm   # -> televideo_mock.prg
x64sc -autostartprgmode 1 -autostart televideo_mock.prg
```

Per l'uso reale, copiare `televideo.prg` sulla SD dell'ESP32 e avviarlo dalla
voce `SD CARD` del menu della cartuccia (oppure sostituirlo a
`espnewsauto.prg` se si vuole l'avvio diretto).

## Tasti

Menu:

- Su/Giù: selezione pagina
- Invio: apri la pagina selezionata
- Q: esci/reset

Pagina:

- Su/Giù: pagina precedente/successiva nell'elenco
- Sx/Dx, F3/F5 oppure `.`/`, `: sottopagina successiva/precedente (ciclica)
- cifre `0`..`9` + Invio: vai a una pagina numerica (es. `120`, `200`, `401`)
- Delete: cancella una cifra digitata
- F1: torna al menu
- R: ricarica la pagina corrente
- Q: esci/reset
