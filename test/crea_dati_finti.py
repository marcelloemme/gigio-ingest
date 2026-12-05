#!/usr/bin/env python3
"""Crea un finto SSD (ssd/M1/1_wip) e un finto server (documenti/1_wip) per provare l'ingest.
Uso: python3.14 -I crea_dati_finti.py <cartella_vuota>
Copre: cartelle e .tzst nuove, identiche, aggiornate, in conflitto, .zip sul server,
nomi con accenti in NFD (come macOS), file ._* e .DS_Store, archivio rovinato, formato non gestito."""
import os
import shutil
import subprocess
import sys
import time
import unicodedata

R = os.path.abspath(sys.argv[1])
SSD = os.path.join(R, "ssd", "M1", "1_wip")
SRV = os.path.join(R, "documenti", "1_wip")
GIORNO = 86400
T0 = time.time() - 30 * GIORNO


def nfd(s):
    return unicodedata.normalize("NFD", s)


def scrivi(p, contenuto, mtime=T0):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(contenuto if isinstance(contenuto, bytes) else contenuto.encode())
    os.utime(p, (mtime, mtime))


def sessione(base, nome, file, mtime=T0, macos=True):
    for rel, dim in file.items():
        scrivi(os.path.join(base, nome, rel), os.urandom(dim) if dim else b"", mtime)
        if macos:
            d, f = os.path.split(os.path.join(base, nome, rel))
            scrivi(os.path.join(d, "._" + f), b"AppleDouble")
    if macos:
        scrivi(os.path.join(base, nome, ".DS_Store"), b"ds")


def tzst(cartella_madre, nome, destinazione):
    tar = shutil.which("gtar") or "tar"
    subprocess.run(f'cd "{cartella_madre}" && "{tar}" -cf - "{nome}" | zstd -q -19 -T0 -o "{destinazione}"',
                   shell=True, check=True)


shutil.rmtree(R, ignore_errors=True)
os.makedirs(SSD)
os.makedirs(SRV)
tmp = os.path.join(R, "_lavoro")
MB = 1 << 20

# 1. cartella nuova con accenti NFD
sessione(os.path.join(SSD, "2024"), nfd("240301_Città nuova"),
         {"Capture/DSCF0001.RAF": 3 * MB, "Capture/DSCF0002.RAF": 2 * MB,
          nfd("Output/ahimè/finale.jpg"): 400_000, "CaptureOne/Settings/x.cos": 2000, "vuoto.txt": 0})
os.makedirs(os.path.join(SSD, "2024", nfd("240301_Città nuova"), "Selects"))  # cartella vuota

# 2. cartella aggiornata: un file cambiato, uno nuovo, uno solo sul server
sessione(os.path.join(SRV, "2024"), "240402_Aggiornata", {"Capture/a.RAF": 1 * MB, "Capture/b.RAF": 1 * MB, "Output/vecchio.jpg": 100_000}, macos=False)
shutil.copytree(os.path.join(SRV, "2024", "240402_Aggiornata"), os.path.join(SSD, "2024", "240402_Aggiornata"))
os.remove(os.path.join(SSD, "2024", "240402_Aggiornata", "Output/vecchio.jpg"))
scrivi(os.path.join(SSD, "2024", "240402_Aggiornata", "Capture/b.RAF"), os.urandom(MB + 5), T0 + GIORNO)
scrivi(os.path.join(SSD, "2024", "240402_Aggiornata", "Output/nuovo.jpg"), os.urandom(200_000), T0 + GIORNO)
for dp, dn, fn in os.walk(os.path.join(SRV, "2024", "240402_Aggiornata")):
    for f in fn:
        p = os.path.join(dp, f)
        q = p.replace(SRV, SSD)
        if os.path.exists(q) and f != "b.RAF":
            os.utime(q, (os.stat(p).st_mtime,) * 2)

# 3. .tzst nuovo (con ._ e .DS_Store dentro, come quelli di BetterZip del 13/01/2026)
sessione(tmp, "250210_Mostra", {"Capture/DSCF1.RAF": 4 * MB, "Capture/DSCF2.RAF": 4 * MB, nfd("Output/però.psd"): 2 * MB})
os.makedirs(os.path.join(SSD, "2025"))
tzst(tmp, "250210_Mostra", os.path.join(SSD, "2025", "250210_Mostra.tzst"))

