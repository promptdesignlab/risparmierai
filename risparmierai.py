#!/usr/bin/env python3
"""
RisparmierAI — prototipo del motore del canale.

Cosa fa, in un unico processo che resta acceso:
  1. Ogni ora legge le fonti (feed in fonti.json) e mette le novità in coda, senza doppioni.
     Le fonti "offerte_amazon" sono siti italiani di offerte: dal loro articolo ricava il
     prodotto Amazon e costruisce il link con il nostro tag. Le bozze arrivano dalle 7 alle 22.
  2. Claude Haiku scarta le offerte deboli e scrive il post per quelle buone.
  3. Ti manda la bozza su Telegram con i tasti Pubblica / Riscrivi / Scarta.
  4. Quando premi Pubblica, il post va sul canale.
Puoi anche inoltrare al bot qualsiasi offerta (da una newsletter, da un sito):
il bot scrive subito la bozza.

Nessuna libreria da installare: usa solo Python standard.
"""

import csv
import html
import json
import os
import re
import sqlite3
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta
from pathlib import Path

CARTELLA = Path(__file__).resolve().parent
FILE_IMPOSTAZIONI = CARTELLA / "impostazioni.env"
FILE_FONTI = CARTELLA / "fonti.json"
FILE_REGISTRO = CARTELLA / "registro_link.csv"
FILE_FISSE = CARTELLA / "fisse.json"
FILE_DB = CARTELLA / "dati" / "risparmierai.db"
FILE_LOG = CARTELLA / "dati" / "registro_attivita.log"

UTENTE_AGENTE = "RisparmierAI/0.1 (+https://promptdesign.it)"


# ---------------------------------------------------------------------------
# Impostazioni e log
# ---------------------------------------------------------------------------

def carica_impostazioni():
    imp = {}
    if FILE_IMPOSTAZIONI.exists():
        for riga in FILE_IMPOSTAZIONI.read_text(encoding="utf-8").splitlines():
            riga = riga.strip()
            if not riga or riga.startswith("#") or "=" not in riga:
                continue
            chiave, valore = riga.split("=", 1)
            imp[chiave.strip()] = valore.strip().strip('"').strip("'")
    # le variabili d'ambiente vincono sul file (utile per i test)
    for k in list(imp) + ["TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_CHAT_ID",
                          "TELEGRAM_CHANNEL_ID", "ANTHROPIC_API_KEY",
                          "TELEGRAM_API", "ANTHROPIC_API", "MINUTI_TRA_RACCOLTE"]:
        if os.environ.get(k):
            imp[k] = os.environ[k]
    imp.setdefault("MODELLO", "claude-haiku-5-5")
    imp.setdefault("MINUTI_TRA_RACCOLTE", "60")
    imp.setdefault("MAX_OFFERTE_PER_GIRO", "20")
    imp.setdefault("TELEGRAM_API", "https://api.telegram.org")
    imp.setdefault("ANTHROPIC_API", "https://api.anthropic.com")
    return imp


def log(msg):
    riga = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(riga, flush=True)
    try:
        FILE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with FILE_LOG.open("a", encoding="utf-8") as f:
            f.write(riga + "\n")
    except OSError:
        pass


def contesto_ssl():
    try:
        import certifi  # se c'è, usa i suoi certificati
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


SSL = contesto_ssl()


