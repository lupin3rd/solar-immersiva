# ex540 — dashboard live per multimetro wireless

Legge il multimetro **Extech EX540 / EX542** ("Wireless TRMS Multimeter/Datalogger",
rimarchiato anche OMEGA HHM-EX540 e Digitech QM1575) attraverso la chiavetta
USB in dotazione, mostra la misura in una pagina web raggiungibile da qualunque
dispositivo della rete locale e può inoltrare il valore normalizzato in **OSC**
o **MIDI**.

Sola lettura sul multimetro: nessun log, nessun comando verso lo strumento.

## Requisiti

- Linux con il driver `cp210x` (incluso nel kernel: non serve installare nulla)
- Python 3.10+
- `pyserial`
- `python-rtmidi` — **opzionale**, serve solo per la modalità MIDI
- Il multimetro acceso e messo in modalità trasmissione RF:
  **tenere premuto `BACKLIGHT` per ~2 s** finché non compare l'icona **RF**.
  Il LED sul ricevitore lampeggia quando il collegamento è stabilito.

L'utente deve poter aprire la porta seriale: sui sistemi Debian/Ubuntu basta
appartenere al gruppo `plugdev` (o `dialout`).

## Avvio

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install python-rtmidi    # opzionale, solo per MIDI

.venv/bin/python -m ex540
```

```
  ex540 0.1.0 - dashboard multimetro
  in ascolto su 0.0.0.0:8000

    locale    http://127.0.0.1:8000/
    rete      http://192.168.3.247:8000/

  configurazione  ex540-config.json
  uscita dati     off
```

### Opzioni

| Opzione | Default | Descrizione |
|---|---|---|
| `--host` | `0.0.0.0` | interfaccia di ascolto |
| `--port` | `8000` | porta HTTP |
| `--serial` | autodetect | porta del ricevitore (`/dev/ttyUSB0`, su Windows `COM5`) |
| `--config` | `ex540-config.json` | file di configurazione |
| `--stale-after` | `2.5` | secondi senza frame prima di tornare in "attesa" |
| `--log-level` | `info` | `debug` mostra anche i frame scartati |

La porta viene cercata per VID/PID (`10c4:ea60`) fra tutte le seriali: se il
ricevitore è l'unico CP2102 collegato non serve passare `--serial`.

## Endpoint

| Percorso | Uso |
|---|---|
| `/` | dashboard |
| `/events` | stream SSE: eventi `reading`, `status`, `config`, `output` |
| `/api/state` | istantanea JSON (misura + configurazione + stato uscita) |
| `/api/config` | `GET` legge, `POST` applica la configurazione |
| `/api/midi/ports` | porte MIDI disponibili |
| `/health` | liveness check |

```bash
curl -N http://127.0.0.1:8000/events
# event: reading
# data: {"type":"reading","ts":1796558244.66,"value":15.62,"unit":"V DC", ...}
```

## Pannello potenza normalizzata

Indicatore a mezzo cerchio con lancetta. Il campo di lavoro si imposta con due
campi, **minimo** e **massimo**, e la misura viene rimappata su quell'intervallo:

```
t = (valore - minimo) / (massimo - minimo)      con saturazione a [0.0, 1.0]
```

- `t = 0.0` → lancetta tutta a sinistra; `t = 1.0` → tutta a destra
- valori oltre i limiti saturano e l'arco passa in ambra
- se `massimo <= minimo` l'indicatore va in errore invece di mostrare un valore falso

I limiti stanno **sul server** (`ex540-config.json`), non nel browser: così il
valore mostrato e quello inviato in OSC/MIDI sono per costruzione lo stesso
numero, e l'invio funziona anche con il browser chiuso.

## Invio OSC / MIDI

Il pannello in basso inoltra il valore normalizzato a ogni nuovo campione.
L'invio lo fa il server, perché un browser non può spedire datagrammi UDP né
pilotare porte MIDI locali.

| Modalità | Cosa viene inviato | Configurazione |
|---|---|---|
| **OSC** | un messaggio con un solo argomento `float32` | IP, porta UDP, indirizzo |
| **MIDI** | control change, valore `0..127` | porta, canale (1-16), numero CC |

Formato del messaggio OSC, con indirizzo `/ex540/level` e valore `0.6146`:

```
2f 65 78 35 34 30 2f 6c 65 76 65 6c 00 00 00 00   "/ex540/level" + padding
2c 66 00 00                                       ",f" + padding
3f 1d 70 a4                                       0.6146 come float32 big endian
```

Conversione MIDI: `valore = round(t * 127)`.

L'invio gira in un thread separato con coda a capacità 1 (conta solo l'ultimo
campione): un host OSC irraggiungibile o una porta MIDI lenta non rallentano
mai la lettura della seriale.

## Latenza

Misurata sul dispositivo, non stimata:

| Tratto | Costo misurato |
|---|---|
| Attesa del prossimo campione | 0–1000 ms (il multimetro trasmette a **1.000 Hz**) |
| Trasmissione seriale dei 14 byte | **54.6 ms** (2400 baud) |
| Decodifica + SSE + socket | **0.21 ms** |
| Parse e paint del browser | pochi ms |

Non c'è nessun polling: il ricevitore trasmette da sé e il lettore è bloccato
su `read()`, svegliato dal kernel all'arrivo dei byte. Il ritardo è intrinseco
all'apparecchio, che campiona e trasmette una volta al secondo, più il tempo
fisico di trasmissione a 2400 baud.

## Il protocollo

Il ricevitore è un convertitore USB-seriale **Silicon Labs CP2102**: per il
sistema è una normale porta seriale, quindi non serve né `libusb` né
reverse-engineering del bus USB.

**2400 bps, 8N1**, nessun flow control hardware. Un campione al secondo,
14 byte ciascuno. Il nibble alto di ogni byte contiene il proprio indice + 1,
quindi il flusso è auto-sincronizzante.

```
byte     0    1    2    3    4    5    6    7    8    9   10   11   12   13
nibble  1x   2x   3x   4x   5x   6x   7x   8x   9x   ax   bx   cx   dx   ex
campo    0    0   |------ valore ------|  f    r    m    s    g    0   |-LRC-|
```

| Campo | Contenuto |
|---|---|
| `2..5` | valore come intero 16 bit, **non** BCD |
| `6` | bit0 segno negativo, bit3 misura +DC |
| `7` | bit0-2 range, bit3 valore riletto dalla memoria del datalogger |
| `8` | modo (secondario) |
| `9` | funzione (posizione del selettore rotativo) |
| `10` | bit0 PEAK, bit1 range manuale, bit2 REL, bit3 HOLD |
| `12..13` | LRC: complemento a due, su 8 bit, della somma dei byte 0..11 |

Scala e unità di misura si ricavano dalla tripletta `(funzione, modo, range)`
con una tabella di 58 combinazioni (`ex540/protocol.py`). Il chip di misura è
un CyrusTek ES51966.

Frame reale catturato sul campo (`00363702010090`):

```
LRC  = -(0x00 + 0x36 + 0x37 + 0x02 + 0x01 + 0x00) & 0xFF = 0x90   ✓
raw  = 0x3637 = 13879     funzione 1, modo 0, range 2 → 3 decimali
valore = 13.879 V DC
```

## Struttura

```
ex540/
  protocol.py   tabella impostazioni, LRC, decoder, riassemblatore di frame
  reader.py     porta seriale, thread di lettura, riconnessione, broadcast
  config.py     configurazione validata e persistita su JSON
  output.py     invio OSC (UDP) e MIDI, in un thread dedicato
  server.py     HTTP + SSE + API di configurazione (solo libreria standard)
  __main__.py   CLI
