#!/usr/bin/env python3
"""Espansione degli archivi che sono già sul server.
Uso: python3.14 -I test/prova_archivi.py <cartella_vuota>      (stampa "ARCHIVI OK" se tutto torna)

Casi:
- zip con un'unica cartella, roba di macOS, nome con accento in NFD, cartella vuota, data nel campo UT;
- zip con i file sciolti; zip la cui cartella ha un altro nome; .tzst; zip fuori dalle cartelle-anno;
- zip rovinato (CRC sbagliato): errore, l'archivio resta, niente cartelle;
- cartella già presente e identica: si cancella solo l'archivio; già presente e diversa: non si tocca niente;
- zip dentro una sessione (consegna): non si elenca;
- cartella temporanea di un'espansione interrotta: si toglie;
- Interrompi a metà: l'archivio resta intero, niente cartella né temporanei; poi l'espansione riesce.
"""
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import time
import unicodedata
import urllib.request
import zipfile
from compression import zstd

T = os.path.abspath(sys.argv[1])
shutil.rmtree(T, ignore_errors=True)
W = os.path.join(T, "server", "documenti", "1_wip")
DATI = os.path.join(T, "dati")
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
PORTA = 8797
URL = f"http://localhost:{PORTA}"
MT = 1_700_000_000  # data dei file negli archivi
errori = []
R = os.urandom


def controlla(cond, msg):
    print(("   ok   " if cond else "   NO   ") + msg)
    if not cond:
        errori.append(msg)


def fai_zip(dest, voci, ut=True):
    """voci: [(nome, bytes o None per cartella)]"""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for nome, dati in voci:
            zi = zipfile.ZipInfo(nome, time.localtime(MT)[:6])
            if ut:
                zi.extra = struct.pack("<HHBi", 0x5455, 5, 1, MT)
            if dati is None:
                zi.external_attr = 0o40755 << 16 | 0x10
                z.writestr(zi, b"")
            else:
                zi.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(zi, dati)


def scrivi(p, dati):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(dati)


grandi = {f"Capture/g{k:02d}.RAF": R(1 << 20) for k in range(30)}
a_raf, e_jpg = R(2 << 20), R(300_000)
nfd = unicodedata.normalize("NFD", "è.jpg")
fai_zip(os.path.join(W, "2024", "240101_Zip.zip"), [
    ("240101_Zip/", None), ("240101_Zip/Capture/a.RAF", a_raf), (f"240101_Zip/Output/{nfd}", e_jpg),
    ("240101_Zip/Selects/", None), ("__MACOSX/240101_Zip/._a.RAF", b"x"), ("240101_Zip/Capture/._a.RAF", b"x"),
    ("240101_Zip/.DS_Store", b"x")])
fai_zip(os.path.join(W, "2024", "240102_Sciolti.zip"), [("a.jpg", R(1000)), ("b.jpg", R(1000))], ut=False)
fai_zip(os.path.join(W, "2022", "221231_marcochiara.zip"), [("marcochiara/x.RAF", R(5000))])
fai_zip(os.path.join(W, "23-25_Lungo.zip"), [("23-25_Lungo/y.RAF", R(5000))])
# nomi con spazio o punto finale: si espandono puliti; una cartella sporca già presente blocca
fai_zip(os.path.join(W, "2022", "220101_Spazio .zip"), [("220101_Spazio /a.jpg.", R(3000))])
fai_zip(os.path.join(W, "2022", "220102_Sporca.zip"), [("220102_Sporca/a.jpg", R(3000))])
scrivi(os.path.join(W, "2022", "220102_Sporca ", "a.jpg"), R(3000))
# .tzst
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
    for nome, dati in (("250101_Tz/Capture/t.RAF", R(400_000)), ("250101_Tz/._t.RAF", b"x")):
        ti = tarfile.TarInfo(nome)
        ti.size, ti.mtime = len(dati), MT
        tf.addfile(ti, io.BytesIO(dati))
