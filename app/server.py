"""Pagina web dell'ingest. Solo libreria standard di Python 3.14.

Variabili d'ambiente:
  SORGENTE      dove sono montati gli SSD (nel container: /ssd = /mnt/disks, sola lettura)
  DESTINAZIONE  le share del server (nel container: /server = /mnt/user; mai /mnt/diskX)
  DATI          indici, manifest e rapporti (nel container: /data = appdata)
  PORTA         porta HTTP (8765)
"""
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from motore import ErroreIngest, Motore  # noqa: E402

os.umask(0)  # cartelle 777 e file 666, come il resto delle share
QUI = os.path.dirname(os.path.abspath(__file__))
MOTORE = Motore(
    os.environ.get("SORGENTE", "/ssd"),
    os.environ.get("DESTINAZIONE", "/server"),
    os.environ.get("DATI", "/data"),
)
LIMITE_LISTA = 300
LISTE = ("nuovi", "cambiati", "piu_piccoli", "recenti_server", "solo_server", "da_rinominare")


def leggera(analisi):
    """Analisi senza gli elenchi completi dei file (troppo pesanti per la pagina)."""
    if not analisi:
        return None
    out = dict(analisi)
    els = []
    for el in analisi["elementi"]:
        e = dict(el)
        for k in LISTE:
            e["n_" + k] = len(el.get(k, []))
            e[k] = [] if el["stato"] == "nuova" and k == "nuovi" else el.get(k, [])[:LIMITE_LISTA]
        els.append(e)
    out["elementi"] = els
    return out


class Gestore(BaseHTTPRequestHandler):
    server_version = "gigio-ingest"

    def log_message(self, fmt, *args):
        pass

    def _json(self, dati, codice=200):
        b = json.dumps(dati, ensure_ascii=False).encode()
        self.send_response(codice)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _file(self, percorso, tipo, scarica=None):
        try:
            with open(percorso, "rb") as f:
                b = f.read()
        except OSError:
            return self._json({"errore": "file non trovato"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(b)))
        if scarica:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(scarica)}")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        m = MOTORE
        if u.path in ("/", "/index.html"):
            return self._file(os.path.join(QUI, "static", "index.html"), "text/html; charset=utf-8")
        if u.path == "/api/stato":
            dal = int(q.get("dal", ["0"])[0])
            return self._json({
                "dischi": m.dischi(), "server_ok": m.server_ok(), "occupato": m.occupato(),
                "disco": m.disco, "sorgente": m.src_rel, "destinazione": m.dst_rel,
                "preferenze": m.preferenze(), "ripristino": m.ultimo_ripristino, "ha_analisi": m.analisi is not None, "ha_risultato": m.risultato is not None,
                "stato": m.stato.istantanea(dal),
            })
        if u.path == "/api/sfoglia":
            try:
                return self._json(m.sfoglia(q.get("quale", ["sorgente"])[0], q.get("percorso", [""])[0]))
            except ErroreIngest as ex:
                return self._json({"errore": str(ex)}, 409)
        if u.path == "/api/analisi":
            return self._json(leggera(m.analisi))
        if u.path == "/api/voce":
            rel = q.get("rel", [""])[0]
            for el in (m.analisi or {}).get("elementi", []):
                if el["rel"] == rel:
                    return self._json({k: el.get(k, []) for k in LISTE})
            return self._json({"errore": "voce non trovata"}, 404)
        if u.path == "/api/risultato":
            return self._json(m.risultato)
        if u.path == "/api/archivi":
            a = m.esp_analisi
            return self._json(None if not a else {**a, "elementi": [{k: v for k, v in e.items() if k != "percorso"} for e in a["elementi"]]})
        if u.path == "/api/archivi/risultato":
            return self._json(m.esp_risultato)
        if u.path.startswith("/scarica/"):
            parti = u.path.split("/")
            nome = os.path.basename(urllib.parse.unquote(parti[-1]))
            if parti[2] == "manifest":
                return self._file(os.path.join(m.dati, "manifest", nome), "text/plain; charset=utf-8", nome)
            if parti[2] == "eliminati":
                return self._file(os.path.join(m.dati, "manifest", nome), "text/plain; charset=utf-8", nome)
            if parti[2] == "log":
                return self._file(os.path.join(m.dati, "rapporti", nome, "log.txt"), "text/plain; charset=utf-8", f"{nome}.txt")
        self._json({"errore": "non trovato"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            corpo = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json({"errore": "richiesta non valida"}, 400)
        m = MOTORE
        try:
            if self.path == "/api/analizza":
                m.avvia_analisi(corpo["sorgente"], corpo["destinazione"], bool(corpo.get("rileggi")))
            elif self.path == "/api/archivi/cerca":
                m.avvia_ricerca_archivi(corpo["cartella"])
            elif self.path == "/api/archivi/espandi":
                m.avvia_espansione(corpo["scelte"])
            elif self.path == "/api/copia":
                m.avvia_copia(corpo["scelte"])
            elif self.path == "/api/interrompi":
                m.stato.annulla = True
                m.stato.log("Richiesta di interruzione: mi fermo alla fine del file in corso.", "avviso")
            elif self.path == "/api/ricomincia":
                if m.occupato():
                    raise ErroreIngest("c'è un lavoro in corso")
                m.analisi = m.risultato = None
                m.esp_analisi = m.esp_risultato = None
                m.stato.fase = "pronto"
            else:
                return self._json({"errore": "non trovato"}, 404)
        except (ErroreIngest, KeyError) as ex:
            return self._json({"errore": str(ex)}, 409)
        self._json({"ok": True})


if __name__ == "__main__":
    porta = int(os.environ.get("PORTA", "8765"))
    print(f"gigio-ingest su http://0.0.0.0:{porta}  sorgente={MOTORE.sorgente}  destinazione={MOTORE.server}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", porta), Gestore).serve_forever()