static/
  index.html    dashboard a tre pannelli, nessuna dipendenza, nessun build step
tests/
  test_protocol.py  test_config.py  test_output.py
tools/
  build_windows_portable.py
```

`protocol.py` non tocca l'hardware, `reader.py` non conosce l'HTTP e
`output.py` non conosce la seriale: si possono testare separatamente.

## Test

```bash
python3 -m unittest discover -s tests -v
```

36 test. Quelli sul protocollo usano frame realmente catturati dal ricevitore.
Quelli sull'invio verificano la codifica OSC byte per byte e la consegna reale
di un datagramma su un socket UDP locale.

## Versione portable per Windows

Non serve installare Python né avere permessi di amministratore.

```bash
python3 tools/build_windows_portable.py
```

Produce `dist/ex540-portable-win64.zip` (~11 MB) contenente Python 3.12
embedded, `pyserial`, `python-rtmidi` e il programma:

```
ex540-portable-win64/
  avvia.bat          doppio clic e parte
  LEGGIMI.txt
  ex540/  static/
  libs/              pyserial + python-rtmidi (cp312 win_amd64)
  python/            Python 3.12.10 embedded
```

Lo script scarica gli artefatti ufficiali (python.org e PyPI), li assembla e
**verifica** il risultato: presenza di `python.exe`, del backend MIDI `.pyd`
per cp312/win_amd64, dei moduli della libreria standard che l'applicazione usa
e delle voci corrette nel file `python312._pth`.

La versione di Python è fissata alla 3.12 perché è l'ultima serie per cui
esistono wheel precompilate di `python-rtmidi` per Windows.

## Servizio systemd (opzionale)

```ini
# /etc/systemd/system/ex540.service
[Unit]
Description=Dashboard multimetro EX540
After=network.target

[Service]
User=%i
WorkingDirectory=/opt/ex540
ExecStart=/opt/ex540/.venv/bin/python -m ex540 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
```

## Sicurezza

La dashboard **non ha autenticazione** e ascolta su tutte le interfacce:
chiunque raggiunga la porta vede la misura e può cambiare i limiti e la
destinazione OSC/MIDI. La misura è di sola lettura, ma l'API di configurazione
no: su una rete non fidata va messa dietro un reverse proxy con
autenticazione, oppure si ascolta solo su `127.0.0.1`.

## Crediti

Il protocollo è documentato dal progetto `ex540` su SourceForge (`ex540-1.1.c`)
e dal manuale Extech EX542 v1.5, sezione *PC Wireless Communication*.
