# Solar IMMERSIVA — ex540: dashboard live per multimetro wireless

Questo piccolo progetto è stato realizzato durante il **laboratorio
IMMERSIVA**. Nasce come ponte fra una misura elettrica reale e
un'installazione audiovisiva immersiva: il programma legge un multimetro
**Extech EX540 / EX542** ("Wireless TRMS Multimeter/Datalogger", rimarchiato
anche OMEGA HHM-EX540 e Digitech QM1575) attraverso la chiavetta USB in
dotazione, mostra la misura in una pagina web raggiungibile da qualunque
dispositivo della rete locale e inoltra il valore normalizzato in **OSC** o
**MIDI** verso un software di resa (Max/MSP, TouchDesigner, Pure Data, un
sintetizzatore...). Così una grandezza fisica — tensione, corrente, potenza —
può pilotare suono, luce o immagini in tempo reale.

Il codice è pubblico su GitHub, dove si svolge la collaborazione:
<https://github.com/lupin3rd/solar-immersiva>.

Si può leggere la misura in **due modi indipendenti**, entrambi accendibili e
spegnibili dalla dashboard:

1. **seriale RF** — la chiavetta USB in dotazione, un campione al secondo;
2. **telecamera** — una webcam USB puntata sul display, letta con un
   riconoscimento a 7 segmenti scritto in Python puro.

Si possono tenere accese entrambe, confrontarle e scegliere quale alimenta la
lancetta e l'uscita OSC/MIDI. Con la **fusione** attiva le due letture si
aiutano: la sorgente scelta (di norma la telecamera, ~10 letture/s) riempie gli
intervalli, l'altra (la seriale RF, 1 campione/s) fa da **riferimento** e vale
sempre. Se la sorgente veloce smette di dare letture il valore continua con il
riferimento: la misura non si interrompe.

Sola lettura sul multimetro: nessun log, nessun comando verso lo strumento.

## Proiezione

In orizzontale la dashboard si impagina come una slide: i quattro pannelli
(misura con grafico, lancetta, sorgenti, uscita) stanno in **una sola
schermata** e il blocco viene scalato per riempire la finestra o il proiettore,
senza scorrimento. La misura di progetto è 1880×1040 px (16:9): su un Full HD
si vede in scala ~1, su un 1280×720 in scala ~0,65, su un 4K in scala ~2, sempre
con le stesse proporzioni. Con lo schermo intero del browser (F11) il
riempimento è esatto. In verticale, o sotto i 960 px di larghezza, la pagina
torna all'impaginazione normale con scorrimento.

## Requisiti

- Linux con il driver `cp210x` (incluso nel kernel: non serve installare nulla)
- Python 3.10+
- `pyserial`
- `python-rtmidi` — **opzionale**, serve solo per la modalità MIDI
- `ffmpeg` **oppure** `opencv-python-headless` — **opzionale**, serve solo per
  la sorgente telecamera (con `ffmpeg` già installato non serve altro)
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

Oppure, per preparare il venv e rilevare automaticamente webcam e porta
seriale:

