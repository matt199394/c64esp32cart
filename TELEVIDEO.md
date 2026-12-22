# Televideo RAI via ESP32 + gateway sul PC

Il C64 non scarica direttamente da RAI: l'ESP32 riceve la richiesta dal C64 e
scarica la pagina già decodificata dal gateway HTTP sul PC
(`/home/matteo/lavoro/esp32televideo/televideo_server.py`).

## 1. Server sul PC

Sulla stessa rete Wi-Fi/LAN dell'ESP32:

```bash
cd /home/matteo/lavoro/esp32televideo
python3 televideo_server.py --port 8080
```

Il server stampa il proprio IP (es. `192.168.1.163`). Se l'IP del PC cambia,
aggiornare in `c64esp32Cart/secrets.h`:

```c
const char *televideoHost = "192.168.1.163";
const unsigned int televideoPort = 8080;
```

Aprire la porta 8080 nel firewall del PC se necessario.

## 2. Firmware ESP32

```bash
cd /home/matteo/lavoro/c64esp32cart
arduino-cli compile --fqbn esp32:esp32:mhetesp32minikit c64esp32Cart
arduino-cli upload  -p /dev/ttyACM0 --fqbn esp32:esp32:mhetesp32minikit c64esp32Cart
```

Nuovo comando C64→ESP32 **120**:

- C64 invia `120`, poi `page_lo`, `page_hi` (con flow control D7 su `$DF00`);
- l'ESP32 fa `GET http://<PC>:8080/televideo/nazionale/<pagina>/0?format=ttx1`;
- l'ESP32 converte la pagina in screen codes + color RAM e la invia al C64
  come blocco di **2001 byte** a `$A000`:
  - 1000 byte screen codes
  - 1000 byte color RAM
  - 1 byte colore di sfondo globale (`$A7D0` → `$D021`)
- in caso di errore rete/server l'ESP32 invia comunque una schermata di errore.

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

- Su/Giù o Sx/Dx: pagina precedente/successiva nell'elenco
- cifre `0`..`9` + Invio: vai a una pagina numerica (es. `120`, `200`, `401`)
- Delete: cancella una cifra digitata
- F1: torna al menu
- R: ricarica la pagina corrente
- Q: esci/reset