scrivi(os.path.join(W, "2025", "250101_Tz.tzst"), zstd.compress(buf.getvalue(), options={zstd.CompressionParameter.checksum_flag: 1}))
# zip rovinato: un byte cambiato nei dati compressi
p = os.path.join(W, "2024", "240103_Rotto.zip")
fai_zip(p, [("240103_Rotto/a.RAF", R(200_000)), ("240103_Rotto/b.RAF", R(200_000))])
with zipfile.ZipFile(p) as z:
    zi = z.getinfo("240103_Rotto/b.RAF")
    off = zi.header_offset + 30 + len(zi.filename.encode()) + len(zi.extra) + 1000
with open(p, "r+b") as f:
    f.seek(off)
    c = f.read(1)
    f.seek(off)
    f.write(bytes([c[0] ^ 0xFF]))
# cartella già presente, identica e diversa
d1, d2 = R(100_000), R(100_000)
fai_zip(os.path.join(W, "2023", "230101_Doppio.zip"), [("230101_Doppio/a.RAF", d1), ("__MACOSX/230101_Doppio/._a.RAF", b"x")])
scrivi(os.path.join(W, "2023", "230101_Doppio", "a.RAF"), d1)
fai_zip(os.path.join(W, "2023", "230102_DoppioDiverso.zip"), [("230102_DoppioDiverso/a.RAF", d2)])
scrivi(os.path.join(W, "2023", "230102_DoppioDiverso", "a.RAF"), R(100_000))
# consegna dentro una sessione: non va toccata
scrivi(os.path.join(W, "2024", "240000_Sess", "Output", "consegna.zip"), b"PK")
fai_zip(os.path.join(W, "2024", "240000_Sess", "Output", "consegna.zip"), [("x.jpg", b"x")])
# avanzo di un'espansione interrotta
os.makedirs(os.path.join(W, "2024", ".gigio-espansione-abcdef123456", "Capture"))
# archivio grande per l'interruzione
fai_zip(os.path.join(W, "2026", "260101_Grande.zip"), [(f"260101_Grande/{k}", v) for k, v in grandi.items()])
os.makedirs(DATI)
os.makedirs(os.path.join(T, "ssd"))

env = dict(os.environ, SORGENTE=os.path.join(T, "ssd"), DESTINAZIONE=os.path.join(T, "server"), DATI=DATI,
           PORTA=str(PORTA), PARALLELI_COPIA="2", RALLENTA="0.03")
srv = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=APP, env=env,
                       stdout=open(os.path.join(T, "server.log"), "w"), stderr=subprocess.STDOUT)