```bash
./run.sh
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
| `--camera` | da config | webcam puntata sul display (`/dev/video0`, su Windows il nome DirectShow) |
| `--config` | `ex540-config.json` | file di configurazione |
| `--stale-after` | `2.5` | secondi senza frame prima di tornare in "attesa" |
| `--log-level` | `info` | `debug` mostra anche i frame scartati |

La porta viene cercata per VID/PID (`10c4:ea60`) fra tutte le seriali: se il
ricevitore è l'unico CP2102 collegato non serve passare `--serial`.

## Endpoint

| Percorso | Uso |
|---|---|
| `/` | dashboard |
| `/events` | stream SSE: eventi `reading`, `status`, `camera`, `sources`, `config`, `output` |
| `/api/state` | istantanea JSON (misure, configurazione, stato uscita e sorgenti) |
| `/api/config` | `GET` legge, `POST` applica la configurazione |
| `/api/camera/frame` | ultimo fotogramma in scala di grigi (anteprima della dashboard) |
| `/api/camera/devices` | webcam visibili (`/dev/video*` su Linux) |
| `/api/midi/ports` | porte MIDI disponibili |
| `/health` | liveness check |

```bash
curl -N http://127.0.0.1:8000/events
# event: reading
# data: {"type":"reading","ts":1796558244.66,"value":15.62,"unit":"V DC", ...}
```

## Sorgente telecamera

La seconda sorgente legge lo stesso valore che il multimetro mostra a display.
La pipeline (`ex540/vision.py`, Python puro, nessuna dipendenza) è:

1. ritaglio della **regione di interesse** scelta dall'utente;
2. **correzioni immagine** (luminosità, contrasto, gamma e auto-livelli),
   applicate anche all'anteprima: nella GUI si vede quello che vede il
   riconoscitore;
3. soglia di Otsu con polarità automatica (display normale o retroilluminato);
4. proiezione delle colonne → separazione delle cifre; il punto decimale, che
   spesso tocca la cifra, viene staccato e attribuito (anche quando si fonde
   con il segmento: punto e segmento si distinguono per altezza e forma);
5. **controllo del punto**: se il punto decimale non viene riconosciuto la
   lettura viene scartata (`require_dot`, attivo di default). Senza punto il
   numero può valere dieci o cento volte quello vero ed è meglio non usarlo.
   Sull'anteprima una pastiglia verde segna il punto riconosciuto: se non
   compare, controlla che il punto sia dentro il riquadro della regione e che
   il display abbia contrasto sufficiente. Quando la telecamera produce
   fotogrammi ma scarta le letture, lo stato diventa **«letture scartate»** e
   il motivo (per esempio «punto decimale non riconosciuto») compare sia sotto
   la misura sia nella scheda telecamera;
6. lettura dei sette segmenti di ogni cifra e ricostruzione del numero;
7. **stabilizzazione**: un valore nuovo viene pubblicato solo dopo due
   fotogrammi identici, così un singolo fotogramma mosso non fa saltare la
   lancetta.

### Luce variabile

Un display ripreso da una webcam cambia luminosità con la luce della stanza:
controluce, riflessi e ombre spostano i livelli e la soglia automatica da sola
non basta. Le correzioni immagine si applicano **prima** del riconoscimento
(anteprima compresa) e sono in `ex540-config.json`, sezione
`sources.camera`:

| Campo | Effetto |
|---|---|
| `brightness` | sposta i livelli, da -100 a 100 (0 = neutro) |
| `contrast` | allarga i livelli attorno al grigio medio, 0.5..2.5 (1 = neutro) |
| `gamma` | schiarisce o scurisce i mezzitoni, 0.3..3 (1 = neutro) |
| `auto_levels` | riporta i livelli della regione fra l'1% e il 99% (default `false`) |

Con luce che cambia durante la giornata conviene attivare **auto-livelli**:
ogni fotogramma riallarga il contrasto della regione, il display resta leggibile
e non serve ritoccare i cursori. Se la regione è piatta (display spento, buio
totale) l'auto-livelli non interviene, per non amplificare solo il rumore.
Luminosità, contrasto e gamma restano utili per correggere un'esposizione
sbagliata in modo fisso; il valore della soglia usata compare nella scheda
telecamera per capire cosa sta facendo il riconoscitore.

### Controlli hardware (opzionali)

Luminosità, contrasto, guadagno ed esposizione si possono impostare anche
**sulla webcam** (`sources.camera.hardware`), non solo in software. Valgono
però solo con il backend `opencv`: con `ffmpeg` vengono ignorati e la scheda
telecamera lo segnala. I valori e gli intervalli dipendono dal driver (per
V4L2 si leggono con `v4l2-ctl -d /dev/video2 --list-ctrls`); per questo ogni
campo è opzionale e vuoto/`null` significa "lascia com'è". Se si imposta
`exposure` senza dire nulla su `auto_exposure`, il server passa
automaticamente in esposizione manuale, altrimenti il valore verrebbe
ignorato dal driver. La scheda telecamera mostra anche quali controlli sono
stati rifiutati.

### Due letture che si aiutano

La telecamera è **reattiva** (vede subito il cambio sul display), la seriale è
**esatta** ma campiona una volta al secondo. La fusione le combina:

- ogni campione del riferimento entra **sempre** nel flusso di uscita, quindi il
  valore viene riallineato almeno una volta al secondo;
- fra un campione e l'altro passano le letture della sorgente veloce, accettate
  solo se non stridono con il riferimento (scarto massimo configurabile, 50% di
  default: è una soglia anti-abbaglio, non di precisione);
- sotto la misura principale c'è **sempre** il valore del riferimento, con lo
  scarto `Δ` e l'età del dato;
- se la telecamera perde il **punto decimale** (la lettura è 10 o 100 volte
  sbagliata) e il riferimento lo dimostra per due letture di fila, la
  correzione viene appresa e applicata (`×10` visibile nella scheda), e tolta
  quando non serve più;
- il badge del pannello in alto dice chi sta dando il valore: **telecamera +
  seriale** (fusione), **telecamera**, **seriale**, oppure **seriale (riserva)**
  quando la veloce tace e la misura continua con il riferimento.

Ogni lettura pubblicata porta `used` (se è entrata in uscita), `role`
(`fast`/`reference`), `confirmed` e, quando attiva, `scale` (la correzione
decimale).

Nella dashboard, scheda *Seriale RF* puoi forzare la porta (vuoto =
autodetect CP210x): utile se il ricevitore non viene riconosciuto o se sul
PC ci sono più porte seriali.

Nella dashboard, scheda *Telecamera*:

- interruttore per accendere/spegnere la sorgente (si applica subito, senza
  riavviare);
- anteprima dal vivo con in sovrimpressione il rettangolo della regione
  (trascinabile: spostalo sulle cifre) e i riquadri delle cifre riconosciute;
- valore letto, affidabilità in percentuale e motivo dello scarto;
- impostazioni: dispositivo (su Windows gli indici 0, 1, 2... delle webcam,
  elencati automaticamente), risoluzione, fotogrammi/s, unità mostrata,
  affidabilità minima, polarità, soglia, luminosità, contrasto, gamma,
  auto-livelli, controlli hardware (luminosità, contrasto, guadagno,
  esposizione) e "scarta se manca il punto decimale".

Acquisizione (`ex540/camera.py`) con due backend, scelti a runtime:

| Backend | Quando | Note |
|---|---|---|
| `opencv` | se `cv2` è installato | Linux e Windows |
| `ffmpeg` | altrimenti | serve il binario `ffmpeg` nel `PATH` |

Il fotogramma viene servito al browser in scala di grigi grezza e disegnato in
un `<canvas>`: nessun codec, nessuna libreria di immagini sul server.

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

La **salita** del livello è ammorbidita: quando il valore sale di colpo, il
livello 0.0 – 1.0 lo raggiunge in circa 1,5 s (da 0 a 1), come un fade-in; le
discese restano immediate. Valore misurato, grafico e riferimento restano
istantanei: si ammorbidisce solo ciò che alimenta la lancetta e l'uscita, così
un salto non fa lampeggiare il proiettore.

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
  vision.py     riconoscimento del display a 7 segmenti (Python puro)
  camera.py     acquisizione webcam (opencv o ffmpeg), stabilizzazione letture
  sources.py    fusione delle due sorgenti: chi alimenta lancetta e uscita
  config.py     configurazione validata e persistita su JSON
  output.py     invio OSC (UDP) e MIDI, in un thread dedicato
  server.py     HTTP + SSE + API di configurazione (solo libreria standard)
  __main__.py   CLI
static/
  index.html    dashboard a quattro pannelli, nessuna dipendenza, nessun build step
tests/
  test_protocol.py  test_vision.py  test_camera.py  test_sources.py
  test_config.py  test_output.py
  vision_fixtures.py   display a 7 segmenti sintetici per i test
tools/
  build_windows_portable.py   bundle Windows (Python embedded)
  build_linux_portable.py     bundle Linux (PyInstaller)
  linux_entry.py              punto d'ingresso del bundle Linux
```

