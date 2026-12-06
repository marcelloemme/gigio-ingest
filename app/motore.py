"""Motore dell'ingest verificato: una cartella di un SSD (es. M1/1_wip) -> una cartella del server (es. documenti/1_wip).

Regole:
- l'SSD si legge soltanto: nessun file della sorgente viene aperto in scrittura;
- sul server tutto espanso: gli archivi .tzst / .tar.zst si scompattano al volo dall'SSD;
- nomi in Unicode NFC, roba di macOS esclusa;
- ogni file si scrive con un nome temporaneo, si rilegge e si confronta l'hash (BLAKE2b),
  e solo dopo prende il suo nome definitivo. Un errore lascia il server com'era;
- i file che esistono solo sul server non si toccano, salvo richiesta esplicita.
"""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
import os
import re
import shutil
import struct
import tarfile
import threading
import time
import unicodedata
import zipfile
import zlib
from collections import deque

try:
    from compression import zstd as _zstd  # Python 3.14+
except ImportError:  # pragma: no cover
    _zstd = None

CHUNK = 4 << 20
TOLLERANZA_DATA = 2.0  # secondi: exFAT, tar e XFS hanno precisioni diverse
ESCLUSI = {
    ".DS_Store", ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
    ".DocumentRevisions-V100", "__MACOSX", ".apdisk", "Thumbs.db", "desktop.ini",
    "$RECYCLE.BIN", "System Volume Information", ".gigio-ingest-incompleta",
}
RALLENTA = float(os.environ.get("RALLENTA", "0"))  # solo per le prove: pausa (s) ogni 4 MB
# Voci lavorate in parallelo. Un archivio zstd si decomprime su un solo core (~100 MB/s su CPU vecchie):
# più archivi insieme usano più core, finché non si arriva al limite della USB o dei dischi.
PARALLELI_ANALISI = max(1, int(os.environ.get("PARALLELI_ANALISI", "3")))
PARALLELI_COPIA = max(1, int(os.environ.get("PARALLELI_COPIA", "2")))
RAPPORTO_ARCHIVI = 1.6  # espanso / compresso, per le stime finché non c'è una misura vera
SUFF_TMP = ".gigio-ingest-tmp"
MARCATORE = ".gigio-ingest-incompleta"  # nella cartella di una sessione mentre la copia non è finita
SUFF_OLD = ".gigio-ingest-old"
# stati di una sessione che c'è già sul server: con la spunta, quella dell'SSD la sostituisce del tutto
SOSTITUZIONE = ("aggiornata", "conflitto", "da_completare")
# Scritture forzate sul disco a gruppi: un fsync per ogni file costava più della metà del tempo
# (dischi meccanici con parità). I file si scrivono e si verificano, poi un sync per tutto il gruppo,
# e solo dopo il giornale li segna come verificati e prendono il loro nome.
GRUPPO_BYTE = int(os.environ.get("GRUPPO_MB", "512")) * 1024 * 1024
GRUPPO_FILE = int(os.environ.get("GRUPPO_FILE", "400"))
RE_ARCHIVIO = re.compile(r"(?:\.tar\.zst|\.tar\.zstd|\.tzst)+$", re.I)
RE_ALTRI_ARCHIVI = re.compile(r"\.(zip|rar|7z|tar|tgz|tar\.gz|tar\.bz2|tar\.xz)$", re.I)
RE_ANNO = re.compile(r"\d{4}")
RE_ESPANDIBILE = re.compile(r"(?:\.zip|\.tar\.zst|\.tar\.zstd|\.tzst)+$", re.I)  # archivi da espandere sul server
PREF_TMP_ESP = ".gigio-espansione-"
RE_DATA = re.compile(r"^(\d{6})[_ ]")


class Annullato(Exception):
    pass


class ErroreIngest(Exception):
    pass


def nfc(s):
    return unicodedata.normalize("NFC", s)


def pulisci(nome):
    """Nome di file o cartella come va scritto sul server: accenti in forma NFC (come li scrive Linux)
    e senza spazi o punti in fondo. macOS li accetta, ma Samba non sa mostrarli al Mac e li
    storpia in nomi tipo «25189Q~8»; e due nomi uguali a parte lo spazio confondono i confronti."""
    n = nfc(nome).rstrip(" .")
    return n or "_"


def solo_pulizia(nome):
    """Vero se il nome cambia per lo spazio o il punto finale (non solo per la forma degli accenti)."""
    return pulisci(nome) != nfc(nome)


def trova_reale(base, rel):
    """Percorso reale sotto base di rel (nomi già puliti): il nome uguale, oppure l'unico nome che
    pulito diventa uguale (es. «sessione » con lo spazio finale). None se non c'è.
    Due nomi diversi che diventano uguali: errore, si sistemano a mano."""
    p = base
    for parte in [x for x in rel.split("/") if x]:
        try:
            with os.scandir(p) as it:
                trovati = [x.path for x in it if pulisci(x.name) == parte]
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not trovati:
            return None
        if len(trovati) > 1:
            nomi = ", ".join(f"«{os.path.basename(x)}»" for x in sorted(trovati))
            raise ErroreIngest(f"sul server ci sono {len(trovati)} nomi che diventano «{parte}» togliendo spazi e punti "
                               f"finali o normalizzando gli accenti ({nomi}): sistemali a mano, poi rifai l'analisi")
        p = trovati[0]
    return p


def da_escludere(nome):
    return nome in ESCLUSI or nome.startswith("._")


def is_residuo(nome):
    return nome.endswith(SUFF_TMP) or nome.endswith(SUFF_OLD)


def mb(n):
    if n >= 1e12:
        return f"{n / 1e12:.2f} TB"
    if n >= 1e9:
        return f"{n / 1e9:.1f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.0f} MB"
    return f"{n / 1e3:.0f} KB"


def durata(s):
    s = int(s)
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    if s >= 60:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s} s"


def scrivi_sul_disco():
    """Tutto quello che è ancora in RAM va sui dischi. Due volte: sulle share di Unraid (FUSE) il
    primo giro può passare dati al filesystem del disco dopo averlo già sincronizzato."""
    os.sync()
    os.sync()


def dimentica_cache(fd):
    """Toglie il file dalla cache della RAM, così la rilettura va al disco (dove si può)."""
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def hash_file(percorso, cb=None, annulla=None):
    h = hashlib.blake2b()
    fd = os.open(percorso, os.O_RDONLY)
    try:
        dimentica_cache(fd)
        with os.fdopen(fd, "rb", closefd=False) as f:
            while True:
                b = f.read(CHUNK)
                if not b:
                    break
                h.update(b)
                if cb:
                    cb(len(b))
                if annulla and annulla():
                    raise Annullato()
    finally:
        os.close(fd)
    return h.hexdigest()


def raggiungibile(p):
    """La cartella risponde? (un SSD scollegato dà errore anche se la cartella di montaggio c'è ancora)"""
    try:
        os.listdir(p)
        return True
    except OSError:
        return False