# 4. .tzst identico a una cartella del server (stessa data e contenuto)
sessione(tmp, "250301_Identica", {"Capture/a.RAF": 1 * MB, "Output/b.jpg": 300_000}, macos=False)
tzst(tmp, "250301_Identica", os.path.join(SSD, "2025", "250301_Identica.tzst"))
shutil.copytree(os.path.join(tmp, "250301_Identica"), os.path.join(SRV, "2025", "250301_Identica"))

# 5. .tar.zst.tar.zst aggiornato: un file diverso, uno con la data diversa ma stesso contenuto
sessione(tmp, "250401_Arch aggiornata", {"Capture/a.RAF": 1 * MB, "Capture/b.RAF": 1 * MB, "Output/c.jpg": 100_000}, macos=False)
shutil.copytree(os.path.join(tmp, "250401_Arch aggiornata"), os.path.join(SRV, "2025", "250401_Arch aggiornata"))
os.utime(os.path.join(SRV, "2025", "250401_Arch aggiornata", "Capture/a.RAF"), (T0 - GIORNO,) * 2)  # stessa roba, data più vecchia
scrivi(os.path.join(tmp, "250401_Arch aggiornata", "Output/c.jpg"), os.urandom(100_000), T0 + GIORNO)  # stessa dimensione, contenuto nuovo
tzst(tmp, "250401_Arch aggiornata", os.path.join(SSD, "2025", "250401_Arch aggiornata.tar.zst.tar.zst"))

# 6. conflitto: sul server un file più recente
sessione(os.path.join(SSD, "2025"), "250501_Conflitto", {"Capture/a.RAF": MB, "Output/x.jpg": 50_000}, macos=False)
shutil.copytree(os.path.join(SSD, "2025", "250501_Conflitto"), os.path.join(SRV, "2025", "250501_Conflitto"))
scrivi(os.path.join(SRV, "2025", "250501_Conflitto", "Output/x.jpg"), os.urandom(60_000), time.time())

# 7. sul server è ancora .zip
sessione(tmp, "230129_Zippata", {"a.RAF": MB}, macos=False)
os.makedirs(os.path.join(SSD, "2023"))
tzst(tmp, "230129_Zippata", os.path.join(SSD, "2023", "230129_Zippata.tzst"))
os.makedirs(os.path.join(SRV, "2023"))
subprocess.run(f'cd "{tmp}" && zip -qr "{SRV}/2023/230129_Zippata.zip" 230129_Zippata', shell=True, check=True)

# 8. sessione su più anni, nuova, con una versione vecchia sul server in 2023
sessione(SSD, "22-24_Progetto lungo", {"2022/a.RAF": MB, "2024/b.RAF": MB})
sessione(os.path.join(SRV, "2023"), "230129_Progetto lungo", {"a.RAF": MB}, macos=False)
sessione(os.path.join(SSD, "2023"), "230129_Altro nome", {"a.RAF": 1000}, macos=False)

# 9. formato non gestito, file sciolto, archivio rovinato
scrivi(os.path.join(SSD, "2025", "250601_strano.zip"), b"PK\x03\x04finto")
scrivi(os.path.join(SSD, "2025", "nota.txt"), "appunti")
os.makedirs(os.path.join(SSD, "2026"))
sessione(tmp, "260101_Rotto", {"a.RAF": 3 * MB}, macos=False)
p = os.path.join(SSD, "2026", "260101_Rotto.tzst")
tzst(tmp, "260101_Rotto", p)
with open(p, "r+b") as f:
    f.seek(os.path.getsize(p) // 2)
    b = f.read(1)
    f.seek(-1, 1)
    f.write(bytes([b[0] ^ 0xFF]))
scrivi(os.path.join(SSD, "._2025"), b"x")

shutil.rmtree(tmp)
os.makedirs(os.path.join(R, "dati"))
print("pronto:", R)