`protocol.py` e `vision.py` non toccano l'hardware, `reader.py` e `camera.py`
non conoscono l'HTTP, `output.py` non conosce nessuna delle due sorgenti: si
possono testare separatamente. Il riconoscimento è verificato su display
sintetici (rumore, sfocatura, display retroilluminato, macchie piene da
rifiutare), quindi i test girano anche senza webcam.

## Test

```bash
python3 -m unittest discover -s tests -v
```

La suite copre: i test sul protocollo usano frame realmente catturati dal
ricevitore, quelli sul riconoscimento usano display a 7 segmenti disegnati al
volo e sporcati con rumore e sfocatura, quelli sull'invio verificano la
codifica OSC byte per byte e la consegna reale di un datagramma su un socket
UDP locale.

## Versione portable per Windows

Non serve installare Python né avere permessi di amministratore.

```bash
python3 tools/build_windows_portable.py
python3 tools/build_windows_portable.py --with-camera   # + opencv, ~90 MB
```

Produce `dist/ex540-portable-win64.zip` (~11 MB, ~100 MB con `--with-camera`)
contenente Python 3.12 embedded, `pyserial`, `python-rtmidi`, il runtime
`MSVCP140.dll` (il MIDI funziona senza ridistribuibile Visual C++) e il
programma:

