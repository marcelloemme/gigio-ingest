# gigio-ingest

Copia verificata degli SSD di lavoro verso un server Unraid, con una pagina web che spiega passo passo cosa sta facendo.

Pensato per un archivio fotografico organizzato a sessioni (per esempio Capture One): sugli SSD le sessioni possono essere cartelle oppure archivi compressi `.tzst` (tar + zstd); sul server stanno sempre espanse.

## Cosa fa
1. **Scegli da dove a dove:** una cartella dell'SSD (es. `M1/1_wip`) e una cartella del server (es. `documenti/1_wip`).
2. **Analisi, in sola lettura.** Prima guarda quali sessioni dell'SSD ci sono già sul server: per un archivio basta leggerne l'inizio. Solo quelle si leggono e si confrontano file per file (nome, dimensione, data; contenuto se serve), più d'una alla volta. Un archivio nuovo non si legge adesso, ma una volta sola durante la copia. Divide le sessioni in:
   - **nuove** e **aggiornate sull'SSD**: da copiare;
   - **da completare**: copie interrotte in precedenza;
   - **identiche**: si possono cancellare dall'SSD;
   - **conflitti**: sul server c'è qualcosa di più recente;
   - **ancora .zip sul server**, oppure **da guardare** (formato non gestito, archivio rovinato).
3. **Riepilogo:** cosa farebbe, quanto spazio serve, quanto tempo ci vorrà. Si può aprire ogni sessione e togliere o aggiungere la spunta.
4. **Copia:** barra di avanzamento, velocità, tempo rimanente e log in diretta.
5. **Fine:** esito per sessione, elenco di cosa si può cancellare dall'SSD, manifest degli hash da scaricare.

## Come protegge i dati
- **L'SSD si legge soltanto:** è montato in sola lettura nel container e il programma non lo apre mai in scrittura.
- **Gli archivi `.tzst` si scompattano al volo** dall'SSD, senza copia intermedia. Il checksum zstd di tutto l'archivio viene sempre controllato.
- **Lavoro in parallelo:** un archivio zstd fatto di un solo blocco si decomprime su un core solo (circa 100 MB/s su una CPU del 2010). L'analisi lavora su 3 voci insieme e la copia su 2 sessioni insieme (variabili `PARALLELI_ANALISI` e `PARALLELI_COPIA`). Il giornale e il manifest sono condivisi e protetti.
- **Cache degli hash:** gli hash già calcolati (per percorso, dimensione e data) stanno in `/data/hash.jsonl`. Un file che non è cambiato non si rilegge. Nei confronti SSD e server si leggono in contemporanea.
- **Cache degli archivi:** l'elenco dei file di ogni archivio letto si conserva in `/data/indici`. Finché nome del disco, percorso, dimensione e data non cambiano, l'archivio non si rilegge: un progetto rimasto uguale risulta "identico" in pochi secondi anche dopo mesi. Con **"Rileggi tutti gli archivi"** l'analisi ignora la cache e ricontrolla il checksum di ogni archivio: serve a scoprire un archivio rovinato sull'SSD senza che data e dimensione siano cambiate. Un archivio trovato rovinato esce dalla cache.
- **Ogni file:**
  1. si scrive con un nome temporaneo nascosto, calcolando l'hash BLAKE2b;
  2. si rilegge e si confronta;
  3. i file verificati si scrivono sui dischi a gruppi, con un solo sync per gruppo (default 512 MB o 400 file, variabili `GRUPPO_MB` e `GRUPPO_FILE`). Un `fsync` per ogni file costava più della metà del tempo, su dischi meccanici con parità;
  4. solo dopo il sync il giornale li segna come verificati e prendono il loro nome definitivo.
- **Un file da sostituire** si mette prima da parte e si cancella solo dopo. Sulle share di Unraid rinominare sopra un file che sta su un altro disco lascerebbe un doppione.
- **Blackout, SSD scollegato, Interrompi:**
  - un giornale delle operazioni, sincronizzato a ogni passo, permette al riavvio di finire o annullare quello che era a metà;
  - alla nuova analisi la sessione risulta "da completare" e si copia solo quello che manca;
  - per gli archivi, i file già scritti e verificati non si riscrivono.
