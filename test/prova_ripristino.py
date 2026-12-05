"""Blackout durante la sostituzione di un file: il ripristino deve lasciare sempre una versione intera.
Uso: python3.14 -I test/prova_ripristino.py <cartella_vuota>"""
import json, os, shutil, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
from motore import Motore, nome_tmp, SUFF_TMP, SUFF_OLD

T = os.path.abspath(sys.argv[1]); shutil.rmtree(T, ignore_errors=True)
D = os.path.join(T, "server/doc"); os.makedirs(D); os.makedirs(os.path.join(T, "ssd"))
dati = os.path.join(T, "dati"); os.makedirs(os.path.join(dati, "giornale"))
casi = {  # nome: (c'è il finale vecchio, c'è .old, c'è .tmp) = momento del blackout
    "a_prima_di_rinominare": (True, False, True),
    "b_vecchio_spostato": (False, True, True),
    "c_nuovo_al_posto": (True, True, False),   # il "finale" qui è già il nuovo
    "d_finito_senza_fatto": (True, False, False),
    "e_nuovo_file": (False, False, True),
}
righe = []
for nome, (fin_c, old_c, tmp_c) in casi.items():
    fin = os.path.join(D, nome + ".RAF"); tmp = nome_tmp(fin, SUFF_TMP); old = nome_tmp(fin, SUFF_OLD)
    nuovo_gia_al_posto = nome in ("c_nuovo_al_posto", "d_finito_senza_fatto")
    if fin_c: open(fin, "w").write("NUOVO" if nuovo_gia_al_posto else "vecchio")
    if old_c: open(old, "w").write("vecchio")
    if tmp_c: open(tmp, "w").write("NUOVO")
    righe.append({"t": "commit", "tmp": tmp, "fin": fin, "old": None if nome == "e_nuovo_file" else old, "size": 5,
                  "hash": "h" * 128, "manifest": os.path.join(dati, "m.b2"), "voce": "doc/" + nome + ".RAF"})
# più un file scritto a metà (solo "inizio") e uno verificato di un archivio (da tenere per la ripresa)
p_meta = os.path.join(D, ".giXXXX" + SUFF_TMP); open(p_meta, "w").write("mez")
p_arch = os.path.join(D, ".giYYYY" + SUFF_TMP); open(p_arch, "w").write("12345")
righe += [{"t": "inizio", "tmp": p_meta},
          {"t": "ok", "tmp": p_arch, "fin": os.path.join(D, "arch.RAF"), "size": 5, "mtime": 0, "hash": "x", "archivio": "A|5|1"}]
with open(os.path.join(dati, "giornale", "x.jsonl"), "w") as f:
    for r in righe: f.write(json.dumps(r) + "\n")
    f.write('{"t": "commit", "tmp": "tronc')  # ultima riga troncata dal blackout

m = Motore(os.path.join(T, "ssd"), os.path.join(T, "server"), dati)
print("messaggio:", m.ultimo_ripristino)
ok = True
for nome in casi:
    fin = os.path.join(D, nome + ".RAF")
    c = open(fin).read() if os.path.exists(fin) else "MANCA"
    print(f"  {nome:24s} -> {c}")
    ok &= c == "NUOVO"
rimasti = sorted(x for x in os.listdir(D) if x.startswith(".gi"))
print("  avanzi:", rimasti, "| pronti per la ripresa:", list(m.riprendibili))
ok &= rimasti == [os.path.basename(p_arch)] and list(m.riprendibili) == [os.path.join(D, "arch.RAF")]
ok &= len(open(os.path.join(dati, "m.b2")).readlines()) == 5
print("RIPRISTINO OK" if ok else "RIPRISTINO SBAGLIATO")