```
ex540-portable-win64/
  avvia.bat          doppio clic e parte
  LEGGIMI.txt
  ex540/  static/
  libs/              pyserial + python-rtmidi (cp312 win_amd64)
                     + numpy + opencv-python-headless con --with-camera
  python/            Python 3.12.10 embedded
```

Lo script scarica gli artefatti ufficiali (python.org e PyPI), li assembla e
**verifica** il risultato: presenza di `python.exe`, del backend MIDI `.pyd`
per cp312/win_amd64, dei moduli della libreria standard che l'applicazione usa
e delle voci corrette nel file `python312._pth`. Con `--with-camera` verifica
anche `numpy` e il backend video di opencv.

La versione di Python è fissata alla 3.12 perché è l'ultima serie per cui
esistono wheel precompilate di `python-rtmidi` per Windows.

## Versione portable per Linux

Con PyInstaller si ottiene una cartella autosufficiente (runtime Python
incluso, nessun `pip` sul target) e il suo `tar.gz`:

```bash
.venv/bin/pip install pyinstaller
python3 tools/build_linux_portable.py

# telecamera senza ffmpeg di sistema (~120 MB finali)
.venv/bin/pip install opencv-python-headless
python3 tools/build_linux_portable.py --with-camera

# uscita MIDI inclusa
.venv/bin/pip install python-rtmidi
python3 tools/build_linux_portable.py --with-midi
```

Produce:

```
dist/ex540-portable-linux-x86_64/
  avvia.sh          avvio
  LEGGIMI.txt
  ex540/            programma + runtime Python
dist/ex540-portable-linux-x86_64.tar.gz     (~9 MB, ~120 MB con opencv)
```

Sulla macchina di destinazione:

```bash
tar xzf ex540-portable-linux-x86_64.tar.gz
cd ex540-portable-linux-x86_64
./avvia.sh
# oppure:  PORT=8099 ./avvia.sh --camera /dev/video2
```

Note importanti:

- il bundle è legato all'**architettura** e alla **glibc** della macchina di
  build (qui x86_64, glibc ≥ 2.38). Per target più vecchi (es. Ubuntu 22.04,
  glibc 2.35) va costruito su quella distribuzione o in un container con una
  base più vecchia;
- sul target serve `ffmpeg` nel `PATH` se non si è costruito con
  `--with-camera`;
- per la seriale l'utente deve stare nel gruppo `dialout`/`plugdev`;
- `ex540-config.json` viene creato accanto ad `avvia.sh`; se ne hai già uno
  (limiti, ROI, correzioni immagine, uscita), copialo lì prima di avviare;
- la dashboard senza password va tenuta su una rete fidata.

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

## Configurazione

`ex540-config.json` contiene tre sezioni; quella nuova riguarda le sorgenti:

```json
{
  "limits": {"min": 0.0, "max": 20.0},
  "output": {"mode": "off"},
  "sources": {
    "active": "camera",
    "fallback": true,
    "fallback_after": 2.5,
    "fuse": true,
    "match_tolerance": 0.5,
    "auto_scale": true,
    "serial": {"enabled": true, "port": ""},
    "camera": {
      "enabled": false,
      "backend": "auto",
      "device": "/dev/video0",
      "width": 640,
      "height": 480,
      "fps": 5.0,
      "roi": {"x": 0.22, "y": 0.34, "w": 0.56, "h": 0.24},
      "threshold": 0,
      "invert": "auto",
      "min_confidence": 0.55,
      "brightness": 0,
      "contrast": 1.0,
      "gamma": 1.0,
      "auto_levels": false,
      "hardware": {
        "brightness": null,
        "contrast": null,
        "gain": null,
        "exposure": null,
        "auto_exposure": null
      },
      "require_dot": true,
      "unit": "V DC"
    }
  }
}
```

