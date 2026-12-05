#!/usr/bin/env python3
"""Archivi nuovi letti una volta sola, lavoro in parallelo, cache degli hash.
Uso: python3.14 -I test/prova_nuovi.py <cartella_vuota>      (stampa "NUOVI OK" se tutto torna)

Casi:
- archivio nuovo: l'analisi non lo legge, la copia lo scompatta e ne salva l'elenco nella cache;
  alla prossima analisi risulta identico senza rileggerlo;
- archivio nuovo con due cartelle principali e archivio nuovo rovinato: la copia fallisce senza
  lasciare niente sul server, e alla prossima analisi vengono letti per intero;
- cartella con un file uguale ma con un'altra data: l'hash si calcola una volta, poi viene dalla cache;
- archivio che c'è già sul server: si legge per intero e risulta identico.
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import unicodedata
import urllib.request
from compression import zstd

T = os.path.abspath(sys.argv[1])
shutil.rmtree(T, ignore_errors=True)
SSD = os.path.join(T, "ssd", "M1", "1_wip")
SRV = os.path.join(T, "server", "documenti", "1_wip")
DATI = os.path.join(T, "dati")
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
PORTA = 8798
URL = f"http://localhost:{PORTA}"
T0 = time.time() - 40 * 86400
errori = []


def controlla(cond, msg):
    print(("   ok   " if cond else "   NO   ") + msg)
    if not cond:
        errori.append(msg)


def scrivi(p, dati, mt=T0):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(dati)
    os.utime(p, (mt, mt))


def archivio(dest, voci):
    """voci: [(nome nel tar, bytes o None per cartella)]"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for nome, dati in voci:
            ti = tarfile.TarInfo(nome)
            ti.mtime = int(T0)
            if dati is None:
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                tf.addfile(ti)
            else:
                ti.size = len(dati)
                tf.addfile(ti, io.BytesIO(dati))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(zstd.compress(buf.getvalue(), options={zstd.CompressionParameter.compression_level: 3, zstd.CompressionParameter.checksum_flag: 1}))
    os.utime(dest, (T0, T0))


R = os.urandom
# archivio nuovo, con roba di macOS e un nome con accento in NFD
nfd = unicodedata.normalize("NFD", "Output/è.jpg")
archivio(os.path.join(SSD, "2025", "250210_Nuova.tzst"), [
    ("250210_Nuova", None), ("250210_Nuova/Capture", None), ("250210_Nuova/Capture/a.RAF", R(2 << 20)),
    ("250210_Nuova/._a.RAF", b"x"), ("250210_Nuova/.DS_Store", b"x"), ("250210_Nuova/Selects", None),
    (f"250210_Nuova/{nfd}", R(300_000))])
# archivio nuovo con due cartelle principali
archivio(os.path.join(SSD, "2025", "250211_Doppia.tzst"), [("A/x.RAF", R(500_000)), ("B/y.RAF", R(500_000))])
# archivio nuovo rovinato a metà
p = os.path.join(SSD, "2026", "260101_Rotta.tzst")
archivio(p, [("260101_Rotta/a.RAF", R(3 << 20))])
with open(p, "r+b") as f:
    f.seek(os.path.getsize(p) // 2)
    b = f.read(1)
    f.seek(-1, 1)
    f.write(bytes([b[0] ^ 0xFF]))
os.utime(p, (T0, T0))
# archivio che c'è già, identico
dati_es = R(700_000)
archivio(os.path.join(SSD, "2025", "250301_Esistente.tzst"), [("250301_Esistente/Capture/a.RAF", dati_es)])
scrivi(os.path.join(SRV, "2025", "250301_Esistente", "Capture", "a.RAF"), dati_es)
# cartella: un file uguale con un'altra data, uno nuovo
dati_c = R(1 << 20)
scrivi(os.path.join(SSD, "2024", "240101_Cartella", "a.RAF"), dati_c)
scrivi(os.path.join(SSD, "2024", "240101_Cartella", "nuovo.jpg"), R(100_000))
scrivi(os.path.join(SRV, "2024", "240101_Cartella", "a.RAF"), dati_c, T0 + 86400)
os.makedirs(DATI)

env = dict(os.environ, SORGENTE=os.path.join(T, "ssd"), DESTINAZIONE=os.path.join(T, "server"), DATI=DATI,
           PORTA=str(PORTA), PARALLELI_ANALISI="3", PARALLELI_COPIA="2")
srv = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=APP, env=env,
                       stdout=open(os.path.join(T, "server.log"), "w"), stderr=subprocess.STDOUT)


