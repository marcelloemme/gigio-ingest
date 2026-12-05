#!/bin/bash
# Prova di resistenza: blackout simulati (kill -9) e SSD scollegato durante la copia, poi ripresa.
# Uso: test/prova_interruzioni.sh <cartella_vuota>    (solo sul Mac, con dati finti)
set -uo pipefail
T=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
QUI=$(cd "$(dirname "$0")/.." && pwd)
PY=/opt/homebrew/bin/python3.14
PORTA=8799
URL=http://localhost:$PORTA

python_dati() {
"$PY" -I - "$T" <<'EOF'
import os, subprocess, sys, shutil
T = sys.argv[1]
ssd = os.path.join(T, "ssd/M1/1_wip/2026")
os.makedirs(ssd + "/261201_Cartella/Capture")
for i in range(10):
    with open(f"{ssd}/261201_Cartella/Capture/IMG{i:03d}.RAF", "wb") as f: f.write(os.urandom(30 << 20))
tmp = os.path.join(T, "_t/261202_Archivio/Capture"); os.makedirs(tmp)
for i in range(10):
    with open(f"{tmp}/IMG{i:03d}.RAF", "wb") as f: f.write(os.urandom(30 << 20))
subprocess.run(f'cd "{T}/_t" && gtar -cf - 261202_Archivio | zstd -q -1 -o "{ssd}/261202_Archivio.tzst"', shell=True, check=True)
shutil.rmtree(os.path.join(T, "_t"))
os.makedirs(os.path.join(T, "documenti/1_wip")); os.makedirs(os.path.join(T, "dati"))
EOF
}

avvia() {  # $1 = RALLENTA
  cd "$QUI/app" || exit 1
  SORGENTE=$T/ssd DESTINAZIONE=$T DATI=$T/dati PORTA=$PORTA RALLENTA=$1 "$PY" -I server.py >> "$T/server.log" 2>&1 &
  echo $! > "$T/pid"; cd - >/dev/null
  for _ in $(seq 50); do curl -s -o /dev/null $URL/api/stato && return; sleep 0.1; done
}
blackout() { kill -9 "$(cat "$T/pid")"; sleep 0.5; echo "   ⚡ blackout simulato (kill -9)"; }
fase() { curl -s $URL/api/stato | "$PY" -c "import json,sys;print(json.load(sys.stdin)['stato']['fase'])"; }
aspetta() { for _ in $(seq 600); do [ "$(fase)" = "$1" ] && return; sleep 0.2; done; echo "timeout aspettando $1"; exit 1; }
analizza() { curl -s -XPOST $URL/api/analizza -d '{"sorgente":"M1/1_wip","destinazione":"documenti/1_wip"}' >/dev/null; aspetta riepilogo; }
stati() { curl -s $URL/api/analisi | "$PY" -c "
import json,sys
for e in json.load(sys.stdin)['elementi']: print('  ', e['stato'].ljust(14), e['rel'].ljust(28), 'da scrivere:', e['n_nuovi']+e['n_cambiati'], '|', ' / '.join(e['avvisi']))"; }
copia() { curl -s -XPOST $URL/api/copia -d "{\"scelte\":{$1}}" >/dev/null; }
quanti_scritti() { cat "$T"/dati/rapporti/*copia*/log.txt 2>/dev/null | grep -c "scritto e verificato"; }
controllo_finale() {
  echo "== controllo finale"
  (cd "$T" && cat dati/manifest/*.b2 | sort -u -k2 | gb2sum -c --quiet - && echo "   manifest: tutto OK ($(cat dati/manifest/*.b2 | sort -u -k2 | wc -l | tr -d ' ') file)")
  diff -rq "$T/ssd/M1/1_wip/2026/261201_Cartella" "$T/documenti/1_wip/2026/261201_Cartella" && echo "   cartella identica all'SSD"
  mkdir -p "$T/_x" && zstd -dc "$T/ssd/M1/1_wip/2026/261202_Archivio.tzst" | gtar -xf - -C "$T/_x" \
    && diff -rq "$T/_x/261202_Archivio" "$T/documenti/1_wip/2026/261202_Archivio" && echo "   archivio identico all'estrazione di riferimento"
  echo "   avanzi sul server: $(find "$T/documenti" -name '.gi*' -o -name '.gigio-ingest-incompleta' | wc -l | tr -d ' ')"
}

rm -rf "$T"; mkdir -p "$T"; python_dati
SCELTE='"2026/261201_Cartella":{},"2026/261202_Archivio.tzst":{}'

echo "== 1. blackout a metà della cartella"
avvia 0.03; analizza; copia "$SCELTE"
for _ in $(seq 400); do [ "$(quanti_scritti)" -ge 4 ] && break; sleep 0.1; done
blackout
echo "   file definitivi sul server: $(find "$T/documenti" -name 'IMG*' | wc -l | tr -d ' '), temporanei: $(find "$T/documenti" -name '*.gigio-ingest-tmp' | wc -l | tr -d ' ')"

echo "== 2. riavvio: ripristino automatico e nuova analisi"
avvia 0.03; grep -h "copia interrotta" "$T/dati/rapporti"/*/log.txt 2>/dev/null | tail -1
analizza; stati

echo "== 3. ripresa, poi blackout a metà dell'archivio"
copia "$SCELTE"
for _ in $(seq 600); do [ "$(find "$T/documenti/1_wip/2026/261202_Archivio" -name '*.gigio-ingest-tmp' 2>/dev/null | wc -l)" -ge 5 ] && break; sleep 0.1; done
blackout
echo "   temporanei verificati dell'archivio: $(find "$T/documenti/1_wip/2026/261202_Archivio" -name '*.gigio-ingest-tmp' | wc -l | tr -d ' ')"

echo "== 4. riavvio e ripresa dell'archivio (i file già verificati non si riscrivono)"
avvia 0; analizza; stati
curl -s $URL/api/stato | "$PY" -c "import json,sys;print('   messaggio di ripristino:', json.load(sys.stdin)['ripristino'])"
copia '"2026/261202_Archivio.tzst":{}'; aspetta fine
grep -h "erano già scritti e verificati" "$T"/dati/rapporti/*copia*/log.txt | tail -1

echo "== 5. SSD scollegato durante la copia"
rm -rf "$T/documenti/1_wip/2026/261201_Cartella"; rm -f "$T/dati/indici/"*
curl -s -XPOST $URL/api/ricomincia -d '{}' >/dev/null; kill "$(cat "$T/pid")"; sleep 0.5; avvia 0.03; analizza
copia '"2026/261201_Cartella":{}'
for _ in $(seq 400); do [ "$(find "$T/documenti" -path '*261201_Cartella*' -name 'IMG*' | wc -l)" -ge 3 ] && break; sleep 0.1; done
mv "$T/ssd/M1" "$T/ssd/.M1-scollegato"; echo "   🔌 SSD scollegato"
aspetta fine
curl -s $URL/api/risultato | "$PY" -c "import json,sys;r=json.load(sys.stdin);print('   fermata:',r['fermata'],'|',[(x['rel'],x['esito'],x.get('file')) for x in r['esiti']])"
mv "$T/ssd/.M1-scollegato" "$T/ssd/M1"; echo "   🔌 SSD ricollegato"
curl -s -XPOST $URL/api/ricomincia -d '{}' >/dev/null; analizza; stati
copia '"2026/261201_Cartella":{}'; aspetta fine
kill "$(cat "$T/pid")"
controllo_finale