- **Nomi:** convertiti in Unicode NFC (macOS scrive gli accenti in NFD) e senza spazi o punti in fondo. macOS accetta `sessione ` o `foto.jpg.`, ma Samba non sa mostrarli al Mac e li storpia in nomi tipo `25189Q~8`. Sul server si scrivono puliti; uno spazio in mezzo al nome (`foto 1.jpg`) va bene e resta. `._*`, `.DS_Store`, `__MACOSX` e simili non si copiano.
- **Nomi sporchi già sul server** (copiati prima così): l'analisi li riconosce come la stessa sessione, la segna «aggiornata» con «N nomi da sistemare» e, con la spunta, li rinomina prima di scrivere. Così accanto alla vecchia cartella non ne nasce una seconda. L'elenco dei rinominati resta accanto al manifest (`…rinominati`). Due nomi diversi che puliti diventano uguali (per esempio `a.jpg` e `a.jpg `, sull'SSD, in un archivio o sul server) bloccano la sessione: sul server ne resterebbe uno solo, quindi vanno rinominati a mano.
- **Permessi:** file `666` e cartelle `777`, proprietario `nobody:users`, come il resto delle share di Unraid.
- **Sessioni che ci sono già sul server (aggiornate, conflitti, copie da completare):** la versione dell'SSD è quella buona. Se la sessione è spuntata, sul server diventa uguale a quella dell'SSD. Prima si scrivono e si verificano i file nuovi e cambiati; poi si eliminano i file che ci sono solo sul server, tranne quelli cambiati dopo l'analisi, e si tolgono le cartelle rimaste vuote. L'elenco dei file eliminati finisce accanto al manifest (`manifest/…eliminati`). Una sessione con file più piccoli sull'SSD o con file da eliminare è segnata «da controllare» e non viene spuntata da sola.
- **Nessun accesso a `/mnt/diskX` o `/mnt/cache`:** il container vede solo le user share, quindi non può mescolare share e dischi nella stessa copia (un problema noto di Unraid).
- **Manifest** in formato `b2sum` per ogni copia, da verificare in seguito con `b2sum -c`.

## Installazione su Unraid
Serve il plugin **Unassigned Devices** per montare gli SSD; meglio montarli in sola lettura.

1. Scarica il modello del container sul server:
   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-gigio-ingest.xml https://raw.githubusercontent.com/marcelloemme/gigio-ingest/main/unraid/my-gigio-ingest.xml
   ```
2. Docker → **Add Container** → Template **gigio-ingest** → **Apply**.
3. Apri la pagina dalla scheda Docker (gigio-ingest → WebUI), porta 8765.

Gli aggiornamenti arrivano dal normale pulsante di aggiornamento della scheda Docker: ogni modifica su `main` passa le prove e pubblica una nuova immagine su `ghcr.io/marcelloemme/gigio-ingest`.

| Nel container | Sul server | Accesso |
|---|---|---|
| `/ssd` | `/mnt/disks` | sola lettura, `slave` (vede i dischi montati dopo l'avvio) |
| `/server` | `/mnt/user` | lettura e scrittura |
| `/data` | `/mnt/user/appdata/gigio-ingest/dati` | indici, giornale, manifest, log |

## Archivi già sul server

Dalla pagina iniziale, **"Cerca archivi da espandere"** in una cartella del server (es. `documenti/1_wip`):
- trova gli archivi a livello di sessione (`.zip`, `.tzst`, `.tar.zst`) nella cartella e nelle sue cartelle-anno, non dentro le sessioni, dove possono esserci consegne ai clienti;
- per uno `.zip` legge solo l'indice; mostra l'elenco con le spunte e niente si tocca finché non si conferma.

Per ogni archivio spuntato:
1. estrae in una cartella temporanea nascosta accanto (`.gigio-espansione-…`), senza la roba di macOS e con i nomi puliti (NFC, senza spazi o punti in fondo);
2. controlla ogni file: CRC-32 dello zip o checksum zstd, poi l'hash del file riletto;
3. scrive tutto sui dischi e dà alla cartella il nome dell'archivio (anche se dentro la cartella ha un altro nome);
4. aggiunge gli hash al manifest e solo allora cancella l'archivio, annotandolo in `manifest/…eliminati`.

Se la cartella c'è già, la confronta file per file con l'archivio e cancella solo l'archivio quando dentro c'è tutto, identico. Un errore, un Interrompi o un blackout lasciano l'archivio al suo posto; le cartelle temporanee rimaste si tolgono all'espansione successiva.

## Prove
- `test/crea_dati_finti.py`: un finto SSD e un finto server con tutti i casi. Tra gli altri:
  - nuove, identiche, aggiornate, conflitto, sul server ancora `.zip`;
  - archivio rovinato;
  - accenti NFD;
  - file di macOS.
- `test/prova_interruzioni.sh`: blackout simulati (`kill -9`) a metà di una cartella e di un archivio, poi SSD scollegato durante la copia; ripresa e controllo finale con `diff -r` e `b2sum -c`. Gira su macOS con `gtar`, `zstd` e `gb2sum` di Homebrew.
- `test/prova_ripristino.py`: blackout in ognuno dei momenti in cui un file viene sostituito. Gira anche nelle prove automatiche di GitHub.
- `test/prova_archivi.py`: espansione degli archivi già sul server (zip normali, con file sciolti, con un'altra cartella dentro, `.tzst`, zip rovinato, cartella già presente identica o diversa, consegne dentro le sessioni, nomi con lo spazio finale, Interrompi a metà).
- `test/prova_nuovi.py`: archivi nuovi letti una volta sola, archivio nuovo rovinato o con più cartelle, lavoro in parallelo, cache degli hash, sostituzione completa di una sessione già sul server, scritture a gruppi con Interrompi a metà di una cartella e di un archivio, nomi con spazio o punto finale (puliti in copia, cartella sporca già sul server rinominata, nomi che diventano uguali bloccati). Crea i dati da sola, gira anche nelle prove automatiche.

In locale, senza Docker:

```bash
SORGENTE=/percorso/dischi DESTINAZIONE=/percorso/share DATI=/tmp/dati python3.14 app/server.py
```

## Limiti
- **Rilettura:** il programma chiede di togliere ogni file dalla cache prima di rileggerlo, ma su `/mnt/user` (FUSE) la cache del filesystem sottostante può restare. La verifica garantisce che quanto scritto coincide con l'SSD; gli errori del disco li trova una verifica periodica del manifest.
- **Nessuna password:** la pagina è pensata per la rete di casa.
- **Formati:** gestisce solo `.tzst` e `.tar.zst`; gli altri archivi (`.zip`, `.rar`, `.7z`) vengono segnalati ma non toccati.