| Campo | Significato |
|---|---|
| `sources.active` | sorgente preferita (veloce): `serial` o `camera` |
| `sources.fallback` | se la preferita tace, passa all'altra (purche' accesa e fresca) |
| `sources.fallback_after` | secondi di silenzio prima di considerarla muta (0.2..60) |
| `sources.fuse` | le due letture si aiutano: il riferimento vale sempre, la veloce riempie gli intervalli |
| `sources.match_tolerance` | scarto massimo fra veloce e riferimento (frazione, 0.5 = 50%) |
| `sources.auto_scale` | corregge da sola un punto decimale perso dalla telecamera |
| `serial.enabled` | accende/spegne la lettura dal ricevitore RF |
| `serial.port` | porta esplicita (`COM5`, `/dev/ttyUSB0`); vuota = autodetect CP210x |
| `camera.enabled` | accende/spegne la telecamera |
| `camera.backend` | `auto`, `opencv` o `ffmpeg` |
| `camera.roi` | regione delle cifre, in frazioni del fotogramma (0..1) |
| `camera.threshold` | `0` = soglia automatica di Otsu, altrimenti 1..255 |
| `camera.invert` | `auto`, `dark` (segmenti scuri) o `light` (retroilluminato) |
| `camera.min_confidence` | sotto questa affidabilità la lettura viene scartata |
| `camera.brightness` | luminosità, -100..100 (0 = neutra) |
| `camera.contrast` | contrasto attorno al grigio medio, 0.5..2.5 (1 = neutro) |
| `camera.gamma` | gamma dei mezzitoni, 0.3..3 (1 = neutro) |
| `camera.auto_levels` | allarga i livelli della regione fra 1% e 99% (default `false`) |
| `camera.hardware.brightness` | luminosità hardware (solo OpenCV; `null` = non toccare) |
| `camera.hardware.contrast` | contrasto hardware (solo OpenCV) |
| `camera.hardware.gain` | guadagno hardware (solo OpenCV) |
| `camera.hardware.exposure` | esposizione hardware (solo OpenCV; passa in manuale) |
| `camera.hardware.auto_exposure` | `true`/`false`/`null`: esposizione automatica, manuale o invariata |
| `camera.require_dot` | scarta le letture senza punto decimale (default `true`) |
| `camera.unit` | unità mostrata accanto al valore (non viene letta dal display) |

La configurazione si applica a caldo: accendere la telecamera non richiede di
riavviare il server.

## Sicurezza

La dashboard **non ha autenticazione** e ascolta su tutte le interfacce:
chiunque raggiunga la porta vede la misura e può cambiare i limiti e la
destinazione OSC/MIDI. La misura è di sola lettura, ma l'API di configurazione
no: su una rete non fidata va messa dietro un reverse proxy con
autenticazione, oppure si ascolta solo su `127.0.0.1`.

## Collaborare

Il progetto è pubblico su GitHub: <https://github.com/lupin3rd/solar-immersiva>.
Chi partecipa allo sviluppo lavora su quel repository, così le modifiche sono
visibili a tutti e ogni proposta può essere discussa prima di entrare in
`main`.

```bash
git clone https://github.com/lupin3rd/solar-immersiva.git
cd solar-immersiva
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
python3 -m unittest discover -s tests -v
```

Flusso di lavoro:

1. crea un ramo per la modifica (`feat/...`, `fix/...`, `docs/...`);
2. mantieni i commit piccoli e con messaggi in italiano secondo
   [Conventional Commits](https://www.conventionalcommits.org/it/) — gli
   stessi usati nella cronologia (`feat(camera): ...`, `fix(output): ...`);
3. aggiungi o aggiorna i test per il codice toccato;
4. apri una pull request verso `main` spiegando cosa cambia e come provarlo;
5. attendi la revisione: nessuna modifica va in `main` senza un secondo paio
   d'occhi.

La suite di test non richiede hardware: usa frame reali registrati dal
ricevitore e display a sette segmenti sintetici. Se il tuo contributo tocca
l'hardware, indica nella pull request modello di multimetro, sistema operativo
e webcam usati.

Il codice è distribuito con licenza **GPLv3** (vedi `LICENSE`).

## Crediti

Il progetto è nato durante il **laboratorio IMMERSIVA**. Il protocollo è
documentato dal progetto `ex540` su SourceForge (`ex540-1.1.c`) e dal manuale
Extech EX542 v1.5, sezione *PC Wireless Communication*.