def api(percorso, corpo=None):
    req = urllib.request.Request(URL + percorso, data=None if corpo is None else json.dumps(corpo).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def aspetta(fase):
    for _ in range(600):
        st = api("/api/stato")
        if st["stato"]["fase"] == fase and not st["occupato"]:
            return st
        time.sleep(0.1)
    raise SystemExit(f"timeout aspettando {fase}")


def analizza():
    n0 = api("/api/stato")["stato"]["log"][-1]["n"] if api("/api/stato")["stato"]["log"] else 0
    api("/api/analizza", {"sorgente": "M1/1_wip", "destinazione": "documenti/1_wip"})
    st = aspetta("riepilogo")
    log = [r["s"] for r in st["stato"]["log"] if r["n"] > n0]
    return {e["rel"]: e for e in api("/api/analisi")["elementi"]}, log


def copia(rels):
    api("/api/copia", {"scelte": {r: {} for r in rels}})
    aspetta("fine")
    return {x["rel"]: x for x in api("/api/risultato")["esiti"]}


def righe_cache():
    p = os.path.join(DATI, "hash.jsonl")
    return sum(1 for _ in open(p)) if os.path.exists(p) else 0


try:
    for _ in range(50):
        try:
            api("/api/stato")
            break
        except OSError:
            time.sleep(0.1)

    print("== 1. prima analisi")
    el, log = analizza()
    letti = [x for x in log if "leggo l'archivio per intero" in x]
    for r in ("2025/250210_Nuova.tzst", "2025/250211_Doppia.tzst", "2026/260101_Rotta.tzst"):
        controlla(el[r]["stato"] == "nuova" and el[r].get("stimato"), f"{r}: nuova, non letta (stimata)")
    controlla(len(letti) == 1 and "250301_Esistente" in letti[0], "si legge per intero solo l'archivio che c'è anche sul server")
    controlla(el["2025/250301_Esistente.tzst"]["stato"] == "identica", "250301_Esistente: identica")
    c = el["2024/240101_Cartella"]
    controlla(c["stato"] == "aggiornata" and c["uguali_contenuto"] == 1, "240101_Cartella: aggiornata, un file uguale nel contenuto")
    controlla(righe_cache() == 2, f"cache degli hash: 2 righe (SSD e server) — sono {righe_cache()}")

    print("== 2. copia (2 sessioni insieme)")
    sel = [r for r, e in el.items() if e["selezionata"]]
    es = copia(sel)
    controlla(es["2025/250210_Nuova.tzst"]["esito"] == "ok", "250210_Nuova copiata")
    controlla(es["2024/240101_Cartella"]["esito"] == "ok", "240101_Cartella aggiornata")
    controlla(es["2025/250211_Doppia.tzst"]["esito"] == "errore", "250211_Doppia: errore (più cartelle)")
    controlla(es["2026/260101_Rotta.tzst"]["esito"] == "errore", "260101_Rotta: errore (rovinato)")
    n = os.path.join(SRV, "2025", "250210_Nuova")
    controlla(sorted(os.listdir(n)) == ["Capture", "Output", "Selects"], "250210_Nuova: niente roba di macOS, cartella vuota creata")
    controlla(os.listdir(os.path.join(n, "Output")) == [unicodedata.normalize("NFC", "è.jpg")], "nome in NFC")
    avanzi = [os.path.join(d, f) for d, _, fs in os.walk(os.path.join(T, "server")) for f in fs if f.startswith(".gi") or f.startswith(".gigio")]
    controlla(not avanzi, f"nessun file temporaneo o marcatore rimasto {avanzi}")
    controlla(not os.path.exists(os.path.join(SRV, "2026")) and not os.path.exists(os.path.join(SRV, "2025", "250211_Doppia"))
              and not os.path.exists(os.path.join(SRV, "2025", "A")), "le copie fallite non lasciano cartelle")
    dopo_copia = righe_cache()

    print("== 3. seconda analisi")
    el, log = analizza()
    controlla(el["2025/250210_Nuova.tzst"]["stato"] == "identica", "250210_Nuova ora identica")
    controlla(any("250210_Nuova.tzst: elenco dei file dalla cache" in x for x in log), "…senza rileggerla (elenco salvato dalla copia)")
    controlla(el["2024/240101_Cartella"]["stato"] == "identica", "240101_Cartella identica")
    controlla(righe_cache() == dopo_copia, "nessun hash ricalcolato (cache)")
    d = el["2025/250211_Doppia.tzst"]
    controlla(d["stato"] == "nuova" and not d.get("stimato"), "250211_Doppia: ora letta per intero")
    controlla(el["2026/260101_Rotta.tzst"]["stato"] == "errore", "260101_Rotta: ora segnalata già nell'analisi")

    print("== 4. copia di 250211_Doppia (letta per intero)")
    es = copia(["2025/250211_Doppia.tzst"])
    controlla(es["2025/250211_Doppia.tzst"]["esito"] == "ok", "250211_Doppia copiata")
    el, log = analizza()
    controlla(el["2025/250211_Doppia.tzst"]["stato"] == "identica", "250211_Doppia ora identica")

    print("== 5. manifest")
    base = os.path.join(T, "server")
    righe = [l for m in os.listdir(os.path.join(DATI, "manifest")) for l in open(os.path.join(DATI, "manifest", m))]
    sbagliati = []
    for l in righe:
        h, rel = l.rstrip("\n").split("  ", 1)
        with open(os.path.join(base, rel), "rb") as f:
            if hashlib.blake2b(f.read()).hexdigest() != h:
                sbagliati.append(rel)
    controlla(len(righe) == 5 and not sbagliati, f"manifest: {len(righe)} righe, tutte giuste")
finally:
    srv.terminate()
    srv.wait()

if errori:
    print(f"NUOVI: {len(errori)} PROBLEMI")
    sys.exit(1)
print("NUOVI OK")