def nome_tmp(finale, suffisso):
    """Nome nascosto, corto e sempre uguale per lo stesso file finale (serve per riprendere)."""
    h = hashlib.sha1(finale.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return os.path.join(os.path.dirname(finale), f".gi{h}{suffisso}")


def sostituisci(tmp, finale, vecchio):
    """tmp -> finale. Se il finale esiste, prima si sposta da parte (vecchio): sulle share di Unraid
    rinominare sopra un file che sta su un altro disco lascerebbe un doppione."""
    if vecchio and os.path.lexists(finale) and not os.path.lexists(vecchio):
        os.rename(finale, vecchio)
    os.rename(tmp, finale)
    if vecchio and os.path.lexists(vecchio):
        os.unlink(vecchio)


class Giornale:
    """Diario delle operazioni sul server, sincronizzato sul disco riga per riga:
    dopo un blackout dice cosa era a metà."""

    def __init__(self, percorso):
        self.f = open(percorso, "a", encoding="utf-8")
        self.lock = threading.Lock()  # più sessioni si copiano insieme

    def scrivi(self, **rec):
        riga = json.dumps(rec, ensure_ascii=False) + "\n"
        with self.lock:
            self.f.write(riga)
            self.f.flush()
            os.fsync(self.f.fileno())

    def chiudi(self):
        self.f.close()


class CacheHash:
    """Hash già calcolati, per percorso + dimensione + data: un file che non è cambiato non si rilegge.
    File di testo in sola aggiunta (niente database: su /mnt/user, che è FUSE, SQLite dà problemi)."""

    def __init__(self, percorso):
        self.percorso = percorso
        self.lock = threading.Lock()
        self.d = {}
        righe = 0
        if os.path.exists(percorso):
            with open(percorso, encoding="utf-8") as f:
                for riga in f:
                    try:
                        k, h = json.loads(riga)
                    except ValueError:
                        continue  # riga troncata da un'interruzione
                    self.d[k] = h
                    righe += 1
        if righe > 2 * len(self.d) + 1000:  # troppe righe ripetute: si riscrive compatto
            with open(percorso + ".tmp", "w", encoding="utf-8") as f:
                for k, h in self.d.items():
                    f.write(json.dumps([k, h], ensure_ascii=False) + "\n")
            os.replace(percorso + ".tmp", percorso)
        self.f = open(percorso, "a", encoding="utf-8")

    @staticmethod
    def chiave(percorso, dim, mtime):
        return f"{nfc(percorso)}|{dim}|{mtime:.6f}"

    def get(self, k):
        with self.lock:
            return self.d.get(k)

    def metti(self, k, h):
        with self.lock:
            if self.d.get(k) == h:
                return
            self.d[k] = h
            self.f.write(json.dumps([k, h], ensure_ascii=False) + "\n")
            self.f.flush()


def sbircia_archivio(percorso):
    """Legge solo l'inizio di un archivio: il nome della cartella principale, o None se il primo
    file sta fuori da una cartella. Bastano pochi KB: non serve decomprimere tutto."""
    with FlussoArchivio(percorso, lambda n: None) as flusso:
        tf = tarfile.open(fileobj=flusso, mode="r|")
        for m in tf:
            parti = parti_sicure(m.name)
            if not parti or any(da_escludere(p) for p in parti):
                continue
            return parti[0] if (len(parti) >= 2 or m.isdir()) else None
    return None


def voci_zip(z):
    """Membri utili di uno zip: [(ZipInfo, parti NFC)], senza __MACOSX, ._* e .DS_Store."""
    out = []
    for zi in z.infolist():
        parti = parti_sicure(zi.filename)
        if not parti or any(da_escludere(p) for p in parti):
            continue
        out.append((zi, parti))
    return out


def cima_comune(percorsi, sono_cartelle):
    """Nome dell'unica cartella che contiene tutto, o None se i file stanno sciolti."""
    prime = {p[0] for p in percorsi}
    if len(prime) != 1:
        return None
    if all(len(p) >= 2 or d for p, d in zip(percorsi, sono_cartelle)):
        return prime.pop()
    return None


def mtime_zip(zi):
    """Data di modifica di un membro zip: dal campo esteso UT (UTC, al secondo) se c'è, altrimenti
    dalla data DOS (ora locale, ai 2 secondi)."""
    ex = zi.extra
    i = 0
    while i + 4 <= len(ex):
        tag, ln = struct.unpack("<HH", ex[i:i + 4])
        if tag == 0x5455 and ln >= 5 and ex[i + 4] & 1:
            return float(struct.unpack("<i", ex[i + 5:i + 9])[0])
        i += 4 + ln
    return time.mktime(zi.date_time + (0, 0, -1))


def parti_sicure(nome):
    """Percorso di un membro tar o zip -> lista di componenti puliti (vedi pulisci), rifiutando '..' e
    percorsi assoluti."""
    parti = [p for p in nome.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parti) or nome.startswith("/"):
        raise ErroreIngest(f"percorso non sicuro nell'archivio: {nome!r}")
    return [pulisci(p) for p in parti]


def controlla_pulizia(origine, rel, nome):
    """Per i membri di un archivio: due nomi diversi che puliti diventano uguali sono un errore (sul
    server ne resterebbe uno solo). Ritorna vero se il nome cambia per uno spazio o un punto finale."""
    parti = [p for p in nome.replace("\\", "/").split("/") if p not in ("", ".")]  # «./x/» e «x» sono lo stesso
    grezzo = "/".join(parti)
    prima = origine.setdefault(rel, grezzo)
    if prima != grezzo and nfc(prima) != nfc(grezzo):
        raise ErroreIngest(f"nell'archivio «{prima}» e «{grezzo}» diventano lo stesso nome togliendo spazi e punti finali: "
                           "rinominane uno e ricrea l'archivio")
    return any(solo_pulizia(p) for p in parti)


def indice_pulito(c):
    """Un indice in cache vale solo se i suoi nomi sono già puliti (quelli vecchi erano solo NFC)."""
    def ok(r):
        return all(pulisci(p) == p for p in r.split("/"))
    return (not c.get("cima") or ok(c["cima"])) and all(ok(r) for r in c.get("file", {})) and all(ok(r) for r in c.get("cartelle", []))


def scansiona(radice, sporchi=None):
    """Albero di una cartella: file {rel_pulito: (dim, mtime, percorso_reale)}, cartelle, residui, doppi.
    I percorsi relativi usano i nomi puliti (vedi pulisci). doppi: nomi diversi che puliti diventano
    uguali nella stessa cartella. Se c'è la lista sporchi, ci finiscono (percorso_reale, rel_pulito)
    dei nomi che puliti cambiano."""
    file, cartelle, residui, doppi = {}, set(), [], []
    pila = [("", radice)]
    while pila:
        rel, p = pila.pop()
        visti = set()
        with os.scandir(p) as it:
            for e in it:
                if da_escludere(e.name):
                    continue
                if is_residuo(e.name):
                    residui.append(e.path)
                    continue
                pulito = pulisci(e.name)
                r = f"{rel}/{pulito}" if rel else pulito
                if pulito in visti:
                    doppi.append(r)
                visti.add(pulito)
                if sporchi is not None and pulito != e.name:
                    sporchi.append((e.path, r))
                if e.is_dir(follow_symlinks=False):
                    cartelle.add(r)
                    pila.append((r, e.path))
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    file[r] = (st.st_size, st.st_mtime, e.path)
    return file, cartelle, residui, doppi


class _Contatore:
    def __init__(self, f, cb):
        self.f, self.cb = f, cb

    def read(self, n=-1):
        b = self.f.read(n)
        self.cb(len(b))
        return b

    def readinto(self, buf):
        n = self.f.readinto(buf)
        self.cb(n or 0)
        return n

    def readable(self):
        return True

    def close(self):
        self.f.close()


class FlussoArchivio:
    """Archivio .tzst letto dall'SSD e decompresso al volo; conta i byte compressi letti.
    Alla fine va svuotato fino in fondo: è lì che zstd controlla il checksum (XXH64)."""

    def __init__(self, percorso, cb):
        if _zstd is None:
            raise ErroreIngest("questo Python non ha compression.zstd (serve Python 3.14)")
        self.raw = open(percorso, "rb")
        self.z = _zstd.ZstdFile(_Contatore(self.raw, cb), mode="rb")

    def read(self, n=-1):
        try:
            return self.z.read(n)
        except Exception as ex:
            if _zstd and isinstance(ex, _zstd.ZstdError):
                raise ErroreIngest(f"archivio rovinato, la decompressione non torna ({ex}). "
                                   "Controlla l'altro SSD: lì la copia potrebbe essere sana") from ex
            raise

    def svuota(self):
        while self.read(CHUNK):
            pass

    def close(self):
        try:
            self.z.close()
        finally:
            self.raw.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class Stato:
    """Stato condiviso con la pagina web: fase, avanzamento, log verboso."""

    def __init__(self):
        self.lock = threading.Lock()
        self.righe = deque(maxlen=20000)
        self.n = 0
        self.fase = "pronto"  # pronto, analisi, riepilogo, copia, fine
        self.titolo = ""
        self.corrente = ""
        self.sotto = ""
        self.fatti = 0
        self.totale = 0
        self.scritti = 0  # copia: byte di file arrivati al loro posto, verificati
        self.da_scrivere = 0
        self.inizio = None
        self.campioni = deque(maxlen=120)
        self.annulla = False
        self.file_log = None

    def log(self, testo, livello="info"):
        with self.lock:
            self.n += 1
            riga = (self.n, time.time(), livello, testo)
            self.righe.append(riga)
            if self.file_log:
                t = time.strftime("%H:%M:%S", time.localtime(riga[1]))
                self.file_log.write(f"{t} [{livello}] {testo}\n")
                self.file_log.flush()

    def avanza(self, n):
        with self.lock:
            self.fatti += n
        if RALLENTA and n and self.fase == "copia":
            time.sleep(RALLENTA)

    def campiona(self):
        with self.lock:
            self.campioni.append((time.time(), self.fatti))

    def velocita(self):
        with self.lock:
            c = list(self.campioni)
        if len(c) < 2:
            return 0.0
        recenti = [x for x in c if x[0] >= c[-1][0] - 30] or c
        t0, f0 = recenti[0]
        t1, f1 = c[-1]
        return (f1 - f0) / (t1 - t0) if t1 > t0 else 0.0

    def istantanea(self, dal=0):
        v = self.velocita()
        with self.lock:
            righe = [r for r in self.righe if r[0] > dal]
            rimasti = max(self.totale - self.fatti, 0)
            trascorso = time.time() - self.inizio if self.inizio else 0
            if v <= 0 and trascorso > 5 and self.fatti:
                v = self.fatti / trascorso
            return {
                "fase": self.fase, "titolo": self.titolo, "corrente": self.corrente,
                "sotto": self.sotto, "fatti": self.fatti, "totale": self.totale,
                "scritti": self.scritti, "da_scrivere": self.da_scrivere,
                "velocita": v, "trascorso": trascorso,
                "eta": (rimasti / v) if v > 0 else None,
                "log": [{"n": r[0], "t": r[1], "l": r[2], "s": r[3]} for r in righe[-2000:]],
            }


class Motore:
    def __init__(self, sorgente, destinazione, dati):
        self.sorgente = sorgente  # dove Unassigned Devices monta gli SSD (/mnt/disks)
        self.server = destinazione  # le share del server (/mnt/user)
        self.src_rel = self.dst_rel = None  # cartelle scelte, relative alle due radici
        self.src_dir = self.dst_dir = None
        self.dati = dati
        for d in ("indici", "manifest", "rapporti", "giornale"):
            os.makedirs(os.path.join(dati, d), exist_ok=True)
        self.stato = Stato()
        self.analisi = None  # risultato pubblico
        self._interno = {}  # dati privati per elemento (percorsi reali, mappe)
        self.risultato = None
        self._thread = None
        self.disco = None
        self.rileggi = False  # analisi che ignora la cache degli archivi e li rilegge tutti
        self.cache_hash = CacheHash(os.path.join(dati, "hash.jsonl"))
        self._attivi = []  # voci in lavorazione in questo momento (analisi e copia lavorano in parallelo)
        self._fatte = 0
        self._lock_cartelle = threading.Lock()
        self._lock_manifest = threading.Lock()
        self._fermata = None
        self._scansioni = {}
        self.riprendibili = {}  # file finale -> file temporaneo già verificato (archivi), per la ripresa
        self.esp_rel = self.esp_dir = None  # espansione degli archivi già sul server
        self.esp_analisi = self.esp_risultato = None
        self._avanzi_esp = []
        self.ultimo_ripristino = None
        try:
            self.ripristina()
        except Exception as ex:  # pragma: no cover
            self.stato.log(f"Ripristino dopo l'interruzione non riuscito: {ex}", "errore")

    # ---------- ripresa dopo blackout, SSD scollegato, riavvio ----------
    def ripristina(self, silenzioso=False):
        """Legge i giornali rimasti: finisce le sostituzioni a metà, toglie i file scritti a metà,
        tiene i file già verificati degli archivi per riusarli alla ripresa."""
        cartella = os.path.join(self.dati, "giornale")
        nomi = sorted(x for x in os.listdir(cartella) if x.endswith(".jsonl"))
        if not nomi:
            return
        tmp_stato, commit, fatti = {}, {}, set()
        for nome in nomi:
            with open(os.path.join(cartella, nome), encoding="utf-8") as f:
                for riga in f:
                    try:
                        r = json.loads(riga)
                    except ValueError:
                        continue  # ultima riga troncata dal blackout
                    t = r.get("t")
                    if t == "inizio":
                        tmp_stato.setdefault(r["tmp"], r)
                    elif t == "ok":
                        tmp_stato[r["tmp"]] = r
                    elif t == "commit":
                        commit[r["tmp"]] = r
                    elif t == "fatto":
                        fatti.add(r["tmp"])
                    elif t == "scartato":
                        tmp_stato.pop(r["tmp"], None)
        completati = tolti = 0
        for tmp, r in commit.items():
            if tmp in fatti:
                continue
            fin, vecchio = r["fin"], r.get("old")
            if os.path.lexists(tmp):
                sostituisci(tmp, fin, vecchio)
            elif vecchio and os.path.lexists(vecchio):
                if os.path.lexists(fin):
                    os.unlink(vecchio)  # il nuovo è già al suo posto
                else:
                    os.rename(vecchio, fin)  # il nuovo non c'è: torna il vecchio
                    continue
            if os.path.isfile(fin) and os.path.getsize(fin) == r["size"]:
                with open(r["manifest"], "a", encoding="utf-8") as m:
                    riga_manifest(m, r["hash"], r["voce"])
                completati += 1
        pendenti = []
        for tmp, r in tmp_stato.items():
            if tmp in commit:
                continue
            if (r["t"] == "ok" and r.get("archivio") and os.path.isfile(tmp)
                    and os.path.getsize(tmp) == r["size"]):
                pendenti.append(r)
            elif os.path.lexists(tmp):
                os.unlink(tmp)
                tolti += 1
        nuovo = os.path.join(cartella, "ripresa.tmp")
        with open(nuovo, "w", encoding="utf-8") as f:
            for r in pendenti:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        for nome in nomi:
            os.unlink(os.path.join(cartella, nome))
        if pendenti:
            os.replace(nuovo, os.path.join(cartella, "00-ripresa.jsonl"))
        else:
            os.unlink(nuovo)
        self.riprendibili = {r["fin"]: r for r in pendenti}
        if not silenzioso and (completati or tolti or pendenti):
            parti = []
            if completati:
                parti.append("ho completato 1 sostituzione rimasta a metà" if completati == 1 else f"ho completato {completati} sostituzioni rimaste a metà")
            if tolti:
                parti.append("ho tolto 1 file scritto a metà" if tolti == 1 else f"ho tolto {tolti} file scritti a metà")
            if pendenti:
                parti.append("1 file già scritto e verificato è pronto per la ripresa" if len(pendenti) == 1 else f"{len(pendenti)} file già scritti e verificati sono pronti per la ripresa")
            self.ultimo_ripristino = "Ho trovato una copia interrotta: " + ", ".join(parti) + "."
            self.stato.log(self.ultimo_ripristino, "avviso")

    # ---------- dischi ----------
    def dischi(self):
        out = []
        if not os.path.isdir(self.sorgente):
            return out
        for e in sorted(os.scandir(self.sorgente), key=lambda e: e.name.lower()):
            if e.name.startswith(".") or not e.is_dir():
                continue
            wip = os.path.join(e.path, "1_wip")
            d = {"nome": e.name, "ha_wip": os.path.isdir(wip)}
            try:
                st = os.statvfs(e.path)
                d.update(totale=st.f_blocks * st.f_frsize, libero=st.f_bavail * st.f_frsize,
                         sola_lettura=bool(st.f_flag & os.ST_RDONLY))
            except OSError:
                pass
            if not d["ha_wip"] and d.get("totale", 0) < 2e9:
                continue  # partizioni di servizio (EFI e simili): non sono SSD di lavoro
            if d["ha_wip"]:
                anni, altre = [], []
                for x in sorted(os.scandir(wip), key=lambda x: x.name):
                    if da_escludere(x.name) or x.name.startswith("."):
                        continue
                    (anni if x.is_dir() and RE_ANNO.fullmatch(x.name) else altre).append(nfc(x.name))
                d.update(anni=anni, altre=altre)
            out.append(d)
        return out

    def server_ok(self):
        return os.path.isdir(self.server)

    @staticmethod
    def risolvi(radice, rel, serve_sotto=True):
        """Percorso scelto nella pagina -> percorso reale, sempre dentro la radice."""
        parti = [p for p in (rel or "").split("/") if p not in ("", ".")]
        if any(p == ".." for p in parti):
            raise ErroreIngest(f"percorso non valido: {rel}")
        if serve_sotto and not parti:
            raise ErroreIngest("scegli una cartella, non la radice")
        base = os.path.realpath(radice)
        p = os.path.realpath(os.path.join(base, *parti))
        if p != base and not p.startswith(base + os.sep):
            raise ErroreIngest(f"percorso fuori dalla radice: {rel}")
        return p, "/".join(parti)

    def sfoglia(self, quale, rel):
        radice = self.sorgente if quale == "sorgente" else self.server
        p, rel = self.risolvi(radice, rel, serve_sotto=False)
        cartelle = []
        if os.path.isdir(p):
            for e in sorted(os.scandir(p), key=lambda e: e.name.lower()):
                if e.name.startswith(".") or da_escludere(e.name) or not e.is_dir():
                    continue
                cartelle.append(nfc(e.name))
                if len(cartelle) >= 3000:
                    break
        return {"percorso": rel, "esiste": os.path.isdir(p), "cartelle": cartelle}

    def preferenze(self):
        try:
            with open(os.path.join(self.dati, "preferenze.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def occupato(self):
        return self._thread is not None and self._thread.is_alive()

    def _avvia(self, funzione, *args):
        if self.occupato():
            raise ErroreIngest("c'è già un lavoro in corso")
        self.stato.annulla = False
        self._thread = threading.Thread(target=funzione, args=args, daemon=True)
        self._thread.start()

    def _campionatore(self):
        while self.occupato():
            self.stato.campiona()
            time.sleep(1)

    def _apri_log(self, tipo):
        ora = time.strftime("%Y-%m-%d_%H%M")
        cartella = os.path.join(self.dati, "rapporti", f"{ora}_{tipo}_{self.disco}")
        os.makedirs(cartella, exist_ok=True)
        if self.stato.file_log:
            self.stato.file_log.close()
        self.stato.file_log = open(os.path.join(cartella, "log.txt"), "a", encoding="utf-8")
        return cartella

    def _inizia_fase(self, fase, titolo, totale):
        s = self.stato
        with s.lock:
            s.fase, s.titolo, s.totale, s.fatti = fase, titolo, totale, 0
            s.scritti = s.da_scrivere = 0
            s.inizio = time.time()
            s.campioni.clear()
            s.corrente = s.sotto = ""
        threading.Thread(target=self._campionatore, daemon=True).start()

    def _controlla(self):
        if self.stato.annulla:
            raise Annullato()

    def _mostra(self, rel, attiva, n_tot, parola):
        """Riga "in corso" della pagina: le voci aperte in questo momento."""
        s = self.stato
        with s.lock:
            if attiva:
                self._attivi.append(rel)
            else:
                if rel in self._attivi:
                    self._attivi.remove(rel)
                self._fatte += 1
            s.corrente = "  ·  ".join(self._attivi)
            insieme = f", {len(self._attivi)} insieme" if len(self._attivi) > 1 else ""
            s.sotto = f"{self._fatte} di {n_tot} {parola} finite{insieme}"

    def _hash(self, percorso, dim, mtime, avanza):
        """Hash di un file, dalla cache se il file non è cambiato (salvo «Rileggi tutto»)."""
        k = CacheHash.chiave(percorso, dim, mtime)
        if not self.rileggi:
            h = self.cache_hash.get(k)
            if h:
                avanza(dim)
                return h
        h = hash_file(percorso, avanza, lambda: self.stato.annulla)
        self.cache_hash.metti(k, h)
        return h

    # ---------- analisi ----------
    def avvia_analisi(self, sorgente_rel, dest_rel, rileggi=False):
        if self.occupato():
            raise ErroreIngest("c'è già un lavoro in corso")
        if not self.server_ok():
            raise ErroreIngest(f"non trovo {self.server}: l'array è avviato?")
        radice, sorgente_rel = self.risolvi(self.sorgente, sorgente_rel)
        dst, dest_rel = self.risolvi(self.server, dest_rel)
        if not os.path.isdir(radice):
            raise ErroreIngest(f"la cartella di partenza non esiste: {sorgente_rel}")
        if not os.path.isdir(dst):
            raise ErroreIngest(f"la cartella di arrivo non esiste: {dest_rel}")
        self.src_rel, self.src_dir, self.dst_rel, self.dst_dir = sorgente_rel, radice, dest_rel, dst
        self.ripristina()
        disco = sorgente_rel.split("/")[0]
        self.disco = re.sub(r"[^\w.-]+", "_", disco)
        with open(os.path.join(self.dati, "preferenze.json"), "w", encoding="utf-8") as f:
            json.dump({"sorgente": sorgente_rel, "destinazione": dest_rel}, f, ensure_ascii=False)
        self.analisi = None
        self.risultato = None
        self.rileggi = bool(rileggi)
        self._avvia(self._analizza, disco, radice)

    def _elementi_ssd(self, radice):
        """Sessioni dell'SSD: 1_wip/<anno>/<voce> e, fuori dagli anni, 1_wip/<voce>."""
        voci = []
        for e in sorted(os.scandir(radice), key=lambda e: e.name):
            if da_escludere(e.name) or e.name.startswith("."):
                continue
            if e.is_dir() and RE_ANNO.fullmatch(e.name):
                for c in sorted(os.scandir(e.path), key=lambda c: c.name):
                    if da_escludere(c.name) or c.name.startswith("."):
                        continue
                    voci.append((pulisci(e.name), c))
            else:
                voci.append(("", e))
        return voci

    def _indice_server(self):
        """Nomi in 1_wip del server (anno/voce e voci sciolte), per trovare zip e nomi simili."""
        idx = []
        for e in os.scandir(self.dst_dir):
            if da_escludere(e.name) or e.name.startswith("."):
                continue
            if e.is_dir() and RE_ANNO.fullmatch(e.name):
                for c in os.scandir(e.path):
                    if not da_escludere(c.name) and not c.name.startswith("."):
                        idx.append(f"{pulisci(e.name)}/{pulisci(c.name)}")
            else:
                idx.append(pulisci(e.name))
        return idx

    def _analizza(self, disco, radice):
        s = self.stato
        cartella = self._apri_log("analisi")
        try:
            voci = self._elementi_ssd(radice)
            self._inizia_fase("analisi", f"Analisi di {self.src_rel}", 0)
            s.log(f"Inizio l'analisi: {self.src_rel} ({len(voci)} voci) confrontato con {self.dst_rel} sul server. Solo lettura: non scrivo niente.")
            if self.rileggi:
                s.log("Rilettura completa: ignoro la cache e rileggo per intero ogni archivio che c'è anche sul server, "
                      "controllando il checksum zstd, e ricalcolo gli hash dei file. Così si scopre anche un archivio "
                      "che si è rovinato sull'SSD senza cambiare data né dimensione.", "avviso")
            # 1. giro veloce: per ogni voce, c'è già sul server? Solo le coincidenze vanno lette e confrontate.
            with s.lock:
                s.corrente, s.sotto = "Guardo quali voci ci sono già sul server…", ""
            self._scansioni = {}
            piani, totale = [], 0
            for anno, e in voci:
                self._controlla()
                rel = f"{anno}/{pulisci(e.name)}" if anno else pulisci(e.name)
                peso, info = self._prepara_voce(disco, anno, e, rel)
                piani.append((anno, e, rel, peso, info))
                totale += peso
            nuove = sum(1 for p in piani if p[4].get("rimandata"))
            if nuove:
                s.log(f"{nuove} archivi non hanno ancora una cartella sul server: sono sessioni nuove, non serve confrontarle. "
                      "Non li leggo adesso: li leggo una volta sola durante la copia, che controlla anche il loro checksum.")
            with s.lock:
                s.totale = totale
            idx_server = self._indice_server()
            # 2. lettura e confronto, più voci insieme
            self._attivi, self._fatte = [], 0

            def lavora(k):
                anno, e, rel, peso, info = piani[k]
                self._controlla()
                consumato = [0]

                def avanza(n):
                    consumato[0] += n
                    s.avanza(n)

                self._mostra(rel, True, len(piani), "voci")
                try:
                    el = self._analizza_voce(disco, anno, e, rel, idx_server, info, avanza)
                except Annullato:
                    raise
                except Exception as ex:  # una voce rotta non ferma le altre
                    el = {"rel": rel, "forma": "?", "stato": "errore", "avvisi": [f"errore durante l'analisi: {ex}"]}
                    s.log(f"{rel}: ERRORE {ex}", "errore")
                finally:
                    self._mostra(rel, False, len(piani), "voci")
                if peso > consumato[0]:
                    s.avanza(peso - consumato[0])  # la barra conta il lavoro previsto, anche quello che non è servito
                return el

            elementi = []
            with ThreadPoolExecutor(PARALLELI_ANALISI) as ex:
                futuri = [ex.submit(lavora, k) for k in range(len(piani))]
                try:
                    for f in futuri:
                        el = f.result()
                        el["id"] = len(elementi)
                        elementi.append(el)
                except Annullato:
                    s.annulla = True
                    for f in futuri:
                        f.cancel()
                    raise
            self._scansioni = {}
            self._controlla_destinazioni(elementi)
            self.analisi = self._riepilogo(disco, elementi)
            with open(os.path.join(cartella, "analisi.json"), "w", encoding="utf-8") as f:
                json.dump({"pubblico": self.analisi}, f, ensure_ascii=False, indent=1)
            r = self.analisi["conteggi"]
            s.log("Analisi finita: " + ", ".join(f"{k} {v}" for k, v in r.items() if v) + ".", "ok")
            with s.lock:
                s.fase = "riepilogo"
        except Annullato:
            s.log("Analisi interrotta.", "avviso")
            with s.lock:
                s.fase = "pronto"
        except Exception as ex:
            s.log(f"Analisi fallita: {ex}", "errore")
            with s.lock:
                s.fase = "pronto"

    def _chiave_indice(self, disco, e):
        st = e.stat()
        k = f"{disco}|{nfc(e.path)}|{st.st_size}|{st.st_mtime_ns}"
        return hashlib.sha1(k.encode()).hexdigest()

    def _prepara_voce(self, disco, anno, e, rel):
        """Giro veloce prima dell'analisi: quanto lavoro serve per questa voce (peso, in byte da leggere)
        e se è un archivio nuovo che non serve leggere adesso."""
        MB = 1 << 20
        try:
            if e.is_dir():
                reale = trova_reale(self.dst_dir, rel)
                if not reale or not os.path.isdir(reale):
                    return MB, {}
                sp = []
                sc = self._scansioni[e.path] = (*scansiona(e.path, sp), sp)
                # sul server c'è: nel caso peggiore si legge tutto da tutte e due le parti
                return MB + 2 * sum(v[0] for v in sc[0].values()), {}
            if e.is_file() and RE_ARCHIVIO.search(e.name):
                chiave = self._chiave_indice(disco, e)
                pc = os.path.join(self.dati, "indici", chiave + ".json")
                if not self.rileggi and os.path.exists(pc):
                    # elenco già in cache; se la sessione c'è sul server, nel caso peggiore si leggono i suoi file
                    try:
                        with open(pc, encoding="utf-8") as f:
                            c = json.load(f)
                        dest = f"{anno}/{c['cima']}" if anno and c.get("cima") else (c.get("cima") or "")
                        if dest and trova_reale(self.dst_dir, dest):
                            return MB + sum(v[0] for v in c["file"].values()), {}
                    except (OSError, ValueError, KeyError):
                        pass
                    return MB, {}
                if os.path.exists(os.path.join(self.dati, "indici", chiave + ".leggi")):
                    return e.stat().st_size, {}  # la copia non è riuscita (rovinato, più cartelle): va letto per intero
                cima = sbircia_archivio(e.path)
                if cima:
                    dest = f"{anno}/{cima}" if anno else cima
                    if not trova_reale(self.dst_dir, dest):
                        return MB, {"rimandata": True, "cima": cima, "chiave": chiave}
                return e.stat().st_size, {}
        except Annullato:
            raise
        except Exception as ex:
            return MB, {"errore": str(ex)}
        return MB, {}

    def _analizza_voce(self, disco, anno, e, rel, idx_server, info, avanza):
        s = self.stato
        nome = pulisci(e.name)
        el = {"rel": rel, "avvisi": [], "simili": []}
        sistemati_ssd = [nfc(e.name)] if solo_pulizia(e.name) else []
        interno = {"percorso": e.path}
        if info.get("errore"):
            raise ErroreIngest(info["errore"])
        if e.is_dir():
            el["forma"] = "cartella"
            sc = self._scansioni.get(e.path)
            if not sc:
                sp = []
                sc = (*scansiona(e.path, sp), sp)
            src, src_dirs, residui_src, doppi, sp = sc
            if doppi:
                el.update(stato="errore", n_file=len(src), dim_sorgente=sum(v[0] for v in src.values()))
                el["avvisi"].append(f"sull'SSD {len(doppi)} nomi diventano uguali togliendo spazi e punti finali o "
                                    f"normalizzando gli accenti (es. {', '.join(doppi[:3])}): sul server ne resterebbe uno solo. "
                                    "Rinominali sull'SSD e rifai l'analisi")
                return el
            sistemati_ssd += [os.path.relpath(pr, e.path) for pr, _ in sp if solo_pulizia(os.path.basename(pr))]
            dest = rel
            el["dim_sorgente"] = sum(v[0] for v in src.values())
        elif e.is_file() and RE_ARCHIVIO.search(e.name):
            el["forma"] = "archivio"
            el["dim_sorgente"] = e.stat().st_size
            cima = info.get("cima")
            if info.get("rimandata") and not trova_reale(self.dst_dir, f"{anno}/{cima}" if anno else cima):
                # sessione nuova: il contenuto si legge (una volta sola) durante la copia
                src, src_dirs, interno["hash_src"] = {}, set(), {}
                el["lettura_rimandata"] = True
                interno["chiave_indice"] = info["chiave"]
            else:
                src, src_dirs, cima, interno["hash_src"], puliti = self._leggi_indice(disco, e, rel, avanza)
                sistemati_ssd += puliti
            if cima:
                dest = f"{anno}/{cima}" if anno else cima
                stelo = pulisci(RE_ARCHIVIO.sub("", e.name))
                if cima != stelo:
                    el["avvisi"].append(f"il nome dell'archivio ({stelo}) è diverso dalla cartella che contiene ({cima}): uso {cima}")
            else:
                stelo = pulisci(RE_ARCHIVIO.sub("", e.name))
                dest = f"{anno}/{stelo}" if anno else stelo
                el["avvisi"].append("l'archivio non contiene un'unica cartella: estraggo il contenuto in una cartella con il nome dell'archivio")
            interno["cima"] = cima
        elif e.is_file() and RE_ALTRI_ARCHIVI.search(e.name):
            el.update(forma="altro archivio", stato="errore", dim_sorgente=e.stat().st_size)
            el["avvisi"].append("formato di archivio non gestito (solo .tzst / .tar.zst): copialo a mano o comprimilo in .tzst")
            return el
        elif e.is_file():
            # file sciolto in 1_wip/<anno>/: si copia così com'è
            el["forma"] = "file"
            st = e.stat()
            src = {nome: (st.st_size, st.st_mtime, e.path)}
            src_dirs = set()
            dest = anno
            el["dim_sorgente"] = st.st_size
        else:
            el.update(forma="?", stato="errore")
            el["avvisi"].append("tipo di voce non riconosciuto (link?)")
            return el

        el["dest"] = dest
        el["n_file"] = len(src)
        el["byte_espansi"] = sum(v[0] for v in src.values())
        dest_dir = os.path.join(self.dst_dir, dest) if dest else self.dst_dir
        interno.update(src=src, src_dirs=src_dirs, dest_dir=dest_dir)

        # Stato sul server. Nomi «sporchi» (spazio o punto finale, accenti NFD): si riconoscono come la
        # stessa cosa e, con la spunta, si rinominano; così non nasce una seconda cartella accanto.
        sporchi = []
        if el["forma"] == "file":
            pulito = os.path.join(dest_dir, nome)
            p = trova_reale(self.dst_dir, f"{dest}/{nome}" if dest else nome)
            dst = {}
            if p and os.path.isfile(p):
                st = os.stat(p)
                dst[nome] = (st.st_size, st.st_mtime, p)
                if p != pulito:
                    sporchi.append((p, nome))
            residui = []
            esiste = bool(dst)
            reale = dest_dir
        else:
            reale = trova_reale(self.dst_dir, dest) if dest else self.dst_dir
            esiste = bool(reale) and os.path.isdir(reale)
            dst, _, residui, doppi_srv = scansiona(reale, sporchi) if esiste else ({}, set(), [], [])
            if doppi_srv:
                el["stato"] = "errore"
                el["avvisi"].append(f"sul server, in {dest}, {len(doppi_srv)} nomi diventano uguali togliendo spazi e punti "
                                    f"finali o normalizzando gli accenti (es. {', '.join(doppi_srv[:3])}): sistemali a mano e rifai l'analisi")
                return el
            if esiste and reale != dest_dir:
                sporchi.append((reale, ""))  # la cartella della sessione, per ultima
        # dal più profondo al meno profondo: ogni rinomina lascia validi i percorsi che restano
        sporchi.sort(key=lambda x: -x[0].count(os.sep))
        interno["sporchi"] = sporchi
        if sporchi:
            el["avvisi"].append(f"sul server {len(sporchi)} nomi finiscono con uno spazio o un punto, o hanno gli accenti "
                                "nella forma di macOS (dal Mac via SMB si vedono storpiati, tipo «25189Q~8»): "
                                "se la spunti, li rinomino come sull'SSD")
        el["da_rinominare"] = [f"{os.path.relpath(pr, self.dst_dir)} → {os.path.join(dest, r) if r else dest}" for pr, r in sporchi]
        if sistemati_ssd:
            el["avvisi"].append(f"{len(sistemati_ssd)} nomi sull'SSD finiscono con uno spazio o un punto "
                                f"(es. «{sistemati_ssd[0]}»): sul server li scrivo senza, così dal Mac via SMB si leggono bene")
        interno["dst"] = dst
        pronti = {r["tmp"] for r in self.riprendibili.values()}
        riusabili = [p for p in residui if p in pronti]
        altri = [p for p in residui if p not in pronti]
        interno["residui"] = altri
        incompleta = bool(esiste and el["forma"] != "file" and os.path.exists(os.path.join(reale, MARCATORE)))
        if incompleta:
            el["avvisi"].append("una copia precedente di questa sessione si è interrotta: i file già copiati e verificati sono a posto, copio solo quello che manca")
        if riusabili:
            el["avvisi"].append(f"{len(riusabili)} file già scritti e verificati in una copia interrotta: alla ripresa non si riscrivono")
        if [p for p in altri if p.endswith(SUFF_TMP)]:
            el["avvisi"].append("file temporanei di una copia interrotta: li tolgo quando copio questa sessione")
        if [p for p in altri if p.endswith(SUFF_OLD)]:
            el["avvisi"].append(f"file *{SUFF_OLD} rimasti da una sostituzione interrotta: controllali a mano")

        # .zip della stessa sessione sul server, e sessioni con la stessa data
        dnome = dest.split("/")[-1] if dest else ""
        zip_server = [x for x in idx_server if x.lower() in (f"{dest}.zip".lower(),)]
        m = RE_DATA.match(dnome)
        if m and el["forma"] != "file":
            for x in idx_server:
                ultimo = x.split("/")[-1]
                if ultimo.startswith(m.group(1)) and x != dest and x not in zip_server:
                    el["simili"].append(x)

        # Confronto
        hash_src = interno.get("hash_src", {})
        conf = self._confronta(src, dst, hash_src, el, interno, avanza)
        el.update(conf)
        if not esiste and zip_server:
            el["stato"] = "zip_server"
            el["avvisi"].append(f"sul server questa sessione è ancora compressa: {zip_server[0]}. Prima si espande lo zip, poi si confronta")
        elif not esiste:
            el["stato"] = "nuova"
            if el["simili"]:
                el["avvisi"].append("sul server c'è una sessione con la stessa data e un altro nome (versione vecchia?): " + ", ".join(el["simili"][:3]))
        elif el["recenti_server"]:
            el["stato"] = "conflitto"
        elif incompleta:
            el["stato"] = "da_completare"
        elif el["nuovi"] or el["cambiati"] or el["solo_server"] or sporchi:
            el["stato"] = "aggiornata"  # anche solo pulita sull'SSD: con la spunta il server diventa uguale
        else:
            el["stato"] = "identica"
        el["byte_da_scrivere"] = sum(src[r][0] for r in el["nuovi"] + el["cambiati"])
        el["byte_solo_server"] = sum(dst[r][0] for r in el["solo_server"])
        if el.get("lettura_rimandata"):
            # contenuto ancora da leggere: dimensione stimata dal rapporto di compressione degli archivi già copiati
            el["stimato"] = True
            el["byte_espansi"] = el["byte_da_scrivere"] = int(el["dim_sorgente"] * self._velocita_note().get("rapporto_archivi", RAPPORTO_ARCHIVI))
            if el["stato"] == "nuova":
                el["avvisi"].append("sessione nuova: il contenuto lo leggo durante la copia (numero di file e dimensione sono stimati)")
        # versione dell'SSD forse alleggerita: file più piccoli che sul server, o file che sull'SSD non ci sono
        el["piu_piccoli"] = [r for r in el["cambiati"] if src[r][0] < dst[r][0]]
        if el["stato"] in ("aggiornata", "da_completare") and (el["piu_piccoli"] or el["solo_server"]):
            el["da_controllare"] = True
            parti = []
            if el["piu_piccoli"]:
                parti.append(f"{len(el['piu_piccoli'])} file sono più piccoli che sul server")
            if el["solo_server"]:
                parti.append(f"{len(el['solo_server'])} file ({mb(el['byte_solo_server'])}) ci sono solo sul server")
            el["avvisi"].append("versione dell'SSD alleggerita o riorganizzata: " + " e ".join(parti)
                                + ". Se la spunti, la sessione sul server diventa uguale a quella dell'SSD: i file più grandi"
                                " vengono sovrascritti e quelli che ci sono solo sul server eliminati. Non la spunto da sola")
        self._interno[rel] = interno
        s.log(self._frase_voce(el), "ok" if el["stato"] in ("identica",) else "info")
        return el

    def _frase_voce(self, el):
        f = {"nuova": "nuova, non c'è sul server", "identica": "identica a quella del server",
             "aggiornata": "aggiornata sull'SSD", "da_completare": "copia interrotta, da completare", "conflitto": "CONFLITTO: sul server ci sono file più recenti",
             "zip_server": "sul server è ancora .zip"}[el["stato"]]
        extra = []
        if el["stato"] != "nuova":
            for k, n in (("nuovi", "file nuovi"), ("cambiati", "cambiati"), ("recenti_server", "più recenti sul server"),
                         ("solo_server", "solo sul server")):
                if el[k]:
                    extra.append(f"{len(el[k])} {n}")
            if el.get("uguali_contenuto"):
                extra.append(f"{el['uguali_contenuto']} uguali nel contenuto ma con data diversa")
            if el.get("da_rinominare"):
                extra.append(f"{len(el['da_rinominare'])} nomi da sistemare sul server")
        return f"{el['rel']} ({el['forma']}, {el['n_file']} file, {mb(el['byte_espansi'])}): {f}" + (f" — {', '.join(extra)}" if extra else "")

    def _confronta(self, src, dst, hash_src, el, interno, avanza):
        nuovi, cambiati, recenti, uguali, uguali_cont, dubbi = [], [], [], 0, 0, []
        for r, (dim, mt, _) in sorted(src.items()):
            d = dst.get(r)
            if d is None:
                nuovi.append(r)
            elif d[0] == dim and abs(d[1] - mt) <= TOLLERANZA_DATA:
                uguali += 1
            elif d[0] == dim:
                dubbi.append(r)  # stessa dimensione, data diversa: decide il contenuto
            elif d[1] > mt + TOLLERANZA_DATA:
                recenti.append(r)
            else:
                cambiati.append(r)
        if dubbi:
            hs = {r: hash_src[r] for r in dubbi if r in hash_src}
            lato_ssd = [r for r in dubbi if r not in hs] if el["forma"] in ("cartella", "file") else []
            lato_server = [r for r in dubbi if r in hs or r in lato_ssd]
            hd = {}

            def calcola(lista, mappa, out):
                for r in lista:
                    dim, mt, p = mappa[r]
                    out[r] = self._hash(p, dim, mt, avanza)

            # SSD e server si leggono insieme: due dischi diversi, due core
            with ThreadPoolExecutor(2) as ex:
                f1 = ex.submit(calcola, lato_ssd, src, hs)
                f2 = ex.submit(calcola, lato_server, dst, hd)
                f1.result()
                f2.result()
            for r in dubbi:
                if hs.get(r) is not None and hs[r] == hd.get(r):
                    uguali_cont += 1
                elif dst[r][1] > src[r][1] + TOLLERANZA_DATA:
                    recenti.append(r)
                else:
                    cambiati.append(r)
            recenti.sort()
            cambiati.sort()
        solo = sorted(r for r in dst if r not in src) if el["forma"] != "file" else []
        return {"nuovi": nuovi, "cambiati": cambiati, "recenti_server": recenti,
                "solo_server": solo, "uguali": uguali, "uguali_contenuto": uguali_cont}

    def _leggi_indice(self, disco, e, rel, avanza):
        """Elenco dei file dentro un .tzst: dalla cache se l'archivio non è cambiato, altrimenti
        lettura completa (decompressione al volo). Calcola anche l'hash dei file che hanno la
        stessa dimensione ma una data diversa rispetto al server, così il confronto è sul contenuto."""
        s = self.stato
        chiave = self._chiave_indice(disco, e)
        pc = os.path.join(self.dati, "indici", chiave + ".json")
        anno = rel.rsplit("/", 1)[0] if "/" in rel else ""
        c = None
        if os.path.exists(pc) and not self.rileggi:
            with open(pc, encoding="utf-8") as f:
                c = json.load(f)
            if not indice_pulito(c):
                c = None  # scritto prima della pulizia dei nomi, con nomi che ora cambiano: si rilegge
        if c is not None and not self.rileggi:
            src = {k: (v[0], v[1], None) for k, v in c["file"].items()}
            interno_hash = c.get("hash", {})
            cima = c.get("cima")
            # servono hash che non abbiamo? allora si rilegge
            dest_dir = trova_reale(self.dst_dir, f"{anno}/{cima}" if anno else cima) if cima else None
            mancano = False
            if dest_dir and os.path.isdir(dest_dir):
                dst, _, _, _ = scansiona(dest_dir)
                for r, (dim, mt, _) in src.items():
                    d = dst.get(r)
                    if d and d[0] == dim and abs(d[1] - mt) > TOLLERANZA_DATA and r not in interno_hash:
                        mancano = True
                        break
            if not mancano:
                s.log(f"{rel}: elenco dei file dalla cache (archivio non cambiato dall'ultima lettura)")
                return src, set(c.get("cartelle", [])), cima, interno_hash, c.get("puliti", [])
        s.log(f"{rel}: leggo l'archivio per intero ({mb(e.stat().st_size)})…")
        t0 = time.time()
        file, cartelle, hashes = {}, set(), {}
        cima_tent, cime = None, set()
        dst_cache, origine, puliti = {}, {}, []

        def dst_per(cima):
            if cima not in dst_cache:
                dd = trova_reale(self.dst_dir, f"{anno}/{cima}" if anno else cima)
                dst_cache[cima] = scansiona(dd)[0] if dd and os.path.isdir(dd) else {}
            return dst_cache[cima]

        try:
            with FlussoArchivio(e.path, avanza) as flusso:
                tf = tarfile.open(fileobj=flusso, mode="r|")
                for m in tf:
                    self._controlla()
                    parti = parti_sicure(m.name)
                    if not parti or any(da_escludere(p) for p in parti):
                        continue
                    cime.add(parti[0])
                    if cima_tent is None:
                        cima_tent = parti[0]
                    rel_m = "/".join(parti)
                    if controlla_pulizia(origine, rel_m, m.name):
                        puliti.append(m.name)
                    if m.isdir():
                        cartelle.add(rel_m)
                        continue
                    if not m.isfile():
                        continue
                    file[rel_m] = (m.size, float(m.mtime))
                    if len(parti) > 1:
                        d = dst_per(parti[0]).get("/".join(parti[1:]))
                        if d and d[0] == m.size and abs(d[1] - m.mtime) > TOLLERANZA_DATA:
                            h = hashlib.blake2b()
                            fo = tf.extractfile(m)
                            while True:
                                b = fo.read(CHUNK)
                                if not b:
                                    break
                                h.update(b)
                            hashes[rel_m] = h.hexdigest()
                flusso.svuota()
        except (ErroreIngest, tarfile.TarError):  # archivio rovinato (non: SSD scollegato o interruzione)
            if os.path.exists(pc):
                os.unlink(pc)  # l'indice vecchio non vale più: alla prossima analisi l'archivio si rilegge
            raise
        un_cima = len(cime) == 1 and all("/" in k for k in file)
        cima = cima_tent if un_cima else None
        if cima:
            nf = {k.split("/", 1)[1]: v for k, v in file.items()}
            nh = {k.split("/", 1)[1]: v for k, v in hashes.items()}
            nc = sorted(k.split("/", 1)[1] for k in cartelle if "/" in k)
        else:
            nf, nh, nc = file, {}, sorted(cartelle)
        with open(pc + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"archivio": rel, "cima": cima, "file": nf, "cartelle": nc, "hash": nh, "puliti": puliti}, f, ensure_ascii=False)
        os.replace(pc + ".tmp", pc)
        dt = time.time() - t0
        s.log(f"{rel}: archivio letto in {durata(dt)} ({mb(e.stat().st_size / max(dt, 0.001))}/s), checksum zstd corretto, {len(nf)} file")
        return {k: (v[0], v[1], None) for k, v in nf.items()}, set(nc), cima, nh, puliti

    def _rinomina_sporchi(self, e, it, manifest_p):
        """Nomi del server con spazio o punto finale (o accenti NFD): prendono il nome pulito, dal più
        profondo alla cartella della sessione. Non si sovrascrive niente: se il nome pulito c'è già, ci si
        ferma. L'elenco resta accanto al manifest (…rinominati) e nel log."""
        s = self.stato
        elenco = (manifest_p[:-3] if manifest_p.endswith(".b2") else manifest_p) + ".rinominati"
        n = 0
        for reale, _ in it["sporchi"]:
            self._controlla()
            if not os.path.lexists(reale):
                continue
            nuovo = os.path.join(os.path.dirname(reale), pulisci(os.path.basename(reale)))
            if os.path.lexists(nuovo):
                raise ErroreIngest(f"non posso rinominare «{os.path.relpath(reale, self.dst_dir)}»: "
                                   f"c'è già «{os.path.relpath(nuovo, self.dst_dir)}». Sistemalo a mano e rifai l'analisi")
            with self._lock_manifest:
                with open(elenco, "a", encoding="utf-8") as f:
                    f.write(f"{os.path.relpath(reale, self.dst_dir)}\t{os.path.relpath(nuovo, self.dst_dir)}\t"
                            f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                    f.flush()
                    os.fsync(f.fileno())
            os.rename(reale, nuovo)
            n += 1
            s.log(f"  rinominato sul server: «{os.path.relpath(reale, self.dst_dir)}» → «{os.path.basename(nuovo)}»", "avviso")
        if n:
            scrivi_sul_disco()
        if e["forma"] != "file" and os.path.isdir(it["dest_dir"]):
            # i percorsi reali sono cambiati: si rilegge la cartella (per eliminare i file solo sul server
            # e i temporanei servono i nomi nuovi)
            dst, _, residui, _ = scansiona(it["dest_dir"])
            it["dst"], it["residui"] = dst, residui
        elif e["forma"] == "file":
            it["dst"] = {r: (v[0], v[1], os.path.join(it["dest_dir"], r)) for r, v in it["dst"].items()}
        it["sporchi"] = []
        return n

    def _elimina_solo_server(self, e, it, manifest_p, voce_manifest, fatti):
        """File che ci sono solo sul server: si eliminano, salvo quelli cambiati dopo l'analisi.
        L'elenco resta accanto al manifest (…eliminati) e nel log."""
        s = self.stato
        fatti.setdefault("eliminati", 0)
        fatti.setdefault("byte_eliminati", 0)
        elenco = manifest_p[:-3] + ".eliminati" if manifest_p.endswith(".b2") else manifest_p + ".eliminati"
        s.log(f"  la versione dell'SSD sostituisce quella del server: elimino {len(e['solo_server'])} file che sull'SSD non ci sono", "avviso")
        for r in e["solo_server"]:
            self._controlla()
            dim, mt, p = it["dst"][r]
            try:
                st = os.stat(p)
            except FileNotFoundError:
                continue
            if st.st_size != dim or abs(st.st_mtime - mt) > 0.001:
                s.log(f"  NON elimino {r}: sul server è cambiato dopo l'analisi", "avviso")
                continue
            with self._lock_manifest:
                with open(elenco, "a", encoding="utf-8") as f:
                    f.write(f"{voce_manifest(r)}\t{dim}\t{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                    f.flush()
                    os.fsync(f.fileno())
            os.unlink(p)
            fatti["eliminati"] += 1
            fatti["byte_eliminati"] += dim
            s.log(f"  eliminato (c'era solo sul server) {r} ({mb(dim)})", "avviso")
        return fatti["eliminati"]

    def _salva_indice(self, chiave, rel, cima, file, cartelle, dim_compresso):
        """Dopo la copia di un archivio nuovo: il suo elenco va nella cache, così alla prossima analisi
        risulta «identico» senza rileggerlo. Aggiorna anche il rapporto di compressione per le stime."""
        _salva_indice_su_file(os.path.join(self.dati, "indici", chiave + ".json"),
                              {"archivio": rel, "cima": cima, "file": file, "cartelle": sorted(cartelle), "hash": {}})
        espansi = sum(v[0] for v in file.values())
        if espansi and dim_compresso:
            with self._lock_manifest:
                v = self._velocita_note()
                v.pop("misurate", None)
                vecchio = v.get("rapporto_archivi")
                nuovo = espansi / dim_compresso
                v["rapporto_archivi"] = nuovo if vecchio is None else 0.7 * vecchio + 0.3 * nuovo
                with open(os.path.join(self.dati, "velocita.json"), "w") as f:
                    json.dump(v, f)

    def _controlla_destinazioni(self, elementi):
        visti = {}
        for el in elementi:
            if el.get("stato") == "errore" or el.get("forma") == "file":
                continue
            d = el.get("dest", "").lower()
            if d in visti:
                for x in (el, visti[d]):
                    x["stato"] = "errore"
                    x["avvisi"].append(f"due voci dell'SSD finirebbero nella stessa cartella del server: {el['dest']}")
            else:
                visti[d] = el

    def _riepilogo(self, disco, elementi):
        conteggi = {k: 0 for k in ("nuova", "da_completare", "aggiornata", "identica", "conflitto", "zip_server", "errore")}
        for el in elementi:
            for k in ("nuovi", "cambiati", "recenti_server", "solo_server", "avvisi", "simili"):
                el.setdefault(k, [])
            for k in ("n_file", "byte_espansi", "byte_da_scrivere", "dim_sorgente", "uguali", "uguali_contenuto"):
                el.setdefault(k, 0)
            el.setdefault("dest", "")
            conteggi[el["stato"]] = conteggi.get(el["stato"], 0) + 1
            el.setdefault("piu_piccoli", [])
            el["selezionata"] = el["stato"] in ("nuova", "aggiornata", "da_completare") and not el.get("da_controllare")
            el["selezionabile"] = el["stato"] in ("nuova", "aggiornata", "da_completare", "conflitto")
        st = os.statvfs(self.dst_dir)
        return {
            "disco": disco, "sorgente": self.src_rel, "destinazione": self.dst_rel, "quando": time.time(), "elementi": elementi, "conteggi": conteggi,
            "libero_server": st.f_bavail * st.f_frsize, "velocita": {**self._velocita_note(), "paralleli_copia": PARALLELI_COPIA},
        }

    def _velocita_note(self):
        p = os.path.join(self.dati, "velocita.json")
        v = {"lettura_archivi": 250e6, "scrittura": 120e6, "verifica": 150e6, "misurate": False}
        if os.path.exists(p):
            try:
                with open(p) as f:
                    v.update(json.load(f), misurate=True)
            except (OSError, ValueError):
                pass
        return v

    # ---------- copia ----------
    def avvia_copia(self, scelte):
        """scelte: {rel: {}}; si copiano solo voci analizzate e selezionabili.
        Una sessione che c'è già sul server, se spuntata, viene sostituita del tutto da quella dell'SSD:
        dopo la copia verificata si eliminano i file che ci sono solo sul server."""
        if not self.analisi:
            raise ErroreIngest("prima serve un'analisi")
        el = {e["rel"]: e for e in self.analisi["elementi"]}
        lista = []
        for rel, opz in scelte.items():
            e = el.get(rel)
            if not e or not e.get("selezionabile"):
                raise ErroreIngest(f"voce non copiabile: {rel}")
            lista.append((e, opz or {}))
        if not lista:
            raise ErroreIngest("nessuna sessione selezionata")
        self.risultato = None
        self._avvia(self._copia, lista)

    def _copia(self, lista):
        s = self.stato
        cartella = self._apri_log("copia")
        ora = time.strftime("%Y-%m-%d_%H%M%S")
        manifest_p = os.path.join(self.dati, "manifest", f"{ora[:15]}_{self.disco}.b2")
        giornale = Giornale(os.path.join(self.dati, "giornale", f"{ora}.jsonl"))
        esiti, fermata = [], None
        # unità di lavoro: byte letti dall'SSD (compressi, per gli archivi) + byte riletti in verifica
        totale = 0
        for e, opz in lista:
            scritti = e["byte_da_scrivere"] + (sum(self._interno[e["rel"]]["src"][r][0] for r in e["recenti_server"]) if e["stato"] == "conflitto" else 0)
            totale += (e["dim_sorgente"] if e["forma"] == "archivio" else scritti) + scritti
        self._inizia_fase("copia", f"Copia da {self.src_rel}", totale)
        s.da_scrivere = sum(e["byte_da_scrivere"] for e, _ in lista)
        s.log(f"Inizio la copia: {len(lista)} sessioni. Ogni file si scrive con un nome temporaneo, si rilegge dal disco "
              f"e si confronta l'hash; solo allora prende il suo nome definitivo. Se salta la corrente o si scollega l'SSD, "
              f"quello che è già a posto resta a posto e alla ripresa si continua da lì.")
        t_scr = t_ver = 0.0
        b_tot = 0
        self._attivi, self._fatte, self._fermata = [], 0, None
        if len(lista) > 1 and PARALLELI_COPIA > 1:
            s.log(f"Copio fino a {min(PARALLELI_COPIA, len(lista))} sessioni insieme.")
        with open(manifest_p, "a", encoding="utf-8") as manifest:

            def lavora(i, e, opz):
                if s.annulla:
                    return {"rel": e["rel"], "esito": "non eseguita"}
                fatti = {"file": 0, "byte": 0}
                t0 = time.time()
                self._mostra(e["rel"], True, len(lista), "sessioni")
                try:
                    st = self._copia_voce(e, opz, manifest, manifest_p, giornale, i, len(lista), fatti)
                    return {"rel": e["rel"], "esito": "ok", **st, "secondi": time.time() - t0}
                except Annullato:
                    if not self._fermata:
                        s.log(f"{e['rel']}: interrotta. I file già copiati e verificati restano: con una nuova analisi la sessione "
                              f"risulta «da completare» e si riprende da lì.", "avviso")
                    return {"rel": e["rel"], "esito": "interrotta", **fatti}
                except Exception as ex:
                    fermata = "ssd" if not raggiungibile(self.src_dir) else "server" if not raggiungibile(self.dst_dir) else None
                    if fermata:
                        with s.lock:
                            prima = self._fermata is None
                            if prima:
                                self._fermata = fermata
                        if prima:
                            s.annulla = True  # ferma anche le altre sessioni in corso
                            s.log(("L'SSD non risponde più (scollegato?)." if fermata == "ssd" else "La cartella di arrivo sul server non risponde più.")
                                  + " Mi fermo. I file già copiati e verificati restano: ricollega, rimonta e fai una nuova analisi per riprendere.", "errore")
                    else:
                        s.log(f"{e['rel']}: ERRORE — {ex}", "errore")
                    return {"rel": e["rel"], "esito": "errore", "motivo": str(ex), **fatti}
                finally:
                    self._mostra(e["rel"], False, len(lista), "sessioni")

            with ThreadPoolExecutor(PARALLELI_COPIA) as ex:
                futuri = [ex.submit(lavora, i, e, opz) for i, (e, opz) in enumerate(lista, 1)]
                for f in futuri:
                    x = f.result()
                    esiti.append(x)
                    if x["esito"] == "ok":
                        t_scr += x["t_scrittura"]
                        t_ver += x["t_verifica"]
                        b_tot += x["byte"]
        fermata = self._fermata
        giornale.chiudi()
        self.ripristina(silenzioso=True)  # chiude il giornale: restano solo i file pronti per una ripresa
        if b_tot and t_scr and t_ver:
            v = self._velocita_note()
            # scrittura e verifica: per sessione; copia: byte scritti per secondo, con tutte le sessioni insieme
            v.update(scrittura=b_tot / t_scr, verifica=b_tot / t_ver, copia=b_tot / max(time.time() - s.inizio, 1),
                     paralleli=PARALLELI_COPIA)
            v.pop("misurate", None)
            with open(os.path.join(self.dati, "velocita.json"), "w") as f:
                json.dump(v, f)
        ok = [x["rel"] for x in esiti if x["esito"] == "ok"]
        identiche = [x["rel"] for x in self.analisi["elementi"] if x["stato"] == "identica"]
        self.risultato = {
            "esiti": esiti, "manifest": os.path.basename(manifest_p), "cartella": os.path.basename(cartella),
            "cancellabili": sorted(identiche + ok), "durata": time.time() - s.inizio, "fermata": fermata,
        }
        with open(os.path.join(cartella, "risultato.json"), "w", encoding="utf-8") as f:
            json.dump(self.risultato, f, ensure_ascii=False, indent=1)
        s.log(f"Fine: {len(ok)} sessioni copiate e verificate su {len(lista)}, in {durata(self.risultato['durata'])}. "
              f"Manifest: {self.risultato['manifest']}.", "ok" if len(ok) == len(lista) else "avviso")
        with s.lock:
            s.fase = "fine"
            s.corrente = s.sotto = ""

    def _copia_voce(self, e, opz, manifest, manifest_p, giornale, i, n, fatti):
        s = self.stato
        rel = e["rel"]
        it = self._interno[rel]
        src, dest_dir = it["src"], it["dest_dir"]
        da_scrivere = set(e["nuovi"]) | set(e["cambiati"])
        if e["stato"] == "conflitto":
            da_scrivere |= set(e["recenti_server"])
        archivio_id = None
        if e["forma"] == "archivio":
            st = os.stat(it["percorso"])
            archivio_id = f"{nfc(it['percorso'])}|{st.st_size}|{st.st_mtime_ns}"
        s.log(f"[{i}/{n}] {rel} → {self.dst_rel}/{e['dest']}: {len(da_scrivere)} file da scrivere ({mb(sum(src[r][0] for r in da_scrivere))})")
        if not raggiungibile(self.dst_dir):
            raise ErroreIngest(f"la cartella di arrivo {self.dst_rel} non è raggiungibile")
        create, staged = [], []
        in_attesa, gruppo, da_confermare = [], [0], []  # scritti e verificati, in attesa del sync del gruppo
        rimandata = bool(e.get("lettura_rimandata"))  # archivio nuovo: il contenuto si scopre adesso
        indice_file, indice_cartelle = {}, set()
        marcatore = os.path.join(dest_dir, MARCATORE) if e["forma"] != "file" else None
        t_ver = [0.0]
        t0 = time.time()

        def crea(d):
            """Come makedirs, ma si ricorda ogni cartella creata (per toglierla se resta vuota)."""
            if os.path.isdir(d):
                return
            with self._lock_cartelle:  # più sessioni insieme possono creare la stessa cartella dell'anno
                mancanti = []
                while not os.path.isdir(d):
                    mancanti.append(d)
                    d = os.path.dirname(d)
                for x in reversed(mancanti):
                    os.mkdir(x, 0o777)
                    os.chmod(x, 0o777)
                    create.append(x)

        def voce_manifest(r):
            return "/".join(x for x in (self.dst_rel, e["dest"], r) if x)

        def scrivi(fonte, r, dim, mtime, conta):
            """Nome temporaneo -> scrittura con hash -> fsync -> rilettura dal disco -> confronto.
            Ritorna (tmp, finale, hash) solo se la copia è identica."""
            self._controlla()
            fin = os.path.join(dest_dir, r)
            crea(os.path.dirname(fin))
            tmp = nome_tmp(fin, SUFF_TMP)
            if os.path.lexists(tmp):
                os.unlink(tmp)  # avanzo di un tentativo precedente
            giornale.scrivi(t="inizio", tmp=tmp)
            try:
                return _scrivi(fonte, r, dim, mtime, conta, tmp, fin)
            except BaseException:
                # file a metà (archivio rovinato, SSD scollegato, Interrompi): non serve a niente, si toglie subito
                try:
                    if os.path.lexists(tmp):
                        os.unlink(tmp)
                    giornale.scrivi(t="scartato", tmp=tmp)
                except OSError:
                    pass  # ci pensa il ripristino
                raise

        def _scrivi(fonte, r, dim, mtime, conta, tmp, fin):
            h = hashlib.blake2b()
            letti = 0
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            with os.fdopen(fd, "wb") as out:
                while True:
                    b = fonte.read(CHUNK)
                    if not b:
                        break
                    h.update(b)
                    out.write(b)
                    letti += len(b)
                    if conta:
                        s.avanza(len(b))
                    self._controlla()
                out.flush()  # il sync arriva per tutto il gruppo, prima che il giornale segni il file come verificato
            if letti != dim:
                raise ErroreIngest(f"{r}: letti {letti} byte invece di {dim} (il file è cambiato dopo l'analisi?)")
            os.chmod(tmp, 0o666)
            os.utime(tmp, (mtime, mtime))
            hd = h.hexdigest()
            tv = time.time()
            h2 = hash_file(tmp, s.avanza, lambda: s.annulla)
            t_ver[0] += time.time() - tv
            if h2 != hd:
                raise ErroreIngest(f"{r}: l'hash riletto non corrisponde (scritto {hd[:16]}…, riletto {h2[:16]}…)")
            in_attesa.append(dict(t="ok", tmp=tmp, fin=fin, size=dim, mtime=mtime, hash=hd, archivio=archivio_id,
                                  manifest=manifest_p, voce=voce_manifest(r)))
            gruppo[0] += dim
            return tmp, fin, hd

        def gruppo_pieno():
            return gruppo[0] >= GRUPPO_BYTE or len(in_attesa) >= GRUPPO_FILE

        def consolida():
            """Un solo sync per tutti i file scritti e verificati del gruppo; poi il giornale li segna come pronti."""
            if not in_attesa:
                return
            scrivi_sul_disco()
            for rec in in_attesa:
                giornale.scrivi(**rec)
            in_attesa.clear()
            gruppo[0] = 0

        def conferma_cartella():
            consolida()
            for x in da_confermare:
                definitivo(*x)
            da_confermare.clear()

        def definitivo(tmp, fin, h, r, dim):
            """Il file verificato prende il suo nome. Il giornale permette di finire il lavoro dopo un blackout."""
            vecchio = nome_tmp(fin, SUFF_OLD) if os.path.lexists(fin) else None
            giornale.scrivi(t="commit", tmp=tmp, fin=fin, old=vecchio, size=dim, hash=h,
                            manifest=manifest_p, voce=voce_manifest(r))
            sostituisci(tmp, fin, vecchio)
            with self._lock_manifest:
                riga_manifest(manifest, h, voce_manifest(r))
                manifest.flush()
                os.fsync(manifest.fileno())
            giornale.scrivi(t="fatto", tmp=tmp)
            try:  # il file appena verificato non serve ricalcolarlo alla prossima analisi
                st_f = os.stat(fin)
                self.cache_hash.metti(CacheHash.chiave(fin, st_f.st_size, st_f.st_mtime), h)
            except OSError:
                pass
            fatti["file"] += 1
            fatti["byte"] += dim
            with s.lock:
                s.scritti += dim
            self.riprendibili.pop(fin, None)
            s.log(f"  {'sostituito' if vecchio else 'scritto'} e verificato: {r} ({mb(dim)})")

        try:
            # prima di scrivere: i nomi sporchi del server prendono il nome pulito, altrimenti si creerebbe
            # una seconda cartella accanto a quella vecchia
            if it.get("sporchi"):
                self._rinomina_sporchi(e, it, manifest_p)
            if marcatore:
                crea(dest_dir)
                if not os.path.exists(marcatore):
                    with open(marcatore, "w", encoding="utf-8") as f:
                        f.write(f"Copia in corso dal {time.strftime('%d/%m/%Y %H:%M')} da {self.src_rel}/{rel}.\n"
                                "Se questo file c'è, la copia non è finita: rifare l'analisi con gigio-ingest.\n")
                        f.flush()
                        os.fsync(f.fileno())
                    os.chmod(marcatore, 0o666)
                for c in sorted(it["src_dirs"]):
                    crea(os.path.join(dest_dir, c))
                if rimandata:
                    s.log(f"  {rel}: sessione nuova, leggo l'archivio e lo scompatto direttamente in {self.dst_rel}/{e['dest']}")
            # file temporanei di tentativi precedenti che non si possono riusare
            pronti = {r["tmp"] for r in self.riprendibili.values()}
            for p in it.get("residui", []):
                if p.endswith(SUFF_TMP) and p not in pronti and os.path.lexists(p):
                    os.unlink(p)

            if e["forma"] == "archivio":
                riusa = {}
                for fin, r in list(self.riprendibili.items()):
                    if fin.startswith(dest_dir + os.sep):
                        if r.get("archivio") == archivio_id:
                            riusa[fin] = r
                        else:  # scritto da un'altra versione dell'archivio: non vale più
                            if os.path.lexists(r["tmp"]):
                                os.unlink(r["tmp"])
                            giornale.scrivi(t="scartato", tmp=r["tmp"])
                            del self.riprendibili[fin]
                riusati = 0
                cima = it.get("cima")
                with FlussoArchivio(it["percorso"], s.avanza) as flusso:
                    tf = tarfile.open(fileobj=flusso, mode="r|")
                    preparati, origine = set(), {}
                    for m in tf:
                        self._controlla()
                        parti = parti_sicure(m.name)
                        if not parti or any(da_escludere(p) for p in parti):
                            continue
                        if rimandata:
                            controlla_pulizia(origine, "/".join(parti), m.name)
                            if parti[0] != cima or (len(parti) < 2 and not m.isdir()):
                                # non tutto sta in una cartella: serve l'analisi completa di questo archivio
                                raise ErroreIngest("l'archivio non contiene un'unica cartella: rifai l'analisi, "
                                                   "questa volta lo leggo per intero prima di copiarlo")
                            if m.isdir():
                                if len(parti) > 1:
                                    indice_cartelle.add("/".join(parti[1:]))
                                    crea(os.path.join(dest_dir, *parti[1:]))
                                continue
                            if not m.isfile():
                                continue
                            r = "/".join(parti[1:])
                            indice_file[r] = (m.size, float(m.mtime))
                            if r in preparati:  # lo stesso file due volte nell'archivio: vale l'ultimo
                                staged[:] = [x for x in staged if x[3] != r]
                        else:
                            if not m.isfile():
                                continue
                            if cima:
                                if parti[0] != cima or len(parti) < 2:
                                    continue
                                parti = parti[1:]
                            r = "/".join(parti)
                            if r not in da_scrivere:
                                continue
                            if m.size != src[r][0]:
                                raise ErroreIngest(f"{r}: dimensione diversa dall'analisi (archivio cambiato?)")
                        preparati.add(r)
                        fin = os.path.join(dest_dir, r)
                        rr = riusa.get(fin)
                        if (rr and rr["size"] == m.size and abs(rr["mtime"] - float(m.mtime)) < 0.001
                                and os.path.isfile(rr["tmp"]) and os.path.getsize(rr["tmp"]) == m.size):
                            staged.append((rr["tmp"], fin, rr["hash"], r, m.size))
                            giornale.scrivi(**rr)
                            s.avanza(m.size)  # verificato nella copia precedente
                            riusati += 1
                            continue
                        staged.append((*scrivi(tf.extractfile(m), r, m.size, float(m.mtime), False), r, m.size))
                        if gruppo_pieno():
                            consolida()  # così, se si interrompe, i file già scritti restano riusabili
                    flusso.svuota()  # il checksum zstd di tutto l'archivio
                s.log("  archivio letto fino in fondo: checksum zstd corretto"
                      + (f"; {riusati} file erano già scritti e verificati da una copia precedente" if riusati else ""))
                mancanti = set() if rimandata else da_scrivere - {x[3] for x in staged}
                if mancanti:
                    raise ErroreIngest(f"{len(mancanti)} file attesi non trovati nell'archivio, es. {sorted(mancanti)[:3]}")
                consolida()
                for x in staged:
                    definitivo(*x)
                staged.clear()
                if rimandata:
                    self._salva_indice(it["chiave_indice"], rel, cima, indice_file, indice_cartelle, e["dim_sorgente"])
            else:
                for r in sorted(da_scrivere):
                    dim, mt, p = src[r]
                    st = os.stat(p)
                    if st.st_size != dim:
                        raise ErroreIngest(f"{r}: sull'SSD è cambiato dopo l'analisi")
                    with open(p, "rb") as f:
                        da_confermare.append((*scrivi(f, r, dim, st.st_mtime, True), r, dim))
                    if gruppo_pieno():
                        conferma_cartella()
                conferma_cartella()

            # sessione che c'era già: la versione dell'SSD sostituisce del tutto quella del server.
            # Solo adesso, con tutti i file nuovi e cambiati scritti e verificati, si tolgono quelli in più.
            eliminati = tolte = 0
            if e["stato"] in SOSTITUZIONE and e["solo_server"]:
                eliminati = self._elimina_solo_server(e, it, manifest_p, voce_manifest, fatti)
            if e["stato"] in SOSTITUZIONE and e["forma"] != "file":
                tenere = set(it["src_dirs"])
                for r in src:
                    parti = r.split("/")[:-1]
                    tenere.update("/".join(parti[:k]) for k in range(1, len(parti) + 1))
                tolte = togli_cartelle_in_piu(dest_dir, tenere)
            if marcatore and os.path.exists(marcatore):
                os.unlink(marcatore)
            s.log(f"[{i}/{n}] {rel}: fatto — {fatti['file']} file scritti e verificati ({mb(fatti['byte'])})"
                  + (f", {eliminati} file eliminati ({mb(fatti['byte_eliminati'])})" if eliminati else "")
                  + (f", {tolte} cartelle tolte" if tolte else ""), "ok")
            return {"file": fatti["file"], "byte": fatti["byte"], "eliminati": eliminati, "cartelle_tolte": tolte,
                    "t_scrittura": time.time() - t0 - t_ver[0], "t_verifica": t_ver[0]}
        except BaseException as ex:
            dati_rovinati = isinstance(ex, ErroreIngest)
            # I file già scritti e verificati non si buttano: per una cartella ogni file vale da sé, per un
            # archivio solo se l'archivio non è rovinato (Interrompi, SSD scollegato)
            if e["forma"] == "archivio" and dati_rovinati:
                in_attesa.clear()
            else:
                try:
                    if e["forma"] == "archivio":
                        consolida()
                    else:
                        conferma_cartella()
                except Exception:
                    pass  # ci pensa il ripristino: quello che non è segnato come verificato si toglie
            if rimandata and dati_rovinati:
                # archivio nuovo che non si è lasciato copiare: alla prossima analisi si legge per intero,
                # così il problema compare già nel riepilogo
                open(os.path.join(self.dati, "indici", it["chiave_indice"] + ".leggi"), "w").close()
            if staged and dati_rovinati:
                # archivio rovinato o cambiato: i file preparati da questo archivio non sono affidabili
                for x in staged:
                    if os.path.lexists(x[0]):
                        os.unlink(x[0])
                    giornale.scrivi(t="scartato", tmp=x[0])
                staged.clear()
            elif staged:
                s.log(f"  {len(staged)} file già scritti e verificati restano pronti: alla ripresa non si riscrivono", "avviso")
            if not fatti["file"] and not fatti.get("eliminati") and not staged and marcatore:
                # non è cambiato niente: si torna esattamente a com'era prima
                try:
                    os.unlink(marcatore)
                except OSError:
                    pass
                with self._lock_cartelle:
                    for c in sorted(create, key=len, reverse=True):
                        try:
                            os.rmdir(c)
                        except OSError:
                            pass
            raise

    # ---------- espansione degli archivi che sono già sul server ----------
    def avvia_ricerca_archivi(self, rel):
        """Cerca gli archivi di sessione in una cartella del server (e nelle sue cartelle-anno). Solo lettura."""
        if self.occupato():
            raise ErroreIngest("c'è già un lavoro in corso")
        if not self.server_ok():
            raise ErroreIngest(f"non trovo {self.server}: l'array è avviato?")
        p, rel = self.risolvi(self.server, rel)
        if not os.path.isdir(p):
            raise ErroreIngest(f"la cartella non esiste: {rel}")
        self.esp_rel, self.esp_dir = rel, p
        self.esp_analisi = self.esp_risultato = None
        self._avvia(self._cerca_archivi)

    def _archivi_candidati(self):
        """Archivi a livello di sessione: <cartella>/<archivio> e <cartella>/<anno>/<archivio>."""
        voci = []
        for e in sorted(os.scandir(self.esp_dir), key=lambda e: e.name):
            if da_escludere(e.name) or e.name.startswith("."):
                continue
            if e.is_dir() and RE_ANNO.fullmatch(e.name):
                for c in sorted(os.scandir(e.path), key=lambda c: c.name):
                    if c.is_file() and not c.name.startswith(".") and RE_ESPANDIBILE.search(c.name):
                        voci.append((pulisci(e.name), c))
            elif e.is_file() and RE_ESPANDIBILE.search(e.name):
                voci.append(("", e))
        return voci

    def _cerca_archivi(self):
        s = self.stato
        self._apri_log("archivi")
        self._inizia_fase("esp_analisi", f"Archivi in {self.esp_rel}", 0)
        s.log(f"Cerco gli archivi di sessione in {self.esp_rel} (e nelle cartelle con il nome di un anno). Solo lettura.")
        try:
            # cartelle temporanee di un'espansione interrotta (blackout): l'archivio è ancora lì, si rifà da capo
            avanzi = []
            for d in [self.esp_dir] + [x.path for x in os.scandir(self.esp_dir) if x.is_dir() and RE_ANNO.fullmatch(x.name)]:
                avanzi += [x.path for x in os.scandir(d) if x.is_dir() and x.name.startswith(PREF_TMP_ESP)]
            candidati = self._archivi_candidati()
            s.totale = len(candidati) or 1
            elementi = []
            for anno, e in candidati:
                self._controlla()
                rel = f"{anno}/{pulisci(e.name)}" if anno else pulisci(e.name)
                s.corrente = rel
                try:
                    el = self._esamina_archivio(e.path, rel)
                except (ErroreIngest, OSError, zipfile.BadZipFile, tarfile.TarError) as ex:
                    el = {"rel": rel, "stato": "errore", "percorso": e.path, "avvisi": [str(ex)], "dim": e.stat().st_size,
                          "formato": "zip" if e.name.lower().endswith(".zip") else "tzst", "dest": "", "n_file": 0, "byte_espansi": 0}
                el["percorso"] = e.path
                el["selezionata"] = el["stato"] in ("pronto", "doppio")
                elementi.append(el)
                s.log(f"{rel}: " + {"pronto": f"da espandere in {el['dest']} ({el['n_file']} file, {mb(el['byte_espansi'])})",
                                     "doppio": f"c'è già la cartella {el['dest']}: la confronto con l'archivio e, se è uguale, tolgo solo l'archivio",
                                     "errore": "non si può espandere"}[el["stato"]]
                      + ("" if not el["avvisi"] else " — " + "; ".join(el["avvisi"])),
                      "errore" if el["stato"] == "errore" else "info")
                s.avanza(1)
            st = os.statvfs(self.esp_dir)
            self.esp_analisi = {"cartella": self.esp_rel, "elementi": elementi, "avanzi": [os.path.basename(a) for a in avanzi],
                                "libero_server": st.f_bavail * st.f_frsize, "quando": time.time()}
            self._avanzi_esp = avanzi
            c = {k: sum(1 for x in elementi if x["stato"] == k) for k in ("pronto", "doppio", "errore")}
            s.log(f"Trovati {len(elementi)} archivi: {c['pronto']} da espandere, {c['doppio']} con la cartella già presente, "
                  f"{c['errore']} da guardare." + (f" Ci sono {len(avanzi)} cartelle temporanee di un'espansione interrotta: le tolgo quando espando." if avanzi else ""), "ok")
            with s.lock:
                s.fase = "esp_riepilogo"
        except Annullato:
            s.log("Ricerca interrotta.", "avviso")
            with s.lock:
                s.fase = "pronto"
        except Exception as ex:
            s.log(f"Ricerca degli archivi non riuscita: {ex}", "errore")
            with s.lock:
                s.fase = "pronto"
        finally:
            s.corrente = s.sotto = ""

    def _esamina_archivio(self, percorso, rel):
        """Indice dell'archivio (per uno .zip si legge solo la directory finale, senza estrarre)."""
        nome = nfc(os.path.basename(percorso))
        stelo = pulisci(RE_ESPANDIBILE.sub("", nome))
        el = {"rel": rel, "dim": os.path.getsize(percorso), "avvisi": [], "stelo": stelo}
        if nome.lower().endswith(".zip"):
            el["formato"] = "zip"
            with zipfile.ZipFile(percorso) as z:
                voci = voci_zip(z)
                el["esclusi_macos"] = len(z.infolist()) - len(voci)
            if any(zi.flag_bits & 1 for zi, _ in voci):
                raise ErroreIngest("archivio cifrato (con password)")
            metodi = {zi.compress_type for zi, _ in voci} - {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
            if metodi:
                raise ErroreIngest(f"metodo di compressione non gestito: {sorted(metodi)}")
            cima = cima_comune([p for _, p in voci], [zi.is_dir() for zi, _ in voci])
            file = [(zi, p) for zi, p in voci if not zi.is_dir()]
            el["n_file"] = len(file)
            el["byte_espansi"] = sum(zi.file_size for zi, _ in file)
        else:
            el["formato"] = "tzst"
            cima = sbircia_archivio(percorso)
            el["n_file"] = None  # si scopre durante l'espansione
            el["byte_espansi"] = int(el["dim"] * RAPPORTO_ARCHIVI)
            el["stimato"] = True
        el["cima"] = cima
        el["dest"] = f"{rel.rsplit('/', 1)[0]}/{stelo}" if "/" in rel else stelo
        if cima and cima != stelo:
            el["avvisi"].append(f"dentro c'è la cartella «{cima}»: la chiamo «{stelo}», come l'archivio")
        if not cima:
            el["avvisi"].append(f"i file non stanno in un'unica cartella: li metto in «{stelo}»")
        dest_dir = os.path.join(self.esp_dir, *el["dest"].split("/"))
        reale = trova_reale(self.esp_dir, el["dest"])
        if reale and reale != dest_dir:
            raise ErroreIngest(f"c'è già «{os.path.relpath(reale, self.esp_dir)}», con uno spazio o un punto finale nel nome: "
                               "rinominala (o falla sistemare dall'ingest dell'SSD), poi cerca di nuovo")
        if os.path.lexists(dest_dir):
            if not os.path.isdir(dest_dir):
                raise ErroreIngest(f"c'è già un file che si chiama {el['dest']}")
            el["stato"] = "doppio"
        else:
            el["stato"] = "pronto"
        return el

    def avvia_espansione(self, scelte):
        if not self.esp_analisi:
            raise ErroreIngest("prima cerca gli archivi")
        el = {e["rel"]: e for e in self.esp_analisi["elementi"]}
        lista = []
        for rel in scelte:
            e = el.get(rel)
            if not e or e["stato"] not in ("pronto", "doppio"):
                raise ErroreIngest(f"archivio non espandibile: {rel}")
            lista.append(e)
        if not lista:
            raise ErroreIngest("nessun archivio selezionato")
        self.esp_risultato = None
        self._avvia(self._espandi, lista)

    def _espandi(self, lista):
        s = self.stato
        cartella = self._apri_log("espansione")
        ora = time.strftime("%Y-%m-%d_%H%M%S")
        manifest_p = os.path.join(self.dati, "manifest", f"{ora[:15]}_espansione.b2")
        totale = sum(e["dim"] + e["byte_espansi"] for e in lista)
        self._inizia_fase("espansione", f"Espansione in {self.esp_rel}", totale)
        s.da_scrivere = sum(e["byte_espansi"] for e in lista if e["stato"] == "pronto")
        s.log(f"Espando {len(lista)} archivi in {self.esp_rel}. Ogni archivio si estrae in una cartella temporanea nascosta: "
              "ogni file si controlla (CRC dello zip o checksum zstd, poi hash riletto), tutto si scrive sui dischi, "
              "poi la cartella prende il nome della sessione e solo allora si cancella l'archivio.")
        for a in getattr(self, "_avanzi_esp", []):
            if os.path.isdir(a):
                shutil.rmtree(a)
                s.log(f"Tolta la cartella temporanea di un'espansione interrotta: {os.path.basename(a)}", "avviso")
        self._avanzi_esp = []
        self._attivi, self._fatte, self._fermata = [], 0, None
        esiti = []
        with open(manifest_p, "a", encoding="utf-8") as manifest:

            def lavora(i, e):
                if s.annulla:
                    return {"rel": e["rel"], "esito": "non eseguita"}
                t0 = time.time()
                self._mostra(e["rel"], True, len(lista), "archivi")
                try:
                    if e["stato"] == "pronto":
                        st = self._espandi_uno(e, manifest, manifest_p, i, len(lista))
                    else:
                        st = self._verifica_doppio(e, manifest_p, i, len(lista))
                    return {"rel": e["rel"], **st, "secondi": time.time() - t0}
                except Annullato:
                    s.log(f"{e['rel']}: interrotta. L'archivio è al suo posto, niente è cambiato.", "avviso")
                    return {"rel": e["rel"], "esito": "interrotta"}
                except Exception as ex:
                    motivo = str(ex)
                    if isinstance(ex, (zipfile.BadZipFile, zlib.error, EOFError)):
                        motivo = f"archivio rovinato, un file non torna con il suo controllo ({ex})"
                    s.log(f"{e['rel']}: ERRORE — {motivo}. L'archivio è al suo posto, niente è cambiato.", "errore")
                    return {"rel": e["rel"], "esito": "errore", "motivo": motivo}
                finally:
                    self._mostra(e["rel"], False, len(lista), "archivi")

            with ThreadPoolExecutor(PARALLELI_COPIA) as ex:
                futuri = [ex.submit(lavora, i, e) for i, e in enumerate(lista, 1)]
                for f in futuri:
                    esiti.append(f.result())
        ok = [x for x in esiti if x["esito"] in ("espanso", "gia_espanso")]
        self.esp_risultato = {"esiti": esiti, "manifest": os.path.basename(manifest_p), "cartella": os.path.basename(cartella),
                              "durata": time.time() - s.inizio}
        with open(os.path.join(cartella, "risultato.json"), "w", encoding="utf-8") as f:
            json.dump(self.esp_risultato, f, ensure_ascii=False, indent=1)
        s.log(f"Fine: {len(ok)} archivi su {len(lista)} espansi e cancellati, in {durata(self.esp_risultato['durata'])}.",
              "ok" if len(ok) == len(lista) else "avviso")
        with s.lock:
            s.fase = "esp_fine"
            s.corrente = s.sotto = ""

    def _apri_membri(self, e, percorso):
        """Generatore (relativo, dimensione, mtime, flusso | None per le cartelle) dei membri utili dell'archivio,
        senza la cartella principale e senza la roba di macOS. Alla fine l'archivio è controllato per intero."""
        s = self.stato
        cima = e.get("cima")

        def togli_cima(parti):
            if cima:
                if parti[0] != cima:
                    raise ErroreIngest(f"l'archivio è cambiato dopo la ricerca ({'/'.join(parti)} fuori da {cima})")
                parti = parti[1:]
            return "/".join(parti)

        if e["formato"] == "zip":
            with zipfile.ZipFile(percorso) as z:
                for zi, parti in voci_zip(z):
                    self._controlla()
                    r = togli_cima(parti)
                    if not r:
                        continue
                    if zi.is_dir():
                        yield r, 0, None, None
                        continue
                    with z.open(zi) as f:  # zipfile controlla il CRC-32 a fine lettura
                        yield r, zi.file_size, mtime_zip(zi), f
                    s.avanza(zi.compress_size)
        else:
            with FlussoArchivio(percorso, s.avanza) as flusso:
                tf = tarfile.open(fileobj=flusso, mode="r|")
                for m in tf:
                    self._controlla()
                    parti = parti_sicure(m.name)
                    if not parti or any(da_escludere(p) for p in parti):
                        continue
                    r = togli_cima(parti)
                    if not r:
                        continue
                    if m.isdir():
                        yield r, 0, None, None
                    elif m.isfile():
                        yield r, m.size, float(m.mtime), tf.extractfile(m)
                flusso.svuota()  # checksum zstd di tutto l'archivio

    def _espandi_uno(self, e, manifest, manifest_p, i, n):
        s = self.stato
        percorso = e["percorso"]
        finale = os.path.join(self.esp_dir, *e["dest"].split("/"))
        genitore = os.path.dirname(finale)
        tmp = os.path.join(genitore, PREF_TMP_ESP + hashlib.sha1(e["dest"].encode()).hexdigest()[:12])
        st0 = os.stat(percorso)
        if st0.st_size != e["dim"]:
            raise ErroreIngest("l'archivio è cambiato dopo la ricerca: rifai la ricerca")
        if os.path.lexists(finale):
            raise ErroreIngest(f"nel frattempo è comparsa la cartella {e['dest']}")
        s.log(f"[{i}/{n}] {e['rel']} → {e['dest']}")
        if os.path.lexists(tmp):
            shutil.rmtree(tmp)
        os.mkdir(tmp, 0o777)
        file = {}
        try:
            for r, dim, mt, f in self._apri_membri(e, percorso):
                dst = os.path.join(tmp, *r.split("/"))
                if f is None:
                    os.makedirs(dst, 0o777, exist_ok=True)
                    continue
                if r in file:
                    raise ErroreIngest(f"due file con lo stesso nome (dopo la normalizzazione degli accenti): {r}")
                os.makedirs(os.path.dirname(dst), 0o777, exist_ok=True)
                h = hashlib.blake2b()
                letti = 0
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
                with os.fdopen(fd, "wb") as out:
                    while True:
                        b = f.read(CHUNK)
                        if not b:
                            break
                        h.update(b)
                        out.write(b)
                        letti += len(b)
                        self._controlla()
                if letti != dim:
                    raise ErroreIngest(f"{r}: letti {letti} byte invece di {dim}")
                if mt is not None:
                    os.utime(dst, (mt, mt))
                hd = h.hexdigest()
                if hash_file(dst, s.avanza, lambda: s.annulla) != hd:
                    raise ErroreIngest(f"{r}: l'hash riletto non corrisponde")
                file[r] = (hd, dim)
                with s.lock:
                    s.scritti += dim
            scrivi_sul_disco()
            if os.path.lexists(finale):
                raise ErroreIngest(f"nel frattempo è comparsa la cartella {e['dest']}")
            os.rename(tmp, finale)
        except BaseException:
            with s.lock:
                s.scritti -= sum(d for _, d in file.values())
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        voce = lambda r: "/".join(x for x in (self.esp_rel, e["dest"], r) if x)  # noqa: E731
        with self._lock_manifest:
            for r, (hd, dim) in sorted(file.items()):
                riga_manifest(manifest, hd, voce(r))
            manifest.flush()
            os.fsync(manifest.fileno())
        for r, (hd, dim) in file.items():
            p = os.path.join(finale, *r.split("/"))
            try:
                stf = os.stat(p)
                self.cache_hash.metti(CacheHash.chiave(p, stf.st_size, stf.st_mtime), hd)
            except OSError:
                pass
        self._togli_archivio(percorso, e, manifest_p)
        b = sum(d for _, d in file.values())
        s.log(f"[{i}/{n}] {e['rel']}: fatto — {len(file)} file scritti e verificati ({mb(b)}) in {e['dest']}, archivio cancellato", "ok")
        return {"esito": "espanso", "file": len(file), "byte": b}

    def _verifica_doppio(self, e, manifest_p, i, n):
        """La cartella c'è già (espansione a mano, o blackout tra il nome e la cancellazione): si confronta
        ogni file con l'archivio; se tutti ci sono e sono identici, si cancella solo l'archivio."""
        s = self.stato
        percorso = e["percorso"]
        finale = os.path.join(self.esp_dir, *e["dest"].split("/"))
        s.log(f"[{i}/{n}] {e['rel']}: la cartella {e['dest']} c'è già, la confronto con l'archivio")
        diversi, mancano, n_ok = [], [], 0
        for r, dim, mt, f in self._apri_membri(e, percorso):
            if f is None:
                continue
            p = os.path.join(finale, *r.split("/"))
            if not os.path.isfile(p):
                # sul server i nomi sono NFC: una cartella espansa a mano dal Mac potrebbe averli NFD
                p2 = os.path.join(finale, *unicodedata.normalize("NFD", r).split("/"))
                if os.path.isfile(p2):
                    p = p2
                else:
                    mancano.append(r)
                    while f.read(CHUNK):
                        pass
                    continue
            h = hashlib.blake2b()
            while True:
                b = f.read(CHUNK)
                if not b:
                    break
                h.update(b)
            if os.path.getsize(p) != dim or hash_file(p, s.avanza, lambda: s.annulla) != h.hexdigest():
                diversi.append(r)
            else:
                n_ok += 1
        if diversi or mancano:
            msg = ((f"{len(mancano)} file dell'archivio mancano nella cartella" if len(mancano) > 1 else "1 file dell'archivio manca nella cartella") if mancano else "") + \
                  (" e " if mancano and diversi else "") + ((f"{len(diversi)} file sono diversi" if len(diversi) > 1 else "1 file è diverso") if diversi else "")
            for r in (mancano + diversi)[:50]:
                s.log(f"  {'manca' if r in mancano else 'diverso'}: {r}", "avviso")
            raise ErroreIngest(msg + ": non cancello l'archivio, guarda tu")
        self._togli_archivio(percorso, e, manifest_p)
        s.log(f"[{i}/{n}] {e['rel']}: la cartella contiene tutti i {n_ok} file dell'archivio, identici: archivio cancellato", "ok")
        return {"esito": "gia_espanso", "file": n_ok}

    def _togli_archivio(self, percorso, e, manifest_p):
        st = os.stat(percorso)
        if st.st_size != e["dim"]:
            raise ErroreIngest("l'archivio è cambiato durante l'espansione: non lo cancello")
        elenco = manifest_p[:-3] + ".eliminati" if manifest_p.endswith(".b2") else manifest_p + ".eliminati"
        with self._lock_manifest:
            with open(elenco, "a", encoding="utf-8") as f:
                f.write(f"{self.esp_rel}/{e['rel']}\t{e['dim']}\t{time.strftime('%Y-%m-%d %H:%M:%S')}\tarchivio espanso in {e['dest']}\n")
                f.flush()
                os.fsync(f.fileno())
        os.unlink(percorso)


def togli_cartelle_in_piu(radice, tenere):
    """Dal basso verso l'alto: toglie le cartelle che sull'SSD non ci sono e che sono vuote
    (o contengono solo roba di macOS). Le altre restano. Ritorna quante ne ha tolte."""
    tolte = 0
    for d, _, _ in os.walk(radice, topdown=False):
        if d == radice:
            continue
        if "/".join(pulisci(p) for p in os.path.relpath(d, radice).split(os.sep)) in tenere:
            continue
        try:
            with os.scandir(d) as it:
                voci = list(it)
            if any(v.is_dir(follow_symlinks=False) or not da_escludere(v.name) for v in voci):
                continue
            for v in voci:
                os.unlink(v.path)
            os.rmdir(d)
            tolte += 1
        except OSError:
            pass
    return tolte


def _salva_indice_su_file(pc, dati):
    with open(pc + ".tmp", "w", encoding="utf-8") as f:
        json.dump(dati, f, ensure_ascii=False)
    os.replace(pc + ".tmp", pc)


def riga_manifest(f, h, percorso):
    """Formato di b2sum (con l'escape di b2sum per i nomi con \\ o a capo)."""
    if "\\" in percorso or "\n" in percorso:
        percorso = percorso.replace("\\", "\\\\").replace("\n", "\\n")
        f.write(f"\\{h}  {percorso}\n")
    else:
        f.write(f"{h}  {percorso}\n")