def http(metodo, url, dati=None, intestazioni=None, timeout=30):
    intestazioni = dict(intestazioni or {})
    intestazioni.setdefault("User-Agent", UTENTE_AGENTE)
    corpo = None
    if dati is not None:
        corpo = json.dumps(dati).encode("utf-8")
        intestazioni["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=corpo, headers=intestazioni, method=metodo)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL) as r:
        return r.read()


# ---------------------------------------------------------------------------
# Archivio (SQLite)
# ---------------------------------------------------------------------------

def apri_db():
    FILE_DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(FILE_DB)
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS offerte (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            chiave      TEXT UNIQUE,
            fonte       TEXT,
            titolo      TEXT,
            link        TEXT,
            testo       TEXT,
            stato       TEXT DEFAULT 'nuova',
            motivo      TEXT,
            post        TEXT,
            msg_bozza   INTEGER,
            creata      TEXT,
            aggiornata  TEXT
        )""")
    db.execute("CREATE TABLE IF NOT EXISTS stato (chiave TEXT PRIMARY KEY, valore TEXT)")
    # Lista personale: cose da tenere d'occhio per Federico (prototipo "RisparmierAI su misura")
    db.execute("""
        CREATE TABLE IF NOT EXISTS osservati (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            richiesta TEXT, parole TEXT, attivo INTEGER DEFAULT 1, creata TEXT)""")
    db.execute("""
        CREATE TABLE IF NOT EXISTS segnalazioni (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            osservato INTEGER, chiave TEXT UNIQUE, titolo TEXT, link TEXT, testo TEXT,
            fonte TEXT, stato TEXT DEFAULT 'da_verificare', motivo TEXT, creata TEXT)""")
    db.execute("""
        CREATE TABLE IF NOT EXISTS prezzi (
            tool TEXT PRIMARY KEY, url TEXT, righe TEXT, firma TEXT, in_attesa TEXT, controllato TEXT)""")
    try:
        db.execute("ALTER TABLE offerte ADD COLUMN voto INTEGER")
    except sqlite3.OperationalError:
        pass  # c'è già
    db.commit()
    return db


def leggi_stato(db, chiave, default=None):
    r = db.execute("SELECT valore FROM stato WHERE chiave=?", (chiave,)).fetchone()
    return r["valore"] if r else default


def scrivi_stato(db, chiave, valore):
    db.execute("INSERT OR REPLACE INTO stato VALUES (?,?)", (chiave, str(valore)))
    db.commit()


def adesso():
    return datetime.now().isoformat(timespec="seconds")


def aggiungi_offerta(db, fonte, titolo, link, testo, chiave=None):
    chiave = chiave or normalizza_link(link) or f"{fonte}:{titolo}"
    try:
        cur = db.execute(
            "INSERT INTO offerte (chiave, fonte, titolo, link, testo, creata, aggiornata) "
            "VALUES (?,?,?,?,?,?,?)",
            (chiave, fonte, titolo, link, testo, adesso(), adesso()))
        db.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None  # già vista: niente doppioni


def aggiorna(db, id_, **campi):
    campi["aggiornata"] = adesso()
    assegnazioni = ", ".join(f"{k}=?" for k in campi)
    db.execute(f"UPDATE offerte SET {assegnazioni} WHERE id=?", (*campi.values(), id_))
    db.commit()


def normalizza_link(link):
    if not link:
        return ""
    p = urllib.parse.urlsplit(link.strip())
    # toglie i parametri di tracciamento più comuni, così lo stesso link non entra due volte
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
             if not k.lower().startswith(("utm_", "ref", "fbclid", "gclid"))]
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower().removeprefix("www."),
                                    p.path.rstrip("/"), urllib.parse.urlencode(query), ""))


# ---------------------------------------------------------------------------
# Fonti
# ---------------------------------------------------------------------------

def testo_pulito(s, max_car=1500):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_car]


def leggi_feed(url):
    """Legge un feed RSS o Atom e restituisce [(titolo, link, testo, id)]."""
    radice = ET.fromstring(http("GET", url, intestazioni={"User-Agent": "Mozilla/5.0 (Macintosh)", "Cache-Control": "no-cache"}, timeout=30))
    voci = []
    atom = "{http://www.w3.org/2005/Atom}"
    for e in radice.iter(f"{atom}entry"):
        link = ""
        for l in e.findall(f"{atom}link"):
            if l.get("rel", "alternate") == "alternate":
                link = l.get("href", "")
                break
        voci.append((
            (e.findtext(f"{atom}title") or "").strip(),
            link,
            testo_pulito(e.findtext(f"{atom}content") or e.findtext(f"{atom}summary")),
            e.findtext(f"{atom}id") or link,
        ))
    for e in radice.iter("item"):
        link = (e.findtext("link") or "").strip()
        voci.append((
            (e.findtext("title") or "").strip(),
            link,
            testo_pulito(e.findtext("description")),
            e.findtext("guid") or link,
        ))
    return voci


RE_ASIN = re.compile(r"amazon\.it/(?:[^\s\"'<>]*?/)?(?:dp|gp/product)/([A-Z0-9]{10})")
RE_CORTO = re.compile(r"https?://amzn\.(?:to|eu)/[A-Za-z0-9]+")
PAROLE_OFFERTA = ("offert", "scont", "prezzo", "minimo storico", "taglia", "€", "euro", "coupon", "black friday", "promo", "costa")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def risolvi_corto(url):
    """amzn.to/xyz -> link amazon.it completo (legge solo il reindirizzamento)."""
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=SSL))
    try:
        opener.open(urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"}), timeout=15)
    except urllib.error.HTTPError as e:
        return e.headers.get("Location", "")
    except Exception:
        return ""
    return ""


RE_BANNER = re.compile(r'data-maz-asin="([A-Z0-9]{10})"[^>]*data-maz-context="banner"')
RE_LINK = re.compile(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
RE_RIEPILOGO = re.compile(r"offerte amazon|offerte del giorno|migliori offerte|tutte le offerte|\d+ offerte|raccolta|selezione|valanga di sconti", re.I)
# preselezione dei prodotti dei riepiloghi, prima di chiedere a Claude
UTILI = re.compile(r"\b(mac ?book|mac mini|mac studio|imac|ipad|iphone|smartphone|airpods|cuffi|auricolar|microfon|webcam|monitor|ssd|hard disk|disco esterno|chiavetta|hub|dock|caricator|power ?bank|alimentator|tastier|mouse|trackpad|kindle|e-?reader|tablet|notebook|portatile|laptop|computer|fotocamer|videocamer|action cam|gopro|dji|osmo|insta360|gimbal|treppied|stabilizzator|ring light|illuminator|stampant|scanner|router|mesh|nas|zaino|borsa per (?:pc|portatile|notebook)|adattator|lampad|presa smart|prese smart|smart plug|libr|ebook|microsd|scheda di memoria|proiettor|apple pencil|pennino|speaker|soundbar|echo|logitech|sandisk|lexar|anker|ugreen|elgato|rode)", re.I)
INUTILI = re.compile(r"\b(aspirapolver|lavapavimenti|friggitric|lego|giocattol|gioc|ps5|playstation|xbox|nintendo|smartwatch|watch|fitness|spazzolin|rasoi|depilator|frullator|caff|cucina|pentol|padell|lavatric|asciugatric|condizionator|stufa|televisor|smart tv|tv|profum|scarp|abbigliament|twinkly|natal|albero|robot|giardin|auto|videocitofon|sorveglianz|blink|cappa|sveglia|baby|cane|gatto)", re.I)
MAX_DA_RIEPILOGO = 6


def leggi_pagina(url):
    return http("GET", url, intestazioni={"User-Agent": "Mozilla/5.0 (Macintosh)"}, timeout=30).decode("utf-8", "ignore")


def conta_asin(pagina):
    """Quante volte compare ogni prodotto Amazon (codice ASIN), senza i banner fissi del sito."""
    banner = set(RE_BANNER.findall(pagina))
    conta = {}
    for m in RE_ASIN.finditer(pagina):
        conta[m.group(1)] = conta.get(m.group(1), 0) + 1
    tutti_corti = RE_CORTO.findall(pagina)
    for corto in set(tutti_corti):
        a = RE_ASIN.search(risolvi_corto(corto) or "")
        if a:
            conta[a.group(1)] = conta.get(a.group(1), 0) + tutti_corti.count(corto)
    return {a: n for a, n in conta.items() if a not in banner}


def asin_nella_pagina(url):
    return conta_asin(leggi_pagina(url))


def prodotti_riepilogo(pagina, asin):
    """Per ogni prodotto di un riepilogo: nome (dal testo del link o dall'immagine) e sconto indicato."""
    nomi = {}
    for href, dentro in RE_LINK.findall(pagina):
        m = RE_ASIN.search(href)
        if not m or m.group(1) not in asin:
            continue
        candidati = [re.sub(r"<[^>]+>", " ", dentro)] + re.findall(r'alt="([^"]+)"', dentro)
        for c in candidati:
            c = " ".join(html.unescape(c).split())
            if len(c) < 12 or "vedi su amazon" in c.lower() or re.fullmatch(r"[\d.,\s€%-]+(euro)?", c, re.I):
                continue
            if len(c) > len(nomi.get(m.group(1), "")):
                nomi[m.group(1)] = c
    prodotti = []
    for a, nome in nomi.items():
        i = pagina.find(a)
        prima = re.findall(r"-(\d{1,2})\s?%", pagina[max(0, i - 600):i])
        prodotti.append((a, nome[:200], int(prima[-1]) if prima else 0))
    return prodotti


def raccogli_amazon(db, f):
    """Fonte di tipo offerte_amazon: articoli di siti di offerte da cui ricaviamo i prodotti Amazon."""
    voci = leggi_feed(f["url"])[: int(f.get("max_voci", 20))]
    da_leggere = [v for v in voci if not leggi_stato(db, f"visto:{f['nome']}:{v[3]}")]
    if not da_leggere:
        return 0
    per_articolo, conta = [], {}
    for titolo, link, testo, id_voce in da_leggere:
        scrivi_stato(db, f"visto:{f['nome']}:{id_voce}", adesso())
        if not any(p in (titolo + " " + testo).lower() for p in PAROLE_OFFERTA):
            continue
        try:
            pagina = leggi_pagina(link)
            asin = conta_asin(pagina)
        except Exception as ex:
            log(f"Articolo non leggibile ({f['nome']}): {ex}")
            continue
        per_articolo.append((titolo, link, testo, asin, pagina))
        osserva(db, f["nome"], titolo, link, testo)
        for a in asin:
            conta[a] = conta.get(a, 0) + 1  # in quanti articoli compare
    settimana = datetime.now().strftime("%G-%V")
    nuove = 0

    def metti_in_coda(a, titolo, testo):
        if leggi_stato(db, f"asin:{a}:{settimana}"):
            return 0  # stesso prodotto già arrivato questa settimana
        scrivi_stato(db, f"asin:{a}:{settimana}", adesso())
        return 1 if aggiungi_offerta(db, f["nome"], titolo, f"https://www.amazon.it/dp/{a}", testo,
                                     chiave=f"amazon:{a}:{settimana}") else 0

    for titolo, link, testo, asin, pagina in per_articolo:
        # i prodotti che compaiono in tanti articoli diversi sono pubblicità fisse della pagina
        buoni = {a: n for a, n in asin.items() if conta[a] < 3 or len(per_articolo) < 4}
        if not buoni:
            continue
        if osservati_attivi(db) and (RE_RIEPILOGO.search(titolo) or len(buoni) >= 10):
            for a_, nome_, sconto_ in prodotti_riepilogo(pagina, buoni):
                osserva(db, f["nome"], nome_, f"https://www.amazon.it/dp/{a_}",
                        f"{nome_}. In offerta su Amazon" + (f", sconto indicato {sconto_}%" if sconto_ else ""))
        if RE_RIEPILOGO.search(titolo) or len(buoni) >= 10:
            # riepilogo con tanti prodotti: preselezione e un'offerta per prodotto
            prodotti = [p for p in prodotti_riepilogo(pagina, buoni)
                        if UTILI.search(p[1]) and not INUTILI.search(p[1])]
            prodotti.sort(key=lambda p: -p[2])
            presi = 0
            for a, nome, sconto in prodotti:
                if presi >= MAX_DA_RIEPILOGO:
                    break
                nota = (f"{nome}. Prodotto in offerta su Amazon, preso da un riepilogo di offerte del giorno"
                        f"{f' (sconto indicato: {sconto}%)' if sconto else ''}. (Riepilogo: {link})")
                presi += metti_in_coda(a, nome, nota)
            nuove += presi
            log(f"Riepilogo {f['nome']}: {len(buoni)} prodotti, {len(prodotti)} adatti, {presi} in coda")
            continue
        # articolo su un prodotto: scelgo il link il cui nome somiglia di più al titolo (modello compreso)
        nomi = {a_: n_ for a_, n_, _ in prodotti_riepilogo(pagina, buoni)}
        senza_prezzi = re.sub(r"-?\d+(?:[.,]\d+)?\s?(?:€|euro|%)|€\s?\d+(?:[.,]\d+)?", " ", titolo.lower())
        parole_t = set(re.findall(r"[a-z0-9]+", senza_prezzi))

        def somiglianza(a_):
            parole_n = set(re.findall(r"[a-z0-9]+", nomi.get(a_, "").lower()))
            comuni = parole_t & parole_n
            return sum(2 if w.isdigit() else 1 for w in comuni if len(w) > 1 or w.isdigit())

        a, volte = max(buoni.items(), key=lambda x: (somiglianza(x[0]), x[1]))
        if not somiglianza(a) and volte < 2 and len(buoni) > 1:
            continue  # nessun prodotto principale chiaro: probabilmente non è un'offerta Amazon
        nome = nomi.get(a, "")
        numeri_t = {w for w in parole_t if w.isdigit()}
        if nome and not numeri_t <= set(re.findall(r"\d+", nome)):
            log(f"Link Amazon diverso dal titolo, salto: {titolo!r} → {nome!r}")
            continue  # il link porta a un altro modello (es. 30 invece di 65)
        prefisso = f"PRODOTTO AL LINK: {nome}. " if nome else ""
        nuove += metti_in_coda(a, titolo, f"{prefisso}{testo} (Segnalato da {f['nome']}: {link})")
    return nuove


RE_RIGA_PREZZO = re.compile(r"(?:[$€£]\s?\d|\d(?:[.,]\d+)?\s?(?:[$€£]|usd|eur)\b|/\s?(?:mo|month|mese|yr|year|anno)\b|"
                            r"per (?:month|user|seat)|al mese|free|gratis|credits?|crediti|minutes|minuti)", re.I)


def estrai_prezzi(pagina):
    """Dal codice di una pagina prezzi tiene solo le righe visibili che parlano di prezzi, piani e limiti."""
    pagina = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", pagina)
    pagina = re.sub(r"(?i)<(br|/p|/div|/li|/h\d|/td|/tr|/span|/button)\b[^>]*>", "\n", pagina)
    testo = html.unescape(re.sub(r"<[^>]+>", " ", pagina))
    righe, viste = [], set()
    for r in testo.split("\n"):
        r = " ".join(r.split())
        if 3 <= len(r) <= 160 and RE_RIGA_PREZZO.search(r) and re.search(r"\d", r) and r not in viste:
            viste.add(r)
            righe.append(r)
    return righe


FILE_PREZZI = Path(__file__).resolve().parent / "prezzi_tool.json"
RE_CIFRA = re.compile(r"[$€£]\s?\d[\d.,]*|\d[\d.,]*\s?(?:[$€£]|usd|eur\b|credits?|crediti|units|minutes|minuti|hours|ore\b|"
                      r"song credits|caratteri|characters|/\s?mo\b|/\s?month)", re.I)


def firma_prezzi(righe):
    """Le cifre con unità (prezzi, crediti, minuti): cambiano solo quando cambiano davvero piani e limiti."""
    return "|".join(sorted({re.sub(r"\s", "", c.lower()).rstrip(".,") for r in righe for c in RE_CIFRA.findall(r)}))


def tocca_a(db, f, ore):
    """True se sono passate almeno `ore` ore dall'ultimo controllo di questa fonte."""
    ultimo = float(leggi_stato(db, f"ultimo:{f['nome']}", 0))
    if time.time() - ultimo < ore * 3600:
        return False
    scrivi_stato(db, f"ultimo:{f['nome']}", time.time())
    return True


def raccogli_prezzi(db, f):
    """Controlla le pagine prezzi dei tool più usati. Un cambio va in coda solo se si vede due volte di fila."""
    if not tocca_a(db, f, float(f.get("ogni_ore", 6))) or not FILE_PREZZI.exists():
        return 0
    nuove, letti = 0, 0
    for t in json.loads(FILE_PREZZI.read_text(encoding="utf-8")):
        if not t.get("attiva", True):
            continue
        try:
            pagina = http("GET", t["url"], intestazioni={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/131.0 Safari/537.36", "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"},
                timeout=30).decode("utf-8", "ignore")
        except Exception as ex:
            log(f"Prezzi {t['tool']}: pagina non leggibile ({ex})")
            continue
        righe = estrai_prezzi(pagina)
        firma = firma_prezzi(righe)
        if len(righe) < 3 or not firma:
            log(f"Prezzi {t['tool']}: nessun prezzo trovato nella pagina")
            continue
        letti += 1
        r = db.execute("SELECT * FROM prezzi WHERE tool=?", (t["tool"],)).fetchone()
        if not r:
            db.execute("INSERT INTO prezzi VALUES (?,?,?,?,?,?)",
                       (t["tool"], t["url"], json.dumps(righe, ensure_ascii=False), firma, None, adesso()))
        elif firma == r["firma"]:
            db.execute("UPDATE prezzi SET in_attesa=NULL, controllato=? WHERE tool=?", (adesso(), t["tool"]))
        elif firma != r["in_attesa"]:
            db.execute("UPDATE prezzi SET in_attesa=?, controllato=? WHERE tool=?", (firma, adesso(), t["tool"]))
        else:  # cambio confermato
            prima = json.loads(r["righe"])
            tolte = [x for x in prima if x not in righe][:20]
            aggiunte = [x for x in righe if x not in prima][:20]
            testo = (f"CAMBIO NELLA PAGINA PREZZI UFFICIALE di {t['tool']} (controllata da noi il {datetime.now():%d/%m/%Y}; "
                     f"prezzi come li mostra la pagina, spesso in dollari).\nRIGHE CHE NON CI SONO PIÙ: "
                     + " · ".join(tolte) + "\nRIGHE NUOVE: " + " · ".join(aggiunte))[:1800]
            if aggiungi_offerta(db, "Prezzi dei tool", f"{t['tool']}: cambiano piani o prezzi", t["url"], testo,
                                chiave=f"prezzi:{t['tool']}:{zlib.crc32(firma.encode())}"):
                nuove += 1
            db.execute("UPDATE prezzi SET righe=?, firma=?, in_attesa=NULL, controllato=? WHERE tool=?",
                       (json.dumps(righe, ensure_ascii=False), firma, adesso(), t["tool"]))
        db.commit()
    log(f"Prezzi dei tool: {letti} pagine lette, {nuove} cambi in coda")
    return nuove


RE_PROMO_TOOL = re.compile(r"chatgpt|openai|claude|gemini|google ai|google one|perplexity|copilot|grok|mistral|le chat|"
                           r"notebooklm|midjourney|elevenlabs|canva|notion", re.I)
RE_PROMO = re.compile(r"gratis|gratuit|mesi|\bmese\b|scont|offert|promo|student|prova|regal|incluso|inclus|-\d+\s?%|a \d", re.I)
RE_PROMO_NO = re.compile(r"\bcome\b|guida|confronto|\bvs\b|migliori|alternativ|cos.è|tutorial|trucchi|prompt|\bapi\b|modello|laptop|notebook|smartphone", re.I)


def raccogli_promo(db, f):
    """Promozioni sugli abbonamenti IA (operatori, banche, studenti, pacchetti) da Google News Italia."""
    if not tocca_a(db, f, float(f.get("ogni_ore", 12))):
        return 0
    nuove, viste = 0, set()
    for q in f.get("ricerche", []):
        url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(f"{q} when:7d")
               + "&hl=it&gl=IT&ceid=IT:it")
        try:
            voci = leggi_feed(url)
        except Exception as ex:
            log(f"Promo abbonamenti: ricerca '{q}' non riuscita ({ex})")
            time.sleep(10)
            continue
        for titolo, link, testo, _ in voci:
            chiave = " ".join(re.findall(r"[a-zà-ù0-9]+", titolo.lower().rsplit(" - ", 1)[0]))[:90]
            if chiave in viste or not RE_PROMO_TOOL.search(titolo) or not RE_PROMO.search(titolo) \
                    or RE_PROMO_NO.search(titolo):
                continue
            viste.add(chiave)
            testata = titolo.rsplit(" - ", 1)[-1] if " - " in titolo else ""
            nota = (f"Articolo di {testata} trovato su Google News. " if testata else "") + (testo or "")
            if nuove < int(f.get("max_voci", 5)) and aggiungi_offerta(db, f["nome"], titolo, link, nota,
                                                                    chiave=f"promo:{chiave}"):
                nuove += 1
        time.sleep(5)  # Google News limita le ricerche troppo ravvicinate
    log(f"Promo abbonamenti: {nuove} in coda")
    return nuove


FILE_PAGINE_PROMO = Path(__file__).resolve().parent / "pagine_promo.json"


def righe_promo_ia(pagina, anche_codice=False):
    """Le frasi di una pagina che uniscono un servizio IA e una promozione (incluso, gratis, mesi, studenti...)."""
    if not anche_codice:
        pagina = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", pagina)
    testo = html.unescape(re.sub(r"<[^>]+>|\\n|\\u003c[^\\]*?\\u003e", "\n", pagina))
    if anche_codice:
        testo = re.sub(r'[{}\[\]"]', "\n", testo)
    righe = set()
    for r in testo.split("\n"):
        r = " ".join(r.split())
        if 12 <= len(r) <= 250 and RE_PROMO_TOOL.search(r) and RE_PROMO.search(r):
            righe.add(r)
    return sorted(righe)


def raccogli_pagine_promo(db, f):
    """Pagine di operatori, Google e OpenAI: segnala le frasi nuove su promozioni IA, se restano per due controlli."""
    if not tocca_a(db, f, float(f.get("ogni_ore", 6))) or not FILE_PAGINE_PROMO.exists():
        return 0
    nuove = 0
    for t in json.loads(FILE_PAGINE_PROMO.read_text(encoding="utf-8")):
        if not t.get("attiva", True):
            continue
        try:
            pagina = http("GET", t["url"], intestazioni={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/131.0 Safari/537.36", "Accept-Language": "it-IT,it;q=0.9"},
                timeout=30).decode("utf-8", "ignore")
        except Exception as ex:
            log(f"Pagina promo {t['nome']}: non leggibile ({ex})")
            continue
        righe = righe_promo_ia(pagina, t.get("anche_codice", False))
        firma = str(zlib.crc32("|".join(righe).encode()))
        chiave = "promo:" + t["nome"]
        r = db.execute("SELECT * FROM prezzi WHERE tool=?", (chiave,)).fetchone()
        if not r:
            db.execute("INSERT INTO prezzi VALUES (?,?,?,?,?,?)",
                       (chiave, t["url"], json.dumps(righe, ensure_ascii=False), firma, None, adesso()))
        elif firma == r["firma"]:
            db.execute("UPDATE prezzi SET in_attesa=NULL, controllato=? WHERE tool=?", (adesso(), chiave))
        elif firma != r["in_attesa"]:
            db.execute("UPDATE prezzi SET in_attesa=?, controllato=? WHERE tool=?", (firma, adesso(), chiave))
        else:
            aggiunte = [x for x in righe if x not in json.loads(r["righe"])][:15]
            if aggiunte:
                testo = (f"FRASI NUOVE SULLA PAGINA UFFICIALE {t['nome']} (controllata da noi il {datetime.now():%d/%m/%Y}), "
                         f"che parlano di servizi IA inclusi o in promozione:\n" + "\n".join(aggiunte))[:1800]
                if aggiungi_offerta(db, "Promo abbonamenti IA", f"{t['nome']}: novità su promozioni IA", t["url"], testo,
                                    chiave=f"paginapromo:{t['nome']}:{firma}"):
                    nuove += 1
            db.execute("UPDATE prezzi SET righe=?, firma=?, in_attesa=NULL, controllato=? WHERE tool=?",
                       (json.dumps(righe, ensure_ascii=False), firma, adesso(), chiave))
        db.commit()
    log(f"Pagine promozioni: {nuove} novità in coda")
    return nuove


def raccogli_appsumo(db, f):
    """Fonte AppSumo: legge i dati delle offerte dalla pagina (non c'è un feed RSS)."""
    pagina = leggi_pagina(f["url"])
    dati = json.loads(re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', pagina, re.S).group(1))
    offerte = dati["props"]["pageProps"]["fallbackData"][0]["deals"]
    nuove = 0
    for d in offerte[: int(f.get("max_voci", 20))]:
        if d.get("has_ended") or d.get("browse_deal_status") != "current":
            continue
        pezzi = [d.get("card_description") or ""]
        piano = ((d.get("unique_plan_types") or [[""]])[0] or [""])[0] or "offerta"
        if d.get("is_free"):
            pezzi.append("Gratis su AppSumo.")
        elif d.get("price"):
            prezzo = f"{d['price']} $"
            pezzi.append(f"Prezzo AppSumo: {prezzo} ({piano})"
                         + (f", prezzo pieno {d['original_price']} $" if d.get("original_price") else "") + ".")
        fine = ((d.get("dates") or {}).get("end_date") or "")[:10]
        if fine:
            pezzi.append(f"L'offerta scade il {fine}.")
        link = "https://appsumo.com" + (d.get("get_absolute_url") or f"/products/{d.get('slug')}/")
        osserva(db, f["nome"], d.get("public_name", ""), link, " ".join(pezzi))
        if aggiungi_offerta(db, f["nome"], d.get("public_name", ""), link, " ".join(pezzi),
                            chiave=f"appsumo:{d.get('slug')}"):
            nuove += 1
    return nuove


def leggi_json(testo):
    trovato = re.search(r"\{.*\}", testo or "", re.S)
    if not trovato:
        raise ValueError(f"risposta non leggibile: {(testo or '')[:120]}")
    return json.loads(trovato.group(0), strict=False)


def chiedi_json(imp, sistema, richiesta, max_tokens=500):
    corpo = {"model": imp["MODELLO"], "max_tokens": max_tokens, "system": sistema,
             "messages": [{"role": "user", "content": richiesta}]}
    risposta = json.loads(http(
        "POST", imp["ANTHROPIC_API"].rstrip("/") + "/v1/messages", corpo,
        {"x-api-key": imp["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}, timeout=60))
    return leggi_json("".join(b.get("text", "") for b in risposta.get("content", []) if b.get("type") == "text"))


_osservati_cache = {"t": 0, "voci": []}


def osservati_attivi(db):
    if time.time() - _osservati_cache["t"] > 30:
        _osservati_cache["voci"] = [(r["id"], r["richiesta"], json.loads(r["parole"] or "[]"))
                                    for r in db.execute("SELECT * FROM osservati WHERE attivo=1")]
        _osservati_cache["t"] = time.time()
    return _osservati_cache["voci"]


def osserva(db, fonte, titolo, link, testo):
    """Primo filtro, veloce e gratis: l'offerta contiene una delle parole di una richiesta personale?"""
    voci = osservati_attivi(db)
    if not voci or not link:
        return 0
    tutto = f" {titolo} {testo} ".lower()
    trovate = 0
    for id_o, _, parole in voci:
        if any(re.search(r"(?<![a-zà-ù])" + re.escape(p.lower()), tutto) for p in parole if p.strip()):
            try:
                db.execute("INSERT INTO segnalazioni (osservato, chiave, titolo, link, testo, fonte, creata) "
                           "VALUES (?,?,?,?,?,?,?)",
                           (id_o, f"{id_o}:{normalizza_link(link)}", titolo[:300], link, (testo or "")[:1500],
                            fonte, adesso()))
                trovate += 1
            except sqlite3.IntegrityError:
                pass
    if trovate:
        db.commit()
    return trovate


def aggiungi_osservato(imp, db, richiesta):
    esito = chiedi_json(imp, (
        "Aiuti a tenere d'occhio le offerte per una persona. Dalla sua richiesta ricava le parole "
        "che, se compaiono nel titolo o nel testo di un'offerta italiana o inglese, la rendono un candidato. "
        "Metti sinonimi, varianti, marche tipiche e la radice delle parole (es. 'trapan' per trapano/trapani). "
        "Da 3 a 15 parole, minuscole, niente parole generiche come 'offerta' o 'sconto'. "
        'Rispondi SOLO con JSON: {"parole": ["..."]}'), richiesta)
    parole = [p.strip().lower() for p in esito.get("parole", []) if isinstance(p, str) and len(p.strip()) >= 3][:15]
    cur = db.execute("INSERT INTO osservati (richiesta, parole, creata) VALUES (?,?,?)",
                     (richiesta, json.dumps(parole, ensure_ascii=False), adesso()))
    db.commit()
    _osservati_cache["t"] = 0
    # ripasso le offerte degli ultimi 3 giorni, così qualcosa può arrivare subito
    limite = datetime.fromtimestamp(time.time() - 3 * 86400).isoformat(timespec="seconds")
    for o in db.execute("SELECT * FROM offerte WHERE creata >= ?", (limite,)).fetchall():
        osserva(db, o["fonte"], o["titolo"] or "", o["link"] or "", o["testo"] or "")
    return cur.lastrowid, parole


def lavora_segnalazioni(tg, imp, db):
    """Secondo filtro con l'IA, poi messaggio privato a Federico. Link senza affiliazione: è per lui."""
    ora = datetime.now().hour
    if not (int(imp.get("ORA_INIZIO", 7)) <= ora < int(imp.get("ORA_FINE", 22))):
        return
    coda = db.execute(
        "SELECT s.*, o.richiesta FROM segnalazioni s JOIN osservati o ON o.id = s.osservato "
        "WHERE s.stato='da_verificare' AND o.attivo=1 ORDER BY s.id LIMIT 20").fetchall()
    for s in coda:
        try:
            esito = chiedi_json(imp, (
                "Controlli se un'offerta corrisponde davvero a quello che una persona sta cercando. "
                "Sii severo: deve essere proprio il tipo di prodotto o servizio richiesto, e rispettare "
                "eventuali limiti (prezzo massimo, marca, uso). Se il prezzo non si capisce dal testo e la "
                "richiesta ha un limite di prezzo, va bene lo stesso ma dillo. "
                'Rispondi SOLO con JSON: {"adatta": true/false, "perche": "una frase in italiano", '
                '"prezzo": "il prezzo se è scritto nel testo, altrimenti vuoto"}'),
                f"Richiesta: {s['richiesta']}\n\nOfferta: {s['titolo']}\nFonte: {s['fonte']}\n"
                f"Link: {s['link']}\nTesto: {s['testo']}")
        except Exception as ex:
            log(f"Lista personale: controllo non riuscito per la segnalazione {s['id']} ({ex})")
            continue
        if not esito.get("adatta"):
            db.execute("UPDATE segnalazioni SET stato='scartata', motivo=? WHERE id=?", (esito.get("perche", ""), s["id"]))
            db.commit()
            continue
        righe = [f"🔎 <b>Per te</b> · {h(s['richiesta'])}", "", f"<b>{h(s['titolo'])}</b>", h(esito.get("perche"))]
        if esito.get("prezzo"):
            righe.append(f"💶 {h(esito['prezzo'])} (secondo la fonte, verifica al link)")
        righe += ["", h(s["link"])]
        tg.scrivi(imp["TELEGRAM_ADMIN_CHAT_ID"], "\n".join(righe), html_ok=True)
        db.execute("UPDATE segnalazioni SET stato='inviata', motivo=? WHERE id=?", (esito.get("perche", ""), s["id"]))
        db.commit()
        log(f"Lista personale: inviata '{s['titolo'][:60]}' per «{s['richiesta']}»")


class MCP:
    """Client minimo per un server MCP via HTTP (JSON-RPC)."""
    def __init__(self, url):
        self.url, self.sid, self.n = url, None, 0
        r = self._invia("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "risparmierai", "version": "1"}})
        self._invia("notifications/initialized", None, notifica=True)

    def _invia(self, metodo, params, notifica=False):
        corpo = {"jsonrpc": "2.0", "method": metodo}
        if params is not None:
            corpo["params"] = params
        if not notifica:
            self.n += 1
            corpo["id"] = self.n
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "User-Agent": "Mozilla/5.0 (Macintosh)"}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(self.url, json.dumps(corpo).encode(), h, method="POST")
        with urllib.request.urlopen(req, timeout=40, context=SSL) as r:
            self.sid = r.headers.get("Mcp-Session-Id") or self.sid
            testo = r.read().decode("utf-8", "ignore")
        if notifica or not testo.strip():
            return None
        if "data:" in testo and not testo.lstrip().startswith("{"):
            testo = "\n".join(l[5:].strip() for l in testo.splitlines() if l.startswith("data:"))
        return json.loads(testo[testo.find("{"):])

    def strumento(self, nome, argomenti):
        r = self._invia("tools/call", {"name": nome, "arguments": argomenti})
        res = (r or {}).get("result") or {}
        if res.get("structuredContent"):
            return res["structuredContent"]
        for blocco in res.get("content", []):
            if blocco.get("type") == "text":
                try:
                    return json.loads(blocco["text"])
                except ValueError:
                    pass
        return {}


def descrivi_deal(d):
    if not isinstance(d, dict) or d.get("has_deal") is False:
        return ""
    pezzi = []
    if d.get("discount_percent"):
        pezzi.append(f"sconto del {d['discount_percent']:g}%")
    if d.get("discount_amount"):
        pezzi.append(f"sconto di {d['discount_amount']:g} $")
    if d.get("credits_amount"):
        pezzi.append(f"{d['credits_amount']:g} crediti in regalo")
    if d.get("free_trial_days") or d.get("description_trial_days"):
        pezzi.append(f"prova gratuita di {d.get('free_trial_days') or d.get('description_trial_days')} giorni")
    if d.get("is_lifetime_plan"):
        pezzi.append("piano a vita (paghi una volta)")
    if d.get("code"):
        pezzi.append(f"codice {d['code']}")
    if d.get("applies_to"):
        pezzi.append(f"vale per {d['applies_to']}")
    if d.get("expires_at"):
        pezzi.append(f"scade il {d['expires_at']}")
    if d.get("terms"):
        pezzi.append(f"condizioni: {d['terms']}")
    return "Offerta TAAFT: " + ", ".join(pezzi) + "." if pezzi else ""


def raccogli_taaft(db, f):
    """TAAFT (There's An AI For That) via il suo server MCP: una volta al giorno offerte con codice e tool nuovi."""
    oggi = datetime.now().strftime("%Y-%m-%d")
    if leggi_stato(db, f"taaft:{f['nome']}") == oggi or datetime.now().hour < int(f.get("dalle_ore", 8)):
        return 0
    scrivi_stato(db, f"taaft:{f['nome']}", oggi)
    mcp = MCP(f.get("url", "https://theresanaiforthat.com/mcp/"))
    trovati = []
    try:
        risposta = mcp.strumento("search_deals", {"limit": 20})
        for d in risposta.get("deals") or risposta.get("results") or risposta.get("tools") or []:
            trovati.append(("deal", d))
    except Exception as ex:
        log(f"TAAFT: offerte non lette ({ex})")
    for q in f.get("ricerche", []):
        try:
            for t in mcp.strumento("search_tools", {"query": q, "sort": "latest", "limit": 5}).get("tools", []):
                trovati.append(("nuovo", t))
        except Exception as ex:
            log(f"TAAFT: ricerca '{q}' non riuscita ({ex})")
    nuove, presi = 0, {"deal": 0, "nuovo": 0}
    tetto = {"deal": int(f.get("max_offerte", 8)), "nuovo": int(f.get("max_novita", 7))}
    for genere, t in trovati:
        if presi[genere] >= tetto[genere]:
            continue
        nome = t.get("name") or t.get("tool_name") or ""
        slug = t.get("slug") or t.get("tool_slug") or nome
        link = t.get("website_url") or t.get("url") or ""
        if not nome or not link:
            continue
        deal = t.get("deal") if isinstance(t.get("deal"), dict) else (t if genere == "deal" else None)
        testo = " ".join(x for x in [t.get("tagline") or t.get("description") or "",
                                     f"Serve a: {t['task']}." if t.get("task") else "",
                                     descrivi_deal(deal),
                                     "Tool appena aggiunto al catalogo di There's An AI For That." if genere == "nuovo" else ""] if x)
        osserva(db, f["nome"], nome, link, testo)
        if aggiungi_offerta(db, f["nome"], nome, link, testo, chiave=f"taaft:{slug}"):
            nuove += 1
            presi[genere] += 1
    log(f"TAAFT: {len(trovati)} trovati, {nuove} nuovi in coda")
    return nuove


def scrivi_numeri(db):
    """dati/numeri.json: i numeri del progetto per la pagina risparmierai.promptdesign.it (letti dal vivo)."""
    conta = {r[0]: r[1] for r in db.execute("SELECT stato, COUNT(*) FROM offerte GROUP BY stato")}
    fonti = json.loads(FILE_FONTI.read_text(encoding="utf-8")) if FILE_FONTI.exists() else []
    conti = {}
    file_conti = CARTELLA / "dati" / "conti.json"
    if file_conti.exists():
        try:
            conti = json.loads(file_conti.read_text(encoding="utf-8"))
        except ValueError:
            pass
    numeri = {
        "aggiornato": datetime.now().isoformat(timespec="minutes"),
        "giorni": (datetime.now().date() - datetime(2026, 12, 3).date()).days,
        "offerte_analizzate": sum(conta.values()),
        "post_pubblicati": conta.get("pubblicata", 0),
        "scartate_dall_ia": conta.get("scartata", 0),
        "fonti_attive": sum(1 for f in fonti if f.get("attiva", True)),
        "incassato_euro": conti.get("incassato_euro"),
        "spesa_mese_euro": conti.get("spesa_mese_euro"),
    }
    (CARTELLA / "dati" / "numeri.json").write_text(json.dumps(numeri, ensure_ascii=False, indent=2), encoding="utf-8")


GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
TAGLI = [
    "parti da un problema concreto di chi crea contenuti",
    "racconta come lo usiamo noi in Prompt Design",
    "metti al centro il risparmio o la prova gratuita",
    "parti da un caso d'uso pratico e piccolo",
]


def offerte_fisse(db):
    """Le offerte fisse della settimana: una bozza il giorno stabilito, dalle 9 in poi."""
    if not FILE_FISSE.exists():
        return 0
    oggi = datetime.now()
    if oggi.hour < 9:
        return 0
    nuove = 0
    for f in json.loads(FILE_FISSE.read_text(encoding="utf-8")):
        if f.get("giorno") != GIORNI[oggi.weekday()]:
            continue
        if f.get("scade") and oggi.strftime("%Y-%m-%d") > f["scade"]:
            log(f"Offerta fissa {f['tool']} scaduta il {f['scade']}: aggiorna fisse.json")
            continue
        chiave = f"fissa:{f['tool']}:{oggi.strftime('%Y-%m-%d')}"
        taglio = TAGLI[int(oggi.strftime("%V")) % len(TAGLI)]
        testo = f"{f['fatti']} Taglio di questa settimana: {taglio}. Usa solo questi fatti."
        if aggiungi_offerta(db, "Offerta fissa", f["tool"], f["link"], testo, chiave=chiave):
            nuove += 1
    return nuove


def raccogli(db, imp):
    nuove_fisse = offerte_fisse(db)
    fonti = json.loads(FILE_FONTI.read_text(encoding="utf-8")) if FILE_FONTI.exists() else []
    nuove = 0
    for f in fonti:
        if not f.get("attiva", True):
            continue
        try:
            if f.get("tipo") == "offerte_amazon":
                nuove += raccogli_amazon(db, f)
                continue
            if f.get("tipo") == "taaft":
                nuove += raccogli_taaft(db, f)
                continue
            if f.get("tipo") == "prezzi_tool":
                nuove += raccogli_prezzi(db, f)
                continue
            if f.get("tipo") == "promo_abbonamenti":
                nuove += raccogli_promo(db, f)
                continue
            if f.get("tipo") == "pagine_promo":
                nuove += raccogli_pagine_promo(db, f)
                continue
            if f.get("tipo") == "appsumo":
                nuove += raccogli_appsumo(db, f)
                continue
            voci = leggi_feed(f["url"])
        except Exception as ex:
            log(f"Fonte non raggiungibile: {f.get('nome')} ({ex})")
            continue
        for titolo, link, testo, id_voce in voci[: int(f.get("max_voci", 30))]:
            osserva(db, f["nome"], titolo, link, testo)
            if aggiungi_offerta(db, f["nome"], titolo, link, testo, chiave=f"{f['nome']}:{id_voce}"):
                nuove += 1
    nuove += nuove_fisse
    log(f"Raccolta finita: {nuove} novità in coda")
    try:
        scrivi_numeri(db)
    except Exception as ex:
        log(f"Numeri per il sito non aggiornati ({ex})")
    return nuove


# ---------------------------------------------------------------------------
# Registro dei link di affiliazione
# ---------------------------------------------------------------------------

def carica_registro():
    """registro_link.csv: tool;dominio;link_affiliato;programma"""
    registro = []
    if FILE_REGISTRO.exists():
        with FILE_REGISTRO.open(encoding="utf-8") as f:
            for r in csv.DictReader(f, delimiter=";"):
                if r.get("dominio"):
                    registro.append(r)
    return registro


def trova_affiliazione(link, titolo, registro):
    dominio = urllib.parse.urlsplit(link or "").netloc.lower().removeprefix("www.")
    for r in registro:
        d = r["dominio"].lower().strip()
        if (dominio and (dominio == d or dominio.endswith("." + d))) or \
           (r.get("tool") and r["tool"].lower() in (titolo or "").lower()):
            return r
    return None


# ---------------------------------------------------------------------------
# Claude: filtro e scrittura
# ---------------------------------------------------------------------------

ISTRUZIONI = """Sei la redazione di RisparmierAI, il canale Telegram di Prompt Design
che segnala offerte, sconti e novità gratuite su strumenti di intelligenza artificiale, software
e tecnologia per chi crea contenuti e lavora con le parole, le immagini, i video e le automazioni.

Tono di Prompt Design: italiano chiaro e caldo, ironia leggera, zero urla da televendita,
niente "IMPERDIBILE!!!", niente emoji a raffica (massimo 2). Si parla a creativi e
professionisti curiosi, non a cacciatori di coupon. Ogni post insegna qualcosa.

Per ogni segnalazione decidi se pubblicarla. Scarta se:
- non riguarda IA, creatività, produttività digitale o tech per creator;
- è vaga, sospetta, solo per sviluppatori molto tecnici o già vista mille volte;
- non c'è niente di concreto per chi legge (né sconto, né prova gratuita, né novità utile).

Le novità da Product Hunt hanno spesso solo una riga di descrizione e nessun prezzo: va bene lo stesso
se dalla descrizione si capisce cosa fa lo strumento e a un creativo può servire davvero.
In quel caso pubblicale con categoria "novità", senza parlare di prezzi o sconti.
Scarta solo se non si capisce cosa fa o se è per sviluppatori.

Le offerte AppSumo sono licenze a vita (lifetime deal) su tool IA e SaaS: pubblicale solo se il tool serve
a chi crea contenuti, scrive, fa marketing, video, immagini o automazioni; scarta quelle per sviluppatori,
vendite B2B, lead generation e CRM per grandi team. Categoria "offerta". Spiega in una frase cosa vuol dire
"a vita" (paghi una volta, niente abbonamento). Il prezzo è in dollari: riportalo nei campi prezzo così com'è
(es. "59 $ a vita") e cita la scadenza se c'è.

Giveaway of the Day regala per un giorno solo la licenza di un software a pagamento (di solito per Windows):
pubblicalo se è utile a chi crea (foto, video, audio, PDF, produttività), categoria "gratis", e di' chiaramente
che è gratis solo oggi e per quale sistema operativo.
SharewareOnSale propone software scontati o gratis: stesse regole, categoria "offerta" o "gratis".
9to5Toys App arriva in inglese e spesso raccoglie più app in un articolo: scegli UNA sola app, quella più utile
a chi crea o lavora (non i giochi), e scrivi il post su quella; se sono solo giochi o app inutili, scarta.
Scrivi sempre in italiano, anche quando la fonte è in inglese.

TAAFT (There's An AI For That) porta due cose: offerte dei suoi partner con codice sconto, prova o crediti
(categoria "offerta" o "gratis": riporta il codice nel testo così com'è, e la scadenza se c'è) e tool IA appena
aggiunti al catalogo (categoria "novità", stesse regole di Product Hunt). Scrivi sempre in italiano.

PREZZI DEI TOOL: è un cambio che abbiamo visto noi sulla pagina prezzi ufficiale (righe tolte e righe nuove).
Pubblica solo se cambia qualcosa che conta per chi paga: prezzo di un piano, crediti o limiti del piano gratuito o
a pagamento, un piano nuovo o tolto, una promozione. Scarta i cambi di testo o di impaginazione. Categoria "prezzi".
Titolo tipo "ElevenLabs: il piano Starter passa da 5 a 6 $ al mese" o "Suno: più crediti nel piano gratuito".
Nel testo di' cosa cambia, prima e dopo, se conviene di più o di meno, e che lo abbiamo visto sulla pagina ufficiale
il giorno indicato. Riporta le cifre come sono (anche in dollari) e non inventare niente che non sia nelle righe.
Se il cambio non è chiaro dalle righe, scarta. Prompt vuoto.

PROMO ABBONAMENTI: articoli di giornali italiani su promozioni per abbonamenti IA (ChatGPT, Claude, Gemini,
Perplexity e simili) tramite operatori telefonici, banche, piani studenti, pacchetti o prove gratuite.
Pubblica solo una promozione concreta, attiva e disponibile in Italia: chi la offre, cosa si ottiene, per quanto tempo,
a chi è rivolta, fino a quando. Scarta guide, confronti, indiscrezioni, promozioni solo per altri paesi o già scadute.
Cita la testata da cui viene la notizia ("secondo …") e scrivi di verificare le condizioni sul sito ufficiale.
Se invece il testo inizia con "FRASI NUOVE SULLA PAGINA UFFICIALE", la fonte è la pagina dell'operatore o del servizio:
pubblica solo se le frasi descrivono una promozione IA chiara (cosa è incluso, per chi, per quanto), altrimenti scarta.
Categoria "gratis" o "offerta". Prompt vuoto.

Le offerte Amazon (il link è un prodotto amazon.it) arrivano da siti italiani di offerte.
Pubblicale solo se il prodotto serve a chi crea o lavora: computer, tablet, monitor, accessori,
audio, microfoni, fotocamere, luci, archiviazione, ufficio, libri (anche Kindle ed ebook),
smart home utile al lavoro (lampade e luci smart per la scrivania, prese smart, assistenti vocali, router e wi-fi),
accessori da viaggio per chi lavora fuori (zaini e borse per portatile, power bank, adattatori, cuffie, cavi).
Scarta elettrodomestici da cucina, moda, giochi per bambini e tutto ciò che non c'entra.
Per queste usa la categoria "hardware" e scrivi con parole tue, senza copiare l'articolo di origine
e senza citarlo. REGOLA AMAZON: non scrivere MAI cifre di prezzo, euro o percentuali di sconto,
né nel testo né nei campi prezzo (lasciali vuoti). Puoi dire "in offerta" o "al prezzo più basso degli ultimi mesi"
se il testo lo dice.
Il prompt mettilo solo se il prodotto ha a che fare con l'IA; altrimenti lascia "prompt" vuoto.
Se nel testo c'è "PRODOTTO AL LINK:", il link porta esattamente a quel prodotto: scrivi SOLO di quello,
con quel nome e quel modello, anche se l'articolo parla di altri modelli. Se non capisci che prodotto è, scarta.

Se la pubblichi, scrivi tre parti separate (in tutto massimo 600 caratteri, testo semplice, niente markdown, niente emoji):
- titolo: breve e concreto, nella forma "Nome: cosa fa o quanto si risparmia"
- testo: due o tre frasi su a cosa serve, dette in modo umano
- prompt: un prompt pratico e breve da copiare per usarlo subito (vuoto per gli oggetti senza IA)
Non inserire il link: lo aggiunge il sistema.
Il prompt deve servire a usare QUESTO strumento o a decidere se comprarlo. Niente esercizi generici
(riassumi un testo, scrivi tre titoli) che si possono fare con qualsiasi chatbot: se non hai un prompt specifico, lascialo vuoto.
Scrivi frasi complete: il testo finisce sempre con un punto.

Non inventare prezzi, sconti o scadenze che non sono nel testo. Se un dato manca, non citarlo.

Dai anche un voto da 1 a 10: quanto questa segnalazione merita un posto nel canale, tenendo conto delle scelte
recenti di Federico che trovi nella richiesta (cosa ha pubblicato e cosa ha lasciato cadere). Il canale pubblica poco:
10 = la aspetterebbe chiunque ci segua (marchio noto, sconto vero, utilità chiara); 7 = buona; 5 o meno = riempitivo.
Tool sconosciuti senza un motivo forte per provarli, doppioni e prodotti simili a quelli già usciti prendono voti bassi.

Rispondi SOLO con un oggetto JSON valido:
{"pubblicare": true/false, "voto": 1-10, "motivo": "una frase", "categoria": "offerta|novità|gratis|hardware|prezzi", "titolo": "", "testo": "", "prompt": "", "prezzo_prima": "", "prezzo_ora": "", "sconto": ""}

I campi prezzo (solo per offerte NON Amazon): prezzo_prima = prezzo pieno, prezzo_ora = prezzo scontato,
sconto = percentuale (es. "-50%"), scritti come nel testo con la valuta (es. "6,99 €", "6 $ al mese").
Compilali solo con dati presenti nel testo; se un dato manca lascia "" e non nominarlo nel testo."""


def chiedi_a_claude(imp, offerta, forza=False, nota="", esempi=""):
    richiesta = (
        (esempi + "\n\n" if esempi else "") +
        f"SEGNALAZIONE DA VALUTARE\nFonte: {offerta['fonte']}\nTitolo: {offerta['titolo']}\n"
        f"Link: {offerta['link']}\nTesto: {offerta['testo']}\n"
    )
    if forza:
        richiesta += "\nQuesta segnalazione l'ha scelta Federico: scrivi comunque il post (pubblicare=true).\n"
    if nota:
        richiesta += f"\nRiscrivi il post con un taglio diverso. {nota}\n"
    corpo = {
        "model": imp["MODELLO"],
        "max_tokens": 1200,
        "system": ISTRUZIONI,
        "messages": [{"role": "user", "content": richiesta}],
    }
    risposta = json.loads(http(
        "POST", imp["ANTHROPIC_API"].rstrip("/") + "/v1/messages", corpo,
        {"x-api-key": imp["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
        timeout=60))
    testo = "".join(b.get("text", "") for b in risposta.get("content", []) if b.get("type") == "text")
    return leggi_json_claude(testo)


CAMPI = ["pubblicare", "voto", "motivo", "categoria", "titolo", "testo", "prompt", "prezzo_prima", "prezzo_ora", "sconto"]


def leggi_json_claude(testo):
    """Legge il JSON di Claude; se ha virgolette non chiuse o è tagliato, recupera i campi uno per uno."""
    trovato = re.search(r"\{.*\}", testo, re.S)
    if trovato:
        try:
            return json.loads(trovato.group(0), strict=False)
        except ValueError:
            pass
    esito = {}
    for i, campo in enumerate(CAMPI):
        m = re.search(rf'"{campo}"\s*:\s*', testo)
        if not m:
            continue
        resto = testo[m.end():]
        if campo == "pubblicare":
            esito[campo] = resto.lstrip().lower().startswith("true")
            continue
        if campo == "voto":
            n = re.match(r"\s*\"?(\d+)", resto)
            if n:
                esito[campo] = int(n.group(1))
            continue
        if not resto.startswith('"'):
            continue
        seguenti = "|".join(re.escape(c) for c in CAMPI[i + 1:]) or "@@@"
        fine = re.search(rf'"\s*,\s*"(?:{seguenti})"\s*:|"\s*\}}\s*$', resto[1:], re.S)
        valore = resto[1:fine.start() + 1] if fine else resto[1:].rstrip('"} \n')
        esito[campo] = valore.replace('\\"', '"').replace("\\n", "\n").strip()
    if "pubblicare" not in esito or (esito["pubblicare"] and not esito.get("titolo")):
        raise ValueError(f"Risposta di Claude non leggibile: {testo[:200]}")
    return esito


def h(t):
    return html.escape((t or "").strip(), quote=False)


def componi_post(esito, offerta, registro):
    aff = trova_affiliazione(offerta["link"], offerta["titolo"], registro)
    valore = ((aff or {}).get("link_affiliato") or "").strip()
    if valore.startswith("tag=") or valore.startswith("ref="):
        # per Amazon basta il tag (es. tag=promptdesign-21): lo aggiungo al link originale
        p = urllib.parse.urlsplit(offerta["link"])
        q = urllib.parse.parse_qsl(p.query) + urllib.parse.parse_qsl(valore)
        link = urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), ""))
    else:
        link = valore or offerta["link"]
    amazon = bool(aff and "amazon" in (aff.get("programma") or "").lower())
    if esito.get("titolo"):
        righe = [f"<b>{h(esito['titolo'])}</b>"]
        prima, ora, sconto = (esito.get(k, "").strip() for k in ("prezzo_prima", "prezzo_ora", "sconto"))
        if not amazon and (ora or sconto):
            pezzi = []
            if prima and ora:
                pezzi.append(f"Prima {prima} → ora {ora}")
            elif ora:
                pezzi.append(f"Ora {ora}")
            if sconto:
                pezzi.append(f"({sconto})" if pezzi else sconto)
            righe += ["", "💶 <b>" + h(" ".join(pezzi)) + "</b>"]
        righe += ["", h(esito.get("testo"))]
        if esito.get("prompt"):
            righe += ["", "<b>Prompt da provare:</b>", h(esito["prompt"])]
    else:  # vecchio formato: un unico testo
        righe = [h(esito.get("post"))]
    if amazon:
        righe += ["", "Prezzo aggiornato al link."]
    righe += ["", f"👉 {h(link)}"]
    if amazon:
        righe += ["", "<i>In qualità di Affiliato Amazon io ricevo un guadagno dagli acquisti idonei.</i>"]
    return "\n".join(righe), bool(aff and aff.get("link_affiliato"))


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

class Telegram:
    def __init__(self, imp):
        self.base = f"{imp['TELEGRAM_API'].rstrip('/')}/bot{imp['TELEGRAM_BOT_TOKEN']}/"

    def chiama(self, metodo, timeout=30, **dati):
        r = json.loads(http("POST", self.base + metodo, dati, timeout=timeout))
        if not r.get("ok"):
            raise RuntimeError(f"Telegram {metodo}: {r}")
        return r["result"]

    def scrivi(self, chat, testo, tasti=None, html_ok=False, **altro):
        dati = {"chat_id": chat, "text": testo[:4096], "disable_web_page_preview": False, **altro}
        if tasti:
            dati["reply_markup"] = {"inline_keyboard": tasti}
        if not html_ok:
            return self.chiama("sendMessage", **dati)
        for tentativo in range(3):
            try:
                return self.chiama("sendMessage", parse_mode="HTML", **dati)
            except RuntimeError as ex:
                if "parse entities" in str(ex).lower():
                    break  # HTML non valido: lo tolgo, non mando mai i tag a vista
                if tentativo == 2:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if tentativo == 2:
                    raise
            time.sleep(5)
        dati["text"] = html.unescape(re.sub(r"</?(b|i|a|code)(\s[^>]*)?>", "", dati["text"]))
        return self.chiama("sendMessage", **dati)


def tasti_bozza(id_):
    return [[
        {"text": "✅ Pubblica", "callback_data": f"pub:{id_}"},
        {"text": "✏️ Riscrivi", "callback_data": f"rif:{id_}"},
        {"text": "🗑 Scarta", "callback_data": f"no:{id_}"},
    ]]


def invia_bozza(tg, imp, db, offerta, post, con_affiliazione):
    intest = f"BOZZA #{offerta['id']} · {offerta['fonte']}"
    if "voto" in offerta.keys() and offerta["voto"]:
        intest += f" · voto {offerta['voto']}/10"
    if "amazon." in (offerta["link"] or "") and re.search(r"\d\s?(€|euro|%)|€\s?\d", post, re.I):
        intest = "⚠️ CONTIENE PREZZI AMAZON, premi Riscrivi · " + intest
    if not con_affiliazione:
        intest += " · senza link di affiliazione"
    msg = tg.scrivi(imp["TELEGRAM_ADMIN_CHAT_ID"], f"{h(intest)}\n\n{post}", tasti_bozza(offerta["id"]), html_ok=True)
    aggiorna(db, offerta["id"], stato="bozza", post=post, msg_bozza=msg["message_id"])


def testo_sano(esito):
    """Scarta le risposte tagliate o malformate prima che arrivino a Federico."""
    campi = [esito.get(k) or "" for k in ("titolo", "testo", "prompt")]
    if any("<" in c or ">" in c for c in campi):
        return False
    testo = (esito.get("testo") or "").strip()
    return len(testo) >= 60 and testo[-1] in ".!?…»)\""


def esempi_scelte(db):
    """Le scelte recenti di Federico, da mostrare a Claude: cosa pubblica e cosa lascia cadere."""
    sì = db.execute("SELECT fonte, titolo FROM offerte WHERE stato='pubblicata' AND fonte!='Offerta fissa' "
                    "ORDER BY aggiornata DESC LIMIT 25").fetchall()
    no = db.execute("SELECT fonte, titolo FROM offerte WHERE stato IN ('rifiutata','ignorata') "
                    "ORDER BY aggiornata DESC LIMIT 25").fetchall()
    if not sì:
        return ""
    righe = ["SCELTE RECENTI DI FEDERICO", "Ha pubblicato:"]
    righe += [f"- [{r['fonte']}] {r['titolo'][:90]}" for r in sì]
    righe += ["Ha lasciato cadere:"] + [f"- [{r['fonte']}] {r['titolo'][:90]}" for r in no]
    return "\n".join(righe)


def lavora_offerta(tg, imp, db, registro, offerta, forza=False, nota="", esempi=""):
    try:
        esito = chiedi_a_claude(imp, offerta, forza=forza, nota=nota, esempi=esempi)
        if esito.get("pubblicare") and esito.get("titolo") and not testo_sano(esito):
            log(f"Testo tagliato o malformato per #{offerta['id']}, lo faccio riscrivere")
            esito = chiedi_a_claude(imp, offerta, forza=forza, esempi=esempi,
                                    nota="La risposta precedente era tagliata: scrivi frasi complete, senza simboli < >.")
            if esito.get("pubblicare") and esito.get("titolo") and not testo_sano(esito):
                raise ValueError("testo tagliato due volte")
    except Exception as ex:
        tentativi = int(leggi_stato(db, f"errori:{offerta['id']}", 0)) + 1
        scrivi_stato(db, f"errori:{offerta['id']}", tentativi)
        if tentativi >= 2:
            aggiorna(db, offerta["id"], stato="scartata", motivo="risposta di Claude non leggibile due volte")
            log(f"Messa da parte #{offerta['id']} dopo due risposte non leggibili")
        else:
            log(f"Claude non ha risposto per #{offerta['id']}: {ex}")
        return False
    if not esito.get("pubblicare") or not (esito.get("titolo") or esito.get("post")):
        aggiorna(db, offerta["id"], stato="scartata", motivo=esito.get("motivo", ""))
        log(f"Scartata #{offerta['id']} {offerta['titolo']!r}: {esito.get('motivo')}")
        return False
    post, con_aff = componi_post(esito, offerta, registro)
    voto = esito.get("voto") if isinstance(esito.get("voto"), int) else None
    if forza:  # offerte fisse, Riscrivi, link mandati da Federico: subito
        aggiorna(db, offerta["id"], voto=voto)
        invia_bozza(tg, imp, db, db.execute("SELECT * FROM offerte WHERE id=?", (offerta["id"],)).fetchone(),
                    post, con_aff)
        log(f"Bozza inviata #{offerta['id']} {offerta['titolo']!r}")
        return True
    minimo = int(imp.get("VOTO_MINIMO", 7))
    if voto is not None and voto < minimo:
        aggiorna(db, offerta["id"], stato="scartata", voto=voto, motivo=f"voto {voto}: {esito.get('motivo', '')}")
        log(f"Scartata #{offerta['id']} {offerta['titolo']!r}: voto {voto}")
        return False
    aggiorna(db, offerta["id"], stato="valutata", voto=voto or minimo, post=post,
             motivo=("affiliato" if con_aff else ""))
    log(f"Valutata #{offerta['id']} {offerta['titolo']!r}: voto {voto}")
    return True


def invia_migliori(tg, imp, db):
    """Tre volte al giorno arrivano solo le bozze migliori, al massimo due per fonte."""
    ora = datetime.now()
    ore = [int(x) for x in imp.get("ORE_INVIO", "9,13,18").split(",") if x.strip()]
    passate = [o for o in ore if ora.hour >= o]
    if not passate:
        return
    chiave = f"invio:{ora:%Y-%m-%d}:{passate[-1]}"
    if leggi_stato(db, chiave):
        return
    scrivi_stato(db, chiave, adesso())
    limite = (ora - timedelta(hours=36)).isoformat(timespec="seconds")
    # bozze ignorate da più di due giorni: contano come un no (e il bot impara anche da quelle)
    vecchie = (ora - timedelta(hours=48)).isoformat(timespec="seconds")
    db.execute("UPDATE offerte SET stato='ignorata', aggiornata=? WHERE stato='bozza' AND aggiornata<?",
               (adesso(), vecchie))
    db.execute("UPDATE offerte SET stato='scartata', motivo='non è entrata tra le migliori', aggiornata=? "
               "WHERE stato='valutata' AND creata<?", (adesso(), limite))
    db.execute("UPDATE offerte SET stato='scartata', motivo='troppo vecchia', aggiornata=? "
               "WHERE stato='nuova' AND fonte!='Offerta fissa' AND creata<?", (adesso(), limite))
    db.commit()
    candidate = db.execute("SELECT * FROM offerte WHERE stato='valutata' ORDER BY voto DESC, id DESC").fetchall()
    per_invio, per_fonte, mandate = int(imp.get("BOZZE_PER_INVIO", 4)), {}, 0
    for o in candidate:
        if mandate >= per_invio:
            break
        if per_fonte.get(o["fonte"], 0) >= 2:
            continue
        per_fonte[o["fonte"]] = per_fonte.get(o["fonte"], 0) + 1
        invia_bozza(tg, imp, db, o, o["post"], o["motivo"] == "affiliato")
        mandate += 1
    log(f"Invio delle {passate[-1]}: {mandate} bozze su {len(candidate)} valutate")


def lavora_coda(tg, imp, db):
    ora = datetime.now().hour
    if not (int(imp.get("ORA_INIZIO", 7)) <= ora < int(imp.get("ORA_FINE", 22))):
        return  # di notte le bozze aspettano: arrivano tutte al mattino
    registro = carica_registro()
    coda = db.execute("SELECT * FROM offerte WHERE stato='nuova' ORDER BY (fonte='Offerta fissa') DESC, id DESC LIMIT ?",
                      (int(imp["MAX_OFFERTE_PER_GIRO"]),)).fetchall()
    esempi = esempi_scelte(db)
    for o in coda:
        lavora_offerta(tg, imp, db, registro, o, forza=(o["fonte"] == "Offerta fissa"), esempi=esempi)


def pubblica(tg, imp, db, id_):
    o = db.execute("SELECT * FROM offerte WHERE id=?", (id_,)).fetchone()
    if not o or o["stato"] == "pubblicata":
        return "Già pubblicata o non trovata."
    canale = imp.get("TELEGRAM_CHANNEL_ID")
    if canale:
        tg.scrivi(canale, o["post"], html_ok=True)
        esito = "✅ Pubblicata sul canale"
    else:
        tg.scrivi(imp["TELEGRAM_ADMIN_CHAT_ID"], "[PROVA · il canale non è ancora collegato]\n\n" + o["post"], html_ok=True)
        esito = "✅ Pubblicata in prova (canale non collegato)"
    aggiorna(db, id_, stato="pubblicata")
    return esito


def rispondi_pulsante(tg, cb, testo):
    """La risposta al pulsante scade dopo qualche minuto: se è tardi, si va avanti lo stesso."""
    try:
        tg.chiama("answerCallbackQuery", callback_query_id=cb["id"], text=testo)
    except Exception:
        pass


def gestisci_pulsante(tg, imp, db, cb):
    azione, _, id_ = (cb.get("data") or "").partition(":")
    id_ = int(id_) if id_.isdigit() else 0
    log(f"Pulsante {azione} su #{id_}")
    msg = cb.get("message", {})
    if str(cb["from"]["id"]) != str(imp["TELEGRAM_ADMIN_CHAT_ID"]):
        rispondi_pulsante(tg, cb, "Non autorizzato")
        return
    if azione == "pub":
        esito = pubblica(tg, imp, db, id_)
    elif azione == "no":
        aggiorna(db, id_, stato="rifiutata")
        esito = "🗑 Scartata"
    elif azione == "rif":
        o = db.execute("SELECT * FROM offerte WHERE id=?", (id_,)).fetchone()
        rispondi_pulsante(tg, cb, "Riscrivo…")
        if o:
            lavora_offerta(tg, imp, db, carica_registro(), o, forza=True,
                           nota="La versione precedente non convinceva.")
        esito = "✏️ Riscritta: trovi la nuova bozza qui sotto"
    else:
        esito = "Comando sconosciuto"
    if azione != "rif":
        rispondi_pulsante(tg, cb, esito)
    try:
        tg.chiama("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                  text=f"{esito}\n\n{msg.get('text', '')}"[:4096])
    except Exception:
        pass


URL_RE = re.compile(r"https?://\S+")


def gestisci_messaggio(tg, imp, db, m):
    chat = str(m["chat"]["id"])
    testo = m.get("text") or m.get("caption") or ""
    admin = imp.get("TELEGRAM_ADMIN_CHAT_ID")
    if not admin:
        tg.scrivi(chat, f"Ciao! Il tuo chat id è {chat}.\nCopialo in impostazioni.env alla voce "
                        "TELEGRAM_ADMIN_CHAT_ID, poi riavvia RisparmierAI.")
        return
    if chat != str(admin):
        return  # risponde solo a Federico
    if testo.startswith("/stato"):
        righe = [f"{r['stato']}: {r['n']}" for r in
                 db.execute("SELECT stato, COUNT(*) n FROM offerte GROUP BY stato")]
        tg.scrivi(chat, "Situazione RisparmierAI\n" + ("\n".join(righe) or "ancora vuoto"))
        return
    if testo.startswith("/raccogli"):
        tg.scrivi(chat, "Raccolgo adesso…")
        scrivi_stato(db, "ultima_raccolta", 0)
        return
    if testo.startswith("/cerca"):
        richiesta = testo[len("/cerca"):].strip()
        if not richiesta:
            tg.scrivi(chat, "Scrivi cosa tenere d'occhio, per esempio:\n/cerca un trapano avvitatore sotto i 100 euro")
            return
        id_o, parole = aggiungi_osservato(imp, db, richiesta)
        trovate = db.execute("SELECT COUNT(*) FROM segnalazioni WHERE osservato=?", (id_o,)).fetchone()[0]
        tg.scrivi(chat, f"Tengo d'occhio: {richiesta} (n. {id_o})\nParole che cerco: {', '.join(parole)}\n"
                        + (f"Ho già {trovate} offerte recenti da controllare: ti scrivo se sono adatte."
                           if trovate else "Ti scrivo appena trovo qualcosa di adatto."))
        lavora_segnalazioni(tg, imp, db)
        return
    if testo.startswith("/lista"):
        voci = db.execute("SELECT o.*, (SELECT COUNT(*) FROM segnalazioni s WHERE s.osservato=o.id "
                          "AND s.stato='inviata') n FROM osservati o WHERE attivo=1").fetchall()
        tg.scrivi(chat, "La tua lista:\n" + ("\n".join(f"{v['id']}. {v['richiesta']} ({v['n']} inviate)" for v in voci)
                                            or "vuota. Aggiungi con /cerca") + "\n\nPer togliere: /togli numero")
        return
    if testo.startswith("/togli"):
        n = testo[len("/togli"):].strip()
        if n.isdigit() and db.execute("UPDATE osservati SET attivo=0 WHERE id=?", (int(n),)).rowcount:
            db.commit()
            _osservati_cache["t"] = 0
            tg.scrivi(chat, f"Tolto il n. {n} dalla lista.")
        else:
            tg.scrivi(chat, "Non trovo quel numero. Guarda /lista")
        return
    if testo.startswith("/start") or testo.startswith("/aiuto"):
        tg.scrivi(chat, "Comandi:\n/stato — quante offerte in coda, bozze, pubblicate\n"
                        "/raccogli — controlla subito le fonti\n"
                        "/cerca cosa — tengo d'occhio un prodotto per te\n/lista — la tua lista\n/togli numero — togli dalla lista\n\n"
                        "Oppure inoltrami un'offerta (con il suo link): scrivo la bozza.")
        return
    # Offerta inoltrata o incollata: link + testo
    link = ""
    for ent in (m.get("entities") or []) + (m.get("caption_entities") or []):
        if ent.get("type") == "text_link":
            link = ent["url"]
            break
    if not link:
        trovato = URL_RE.search(testo)
        link = trovato.group(0).rstrip(").,") if trovato else ""
    if not link:
        tg.scrivi(chat, "Mi serve un link per preparare la bozza. Inoltrami l'offerta con il suo link.")
        return
    titolo = testo.split("\n", 1)[0][:120]
    id_ = aggiungi_offerta(db, "inoltro", titolo, link, testo_pulito(testo))
    if not id_:
        tg.scrivi(chat, "Questa l'ho già vista: la trovi tra le bozze o le pubblicate.")
        return
    tg.scrivi(chat, f"Ricevuta (#{id_}), scrivo la bozza…")
    o = db.execute("SELECT * FROM offerte WHERE id=?", (id_,)).fetchone()
    lavora_offerta(tg, imp, db, carica_registro(), o, forza=True)


# ---------------------------------------------------------------------------
# Ciclo principale
# ---------------------------------------------------------------------------

def controlla_impostazioni(imp):
    mancanti = [k for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY") if not imp.get(k)]
    if mancanti:
        log("Mancano in impostazioni.env: " + ", ".join(mancanti) + ". Leggi LEGGIMI.md.")
        sys.exit(1)


def ascolta(tg, imp, db, attesa):
    offset = int(leggi_stato(db, "offset", 0))
    dati = {"offset": offset, "timeout": attesa, "allowed_updates": ["message", "callback_query"]}
    r = json.loads(http("POST", tg.base + "getUpdates", dati, timeout=attesa + 15))
    if r.get("result"):
        log(f"Telegram: {len(r['result'])} messaggi o pulsanti da gestire")
    for agg in r.get("result", []):
        scrivi_stato(db, "offset", agg["update_id"] + 1)
        try:
            if "callback_query" in agg:
                gestisci_pulsante(tg, imp, db, agg["callback_query"])
            elif "message" in agg:
                gestisci_messaggio(tg, imp, db, agg["message"])
        except Exception:
            log("Errore gestendo un messaggio:\n" + traceback.format_exc())


def principale(una_volta=False, minuti=0):
    fine = time.time() + minuti * 60 if minuti else 0
    imp = carica_impostazioni()
    controlla_impostazioni(imp)
    db = apri_db()
    tg = Telegram(imp)
    log(f"RisparmierAI acceso · modello {imp['MODELLO']} · "
        f"canale {'collegato' if imp.get('TELEGRAM_CHANNEL_ID') else 'non ancora collegato (modalità prova)'}")
    intervallo = int(imp["MINUTI_TRA_RACCOLTE"]) * 60
    while True:
        try:
            if imp.get("TELEGRAM_ADMIN_CHAT_ID") and \
               time.time() - float(leggi_stato(db, "ultima_raccolta", 0)) >= intervallo:
                scrivi_stato(db, "ultima_raccolta", time.time())
                raccogli(db, imp)
                lavora_coda(tg, imp, db)
                lavora_segnalazioni(tg, imp, db)
            if imp.get("TELEGRAM_ADMIN_CHAT_ID"):
                invia_migliori(tg, imp, db)
            ascolta(tg, imp, db, attesa=2 if una_volta else 50)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as ex:
            log(f"Rete non disponibile ({ex}), riprovo tra un minuto")
            time.sleep(60)
        except Exception:
            log("Errore imprevisto:\n" + traceback.format_exc())
            time.sleep(30)
        if una_volta or (fine and time.time() >= fine):
            break


if __name__ == "__main__":
    minuti = int(sys.argv[sys.argv.index("--minuti") + 1]) if "--minuti" in sys.argv else 0
    principale(una_volta="--una-volta" in sys.argv, minuti=minuti)