def api(percorso, corpo=None):
    req = urllib.request.Request(URL + percorso, data=None if corpo is None else json.dumps(corpo).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def aspetta(fase):
    for _ in range(1200):
        st = api("/api/stato")
        if st["stato"]["fase"] == fase and not st["occupato"]:
            return st
        time.sleep(0.1)
    raise SystemExit(f"timeout aspettando {fase}")


def cerca():
    api("/api/archivi/cerca", {"cartella": "documenti/1_wip"})
    aspetta("esp_riepilogo")
    return {e["rel"]: e for e in api("/api/archivi")["elementi"]}


def espandi(rels):
    api("/api/archivi/espandi", {"scelte": rels})
    aspetta("esp_fine")
    r = api("/api/archivi/risultato")
    api("/api/ricomincia", {})
    return {x["rel"]: x for x in r["esiti"]}, r


def albero(radice):
    out = set()
    for d, ds, fs in os.walk(radice):
        r = os.path.relpath(d, radice)
        out.update(os.path.normpath(os.path.join(r, x)) + "/" for x in ds)
        out.update(os.path.normpath(os.path.join(r, x)) for x in fs)
    return out


try:
    for _ in range(50):
        try:
            api("/api/stato")
            break
        except OSError:
            time.sleep(0.1)

    print("== 1. ricerca")
    el = cerca()
    attesi = {"2024/240101_Zip.zip", "2024/240102_Sciolti.zip", "2022/221231_marcochiara.zip", "23-25_Lungo.zip",
              "2025/250101_Tz.tzst", "2024/240103_Rotto.zip", "2023/230101_Doppio.zip", "2023/230102_DoppioDiverso.zip",
              "2026/260101_Grande.zip", "2022/220101_Spazio .zip", "2022/220102_Sporca.zip"}
    controlla(set(el) == attesi, f"archivi trovati: tutti e soli quelli di sessione ({sorted(set(el) ^ attesi)})")
    z = el["2024/240101_Zip.zip"]
    controlla(z["stato"] == "pronto" and z["n_file"] == 2 and z["dest"] == "2024/240101_Zip" and z["esclusi_macos"] == 3,
              f"240101_Zip: 2 file, roba di macOS scartata, destinazione giusta ({z['n_file']}, {z['esclusi_macos']})")
    m = el["2022/221231_marcochiara.zip"]
    controlla(m["dest"] == "2022/221231_marcochiara" and any("marcochiara" in a for a in m["avvisi"]), "marcochiara: cartella rinominata come l'archivio, con avviso")
    controlla(el["2023/230101_Doppio.zip"]["stato"] == "doppio", "230101_Doppio: cartella già presente")
    controlla(el["2022/220101_Spazio .zip"]["dest"] == "2022/220101_Spazio", "220101_Spazio: destinazione senza lo spazio finale")
    controlla(el["2022/220102_Sporca.zip"]["stato"] == "errore" and "spazio" in el["2022/220102_Sporca.zip"]["avvisi"][0],
              "220102_Sporca: c'è già la cartella con lo spazio finale, errore")
    controlla(el["2024/240103_Rotto.zip"]["stato"] == "pronto", "240103_Rotto: l'indice si legge (il danno si scopre estraendo)")
    controlla(api("/api/archivi")["avanzi"] == [".gigio-espansione-abcdef123456"], "avanzo di un'espansione interrotta segnalato")
    api("/api/ricomincia", {})

    print("== 2. Interrompi a metà")
    cerca()
    api("/api/archivi/espandi", {"scelte": ["2026/260101_Grande.zip"]})
    for _ in range(400):
        if api("/api/stato")["stato"].get("scritti", 0) >= 6 << 20:
            break
        time.sleep(0.05)
    api("/api/interrompi", {})
    aspetta("esp_fine")
    r = api("/api/archivi/risultato")
    api("/api/ricomincia", {})
    controlla(r["esiti"][0]["esito"] == "interrotta", "260101_Grande: interrotto")
    controlla(os.path.isfile(os.path.join(W, "2026", "260101_Grande.zip")), "260101_Grande: l'archivio è ancora lì")
    controlla(os.listdir(os.path.join(W, "2026")) == ["260101_Grande.zip"], f"niente cartella né temporanei: {os.listdir(os.path.join(W, '2026'))}")
    controlla(not os.path.exists(os.path.join(W, "2024", ".gigio-espansione-abcdef123456")), "avanzo tolto all'avvio")

    print("== 3. espansione di tutto")
    el = cerca()
    es, r = espandi(sorted(x for x in el if el[x]["stato"] != "errore"))
    for x in ("2024/240101_Zip.zip", "2024/240102_Sciolti.zip", "2022/221231_marcochiara.zip", "23-25_Lungo.zip",
              "2025/250101_Tz.tzst", "2026/260101_Grande.zip"):
        controlla(es[x]["esito"] == "espanso" and not os.path.exists(os.path.join(W, *x.split("/"))), f"{x}: espanso, archivio cancellato")
    controlla(albero(os.path.join(W, "2024", "240101_Zip")) == {"Capture/", "Output/", "Selects/", "Capture/a.RAF", unicodedata.normalize("NFC", "Output/è.jpg")},
              f"240101_Zip: albero giusto, nome in NFC, niente macOS ({sorted(albero(os.path.join(W, '2024', '240101_Zip')))})")
    p = os.path.join(W, "2024", "240101_Zip", "Capture", "a.RAF")
    controlla(open(p, "rb").read() == a_raf and abs(os.path.getmtime(p) - MT) < 1, "240101_Zip: contenuto e data giusti")
    controlla(sorted(os.listdir(os.path.join(W, "2024", "240102_Sciolti"))) == ["a.jpg", "b.jpg"], "240102_Sciolti: file nella cartella con il nome dell'archivio")
    controlla(os.listdir(os.path.join(W, "2022", "221231_marcochiara")) == ["x.RAF"], "marcochiara: contenuto in 221231_marcochiara")
    controlla(albero(os.path.join(W, "2022", "220101_Spazio")) == {"a.jpg"}, "220101_Spazio: espanso con i nomi puliti")
    controlla(albero(os.path.join(W, "2025", "250101_Tz")) == {"Capture/", "Capture/t.RAF"}, ".tzst espanso, niente macOS")
    controlla(es["2024/240103_Rotto.zip"]["esito"] == "errore" and os.path.isfile(os.path.join(W, "2024", "240103_Rotto.zip"))
              and not os.path.exists(os.path.join(W, "2024", "240103_Rotto")), "240103_Rotto: errore, archivio al suo posto, niente cartella")
    controlla(es["2023/230101_Doppio.zip"]["esito"] == "gia_espanso" and not os.path.exists(os.path.join(W, "2023", "230101_Doppio.zip"))
              and open(os.path.join(W, "2023", "230101_Doppio", "a.RAF"), "rb").read() == d1, "230101_Doppio: cartella identica, cancellato solo l'archivio")
    controlla(es["2023/230102_DoppioDiverso.zip"]["esito"] == "errore" and os.path.isfile(os.path.join(W, "2023", "230102_DoppioDiverso.zip")),
              "230102_DoppioDiverso: diverso, archivio al suo posto")
    controlla(os.path.isfile(os.path.join(W, "2024", "240000_Sess", "Output", "consegna.zip")), "consegna dentro la sessione: non toccata")
    tmp = [d for d, ds, fs in os.walk(os.path.join(T, "server")) for x in ds + fs if x.startswith(".gigio")]
    controlla(not tmp, f"nessun temporaneo rimasto {tmp}")

    print("== 4. manifest ed elenco degli archivi cancellati")
    righe = [l for x in os.listdir(os.path.join(DATI, "manifest")) if x.endswith(".b2") for l in open(os.path.join(DATI, "manifest", x))]
    sbagliati = []
    for l in righe:
        h, rel = l.rstrip("\n").split("  ", 1)
        with open(os.path.join(T, "server", rel), "rb") as f:
            if hashlib.blake2b(f.read()).hexdigest() != h:
                sbagliati.append(rel)
    controlla(len(righe) == 2 + 2 + 1 + 1 + 1 + 1 + 30 and not sbagliati, f"manifest: {len(righe)} righe, tutte giuste {sbagliati[:3]}")
    canc = [l.split("\t")[0] for x in os.listdir(os.path.join(DATI, "manifest")) if x.endswith(".eliminati") for l in open(os.path.join(DATI, "manifest", x))]
    controlla(len(canc) == 8 and "documenti/1_wip/2023/230101_Doppio.zip" in canc, f"elenco degli archivi cancellati: {len(canc)}")
    el = cerca()
    controlla(set(el) == {"2024/240103_Rotto.zip", "2023/230102_DoppioDiverso.zip", "2022/220102_Sporca.zip"}, f"nuova ricerca: restano solo i tre da guardare ({sorted(el)})")
finally:
    srv.terminate()
    srv.wait()

if errori:
    print(f"ARCHIVI: {len(errori)} PROBLEMI")
    sys.exit(1)
print("ARCHIVI OK")
