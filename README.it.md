<img src="custom_components/ble_fingerprint/brand/icon.png" alt="BLE Radar" width="96" align="right">

# BLE Radar

🇬🇧 [English](README.md) · 🇮🇹 Italiano

[![Marketplace](https://img.shields.io/badge/Home%20Assistant-Marketplace-41BDF5.svg)](#installazione)
[![Validate](https://github.com/scoprire87/BLE_Radar/actions/workflows/validate.yml/badge.svg)](https://github.com/scoprire87/BLE_Radar/actions/workflows/validate.yml)
[![Tests](https://github.com/scoprire87/BLE_Radar/actions/workflows/tests.yml/badge.svg)](https://github.com/scoprire87/BLE_Radar/actions/workflows/tests.yml)

Integrazione per Home Assistant che stima la **stanza**, il **piano** e le
**coordinate (x, y)** di un telefono, un tag o un altro dispositivo Bluetooth dal
segnale ricevuto dai proxy Bluetooth (ESPHome, Shelly, …). Ascolta direttamente il
Bluetooth di Home Assistant: non servono altre integrazioni.

Combina due metodi:
- **fingerprint**: confronto con una mappa di punti di riferimento ("vertici")
  registrati in precedenza, robusto a muri e proxy montati in scatole a muro;
- **trilaterazione**: la posizione e la correzione di ogni proxy vengono **stimate da
  sole** dai vertici registrati con coordinate, senza disegnare una planimetria.

Non richiede librerie esterne (niente numpy/scipy).

![Come funziona: i proxy BLE ricevono il segnale, BLE Radar lo converte in distanze, combina fingerprint e trilaterazione e pubblica stanza, piano e coordinate](img/come-funziona.svg)

## Requisiti

- Home Assistant 2024.11 o successivo.
- L'integrazione Bluetooth con uno o più proxy Bluetooth (ESPHome, Shelly, …); almeno 3
  per la trilaterazione, il fingerprint funziona anche con meno.
- Nient'altro. Si possono usare anche dispositivi che hanno già sensori
  `..._distance_to_<proxy>` di un'altra integrazione (ad esempio
  [Bermuda](https://github.com/agittins/bermuda)).

## Installazione

1. Vai in **Impostazioni → Marketplace**, cerca **BLE Radar** (oppure usa il
   pulsante qui sotto) e seleziona **Installa**. Riavvia Home Assistant se il
   Marketplace lo chiede.

   [![Apri nel Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=scoprire87&repository=BLE_Radar)

2. Impostazioni → Dispositivi e servizi → Aggiungi integrazione → *BLE Radar*.
   Non chiede nulla: compare la pagina **BLE Radar** nella barra laterale.

Non lo trovi? In **Impostazioni → Marketplace** seleziona **Aggiungi da link**,
inserisci `scoprire87/BLE_Radar` e installalo (per aggiungere link serve collegare
GitHub). Nelle versioni di Home Assistant precedenti al Marketplace usa HACS → ⋮ →
Repository personalizzati (categoria *Integrazione*). Altrimenti copia
`custom_components/ble_fingerprint` nella cartella `custom_components` della
configurazione.

## La pagina BLE Radar

Tutto si configura dalla pagina nella barra laterale (solo per gli amministratori).

### 1. Dispositivi

In **Trova dispositivi Bluetooth** avvicina il dispositivo a un proxy e seleziona
**Cerca dispositivi vicini**: i dispositivi sono elencati in tre gruppi, secondo come
possono essere seguiti, i più vicini in alto. **Traccia** ne aggiunge uno con un nome e
BLE Radar lo segue da solo. Per ogni dispositivo tracciato nasce un sensore di
posizione.

- **iBeacon**: un identificativo fisso, qualunque MAC usi. **Telefoni Android**: attiva
  il sensore *BLE Transmitter* dell'app Home Assistant (Impostazioni → App companion →
  Gestisci sensori) e il telefono compare qui.
- **Indirizzo fisso**: tag, orologi, braccialetti (elencati insieme agli iBeacon). Gli
  indirizzi casuali che cambiano (beacon di PC e telefoni) non compaiono qui.
- **Dati del produttore**: dispositivi che cambiano indirizzo ogni pochi minuti ma
  inviano sempre gli stessi dati del produttore (ad esempio cuffie con Google Fast
  Pair). In alto i dati arrivati da due o più indirizzi: più indirizzi, più è sicuro che
  sia lo stesso dispositivo. Un dispositivo che non è nell'elenco si aggiunge incollando
  id del produttore e dati, come li mostra un'app come nRF Connect (es.
  `0x1727 080302509BB581493E10`). Se restano uguali solo i primi byte (confronta i dati
  in momenti diversi), scrivi quelli seguiti da `*`, es. `0x1727 080302*`: verranno
  riconosciuti anche altri dispositivi dello stesso modello. Le cuffie di solito si sentono solo con la custodia
  aperta e quando non sono connesse a un'app del genere.
- **Telefoni con indirizzo privato** (iPhone, Android senza il trasmettitore dell'app)
  cambiano MAC ogni pochi minuti: incolla l'**IRK** del telefono e BLE Radar ne
  riconosce gli indirizzi. L'IRK non si legge via radio: viene da un dispositivo
  associato al telefono (ad esempio il Portachiavi di un Mac con lo stesso iCloud, o un
  ESP32).

BLE Radar trasforma il segnale (RSSI) ricevuto da ogni proxy in una distanza con il
modello logaritmico (*Segnale a 1 metro* e *Attenuazione* nelle opzioni); le differenze
tra telefoni sono corrette dalla calibrazione di ogni dispositivo. I proxy prendono il
nome del loro dispositivo in Home Assistant (*Proxy cucina* → `proxy_cucina`).

**Da sensori di distanza (facoltativo)**: si possono usare anche i dispositivi che
hanno già sensori *Distance to …* di un'altra integrazione. Bermuda crea questi sensori
**disattivati**: questi dispositivi sono elencati in **Sensori di distanza da
attivare**. Un dispositivo tracciato così si può passare al motore di BLE Radar con
**Segui con BLE Radar** (IRK, iBeacon o indirizzo vengono presi dal dispositivo):
sensore di posizione, storico e calibrazione restano, e le mappe registrate con Bermuda
continuano a valere perché i proxy mantengono i nomi di Bermuda.

### 2. Planimetria e stanze

1. **Nuovo piano**: dai un nome (es. «Piano terra», «Primo piano») e carica la planimetria
   (PNG, JPEG o WEBP; le immagini grandi vengono ridotte automaticamente).
2. **Imposta scala**: clicca due punti di cui conosci la distanza (ad esempio le due
   estremità di una parete) e scrivi i metri.
3. **Disegna stanza**: clicca sugli angoli della stanza in ordine, dai un nome e salva.
   Con **Modifica forma** trascini gli angoli, aggiungi un angolo cliccando vicino a un
   lato e lo togli con un doppio clic.
4. **Sposta proxy**: sono elencati i proxy con sensori di distanza; **Posiziona …** e
   clicca sulla planimetria dove si trova il proxy (quadrato pieno). I proxy non
   posizionati a mano vengono stimati dai punti registrati (quadrati tratteggiati):
   trascinane uno per correggerlo, clicca un proxy posizionato per tornare alla stima.

La mappa della pagina si ingrandisce con **−** / **+** sopra di essa (fino al
400%), allargando due dita o con Ctrl + rotella del mouse, e si sposta
trascinandola col dito o col mouse, per posizionare con precisione proxy, angoli e
punti di calibrazione.

Caricare o sostituire la planimetria mantiene stanze, punti e proxy nella stessa
posizione. Le mappe salvate dalle versioni precedenti con stanze disegnate sul foglio
bianco prima di caricare la planimetria (piccole, in alto a sinistra) mostrano il
pulsante **Adattali alla planimetria**; i punti registrati rimasti lontani da stanze
ridisegnate in seguito mostrano **Riportali nelle loro stanze** (i punti guidati
tornano al loro posto, le distanze registrate restano).

La mappa è salvata in `.storage` di Home Assistant e le planimetrie nella cartella
`ble_fingerprint` della configurazione, fuori dall'integrazione: aggiornamenti e
reinstallazioni le mantengono.

### 3. Calibrazione guidata

I punti registrati con un dispositivo valgono per **tutti** i dispositivi tracciati.
I telefoni trasmettono con potenze diverse, quindi lo stesso punto dà distanze diverse:
per rendere più preciso un altro dispositivo registra alcuni punti anche con lui (anche
solo qualche centro). Ogni punto conserva le misure di ogni dispositivo che l'ha
registrato; un dispositivo usa le proprie dove le ha, e altrove quelle degli altri
moltiplicate per il suo **fattore di distanza**, imparato dai punti registrati da
entrambi (visibile nella scheda Dispositivi). Nella calibrazione un punto verde pieno è
registrato con il dispositivo scelto, un anello verde solo con un altro. I punti salvati
dalle versioni precedenti non indicano il dispositivo: valgono così come sono per
tutti. **Elimina la calibrazione di …** ed **Elimina tutte le calibrazioni** cancellano
i punti registrati (stanze e proxy posizionati a mano restano), ad esempio per
ricominciare scegliendo il primo dispositivo.

Scegli una stanza (la tabella mostra quali sono fatte): la pagina ti indica uno alla
volta i punti da registrare. Il **centro è necessario**; poi c'è un punto
**facoltativo** per ogni angolo della stanza, a mezzo metro dai muri, che migliora la
precisione vicino ai muri e la stima della posizione dei proxy (**Salta** passa
oltre). Vai nel punto evidenziato con il telefono in mano, come lo porti di solito,
resta fermo e premi **Registra**: le distanze vengono campionate per la durata scelta
(con gli Shelly almeno 15 secondi) e salvate con le coordinate e il piano giusti. La
calibrazione è completa quando ogni stanza ha il suo centro.

![Calibrazione guidata: il punto da raggiungere è evidenziato in arancione, quelli già registrati sono verdi](img/panel-calibration.png)

**Calibrazione automatica del segnale.** Per ogni punto registrato con un dispositivo
seguito da BLE Radar viene salvato anche il segnale (RSSI) di ogni proxy. Sapendo dov'è
il punto, dove sono i proxy (posizionati a mano) e la scala del piano, BLE Radar conosce
la distanza vera da ogni proxy e adatta il modello alla tua casa: il segnale a 1 m di
ogni proxy (comprende le differenze tra modelli di proxy e la perdita di un proxy in
una scatola a muro), l'attenuazione della casa e quanto ogni telefono trasmette più
forte o più piano degli altri. Si aggiorna a ogni punto registrato, scarta le misure
anomale, e la scheda Calibrazione mostra cosa manca (scala, proxy posizionati, punti),
i valori trovati e l'errore mediano in metri; si può disattivare. Finché i punti non
bastano si usano *Segnale a 1 metro* e *Attenuazione* delle opzioni.

### 4. Mappa

Mostra in tempo reale stanze, proxy e posizione dei dispositivi tracciati.

![Mappa in tempo reale con le stanze disegnate, i proxy stimati e la posizione](img/panel-map.png)

## Card per la dashboard

La card **BLE Radar** mostra la planimetria con la posizione in tempo reale:

![Card BLE Radar in una dashboard](img/card.png)

```yaml
type: custom:ble-radar-card
title: Dove siamo          # opzionale
floor: Piano terra         # opzionale: nome del piano (predefinito il primo)
show_proxies: false        # opzionale
show_rooms: true           # opzionale
```

## Servizi

Utili per automazioni o per chi preferisce lo YAML; la pagina laterale li usa al
posto tuo.

| Servizio | Cosa fa |
|---|---|
| `record_vertex` | Registra un punto leggendo le distanze attuali (mediana su `duration` secondi) |
| `save_vertex` | Salva un punto passando le distanze a mano (`distances: {sensore: metri}`) |
| `delete_vertex` | Elimina un punto (`room`, `vertex_id`) |
| `delete_room` | Elimina una stanza con tutti i suoi punti |
| `set_proxy` | Imposta a mano posizione (ed eventualmente correzione) di un proxy; senza `x`/`y` rimuove l'impostazione |
| `get_map` | Restituisce la mappa, i proxy impostati a mano e quelli **stimati** (posizione, fattore di correzione, residuo) |

La mappa è salvata in `.storage/ble_fingerprint_map`, le planimetrie nella cartella
`ble_fingerprint` della configurazione di Home Assistant.

## Il sensore

- **Stato**: la stanza stimata, oppure sconosciuto (`unknown`).
- **Attributi**:
  - `x`, `y`: coordinate stimate, in pixel della planimetria;
  - `floor`, `floor_name`: id e nome del piano;
  - `fingerprint_room`: la stanza indicata dal solo fingerprint;
  - `confidence`: affidabilità della stima, da 0 a 1;
  - `method`: `fingerprint`, `trilateration` o `combined`;
  - `score`: scarto in metri dal vertice più simile (più è basso, meglio è);
  - `status`: `ok`, oppure perché manca la posizione: `no_sensors` (il dispositivo
    non ha sensori di distanza), `no_distances` (nessun proxy lo sente), `no_map`
    (nessun punto registrato), `no_match` (troppo pochi proxy in comune con i punti
    registrati). La scheda Mappa lo mostra accanto al dispositivo;
  - `stale`, `last_seen`: con **Ultima posizione nota** attiva per il dispositivo
    (scheda Dispositivi), quando non si sente più il sensore mantiene l'ultima stanza e
    le coordinate con `stale: true` (anche dopo un riavvio) e la mappa mostra un
    segnaposto tratteggiato. Utile per sapere da dove iniziare a cercare le cuffie;
  - `own_points`: punti registrati con questo dispositivo; `distance_factor`:
    correzione applicata ai punti registrati con altri dispositivi;
  - `proxies`: proxy validi ora; `trilateration_proxies` e `trilateration_rms`:
    proxy usati dalla trilaterazione e residuo in metri.

Il sensore compare sotto un proprio dispositivo, collegato a quello tracciato.

### Aggiornare dalle versioni 1.x

La configurazione esistente viene migrata da sola: il dispositivo tracciato, il nome e
l'entità restano gli stessi e la mappa salvata resta valida (le installazioni della
1.0, che non salvavano il dispositivo, lo fanno scegliere nella pagina laterale). I
punti registrati senza piano continuano a funzionare con il solo fingerprint; per usare
le stanze disegnate crea il piano nella pagina laterale e registra i punti con la
calibrazione guidata.

## Come funziona

1. **Fingerprint.** Per ogni vertice si calcola lo scarto medio (RMS, in metri) tra
   le distanze attuali e quelle salvate. Un proxy visto da una sola parte conta come
   se fosse alla distanza massima. Tra i *k* vertici più simili la **stanza** è scelta
   con un voto pesato e le coordinate sono la loro media pesata. La stanza determina
   anche il **piano**.
2. **Proxy stimati dalla mappa.** Dai vertici con coordinate si ricava, per ogni piano,
   dove si trova ogni proxy e il suo **fattore di correzione** (distanza misurata /
   distanza reale), che assorbe l'attenuazione di quel proxy. Il fit usa una perdita
   asimmetrica: i muri possono solo allungare le distanze. Le misure sono quelle del
   tuo telefono, quindi la correzione è calibrata proprio sul dispositivo tracciato.
3. **Trilaterazione.** Con almeno 3 proxy stimati, la posizione è il fit ai minimi
   quadrati delle distanze corrette (peso 1/r², i proxy vicini contano di più),
   partendo dal punto del fingerprint e limitato all'area della mappa. Le distanze
   cambiate bruscamente vengono attenuate invece che scartate.
4. **Fusione.** Le due stime vengono mediate in base alla loro qualità (residuo e
   numero di proxy).
5. **Movimento fluido.** Un filtro di Kalman a velocità costante riduce i salti; si
   azzera dopo un'assenza o un cambio di piano.
6. **Stanze disegnate.** Se il piano ha stanze disegnate, la stanza è quella che
   contiene la posizione calcolata; se la posizione cade fuori da tutte (ad esempio
   dentro un muro) viene agganciata alla stanza più vicina, come in BPS.
7. La stanza cambia solo se la nuova resta la migliore per il tempo di conferma; se
   per un certo tempo non c'è alcun proxy valido, la posizione torna sconosciuta.

## Opzioni

Da *Configura* sull'integrazione:

| Opzione | Predefinito | Descrizione |
|---|---|---|
| Mostra la pagina nella barra laterale | attivo | La pagina BLE Radar |
| Conferma cambio stanza | 5 s | Tempo per cui la nuova stanza deve restare la migliore (0 = immediato) |
| Ritorno a «sconosciuta» | 60 s | Tempo senza alcun proxy valido (0 = mai) |
| Movimento fluido | attivo | Filtro di Kalman sulle coordinate |

Nella sezione **Avanzate**:

| Opzione | Predefinito | Descrizione |
|---|---|---|
| Trilaterazione | attiva | Usa i proxy stimati dalla mappa per affinare le coordinate |
| Scala predefinita | 1 | Unità per metro dei punti senza piano o dei piani senza scala (la scala dei piani si imposta nella pagina laterale) |
| Distanza massima | 10 m | Distanze pari o superiori vengono ignorate |
| Vertici più vicini (k) | 3 | Vertici usati per stanza e coordinate |
| Proxy in comune minimi | 2 | Proxy che misura e vertice devono condividere |

## Limiti noti

- Un proxy spento o offline viene trattato come "lontano": finché non torna, le
  stanze vicine a quel proxy risultano penalizzate.
- La precisione dipende dalla quantità e qualità dei vertici registrati.
- La trilaterazione funziona solo con vertici dotati di coordinate; un proxy fuori
  dall'area dei vertici (es. in giardino) viene stimato con meno precisione: in quel
  caso puoi impostarne la posizione con `set_proxy`.
- Le coordinate di ogni piano sono indipendenti: usa lo stesso riferimento per tutti
  i vertici dello stesso piano.

## Riconoscimenti

Il motore di trilaterazione, il punteggio di qualità, il filtro di Kalman e la
correzione per proxy si ispirano a [BPS – BLE Positioning System](https://github.com/Hogster/BPS)
di Hogster (licenza MIT, vedi [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). Il
modello di distanza è lo stesso di [Bermuda](https://github.com/agittins/bermuda).

## Sviluppo

```bash
pip install -r requirements_test.txt
pytest
```
