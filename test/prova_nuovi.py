#!/usr/bin/env python3
"""Archivi nuovi letti una volta sola, lavoro in parallelo, cache degli hash.
Uso: python3.14 -I test/prova_nuovi.py <cartella_vuota>      (stampa "NUOVI OK" se tutto torna)

Casi:
- archivio nuovo: l'analisi non lo legge, la copia lo scompatta e ne salva l'elenco nella cache;
  alla prossima analisi risulta identico senza rileggerlo;
- archivio nuovo con due cartelle principali e archivio nuovo rovinato: la copia fallisce senza
  lasciare niente sul server, e alla prossima analisi vengono letti per intero;
- cartella con un file uguale ma con un'altra data: l'hash si calcola una volta, poi viene dalla cache;
- archivio che c'è già sul server: si legge per intero e risulta identico;
- sostituzione: una sessione spuntata che c'è già sul server diventa uguale a quella dell'SSD
  (file in più eliminati, cartelle rimaste vuote tolte, elenco degli eliminati accanto al manifest),
  salvo i file cambiati sul server dopo l'analisi; una sessione solo pulita sull'SSD risulta aggiornata;
- scritture forzate a gruppi (qui gruppi da 3 file) e Interrompi a metà di una cartella e di un archivio:
  i file già verificati restano (cartella) o si riusano (archivio), niente file a metà, la ripresa completa tutto;
- nomi con spazio o punto finale (Samba li mostra al Mac storpiati, tipo «25189Q~8»): sul server si scrivono
  puliti, una cartella già copiata con il nome sporco si riconosce e si rinomina invece di duplicarla, due nomi
  che puliti diventano uguali (sull'SSD o sul server) bloccano la sessione.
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
           PORTA=str(PORTA), PARALLELI_ANALISI="3", PARALLELI_COPIA="2",
           GRUPPO_FILE="3", RALLENTA=os.environ.get("RALLENTA_PROVA", "0.02"))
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

    print("== 6. sostituzione completa")
    # sessione riaperta, modificata e riorganizzata sull'SSD
    A_ssd, A_srv = os.path.join(SSD, "2024", "240201_Rifatta"), os.path.join(SRV, "2024", "240201_Rifatta")
    dati_x = R(500_000)
    scrivi(os.path.join(A_ssd, "240201.cosessiondb"), R(2000), T0 + 2 * 86400)
    scrivi(os.path.join(A_ssd, "Capture", "x.RAF"), dati_x)
    scrivi(os.path.join(A_ssd, "Output", "nuovo.jpg"), R(50_000))
    os.makedirs(os.path.join(A_ssd, "Selects"))
    scrivi(os.path.join(A_srv, "240201.cosessiondb"), R(1000))
    scrivi(os.path.join(A_srv, "Vecchia", "x.RAF"), dati_x)
    scrivi(os.path.join(A_srv, "Vecchia", ".DS_Store"), b"x")
    scrivi(os.path.join(A_srv, "Trash", "scarto.RAF"), R(300_000))
    scrivi(os.path.join(A_srv, "Capture", "y.RAF"), R(400_000))
    os.makedirs(os.path.join(A_srv, "Vuota", "Dentro"))
    # archivio solo pulito sull'SSD: niente da scrivere, due file in più sul server
    dati_p = R(200_000)
    archivio(os.path.join(SSD, "2025", "250401_Pulita.tzst"), [("250401_Pulita/Capture/a.RAF", dati_p)])
    B_srv = os.path.join(SRV, "2025", "250401_Pulita")
    scrivi(os.path.join(B_srv, "Capture", "a.RAF"), dati_p)
    scrivi(os.path.join(B_srv, "Capture", "b.RAF"), R(100_000))
    scrivi(os.path.join(B_srv, "Capture", "c.RAF"), R(100_000))

    el, log = analizza()
    a, b = el["2024/240201_Rifatta"], el["2025/250401_Pulita.tzst"]
    controlla(a["stato"] == "aggiornata" and a.get("da_controllare") and not a["selezionata"], "240201_Rifatta: aggiornata, da controllare, non spuntata")
    controlla(a["n_solo_server"] == 3 and a["byte_solo_server"] == 1_200_000, f"240201_Rifatta: 3 file solo sul server, 1,2 MB — {a['n_solo_server']}, {a['byte_solo_server']}")
    controlla(b["stato"] == "aggiornata" and b["byte_da_scrivere"] == 0 and b["n_solo_server"] == 2, "250401_Pulita: aggiornata anche se solo pulita")
    # c.RAF cambia sul server dopo l'analisi: non va eliminato
    os.utime(os.path.join(B_srv, "Capture", "c.RAF"), (T0 + 5, T0 + 5))
    es = copia(["2024/240201_Rifatta", "2025/250401_Pulita.tzst"])
    controlla(es["2024/240201_Rifatta"]["esito"] == "ok" and es["2024/240201_Rifatta"]["eliminati"] == 3, "240201_Rifatta: copiata, 3 file eliminati")
    controlla(es["2024/240201_Rifatta"]["cartelle_tolte"] == 4, f"240201_Rifatta: tolte Vecchia, Trash, Vuota, Vuota/Dentro — {es['2024/240201_Rifatta'].get('cartelle_tolte')}")

    def albero(radice):
        f, d = set(), set()
        for x, ds, fs in os.walk(radice):
            r = os.path.relpath(x, radice)
            d.update(os.path.normpath(os.path.join(r, y)) for y in ds)
            f.update(os.path.normpath(os.path.join(r, y)) for y in fs)
        return f, d
    fa, da = albero(A_ssd)
    fb, db = albero(A_srv)
    controlla(fa == fb and da == db, f"240201_Rifatta: sul server uguale all'SSD (file {sorted(fb)}, cartelle {sorted(db)})")
    controlla(es["2025/250401_Pulita.tzst"]["esito"] == "ok" and es["2025/250401_Pulita.tzst"]["eliminati"] == 1, "250401_Pulita: eliminato b.RAF")
    controlla(sorted(os.listdir(os.path.join(B_srv, "Capture"))) == ["a.RAF", "c.RAF"], "250401_Pulita: c.RAF, cambiato dopo l'analisi, resta")
    el_ = [x for x in os.listdir(os.path.join(DATI, "manifest")) if x.endswith(".eliminati")]
    voci = [l.split("\t")[0] for x in el_ for l in open(os.path.join(DATI, "manifest", x))]
    controlla(sorted(voci) == sorted(["documenti/1_wip/2024/240201_Rifatta/Capture/y.RAF", "documenti/1_wip/2024/240201_Rifatta/Trash/scarto.RAF",
                                      "documenti/1_wip/2024/240201_Rifatta/Vecchia/x.RAF", "documenti/1_wip/2025/250401_Pulita/Capture/b.RAF"]),
              f"elenco degli eliminati accanto al manifest: {voci}")
    el, log = analizza()
    controlla(el["2024/240201_Rifatta"]["stato"] == "identica", "240201_Rifatta ora identica")
    b = el["2025/250401_Pulita.tzst"]
    controlla(b["stato"] == "aggiornata" and b["n_solo_server"] == 1, "250401_Pulita: resta solo c.RAF da decidere")

    print("== 7. Interrompi a metà, poi ripresa")
    L_ssd = os.path.join(SSD, "2024", "240301_Lunga")
    for k in range(40):
        scrivi(os.path.join(L_ssd, "Capture", f"f{k:02d}.RAF"), R(1 << 20))
    archivio(os.path.join(SSD, "2025", "250501_LungoArch.tzst"),
             [("250501_LungoArch", None)] + [(f"250501_LungoArch/Capture/g{k:02d}.RAF", R(1 << 20)) for k in range(40)])
    el, log = analizza()
    api("/api/copia", {"scelte": {"2024/240301_Lunga": {}, "2025/250501_LungoArch.tzst": {}}})
    for _ in range(600):
        st = api("/api/stato")["stato"]
        if st.get("scritti", 0) >= 8 << 20:
            break
        time.sleep(0.05)
    api("/api/interrompi", {})
    aspetta("fine")
    es = {x["rel"]: x for x in api("/api/risultato")["esiti"]}
    L_srv, A_srv2 = os.path.join(SRV, "2024", "240301_Lunga"), os.path.join(SRV, "2025", "250501_LungoArch")
    finali = [f for f in os.listdir(os.path.join(L_srv, "Capture"))] if os.path.isdir(os.path.join(L_srv, "Capture")) else []
    controlla(es["2024/240301_Lunga"]["esito"] == "interrotta" and 0 < len([f for f in finali if f.endswith(".RAF")]) < 40,
              f"240301_Lunga: interrotta a metà, {len(finali)} file al loro posto")
    controlla(all(open(os.path.join(L_srv, "Capture", f), "rb").read() == open(os.path.join(L_ssd, "Capture", f), "rb").read()
                  for f in finali if f.endswith(".RAF")), "240301_Lunga: i file al loro posto sono identici all'SSD")
    tmp_l = [f for f in finali if f.startswith(".gi")]
    controlla(not tmp_l, f"240301_Lunga: niente file temporanei {tmp_l}")
    pronti = [x for x in os.listdir(os.path.join(A_srv2, "Capture"))] if os.path.isdir(os.path.join(A_srv2, "Capture")) else []
    controlla(es["2025/250501_LungoArch.tzst"]["esito"] == "interrotta", "250501_LungoArch: interrotta")
    print(f"   (archivio: {len(pronti)} file temporanei verificati tenuti per la ripresa)")
    el, log = analizza()
    controlla(el["2024/240301_Lunga"]["stato"] == "da_completare", "240301_Lunga: da completare")
    controlla(el["2025/250501_LungoArch.tzst"]["stato"] == "da_completare", "250501_LungoArch: da completare")
    n0 = api("/api/stato")["stato"]["log"][-1]["n"]
    es = copia(["2024/240301_Lunga", "2025/250501_LungoArch.tzst"])
    log = [r["s"] for r in api("/api/stato")["stato"]["log"] if r["n"] > n0]
    controlla(all(x["esito"] == "ok" for x in es.values()), "ripresa: tutte e due ok")
    if pronti:
        controlla(any("erano già scritti e verificati" in x for x in log), "250501_LungoArch: file già verificati riusati, non riscritti")
    for ssd_d, srv_d in ((L_ssd, L_srv), (os.path.join(SSD, "2025", "250501_LungoArch.tzst"), A_srv2)):
        if os.path.isdir(ssd_d):
            fa, _ = albero(ssd_d)
        else:
            fa = {f"Capture/g{k:02d}.RAF" for k in range(40)}
        fb, _ = albero(srv_d)
        controlla(fa == fb, f"{os.path.basename(srv_d)}: sul server tutti e soli i 40 file ({len(fb)})")
    el, log = analizza()
    controlla(el["2024/240301_Lunga"]["stato"] == "identica" and el["2025/250501_LungoArch.tzst"]["stato"] == "identica", "dopo la ripresa: identiche")

    print("== 8. nomi con spazio o punto finale")
    # sessione dell'SSD con lo spazio finale, già copiata così sul server da una versione vecchia
    G_ssd, G_vecchia = os.path.join(SSD, "2025", "250403_Giacosa 35 "), os.path.join(SRV, "2025", "250403_Giacosa 35 ")
    G_srv = os.path.join(SRV, "2025", "250403_Giacosa 35")
    dati_g, dati_h = R(300_000), R(200_000)
    for base in (G_ssd, G_vecchia):
        scrivi(os.path.join(base, "Capture", "a.RAF"), dati_g)
        scrivi(os.path.join(base, "Output", "foto.jpg "), dati_h)
    scrivi(os.path.join(G_ssd, "Output", "nuovo.jpg"), R(50_000))
    scrivi(os.path.join(G_ssd, "Output", "spazio dentro.jpg"), R(10_000))  # spazio in mezzo: va bene così
    # sessione nuova con nomi sporchi, cartella e archivio
    scrivi(os.path.join(SSD, "2025", "250404_Nuova. ", "x.jpg."), R(60_000))
    scrivi(os.path.join(SSD, "2025", "250404_Nuova. ", "Sotto.", "y.jpg"), R(60_000))
    archivio(os.path.join(SSD, "2025", "250405_Arch .tzst"), [("250405_Arch ", None), ("./250405_Arch ", None), ("250405_Arch /Capture", None),
                                                               ("250405_Arch /Capture/b.RAF ", R(80_000))])
    # due nomi che puliti diventano uguali: sull'SSD e sul server
    scrivi(os.path.join(SSD, "2025", "250406_Doppio", "a.jpg"), R(1000))
    scrivi(os.path.join(SSD, "2025", "250406_Doppio", "a.jpg "), R(1000))
    scrivi(os.path.join(SSD, "2024", "240601_X", "a.jpg"), R(1000))
    scrivi(os.path.join(SRV, "2024", "240601_X", "a.jpg"), R(1000))
    scrivi(os.path.join(SRV, "2024", "240601_X ", "a.jpg"), R(1000))

    el, log = analizza()
    g = el.get("2025/250403_Giacosa 35")
    controlla(g is not None and g["stato"] == "aggiornata" and g["n_da_rinominare"] == 2 and g["selezionata"],
              f"250403_Giacosa 35: riconosciuta (non nuova), 2 nomi da sistemare, spuntata — {g and (g['stato'], g.get('n_da_rinominare'))}")
    controlla(g is not None and g["n_nuovi"] == 2 and g["n_solo_server"] == 0, "250403_Giacosa 35: 2 file nuovi, niente da eliminare")
    controlla(g is not None and any("finiscono con uno spazio" in x for x in g["avvisi"]), "250403_Giacosa 35: avviso sui nomi")
    n = el.get("2025/250404_Nuova")
    controlla(n is not None and n["stato"] == "nuova" and n["dest"] == "2025/250404_Nuova", "250404_Nuova: nuova, destinazione con il nome pulito")
    ar = el.get("2025/250405_Arch .tzst")
    controlla(ar is not None and ar["stato"] == "nuova" and ar["dest"] == "2025/250405_Arch", f"250405_Arch: destinazione pulita — {ar and ar['dest']}")
    d = el.get("2025/250406_Doppio")
    controlla(d is not None and d["stato"] == "errore" and not d["selezionabile"], "250406_Doppio (a.jpg e «a.jpg »): errore, non copiabile")
    x = el.get("2024/240601_X")
    controlla(x is not None and x["stato"] == "errore" and "sistemali a mano" in " ".join(x["avvisi"]), "240601_X: due cartelle sul server, errore")

    es = copia(["2025/250403_Giacosa 35", "2025/250404_Nuova", "2025/250405_Arch .tzst"])
    controlla(all(v["esito"] == "ok" for v in es.values()), f"copia dei nomi sporchi: ok — {[v['esito'] for v in es.values()]}")
    controlla(not os.path.exists(G_vecchia) and os.path.isdir(G_srv), "250403_Giacosa 35: la cartella con lo spazio è stata rinominata, non duplicata")
    fg, dg = albero(G_srv)
    controlla(fg == {"Capture/a.RAF", "Output/foto.jpg", "Output/nuovo.jpg", "Output/spazio dentro.jpg"}, f"250403_Giacosa 35: nomi puliti sul server — {sorted(fg)}")
    controlla(open(os.path.join(G_srv, "Output", "foto.jpg"), "rb").read() == dati_h, "250403_Giacosa 35: il file rinominato è intatto")
    fn, dn = albero(os.path.join(SRV, "2025", "250404_Nuova"))
    controlla(fn == {"x.jpg", "Sotto/y.jpg"}, f"250404_Nuova: nomi puliti — {sorted(fn)}")
    fa_, _ = albero(os.path.join(SRV, "2025", "250405_Arch"))
    controlla(fa_ == {"Capture/b.RAF"}, f"250405_Arch: nomi puliti — {sorted(fa_)}")
    sporchi = [y for x, ds, fs in os.walk(SRV) for y in ds + fs if y != y.rstrip(" .") and not x.endswith("240601_X ") and y != "240601_X "]
    controlla(not sporchi, f"sul server nessun altro nome con spazio o punto finale — {sporchi}")
    rin = [l.split("\t")[:2] for f in os.listdir(os.path.join(DATI, "manifest")) if f.endswith(".rinominati")
           for l in open(os.path.join(DATI, "manifest", f), encoding="utf-8")]
    controlla(sorted(rin) == sorted([["2025/250403_Giacosa 35 /Output/foto.jpg ", "2025/250403_Giacosa 35 /Output/foto.jpg"],
                                     ["2025/250403_Giacosa 35 ", "2025/250403_Giacosa 35"]]), f"elenco dei rinominati accanto al manifest: {rin}")
    el, log = analizza()
    controlla(all(el[r]["stato"] == "identica" for r in ("2025/250403_Giacosa 35", "2025/250404_Nuova", "2025/250405_Arch .tzst")),
              f"dopo la copia: identiche — {[el[r]['stato'] for r in ('2025/250403_Giacosa 35', '2025/250404_Nuova', '2025/250405_Arch .tzst')]}")
finally:
    srv.terminate()
    srv.wait()

if errori:
    print(f"NUOVI: {len(errori)} PROBLEMI")
    sys.exit(1)
print("NUOVI OK")
