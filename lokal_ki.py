"""Lokale KI (App „KI (colibri)“ im selben App-Netz): Einordnen im Reiter Bank und der lokale Monatsbericht.

Nichts davon verlässt den Server. Ohne BUDGET_KI_URL (Desktop-Programm, Tests) ist alles aus.

- Bank: Umsätze mit ki == "wartet" gehen in Paketen an die KI. Sie wählt die Kategorie (neue Empfänger) und
  sagt, ob ein ähnlicher Eintrag im Buch derselbe Einkauf ist. Danach erledigt bank.automatisch() den Rest.
- Monatsbericht: in der Nacht zum 1. (bis zum 7. nachgeholt) für den Vormonat. Anders als Claude bekommt die
  lokale KI auch Einnahmen, Kontostände, Depot und Sparziel (bleibt auf dem Server). Er steht im Bericht unter „lokal“;
  ein Bericht von Claude bliebe daneben erhalten.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import ausgaben
import bank
import buch
import depot
import ki_anbieter
from buch import BuchFehler, DATA, json_laden, json_speichern, lock
from ki_anbieter import ALLES

URL = os.environ.get("BUDGET_KI_URL", "").rstrip("/")
SUCHE = os.environ.get("BUDGET_SUCHE_URL", "").rstrip("/")  # App „Suche (SearXNG)“
ZUSTAND = DATA / "ki.json"
RUECKMELDUNG = DATA / "rueckmeldung.json"  # 👍/👎 zu Sparvorschlägen: {monat: {titel: 1 | -1}}
MAX_HINWEISE = 2000
MAX_PROFIL = 500


def bewerten(monat, titel, wert):
    """Rückmeldung zu einem Sparvorschlag; 0 nimmt sie zurück."""
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", str(monat)) or not str(titel).strip() or wert not in (1, -1, 0):
        raise BuchFehler("Monat, Titel und Bewertung (1, -1 oder 0) angeben")
    with lock:
        daten = json_laden(RUECKMELDUNG, {})
        je_monat = daten.setdefault(monat, {})
        if wert:
            je_monat[str(titel)[:200]] = wert
        else:
            je_monat.pop(str(titel)[:200], None)
        json_speichern(RUECKMELDUNG, {m: v for m, v in daten.items() if v})


def bewertungen(monat):
    return json_laden(RUECKMELDUNG, {}).get(monat, {})


def hinweise():
    return str(json_laden(DATA / "einstellungen.json", {}).get("ki_hinweise") or "").strip()


def profil():
    """Freiwillige Angaben zur Person (Reiter Analyse); leer bekommt die KI keine."""
    return str(json_laden(DATA / "einstellungen.json", {}).get("ki_profil") or "").strip()


def profil_zeilen(frei=ALLES):
    return [f"Angaben zur Person: {profil()}"] if profil() and "person" in frei else []


PAKET = 12
UMBUCHUNG = "Umbuchung (eigenes Konto, Depot, Sparen)"
zustand = {"bank": "", "bericht": ""}
_bank_lauf = threading.Lock()


def an(funktion=None):
    """Ob die KI diese Aufgabe (oder irgendeine) machen kann; welche KI das ist, steht in ki_anbieter."""
    if not ki_anbieter.eingestellt():
        return bool(URL)
    return any(not ki_anbieter.grund(f) for f in ([funktion] if funktion else ki_anbieter.FUNKTIONEN))


def _plan(funktion):
    p = ki_anbieter.plan(funktion)
    if not p:
        raise BuchFehler(f"{ki_anbieter.FUNKTIONEN[funktion]}: {ki_anbieter.grund(funktion)}")
    return p


def frage(system, nutzer, max_tokens=300, denken=False, timeout=3600, plan=None):
    if plan and plan.anbieter != "lokal":
        text = ki_anbieter.senden(plan, system, nutzer, max_tokens, timeout)
        return re.sub(r"(?s)<think>.*?</think>", "", text).replace("<think>", "").strip()
    if plan and ki_anbieter.plan(plan.funktion) != plan:
        raise OSError("KI: Einstellungen inzwischen geändert, nichts gesendet")
    koerper = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": nutzer}],
               "max_tokens": max_tokens, "temperature": 0, "enable_thinking": denken,
               "chat_template_kwargs": {"enable_thinking": denken}}
    req = urllib.request.Request(f"{URL}/v1/chat/completions", json.dumps(koerper).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = json.load(r)["choices"][0]["message"]["content"] or ""
    except urllib.error.HTTPError as ex:
        try:
            grund = json.loads(ex.read()).get("fehler") or ex.reason
        except ValueError:
            grund = ex.reason
        raise OSError(f"KI: {grund}")
    except (KeyError, IndexError, ValueError):
        raise OSError("KI: unerwartete Antwort")
    return re.sub(r"(?s)<think>.*?</think>", "", text).replace("<think>", "").strip()


# ---------- Bank ----------

def _kategorien(konten, frei=ALLES):
    typen = ("EXPENSE", "INCOME") if "einnahmen" in frei else ("EXPENSE",)
    return sorted(k["pfad"] for k in konten.values() if k["typ"] in typen and not k["platzhalter"])


def _beispiele(konten, buchungen, umsaetze=(), anzahl=40, frei=ALLES):
    """Frühere Zuordnungen (Beschreibung → Kategorie), je Beschreibung einmal.

    Zuerst die, deren Wörter zu den gefragten Umsätzen passen (z. B. derselbe Händler mit anderer Nummer),
    dann die neuesten.
    """
    gesucht = set()
    for u in umsaetze:
        gesucht |= bank.woerter(f"{u['name']} {u['zweck']}")
    gesehen, passend, neueste = set(), [], []
    for b in sorted(buchungen, key=lambda b: b["datum"], reverse=True):
        art, _, pos, einfach = buch.einordnen(konten, b)
        name = b["beschreibung"].strip()
        if art in (("ausgabe", "einnahme") if "einnahmen" in frei else ("ausgabe",)) and einfach and len(pos) == 1 and name.lower() not in gesehen:
            gesehen.add(name.lower())
            zeile = f"{name[:60]} -> {konten[pos[0]['konto']]['pfad']}"
            (passend if bank.woerter(name) & gesucht else neueste).append(zeile)
    return (passend[:anzahl // 2] + neueste)[:anzahl]


def _zeile(u):
    return f"{u['datum']} | {u['name']} | Zweck: {u['zweck'][:100] or '-'} | {u['betrag'] / 100:.2f} EUR"


def kategorien_fragen(umsaetze, konten, buchungen, plan=None):
    """{umsatz_id: konto_id} für die Umsätze, bei denen die KI eine Kategorie aus der Liste nennt."""
    if not umsaetze:
        return {}
    frei = plan.frei if plan else ALLES
    pfade = _kategorien(konten, frei)
    system = ("Du ordnest Bankumsätze genau einer Kategorie zu. Negative Beträge sind "
              "Ausgaben, positive Einnahmen oder Erstattungen (dann die Ausgabenkategorie des Kaufs). Kategorien:\n"
              + "\n".join(f"- {p}" for p in pfade) + f"\n- {UMBUCHUNG}\n\nFrühere Zuordnungen:\n"
              + "\n".join(_beispiele(konten, buchungen, umsaetze, frei=frei))
              + "".join(f"\n\n{z}" for z in profil_zeilen(frei)) +
              "\n\nAntworte je Umsatz mit genau einer Zeile 'Nummer: Kategorie', die Kategorie exakt wie in der Liste, sonst nichts.")
    nutzer = "\n".join(f"{i + 1}. {_zeile(u)}" for i, u in enumerate(umsaetze))
    antwort = frage(system, nutzer, max_tokens=40 * len(umsaetze) + 40, plan=plan)
    nach_pfad = {p.lower(): next(k["id"] for k in konten.values() if k["pfad"] == p) for p in pfade}
    ergebnis = {}
    for m in re.finditer(r"(?m)^\W*(\d+)\s*[:.)-]\s*(.+?)\s*$", antwort):
        i, text = int(m[1]) - 1, m[2].strip().strip("*'\"").lower()
        if 0 <= i < len(umsaetze) and text in nach_pfad:
            ergebnis[umsaetze[i]["id"]] = nach_pfad[text]
        elif 0 <= i < len(umsaetze):
            # Ohne „Ausgaben:“ davor oder nur das letzte Stück: eindeutig zuordnen, sonst nichts.
            passend = [kid for p, kid in nach_pfad.items() if p.endswith(":" + text) or p == text]
            if len(passend) == 1:
                ergebnis[umsaetze[i]["id"]] = passend[0]
    return ergebnis


def duplikate_fragen(umsaetze, plan=None):
    """{umsatz_id: kandidat} für Umsätze, deren Einkauf laut KI schon im Buch steht."""
    if not umsaetze:
        return {}
    system = ("Du prüfst, ob ein Bankumsatz schon im Haushaltsbuch steht, z. B. per Kassenbon eingetragen. "
              "Derselbe Einkauf kann im Buch einen etwas anderen Betrag (Trinkgeld, Pfand), ein anderes Datum "
              "(ein paar Tage) oder ein anderes Zahlkonto haben. Zwei verschiedene Einkäufe im selben Laden sind "
              "kein Treffer. Antworte je Umsatz mit genau einer Zeile 'Nummer: Buchstabe' der passenden Buchung "
              "oder 'Nummer: keine', sonst nichts.")
    teile = []
    for i, u in enumerate(umsaetze):
        teile.append(f"{i + 1}. Umsatz: {_zeile(u)}")
        for j, k in enumerate(u["kandidaten"]):
            teile.append(f"   {'abc'[j]}) {k['datum']} | {k['beschreibung']} | {k['betrag'] / 100:.2f} EUR | {k['konto']}")
    antwort = frage(system, "\n".join(teile), max_tokens=12 * len(umsaetze) + 20, plan=plan)
    ergebnis = {}
    for m in re.finditer(r"(?mi)^\W*(\d+)\s*[:.)-]\s*([abc]|keine)\b", antwort):
        i = int(m[1]) - 1
        if 0 <= i < len(umsaetze) and m[2].lower() != "keine":
            j = "abc".index(m[2].lower())
            if j < len(umsaetze[i]["kandidaten"]):
                ergebnis[umsaetze[i]["id"]] = umsaetze[i]["kandidaten"][j]
    return ergebnis


def bank_einordnen():
    """Arbeitet alle wartenden Umsätze in Paketen ab. Läuft höchstens einmal gleichzeitig."""
    if not an("bank") or not _bank_lauf.acquire(blocking=False):
        return
    try:
        plan = _plan("bank")
        while True:
            daten = json_laden(bank.BANK, {})
            wartend = [u for u in daten.get("umsaetze", []) if u["status"] == "offen" and u.get("ki") == "wartet"][:PAKET]
            if not wartend:
                zustand["bank"] = ""
                return
            zustand["bank"] = f"KI ordnet {len(wartend)} Umsätze ein …"
            konten, buchungen = buch.lesen()
            # Ohne Freigabe der Einnahmen gehen Eingänge nicht an einen fremden Dienst; sie bleiben zum Einordnen von Hand.
            fragbar = [u for u in wartend if u["betrag"] < 0 or "einnahmen" in plan.frei]
            kategorie = kategorien_fragen([u for u in fragbar if not u.get("sicher")], konten, buchungen, plan)
            doppelt = duplikate_fragen([u for u in fragbar if u.get("kandidaten")], plan)
            with lock:
                daten = json_laden(bank.BANK, {})
                nach_id = {u["id"]: u for u in daten.get("umsaetze", [])}
                for alt in wartend:
                    u = nach_id.get(alt["id"])
                    if not u or u["status"] != "offen":
                        continue
                    u["ki"] = "fertig"
                    if alt["id"] in kategorie:
                        u["ki_vorschlag"] = kategorie[alt["id"]]
                    if alt["id"] in doppelt:
                        k = doppelt[alt["id"]]
                        u["ki_duplikat"] = {"id": k["id"], "datum": k["datum"], "beschreibung": k["beschreibung"]}
                if daten.get("automatik", True):
                    bank.automatisch(daten)
                json_speichern(bank.BANK, daten)
    except (OSError, BuchFehler) as ex:
        zustand["bank"] = f"{ex} – neuer Versuch später"
        print(f"KI (Bank): {ex}")
    finally:
        _bank_lauf.release()


def bank_anstossen(von_hand=False):
    if an("bank") and (von_hand or ki_anbieter.von_selbst("bank")):
        threading.Thread(target=bank_einordnen, daemon=True).start()


# ---------- Monatsbericht ----------

def _vormonat(heute):
    erster = heute.replace(day=1) - timedelta(days=1)
    return f"{erster.year}-{erster.month:02d}"


def bericht_eingabe(monat, frei=ALLES):
    """Dieselben Daten wie Claude (nur Ausgaben): Summen, Vormonat, Ø der drei Monate davor, Posten, Festes."""
    m = ausgaben.w_monat({"monat": monat})
    jahr, mon = int(monat[:4]), int(monat[5:])
    davor = [f"{jahr - (mon - k <= 0)}-{(mon - k - 1) % 12 + 1:02d}" for k in (1, 2, 3)]
    schnitt = {}
    for d in davor:
        summen, _ = ausgaben.monatssummen(d)
        for k, v in summen.items():
            schnitt[k] = schnitt.get(k, 0) + v / 3
    zeilen = buch.ausgabezeilen(f"{monat}-01", f"{monat}-31")
    posten = sorted(zeilen, key=lambda z: -z["gesamt"])[:40]
    # Was hinter den Kategorien steckt: je Kategorie die Händler mit Summe und Anzahl, damit die KI
    # Unterschiede erklären kann statt zu raten.
    je_kat = {}
    for z in zeilen:
        for p in z["positionen"]:
            h = je_kat.setdefault(p["kategorie"], {}).setdefault(z["beschreibung"].strip()[:40], [0, 0])
            h[0] += p["betrag"]
            h[1] += 1
    davor_summe = {}
    for d in davor:
        for z in buch.ausgabezeilen(f"{d}-01", f"{d}-31"):
            for p in z["positionen"]:
                k = davor_summe.setdefault(p["kategorie"], {})
                k[z["beschreibung"].strip()[:40]] = k.get(z["beschreibung"].strip()[:40], 0) + p["betrag"] / 3
    fest = ausgaben.w_wiederkehrend({})["wiederkehrend"]
    teile = [f"Monat {monat}: {m['buchungen']} Ausgaben, gesamt {m['gesamt']:.2f} EUR (Vormonat {m['gesamt_vormonat']:.2f} EUR).",
             "Kategorien (Monat | Vormonat | Ø der 3 Monate davor):"]
    teile += [f"- {k['kategorie']}: {k['betrag']:.2f} | {k['vormonat']:.2f} | {schnitt.get(k['kategorie'], 0) / 100:.2f}"
              for k in m["kategorien"]]
    teile.append("Händler je Kategorie (Summe, Anzahl, Ø pro Monat in den 3 Monaten davor):")
    for k in m["kategorien"]:
        haendler = sorted((je_kat.get(k["kategorie"]) or {}).items(), key=lambda x: -x[1][0])[:6]
        if haendler:
            teile.append(f"- {k['kategorie']}: " + "; ".join(
                f"{n} {v[0] / 100:.2f} ({v[1]}x, Ø {davor_summe.get(k['kategorie'], {}).get(n, 0) / 100:.2f})" for n, v in haendler))
    alt = (json_laden(ausgaben.BERICHTE, {}).get(davor[0]) or {})
    alte_vorschlaege = alt.get("vorschlaege") or (alt.get("lokal") or {}).get("vorschlaege") or []
    if alte_vorschlaege and "berichte" in frei:
        teile.append("Sparvorschläge aus dem Bericht zum Vormonat (prüfe, ob sie gewirkt haben):")
        teile += [f"- {v['titel']}: {v['betrag'] / 100:.2f} EUR ({v.get('kategorie') or 'ohne Kategorie'})" for v in alte_vorschlaege]
    teile.append("Größte Posten:")
    teile += [f"- {z['datum']} {z['beschreibung'][:50]}: {z['gesamt'] / 100:.2f} EUR ({', '.join(sorted({p['kategorie'] for p in z['positionen']}))})"
              for z in posten]
    teile.append("Alle Ausgaben des Monats (Datum | Beschreibung | Betrag | Kategorie); Beispiele nur aus dieser Liste:")
    teile += [f"- {z['datum']} | {z['beschreibung'][:60]} | {z['gesamt'] / 100:.2f} EUR | "
              f"{', '.join(sorted({p['kategorie'].split(':', 1)[-1] for p in z['positionen']}))}"
              for z in sorted(zeilen, key=lambda z: z["datum"])[:150]]
    if fest:
        teile.append("Feste wiederkehrende Ausgaben:")
        teile += [f"- {w['name']}: {w['betrag']:.2f} EUR alle {w['alle_monate']} Monat(e) ({w['kategorie']})" for w in fest]
    # Nur für die lokale KI (bleibt auf dem Server): Einnahmen, Sparquote, Kontostände, Sparziel.
    import budget  # erst hier: budget importiert dieses Modul
    b, st = budget.bericht(monat), budget.stand()
    quote = f"{(b['einnahmen'] - b['gesamt']) / b['einnahmen'] * 100:.0f} %" if b["einnahmen"] > 0 else "-"
    quellen = ", ".join(f"{q['name']} {q['betrag'] / 100:.2f}" for q in b["einnahmequellen"]) or "-"
    gespart = f"{'auf Sparkonten' if st['gespart_eigen'] else 'ins Depot'}: {b['ins_depot'] / 100:.2f} EUR"
    if "einnahmen" in frei:
        teile.append(f"Einnahmen im Monat: {b['einnahmen'] / 100:.2f} EUR ({quellen}); "
                     + (f"{gespart}; " if "depot" in frei else "") + f"Sparquote: {quote}.")
    elif "depot" in frei:
        teile.append(f"Im Monat {gespart}.")
    # Rückblick über ein Jahr: Ausgaben, Einnahmen und die größten Kategorien je Monat.
    rueckblick = [f"{jahr - (mon - k <= 0)}-{(mon - k - 1) % 12 + 1:02d}" for k in range(12, 0, -1)]
    zeilen_rb = []
    for r in rueckblick:
        summen, anzahl = ausgaben.monatssummen(r)
        if not anzahl:
            continue
        try:
            ein = budget.monat(r)["einnahmen"]
        except (BuchFehler, KeyError, ValueError):
            ein = 0
        groesste = ", ".join(f"{k.split(':', 1)[-1]} {v / 100:.0f}" for k, v in sorted(summen.items(), key=lambda x: -x[1])[:5])
        zeilen_rb.append(f"- {r}: Ausgaben {sum(summen.values()) / 100:.2f}"
                         + (f", Einnahmen {ein / 100:.2f}" if "einnahmen" in frei else "") + f" EUR ({groesste})")
    if zeilen_rb:
        teile.append(f"Rückblick der letzten 12 Monate (Ausgaben, {'Einnahmen, ' if 'einnahmen' in frei else ''}größte Kategorien in EUR):")
        teile += zeilen_rb
    berichte = json_laden(ausgaben.BERICHTE, {})
    fruehere = [(k, (v.get("lokal") or {}).get("text") or v.get("text")) for k, v in sorted(berichte.items())
                if "W" not in k and k < monat]
    fruehere = [(k, t) for k, t in fruehere if t][-3:]
    if fruehere and "berichte" in frei:
        teile.append("Deine früheren Fazits (wiederhole keine Tipps und keine Rezepte daraus):")
        teile += [f"- {k}: {t[:600]}" for k, t in fruehere]
    teile += rueckmeldung_zeilen(frei)
    teile += vermoegen_zeilen(st, frei)
    return "\n".join(teile)


def rueckmeldung_zeilen(frei=ALLES):
    """Angaben zur Person, Hinweise, 👍/👎 der letzten zwölf Monate und Reaktionen auf frühere Berichte."""
    if "person" not in frei:
        return []
    teile = profil_zeilen()
    letzte = sorted(reaktionen().items(), key=lambda x: x[1].get("zeit", ""))[-5:]
    if letzte:
        teile.append("Reaktionen des Nutzers auf frühere Berichte (beachte sie):")
        teile += [f"- {'👍' if v['wert'] > 0 else '👎' if v['wert'] < 0 else '•'} Bericht {k}: {v.get('text') or 'ohne Text'}"
                  for k, v in letzte]
    eigene = hinweise()
    if eigene:
        teile.append(f"Hinweise des Nutzers an dich (beachte sie):\n{eigene}")
    gut, schlecht = [], []
    for m, je in sorted(json_laden(RUECKMELDUNG, {}).items())[-12:]:
        for titel, wert in je.items():
            (gut if wert > 0 else schlecht).append(f"{titel} ({m})")
    if gut:
        teile.append("Sparvorschläge, die der Nutzer gut fand (in diese Richtung weiterdenken): " + "; ".join(gut))
    if schlecht:
        teile.append("Sparvorschläge, die der Nutzer unpassend fand (so etwas nicht mehr vorschlagen): " + "; ".join(schlecht))
    return teile


def vermoegen_zeilen(st, frei=ALLES):
    """Kontostände, Vermögen, Depot und Sparziel (lokale KI; andere nur, was freigegeben ist)."""
    teile = []
    erspart = f"{'erspart' if st['gespart_eigen'] else 'im Depot (zählt als erspart)'}: {st['erspartes'] / 100:.2f} EUR."
    if "salden" in frei:
        teile.append("Kontostände heute:")
        # Ohne Freigabe des Depots auch keine Konten, die dazugehören oder als gespart zählen.
        teile += [f"- {k['pfad']}: {k['saldo'] / 100:.2f} EUR" for k in st["konten"] if "depot" in frei or not (k["depot"] or k["gespart"])]
        if "depot" in frei:
            teile.append(f"Vermögen: {st['vermoegen'] / 100:.2f} EUR, davon {erspart}")
    elif "depot" in frei:
        teile.append(f"Davon {erspart}".replace("Davon erspart", "Erspart").replace("Davon im", "Im"))
    if "depot" in frei:
        teile += depot_zeilen()
    if st["ziel"] and "sparziel" in frei:
        z = st["ziel"]
        # Was noch fehlt, verrät zusammen mit dem Ziel das Vermögen.
        teile.append(f"Sparziel: {z['betrag'] / 100:.2f} EUR Vermögen bis {z['datum']}"
                     + (f", fehlt {z['fehlt'] / 100:.2f} EUR, also {z['pro_monat'] / 100:.2f} EUR pro Monat." if {"salden", "depot"} <= frei else "."))
    return teile


# Vorgabe für die Anweisung; im Reiter Analyse änderbar (früher nur Konfiguration → „bericht_anweisung“).
ANWEISUNG = ("Du schreibst den Monatsbericht für ein persönliches Budget-Panel. Sprich die Person mit du an. Das Panel "
             "zeichnet Verlauf, Kategorien, Händler und größte Posten selbst: zähl diese Zahlen nicht bloß auf, sondern "
             "ordne sie ein und sag, was die Grafiken nicht von selbst zeigen. Schreib ausführlich und konkret: arbeite "
             "mehrere klar getrennte Punkte aus (auch zu Einnahmen, Sparquote, Kontoständen, Depot und Sparziel), belege "
             "jeden mit Zahlen und echten Buchungen als Beispiel und sag, was daraus folgt; wenn im Monat auffällig wenig "
             "gebucht ist, sag das. Dazu ein Rezepttipp in einem Satz und 2 bis 3 konkrete, realistische Sparvorschläge, "
             "Titel mit höchstens vier Wörtern, Betrag in Euro pro Monat. Regeln: ehrlich, ohne Vorwürfe. Einzelne "
             "Ausgaben nicht hochrechnen und nicht als Muster werten. Beachte, was in den Angaben zur Person und in den "
             "Hinweisen steht. Zum Depot darfst du Tipps geben (Aufteilung, Kosten, Sparrate, Risiko, Notgroschen), "
             "sachlich begründet und ohne Kursprognosen.")
# Fest angehängt, damit die App die Antwort lesen kann.
FORMAT = ("Antworte nur mit JSON in dieser Form: "
          '{"fazit": "...", "punkte": [{"titel": "...", "art": "achtung", "text": "...", "beispiele": '
          '[{"datum": "2026-11-03", "beschreibung": "Supermarkt"}]}], "rezept": "...", '
          '"vorschlaege": [{"titel": "...", "betrag": 12.5, "kategorie": "Ausgaben:Lebensmittel"}], "depot": "..."}. '
          '"fazit": 3 bis 5 Sätze Gesamteindruck. "punkte": 4 bis 6 klar verschiedene Punkte, jeder zu einem eigenen '
          "Thema (z. B. Entwicklung der Ausgaben, eine auffällige Kategorie oder ein Händler, Einnahmen und Sparquote, "
          "Fixkosten, Konten und Sparziel, ein Muster im Alltag), keine Wiederholungen; Titel höchstens sechs Wörter; "
          '"art" ist "gut" (läuft gut), "achtung" (wird teurer oder riskant), "hinweis" (zur Einordnung) oder "spar" '
          '(Sparchance); "text" 3 bis 6 Sätze mit konkreten Zahlen aus den Daten, Vergleich zum Ø oder Vormonat und was '
          'daraus folgt; "beispiele" 1 bis 3 passende Buchungen aus der Liste der Ausgaben des Monats (Datum und '
          'Beschreibung genau so), leer, wenn keine passt. "rezept": ein Rezepttipp in einem Satz. '
          '"vorschlaege": Betrag in Euro pro Monat, die Kategorie exakt wie in den Daten oder leer. "depot": kurzes '
          "Update zu den Depotpositionen (2 bis 5 Sätze): wichtige Nachrichten des Monats und Kennzahlen aus den "
          "Suchergebnissen (mit Quelle), Einordnung; leer, wenn es nichts Wichtiges gibt oder kein Depot da ist.")
OPTIONEN = DATA / "options.json"  # von Home Assistant geschrieben




ARTEN = ("gut", "achtung", "hinweis", "spar")


def _beispiel(b, zeilen):
    """Eine Buchung, die die KI als Beispiel nennt, im Buch suchen; Betrag und Kategorie kommen aus dem Buch,
    damit nichts Erfundenes im Bericht landet. Ohne eindeutigen Treffer kein Beispiel."""
    if not isinstance(b, dict):
        return None
    name, datum = str(b.get("beschreibung") or "").strip().lower(), str(b.get("datum") or "")[:10]
    if len(name) < 2:
        return None
    passend = [z for z in zeilen if name in z["beschreibung"].lower() or z["beschreibung"].lower() in name]
    genau = [z for z in passend if z["datum"] == datum]
    treffer = genau or (passend if len(passend) == 1 else [])
    if not treffer:
        return None
    z = treffer[0]
    return {"id": z["id"], "datum": z["datum"], "beschreibung": z["beschreibung"], "betrag": z["gesamt"],
            "kategorie": ", ".join(sorted({p["kategorie"].split(":", 1)[-1] for p in z["positionen"]}))}


def _punkte(roh, zeilen):
    punkte = []
    for p in roh if isinstance(roh, list) else []:
        if not isinstance(p, dict):
            continue
        titel, text = str(p.get("titel") or "").strip()[:80], str(p.get("text") or "").strip()[:2500]
        if not titel or not text:
            continue
        art = str(p.get("art") or "").strip().lower()
        beispiele, gesehen = [], set()
        for b in p.get("beispiele")[:4] if isinstance(p.get("beispiele"), list) else []:
            z = _beispiel(b, zeilen)
            if z and z["id"] not in gesehen:
                gesehen.add(z.pop("id"))
                beispiele.append(z)
        punkte.append({"titel": titel, "art": art if art in ARTEN else "hinweis", "text": text, "beispiele": beispiele[:3]})
    return punkte[:8]


def _json(antwort):
    return json.loads(antwort[antwort.index("{"):antwort.rindex("}") + 1])


def _bericht_lesen(antwort, zeilen=()):
    try:
        roh = _json(antwort)
        text = str(roh["fazit"]).strip()
        vorschlaege = [{"titel": str(v["titel"]), "betrag": v["betrag"], "kategorie": str(v.get("kategorie") or "")}
                       for v in roh.get("vorschlaege") or [] if v.get("titel") and v.get("betrag") is not None]
        depot_text = str(roh.get("depot") or "").strip()[:3000]
        punkte = _punkte(roh.get("punkte"), zeilen)
        rezept = str(roh.get("rezept") or "").strip()[:400]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise OSError("KI: Bericht nicht lesbar")
    if not text:
        raise OSError("KI: Bericht leer")
    return {"text": text, "vorschlaege": vorschlaege, "depot": depot_text, "punkte": punkte, "rezept": rezept}


KONTEXT = 16384  # so groß ist das Fenster der App „KI (colibri)“


def _platz(*texte, hoechstens=8000):
    """Wie viel die Antwort (mit Nachdenken) noch haben darf, grob 3 Zeichen je Token."""
    return max(2500, min(hoechstens, KONTEXT - sum(len(t) for t in texte) // 3 - 300))


PRUEFUNG = ("Du prüfst den Entwurf eines Monatsberichts gegen die Daten und die Anweisung. Korrigiere jede Zahl, die "
            "nicht zu den Daten passt, streiche Aussagen, die die Daten nicht belegen, und alles, was gegen die Regeln der "
            "Anweisung verstößt. Sparvorschläge müssen realistisch sein (nicht mehr als die Ausgaben der Kategorie). "
            "Ist der Entwurf gut, gib ihn unverändert zurück.")


def suchen(anfrage, anzahl=3, nachrichten=False, zeitraum="month"):
    """Die ersten Treffer (Titel, Auszug, Adresse) über die eigene SearXNG-App; ohne sie oder bei Fehlern leer.

    nachrichten=True: nur News des letzten Monats, mit Datum."""
    if not SUCHE:
        return []
    parameter = {"q": anfrage, "format": "json", "language": "de-DE"}
    if nachrichten:
        parameter.update(categories="news", time_range=zeitraum)
    url = f"{SUCHE}/search?" + urllib.parse.urlencode(parameter)
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            treffer = json.load(r).get("results") or []
    except (OSError, ValueError):
        return []
    def kurz(text, laenge):
        return " ".join(str(text or "").split())[:laenge]
    return [(f"{kurz(t.get('publishedDate'), 10)} " if nachrichten and t.get("publishedDate") else "")
            + f"{kurz(t.get('title'), 120)}: {kurz(t.get('content'), 300)} ({kurz(t.get('url'), 100)})"
            for t in treffer[:anzahl] if t.get("content")]


def netz_fakten(frei=ALLES):
    """Aktuelles aus dem Netz für den Bericht. In die Suche gehen nur allgemeine Fragen und die ISINs, nie Beträge."""
    if not SUCHE:
        return ""
    heute = date.today()
    fragen = [f"Tagesgeld Zinsen Vergleich {heute.year}", "EZB Leitzins aktuell", f"Inflationsrate Deutschland {heute.year}"]
    try:
        positionen = [z for z in depot.uebersicht(warten=False)["positionen"] if z.get("isin")] if "depot" in frei else []
    except (OSError, BuchFehler, ValueError, KeyError):
        positionen = []
    fragen = [(f, False) for f in fragen]
    for z in positionen[:8]:
        # Je Position Kennzahlen (bei ETFs Kosten und Größe, bei Aktien Bewertung und Dividende) und die News des Monats.
        fragen += [(f"{z['isin']} {z['name']} Kennzahlen TER KGV Dividendenrendite", False), (z["name"], True)]
    teile = []
    for f, news in fragen:
        treffer = suchen(f, 4 if news else 3, news)
        if treffer:
            teile.append(f"{'Nachrichten' if news else 'Suche'} „{f}“:")
            teile += [f"- {t}" for t in treffer]
    if not teile:
        return ""
    return (f"Aus dem Netz (Suchergebnisse vom {heute.isoformat()}, können ungenau oder veraltet sein; nur nutzen, "
            "wenn sie zueinander passen, und dann die Quelle nennen):\n" + "\n".join(teile))


def depot_zeilen():
    """Depotpositionen mit Wert, Anteil, Gewinn seit Kauf und Tagesänderung (nur für die lokale KI)."""
    try:
        dep = depot.uebersicht(warten=False)
    except (OSError, BuchFehler, ValueError, KeyError):
        return []
    mit_wert = [z for z in dep["positionen"] if "wert" in z]
    if not mit_wert:
        return []
    gesamt = sum(z["wert"] for z in mit_wert) or 1
    teile = [f"Depot (Kurs von Tradegate/L&S): Wert {dep['wert'] / 100:.2f} EUR, Einstand {dep['einstand'] / 100:.2f} EUR"
             + (f", {dep['prozent']:+.1f} %" if dep.get("prozent") is not None else "") + ". Positionen:"]
    teile += [f"- {z['name']} ({z['isin']}): {z['wert'] / 100:.2f} EUR, {z['wert'] / gesamt * 100:.0f} % des Depots, "
              f"{z['prozent']:+.1f} % seit Kauf" + (f", heute {z['heute']:+.1f} %" if z.get("heute") is not None else "")
              for z in sorted(mit_wert, key=lambda z: -z["wert"])]
    return teile


# ---------- Depot-Update jeden Sonntag ----------

DEPOT_UPDATE = DATA / "depot_update.json"
DEPOT_ANWEISUNG = ("Du schreibst ein kurzes Depot-Update für die vergangene Woche. Sprich die Person mit du an. "
                   "3 bis 6 Sätze auf Deutsch: die wichtigen Nachrichten der Woche zu den Positionen und was sie "
                   "bedeuten, auffällige Kennzahlen, und nur wenn wirklich nötig ein Handlungshinweis (sachlich "
                   "begründet, keine Kursprognosen, kein Hin und Her). Nenne zu jeder Nachricht kurz die Quelle. Nutze "
                   "nur Suchergebnisse, die eindeutig zur Position passen; ist nichts Wichtiges passiert, sag das in "
                   "einem Satz.")
DEPOT_FORMAT = "Antworte nur mit dem Text des Depot-Updates, ohne JSON."


def depot_update_erstellen():
    plan = _plan("depot")
    zeilen = depot_zeilen()
    if not zeilen:
        return False
    positionen = [z for z in depot.uebersicht(warten=False)["positionen"] if z.get("isin")]
    netz = []
    for z in positionen[:8]:
        for f, news in ((z["name"], True), (f"{z['isin']} {z['name']} Kennzahlen", False)):
            treffer = suchen(f, 4 if news else 2, news, "week")
            if treffer:
                netz.append(f"{'Nachrichten der Woche' if news else 'Kennzahlen'} „{f}“:")
                netz += [f"- {t}" for t in treffer]
    eigene = hinweise()
    daten = "\n".join(zeilen + profil_zeilen(plan.frei) + ([f"Hinweise des Nutzers: {eigene}"] if eigene and "person" in plan.frei else [])
                      + (["Aus dem Netz (können ungenau sein):"] + netz if netz else ["Keine Suchergebnisse."]))
    text = frage(anweisung("depot", plan.frei) + "\n\n" + DEPOT_FORMAT, daten, max_tokens=4000, denken=True, timeout=6 * 3600, plan=plan).strip()
    if not text or text.startswith("{"):
        raise OSError("KI: Depot-Update leer oder unlesbar")
    jahr, woche, _ = date.today().isocalendar()
    json_speichern(DEPOT_UPDATE, {"woche": f"{jahr}-W{woche:02d}", "text": text[:4000],
                                  "erstellt": time.strftime("%Y-%m-%d %H:%M"), **_von(plan)})
    return True


def depot_update_faellig(jetzt):
    """Sonntags ab 3 Uhr, einmal je Kalenderwoche; nach einem Fehler frühestens 6 Stunden später."""
    if jetzt.weekday() != 6 or jetzt.hour < 3:
        return False
    jahr, woche, _ = jetzt.date().isocalendar()
    if json_laden(DEPOT_UPDATE, {}).get("woche") == f"{jahr}-W{woche:02d}":
        return False
    return time.time() - json_laden(ZUSTAND, {}).get("depot_versuch", 0) > 6 * 3600


def _von(plan):
    """Wer den Text geschrieben hat; die lokale KI steht wie bisher ohne Angabe da."""
    return {"von": plan.name} if plan.name else {}


def bericht_erstellen(monat):
    """Zwei Durchgänge: Entwurf, dann Prüfung gegen die Daten. Darf zusammen Stunden dauern."""
    plan = _plan("bericht")
    system = anweisung(frei=plan.frei) + "\n\n" + FORMAT
    daten = bericht_eingabe(monat, plan.frei)
    netz = netz_fakten(plan.frei)
    if netz:
        daten += "\n\n" + netz
    zeilen = buch.ausgabezeilen(f"{monat}-01", f"{monat}-31")
    b = _bericht_lesen(frage(system, daten, max_tokens=_platz(system, daten), denken=True, timeout=10 * 3600, plan=plan), zeilen)
    entwurf = json.dumps({"fazit": b["text"], "punkte": [{**p, "beispiele": [{"datum": x["datum"], "beschreibung": x["beschreibung"]}
                                                                               for x in p["beispiele"]]} for p in b["punkte"]],
                          "rezept": b["rezept"], "vorschlaege": b["vorschlaege"], "depot": b["depot"]}, ensure_ascii=False)
    try:
        system2 = anweisung("pruefung", plan.frei) + "\n\nAnweisung:\n" + anweisung(frei=plan.frei) + "\n\n" + FORMAT
        nutzer2 = f"Daten:\n{daten}\n\nEntwurf:\n{entwurf}"
        geprueft = _bericht_lesen(frage(system2, nutzer2, max_tokens=_platz(system2, nutzer2), denken=True, timeout=10 * 3600, plan=plan), zeilen)
        # Streicht die Prüfung alle Punkte, bleiben die des Entwurfs.
        b = {**geprueft, "punkte": geprueft["punkte"] or b["punkte"]}
    except OSError as ex:
        print(f"KI (Bericht): Prüfung fehlgeschlagen, Entwurf bleibt ({ex})")
    zusatz = {**{k: b[k] for k in ("depot", "punkte", "rezept") if b[k] and (k != "depot" or "depot" in plan.frei)}, **_von(plan)} or None
    try:
        ausgaben.bericht_speichern(monat, b["text"], b["vorschlaege"], lokal=True, zusatz=zusatz)
    except BuchFehler:
        # Eine erfundene Kategorie: dann die Vorschläge ohne Kategorie.
        ausgaben.bericht_speichern(monat, b["text"], [{**v, "kategorie": ""} for v in b["vorschlaege"]], lokal=True, zusatz=zusatz)


# ---------- Gesamtfazit über den ganzen Zeitraum (Reiter Analyse) ----------

GESAMT = DATA / "gesamtfazit.json"
GESAMT_ANWEISUNG = ('Du schreibst das Gesamtfazit über den ganzen Zeitraum eines persönlichen Budgets. Sprich die Person '
                    'mit du an. Schau auf die Entwicklung über alle Monate statt auf einzelne: wie sich Ausgaben, '
                    'Einnahmen und Sparquote entwickeln, welche Kategorien dauerhaft wachsen oder schrumpfen, ob das '
                    'Sparziel näherkommt und wie das Depot dasteht. Ordne ein, statt nur Zahlen aufzuzählen, die das '
                    'Panel ohnehin zeigt, und belege deine Punkte mit Zahlen und echten Buchungen als Beispiel. Regeln: '
                    'ehrlich, ohne Vorwürfe. Einzelne Ausgaben nicht als Muster werten. Beachte, was in den Angaben zur '
                    'Person und in den Hinweisen steht. Zum Depot darfst du Tipps geben, sachlich begründet und ohne '
                    'Kursprognosen.')
GESAMT_FORMAT = ('Antworte nur mit JSON für das Gesamtfazit in dieser Form: {"fazit": "...", "punkte": [{"titel": "...", '
                 '"art": "hinweis", "text": "...", "beispiele": [{"datum": "2026-11-03", "beschreibung": "Supermarkt"}]}], '
                 '"achten": ["..."]}. "fazit": 4 bis 6 Sätze. "punkte": 4 bis 6 klar verschiedene Punkte zur Entwicklung, '
                 'jeder zu einem eigenen Thema, Titel höchstens sechs Wörter, "art" ist "gut", "achtung", "hinweis" oder '
                 '"spar", "text" 3 bis 6 Sätze mit konkreten Zahlen, "beispiele" 1 bis 3 passende Buchungen aus den '
                 'auffälligen Buchungen (Datum und Beschreibung genau so) oder leer. "achten": bis zu drei kurze '
                 'Stichpunkte, worauf in den nächsten Monaten zu achten ist.')
MAX_ANWEISUNG = 8000
# Was sich im Reiter Analyse ändern lässt: Titel, Vorgabe, was die App fest anhängt.
ANWEISUNGEN = {
    "bericht": ("Monatsbericht", ANWEISUNG, FORMAT),
    "pruefung": ("Prüfung des Monatsberichts (zweiter Durchgang)", PRUEFUNG,
                 "Danach folgen die Anweisung des Monatsberichts und dasselbe Antwortformat."),
    "gesamt": ("Gesamtfazit", GESAMT_ANWEISUNG, GESAMT_FORMAT),
    "depot": ("Depot-Update (sonntags)", DEPOT_ANWEISUNG, DEPOT_FORMAT),
}


def _eigene():
    return json_laden(DATA / "einstellungen.json", {}).get("ki_anweisungen") or {}


def vorgabe(name):
    if name == "bericht":
        # Was in der Konfiguration der App steht, gilt als Vorgabe (Desktop und Tests: der Text im Code).
        return str(json_laden(OPTIONEN, {}).get("bericht_anweisung") or "").strip() or ANWEISUNG
    return ANWEISUNGEN[name][1]


def anweisung(name="bericht", frei=ALLES):
    if "person" not in frei:
        return ANWEISUNGEN[name][1]  # eigene Fassungen können Persönliches enthalten: dann der neutrale Text der App
    return str(_eigene().get(name) or "").strip() or vorgabe(name)


def anweisung_speichern(name, text):
    """Leer stellt die Vorgabe wieder her."""
    if name not in ANWEISUNGEN:
        raise BuchFehler("Unbekannte Anweisung")
    text = str(text or "").strip()
    if len(text) > MAX_ANWEISUNG:
        raise BuchFehler(f"Höchstens {MAX_ANWEISUNG} Zeichen")
    with lock:
        e = json_laden(DATA / "einstellungen.json", {})
        eigene = {k: v for k, v in (e.get("ki_anweisungen") or {}).items() if k != name}
        if text and text != vorgabe(name):
            eigene[name] = text
        e["ki_anweisungen"] = eigene
        json_speichern(DATA / "einstellungen.json", e)


def anweisungen_liste():
    eigene = _eigene()
    return [{"name": n, "titel": t, "text": anweisung(n), "vorgabe": vorgabe(n), "eigen": bool(eigene.get(n)), "fest": f}
            for n, (t, _, f) in ANWEISUNGEN.items()]


def gesamt_eingabe(frei=ALLES):
    """Alles über den ganzen Zeitraum: Summen, jeder Monat einzeln, die Monatsfazits, Vermögen und Depot."""
    import budget  # erst hier: budget importiert dieses Modul
    konten, buchungen = buch.lesen()
    monate = budget.messmonate(konten, buchungen)
    laufend = date.today().strftime("%Y-%m")
    g = budget.gesamtmonat()
    voll = g["schnitt_monate"]
    teile = [f"Zeitraum: {monate[0]} bis {monate[-1]}, davon {len(voll)} volle Monate"
             + (f" ({laufend} läuft noch)." if laufend in monate else "."),
             f"Gesamt: Ausgaben {g['ausgaben'] / 100:.2f} EUR"
             + (f", Einnahmen {g['einnahmen'] / 100:.2f} EUR" if "einnahmen" in frei else "")
             + (f", Kursgewinne {g['kurs'] / 100:.2f} EUR" if {"einnahmen", "depot"} <= frei else "") + f"; Ø Ausgaben je vollem Monat {g['ausgaben_schnitt'] / 100:.2f} EUR.",
             "Kategorien (Summe | Ø je vollem Monat, EUR):"]
    teile += [f"- {k['pfad']}: {k['betrag'] / 100:.2f} | {k['schnitt'] / 100:.2f}" for k in g["kategorien"][:25]]
    mit_ein = "einnahmen" in frei
    teile.append(f"Jeder Monat (Ausgaben, {'Einnahmen, Sparquote, ' if mit_ein else ''}größte Kategorien in EUR):")
    for m in monate:
        summen, anzahl = ausgaben.monatssummen(m)
        try:
            ein = budget.monat(m)["einnahmen"]
        except (BuchFehler, KeyError, ValueError):
            ein = 0
        aus = sum(summen.values())
        quote = f"{(ein - aus) / ein * 100:.0f} %" if ein > 0 else "-"
        groesste = ", ".join(f"{k.split(':', 1)[-1]} {v / 100:.0f}" for k, v in sorted(summen.items(), key=lambda x: -x[1])[:5])
        teile.append(f"- {m}{' (läuft)' if m == laufend else ''}: Ausgaben {aus / 100:.2f}, "
                     + (f"Einnahmen {ein / 100:.2f}, Sparquote {quote}, " if mit_ein else "") + f"{anzahl} Buchungen ({groesste or '-'})")
    berichte = json_laden(ausgaben.BERICHTE, {})
    fazits = [(k, (v.get("lokal") or {}).get("text") or v.get("text")) for k, v in sorted(berichte.items()) if "W" not in k]
    fazits = [(k, t) for k, t in fazits if t]
    if fazits and "berichte" in frei:
        teile.append("Die bisherigen Monatsfazits:")
        teile += [f"- {k}: {t[:500]}" for k, t in fazits[-12:]]
    alle = buch.ausgabezeilen()
    if alle:
        teile.append("Auffällige Buchungen (die größten im ganzen Zeitraum; Datum | Beschreibung | Betrag | Kategorie):")
        teile += [f"- {z['datum']} | {z['beschreibung'][:60]} | {z['gesamt'] / 100:.2f} EUR | "
                  f"{', '.join(sorted({p['kategorie'].split(':', 1)[-1] for p in z['positionen']}))}"
                  for z in sorted(alle, key=lambda z: -z["gesamt"])[:40]]
        haendler = {}
        for z in alle:
            h = haendler.setdefault(z["beschreibung"].strip()[:40], [0, 0])
            h[0] += z["gesamt"]
            h[1] += 1
        teile.append("Häufigste Händler (Summe, Anzahl):")
        teile += [f"- {n}: {v[0] / 100:.2f} EUR, {v[1]}x" for n, v in sorted(haendler.items(), key=lambda x: -x[1][0])[:15]]
    teile += rueckmeldung_zeilen(frei)
    teile += vermoegen_zeilen(budget.stand(), frei)
    return "\n".join(teile)


def gesamt_erstellen():
    plan = _plan("gesamt")
    system, daten = anweisung("gesamt", plan.frei) + "\n\n" + GESAMT_FORMAT, gesamt_eingabe(plan.frei)
    antwort = frage(system, daten, max_tokens=_platz(system, daten), denken=True, timeout=10 * 3600, plan=plan).strip()
    try:
        roh = _json(antwort)
        aus = {"text": str(roh["fazit"]).strip()[:6000], "punkte": _punkte(roh.get("punkte"), buch.ausgabezeilen()),
               "achten": [str(a).strip()[:300] for a in roh.get("achten") or [] if str(a).strip()][:3]}
    except (ValueError, KeyError, TypeError, AttributeError):
        # Ohne JSON (z. B. eine eigene Anweisung ohne Format): der Text so, wie er kommt.
        if not antwort or antwort.startswith("{"):
            raise OSError("KI: Gesamtfazit leer oder unlesbar")
        aus = {"text": antwort[:6000]}
    if not aus["text"]:
        raise OSError("KI: Gesamtfazit leer")
    json_speichern(GESAMT, {**aus, "erstellt": time.strftime("%Y-%m-%d %H:%M"), **_von(plan)})


# ---------- Tagestipp: wie sich die Tageskosten über mehrere Kategorien senken lassen ----------

TIPP = DATA / "tagestipp.json"  # nur der neueste
TIPP_RUECKMELDUNG = DATA / "tagestipp_rueckmeldung.json"  # {Datum: {Kategorie: 1 | -1}}
TIPP_MONATE = 3
TIPP_MAX_ANTEIL = 60  # Prozent; mehr ist keine Senkung im Alltag mehr
TIPP_ANWEISUNG = (
    "Du gibst einen kurzen Spartipp zur Frage, was ein Tag kostet. Sprich die Person mit du an. Zeig, wie sich die Kosten pro Tag "
    "gleichmäßig senken lassen: mit kleinen Schritten in mehreren Kategorien statt einer großen Kürzung an einer Stelle. Nimm nur "
    "die variablen Kategorien aus der Liste, keine Fixkosten. Wähl Schritte, die zu den Buchungen passen und im Alltag machbar "
    "sind. Halte dich an die Regeln für Berichte, die Angaben zur Person, die Hinweise und die Rückmeldungen: Was dort nicht als "
    "Sparpotenzial gilt, schlägst du nicht vor. Ehrlich, ohne Vorwürfe. Nenne selbst keine Geldbeträge und keine Prozente, die "
    "rechnet die App.")
TIPP_FORMAT = (
    'Antworte nur mit JSON in dieser Form: {"tipp": "...", "schritte": [{"kategorie": "Ausgaben:Lebensmittel", "anteil": 10, '
    '"was": "..."}]}. "tipp": 2 bis 4 Sätze. "schritte": 2 bis 4 Schritte, jeder in einer anderen Kategorie, exakt wie in der '
    'Liste. "anteil": um wie viel Prozent diese Kategorie sinken könnte, als Zahl von 1 bis 60, in allen Schritten ähnlich groß. '
    '"was": ein Satz, was konkret zu tun ist.')


def tipp_daten():
    """Grundlage des Tipps: variable Kosten je Kategorie und Tag der letzten drei Monate mit Daten; None, wenn es zu wenig ist."""
    import budget  # erst hier: budget importiert dieses Modul
    if not buch.vorhanden():
        return None
    t = budget.tage("", TIPP_MONATE)
    if len(t["tage"]) < 7:
        return None
    von, bis, anzahl = t["tage"][0]["datum"], t["tage"][-1]["datum"], len(t["tage"])
    konten, _ = buch.lesen()
    ist_fix, variabel, posten = budget.fix_regel(konten), {}, {}
    for z in buch.ausgabezeilen(von, bis):
        if ist_fix(z):
            continue
        for p in z["positionen"]:
            variabel[p["kategorie"]] = variabel.get(p["kategorie"], 0) + p["betrag"]
            posten.setdefault(p["kategorie"], []).append((p["betrag"], z["datum"], z["beschreibung"].strip()[:60]))
    variabel = {k: v for k, v in variabel.items() if v >= anzahl}  # ab 1 Cent am Tag; Erstattungen überwiegen: fällt weg
    if len(variabel) < 2:
        return None
    return {"von": von, "bis": bis, "tage": anzahl, "variabel": variabel, "posten": posten, "kategorien": t["kategorien"]}


def tipp_eingabe(d, frei=ALLES):
    n = d["tage"]
    gesamt, var = sum(k["summe"] for k in d["kategorien"] if k["summe"] > 0), sum(d["variabel"].values())
    teile = [f"Zeitraum {d['von']} bis {d['bis']} ({n} Tage). Kosten pro Tag: {gesamt / n / 100:.2f} EUR, davon variabel "
             f"{var / n / 100:.2f} EUR.", "Variable Kategorien (EUR pro Tag), nur diese kommen infrage:"]
    teile += [f"- {k}: {v / n / 100:.2f}" for k, v in sorted(d["variabel"].items(), key=lambda x: -x[1])]
    fix = [k for k in d["kategorien"] if k["fix"] and k["summe"] > 0]
    if fix:
        teile.append("Fixkosten (EUR pro Tag, nicht kürzen):")
        teile += [f"- {k['pfad']}: {k['summe'] / n / 100:.2f}" for k in fix]
    ende = date.fromisoformat(d["bis"])
    teile.append("Vergleich, Ausgaben je Monat und Kategorie (EUR, der letzte Monat kann unvollständig sein):")
    for i in range(5, -1, -1):
        m = buch.monat_plus(ende.replace(day=1), -i, 1).strftime("%Y-%m")
        summen, anzahl = ausgaben.monatssummen(m)
        if anzahl:
            teile.append(f"- {m}: " + ", ".join(f"{k.split(':', 1)[-1]} {v / 100:.0f}" for k, v in
                                                sorted(summen.items(), key=lambda x: -x[1]) if k in d["variabel"]))
    teile.append("Beispielbuchungen je Kategorie (Datum | Beschreibung | EUR):")
    for k in sorted(d["variabel"], key=lambda k: -d["variabel"][k])[:10]:
        for betrag, datum, name in sorted(d["posten"][k], reverse=True)[:6]:
            teile.append(f"- {k} | {datum} | {name} | {betrag / 100:.2f}")
    teile.append("Regeln für Berichte (daraus gilt hier, was kein Sparpotenzial ist und wie du schreibst; Aufbau und Themen nicht):\n"
                 + anweisung(frei=frei))
    teile += rueckmeldung_zeilen(frei)
    gut, schlecht = [], []
    for datum, je in sorted(json_laden(TIPP_RUECKMELDUNG, {}).items())[-12:] if "person" in frei else []:
        for kategorie, wert in je.items():
            (gut if wert > 0 else schlecht).append(f"{kategorie} ({datum})")
    if gut:
        teile.append("Schritte früherer Tagestipps, die gut ankamen: " + "; ".join(gut))
    if schlecht:
        teile.append("Schritte früherer Tagestipps, die nicht passten (nicht wiederholen): " + "; ".join(schlecht))
    alt = json_laden(TIPP, {}).get("text")
    if alt and "berichte" in frei:
        teile.append(f"Dein letzter Tipp (nicht wörtlich wiederholen): {alt}")
    return "\n".join(teile)


def _ohne_betraege(text, hoechstens):
    """Sätze mit Geldbetrag oder Prozent fallen weg: Solche Zahlen rechnet nur die App."""
    saetze = re.split(r"(?<=[.!?])\s+", " ".join(str(text or "").split()))
    zahl = re.compile(r"(?i)[€%]|\d\s*eur\b|\b(?:euro|cent|prozent)\b")
    return " ".join(s for s in saetze if s and not zahl.search(s))[:hoechstens] if hoechstens else ""


def _tipp_lesen(antwort, d):
    """Prüft die Antwort: nur echte variable Kategorien, mögliche und ähnlich große Anteile; die Beträge rechnet die App."""
    try:
        roh = _json(antwort)
        text, schritte = roh["tipp"], roh["schritte"]
        if not isinstance(text, str) or not isinstance(schritte, list):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise OSError("KI: Tagestipp nicht lesbar")
    nach_name, aus = {k.lower(): k for k in d["variabel"]}, []
    for s in schritte:
        if not isinstance(s, dict) or len(aus) == 4:
            continue
        kategorie, anteil = nach_name.get(str(s.get("kategorie") or "").strip().lower()), s.get("anteil")
        if not kategorie or any(x["kategorie"] == kategorie for x in aus) or isinstance(anteil, bool) \
                or not isinstance(anteil, (int, float)) or not 1 <= anteil <= TIPP_MAX_ANTEIL:
            continue
        heute = round(d["variabel"][kategorie] / d["tage"])
        betrag = round(heute * anteil / 100)
        if betrag >= 1:
            aus.append({"kategorie": kategorie, "anteil": round(anteil), "heute": heute, "betrag": betrag,
                        "was": _ohne_betraege(s.get("was"), 300)})
    text = " ".join(re.split(r"(?<=[.!?])\s+", _ohne_betraege(text, 900))[:4])
    if not text or len(aus) < 2:
        raise OSError("KI: Tagestipp ohne brauchbare Schritte")
    if max(s["anteil"] for s in aus) > 3 * min(s["anteil"] for s in aus):
        raise OSError("KI: Tagestipp nicht gleichmäßig verteilt")
    return {"text": text, "schritte": aus, "summe": sum(s["betrag"] for s in aus)}


def tipp_erstellen():
    """False, wenn es für einen Tipp zu wenige Daten gibt."""
    d = tipp_daten()
    if not d:
        return False
    plan = _plan("tipp")
    system, daten = TIPP_ANWEISUNG + "\n\n" + TIPP_FORMAT, tipp_eingabe(d, plan.frei)
    neu = _tipp_lesen(frage(system, daten, max_tokens=_platz(system, daten, hoechstens=4000), denken=True, timeout=6 * 3600, plan=plan), d)
    jahr, woche, _ = date.today().isocalendar()
    json_speichern(TIPP, {**neu, **({"schreiber": plan.name} if plan.name else {}), "von": d["von"], "bis": d["bis"], "tage": d["tage"], "woche": f"{jahr}-W{woche:02d}",
                          "erstellt": time.strftime("%Y-%m-%d %H:%M")})
    return True


def tipp_faellig(jetzt):
    """Einmal je Kalenderwoche (ab 3 Uhr) und nach jedem Monatsbericht; nach einem Versuch frühestens 6 Stunden später."""
    z = json_laden(ZUSTAND, {})
    if time.time() - z.get("tipp_versuch", 0) <= 6 * 3600:
        return False
    jahr, woche, _ = jetzt.date().isocalendar()
    return bool(z.get("tipp_offen")) or jetzt.hour >= 3 and json_laden(TIPP, {}).get("woche") != f"{jahr}-W{woche:02d}"


def tipp_lauf():
    json_speichern(ZUSTAND, {**json_laden(ZUSTAND, {}), "tipp_versuch": time.time()})
    zustand["bericht"] = "Tagestipp läuft"
    if tipp_erstellen():
        json_speichern(ZUSTAND, {k: v for k, v in json_laden(ZUSTAND, {}).items() if k != "tipp_offen"})
        print("Tagestipp fertig")
    zustand["bericht"] = ""


def tipp_bewerten(erstellt, kategorie, wert):
    """👍/👎 zu einem Schritt des gezeigten Tipps; 0 nimmt sie zurück."""
    with lock:
        t = json_laden(TIPP, {})
        if wert not in (1, -1, 0) or isinstance(wert, bool) or not t or t.get("erstellt") != erstellt \
                or kategorie not in [s["kategorie"] for s in t["schritte"]]:
            raise BuchFehler("Dieser Tipp ist nicht mehr aktuell")
        daten = json_laden(TIPP_RUECKMELDUNG, {})
        je = daten.setdefault(erstellt, {})
        if wert:
            je[kategorie] = wert
        else:
            je.pop(kategorie, None)
        json_speichern(TIPP_RUECKMELDUNG, {k: v for k, v in daten.items() if v})


def tipp_stand():
    """Fürs Panel; ohne KI oder ohne Tipp leer."""
    t = json_laden(TIPP, {}) if (an("tipp") or ki_anbieter.eingestellt()) and ki_anbieter.zeigen("tipp") else {}
    if not t.get("schritte"):
        return {"tipp": None}
    return {"tipp": t, "laeuft": laeuft(), **({} if an("tipp") else {"fest": True}), "bewertungen": json_laden(TIPP_RUECKMELDUNG, {}).get(t["erstellt"], {})}


# Immer nur ein Bericht gleichzeitig (der Server hat wenig RAM): Schleife und Knopf im Reiter Analyse teilen sich das.
_auftrag = threading.Lock()


def laeuft():
    return _auftrag.locked()


def auftrag(ziel):
    """Von Hand: Monatsbericht für ziel (JJJJ-MM) und danach das Gesamtfazit, oder ziel == "gesamt" nur das Gesamtfazit."""
    if ziel not in ("gesamt", "tipp", "depot") and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", str(ziel)):
        raise BuchFehler("Monat (JJJJ-MM) oder gesamt angeben")
    funktion = ziel if ziel in ("gesamt", "tipp", "depot") else "bericht"
    if not an(funktion):
        raise BuchFehler(f"{ki_anbieter.FUNKTIONEN[funktion]}: {ki_anbieter.grund(funktion)}" if ki_anbieter.eingestellt()
                         else "Ohne lokale KI geht das nicht")
    if not buch.vorhanden():
        raise BuchFehler("Noch kein Buch")
    if not _auftrag.acquire(blocking=False):
        raise BuchFehler("Die lokale KI schreibt gerade schon einen Bericht")

    def lauf():
        try:
            if ziel == "tipp":
                tipp_lauf()
                return
            if ziel == "depot":
                zustand["bericht"] = "Depot-Update läuft"
                depot_update_erstellen()
                zustand["bericht"] = ""
                return
            if ziel != "gesamt":
                zustand["bericht"] = f"Monatsbericht {ziel} läuft"
                bericht_erstellen(ziel)
            if ziel == "gesamt" or ki_anbieter.von_selbst("gesamt"):
                zustand["bericht"] = "Gesamtfazit läuft"
                gesamt_erstellen()
            zustand["bericht"] = ""
            print(f"Bericht von Hand fertig ({ziel})")
        except (OSError, BuchFehler) as ex:
            zustand["bericht"] = f"Bericht: {ex}"
            print(f"KI (Bericht): {ex}")
        finally:
            _auftrag.release()
    threading.Thread(target=lauf, daemon=True).start()


def bericht_faellig(jetzt):
    if jetzt.day > 7:
        return None
    monat = _vormonat(jetzt.date())
    if (json_laden(ausgaben.BERICHTE, {}).get(monat) or {}).get("lokal"):
        return None
    versuch = json_laden(ZUSTAND, {}).get("bericht_versuch", {})
    if versuch.get("monat") == monat and time.time() - versuch.get("zeit", 0) < 6 * 3600:
        return None
    # Nachts (ab 1 Uhr), damit Bankumsätze vom Monatsende noch drin sind; ab dem 2. auch tagsüber.
    if jetzt.day == 1 and jetzt.hour < 1:
        return None
    return monat


def gesamt_faellig(jetzt):
    """Nur wenn die App den Monatsbericht nicht selbst schreibt: das Gesamtfazit einmal im Monat (bis zum 7.)."""
    if ki_anbieter.von_selbst("bericht") or not ki_anbieter.von_selbst("gesamt") or jetzt.day > 7:
        return False
    if json_laden(GESAMT, {}).get("erstellt", "")[:7] == jetzt.strftime("%Y-%m"):
        return False
    return time.time() - json_laden(ZUSTAND, {}).get("gesamt_versuch", 0) > 6 * 3600


def monatliches():
    if ki_anbieter.von_selbst("verbessern") and any(not v.get("eingearbeitet") for v in reaktionen().values()):
        zustand["bericht"] = "Lokale KI verbessert ihre Anweisung"
        anweisung_verbessern()
        zustand["bericht"] = ""
    monat = bericht_faellig(datetime.now()) if ki_anbieter.von_selbst("bericht") else None
    if monat and buch.vorhanden():
        json_speichern(ZUSTAND, {**json_laden(ZUSTAND, {}), "bericht_versuch": {"monat": monat, "zeit": time.time()}})
        zustand["bericht"] = f"Monatsbericht {monat} läuft"
        bericht_erstellen(monat)
        print(f"Lokaler Monatsbericht {monat} fertig")
        if ki_anbieter.von_selbst("gesamt"):
            zustand["bericht"] = "Gesamtfazit läuft"
            gesamt_erstellen()
            print("Gesamtfazit fertig")
        zustand["bericht"] = ""
        json_speichern(ZUSTAND, {**json_laden(ZUSTAND, {}), "tipp_offen": True})
    elif gesamt_faellig(datetime.now()) and buch.vorhanden():
        json_speichern(ZUSTAND, {**json_laden(ZUSTAND, {}), "gesamt_versuch": time.time()})
        zustand["bericht"] = "Gesamtfazit läuft"
        gesamt_erstellen()
        zustand["bericht"] = ""
    if ki_anbieter.von_selbst("depot") and depot_update_faellig(datetime.now()) and buch.vorhanden():
        json_speichern(ZUSTAND, {**json_laden(ZUSTAND, {}), "depot_versuch": time.time()})
        zustand["bericht"] = "Depot-Update läuft"
        if depot_update_erstellen():
            print("Depot-Update fertig")
        zustand["bericht"] = ""
    if ki_anbieter.von_selbst("tipp") and tipp_faellig(datetime.now()) and buch.vorhanden():
        tipp_lauf()


def schleife():
    while True:
        try:
            if an():
                bank_anstossen()
            if an() and _auftrag.acquire(blocking=False):
                try:
                    monatliches()
                finally:
                    _auftrag.release()
        except buch.Gesperrt:
            pass  # Desktop-Programm gesperrt: nichts lesen, nichts senden
        except (OSError, BuchFehler) as ex:
            zustand["bericht"] = f"Monatsbericht: {ex}"
            print(f"KI (Bericht): {ex}")
        time.sleep(1800)


# ---------- Reaktionen auf Berichte: die lokale KI verbessert damit ihre eigene Anweisung ----------

REAKTIONEN = DATA / "reaktionen.json"  # {kennung: {wert, text, zeit, eingearbeitet, aenderung}}
VERBESSERN = ("Du verbesserst die Anweisung, nach der eine lokale KI den Text „{titel}“ schreibt. Der Nutzer hat auf Berichte "
              "reagiert. Bau seine Rückmeldungen so in die Anweisung ein, dass künftige Berichte besser passen: "
              "was gefiel, bleibt oder wird gestärkt, was störte, wird geändert. Behalte alle bestehenden Regeln "
              "(z. B. was kein Sparpotenzial ist), außer der Nutzer widerspricht einer ausdrücklich. Schreib die ganze Anweisung "
              "als zusammenhängenden Text, nicht länger als nötig, höchstens 6000 Zeichen, ohne Antwortformat (das hängt "
              'die App selbst an). Antworte nur mit JSON: {{"anweisung": "...", "aenderung": "ein Satz, was du geändert hast"}}')


def reaktionen():
    return json_laden(REAKTIONEN, {})


def reagieren(kennung, wert, text):
    """👍/👎 und ein kurzer Text zu einem Bericht der lokalen KI; wert 0 ohne Text nimmt die Reaktion zurück."""
    kennung, text = str(kennung), str(text or "").strip()
    if kennung != "gesamt" and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", kennung):
        raise BuchFehler("Bericht (JJJJ-MM oder gesamt) angeben")
    if wert not in (1, -1, 0) or len(text) > 500:
        raise BuchFehler("Reaktion 1, -1 oder 0 und höchstens 500 Zeichen")
    with lock:
        alle = json_laden(REAKTIONEN, {})
        if wert or text:
            alle[kennung] = {"wert": wert, "text": text, "zeit": time.strftime("%Y-%m-%d %H:%M:%S"), "eingearbeitet": ""}
        else:
            alle.pop(kennung, None)
        json_speichern(REAKTIONEN, alle)
    if wert or text:
        verbessern_anstossen()


def anweisung_verbessern():
    """Arbeitet offene Reaktionen in die Anweisungen ein (je eine Anfrage für Monatsbericht und Gesamtfazit)."""
    plan = _plan("verbessern")
    offen = {k: v for k, v in reaktionen().items() if not v.get("eingearbeitet")}
    for name in ("bericht", "gesamt"):
        teil = {k: v for k, v in offen.items() if (k == "gesamt") == (name == "gesamt")}
        if not teil:
            continue
        rueck = "\n".join(f"- {'👍' if v['wert'] > 0 else '👎' if v['wert'] < 0 else '•'} zum Bericht {k}: {v.get('text') or 'ohne Text'}"
                          for k, v in sorted(teil.items()))
        system = VERBESSERN.format(titel=ANWEISUNGEN[name][0])
        nutzer = f"Bisherige Anweisung:\n{anweisung(name)}\n\nRückmeldungen des Nutzers:\n{rueck}"
        try:
            roh = _json(frage(system, nutzer, max_tokens=_platz(system, nutzer, hoechstens=6000), denken=True, timeout=4 * 3600, plan=plan))
            neu, aenderung = str(roh.get("anweisung") or "").strip(), str(roh.get("aenderung") or "").strip()[:400]
        except (ValueError, AttributeError):
            raise OSError("KI: verbesserte Anweisung nicht lesbar")
        if len(neu) < 200 or len(neu) > MAX_ANWEISUNG:
            raise OSError("KI: verbesserte Anweisung unbrauchbar")
        anweisung_speichern(name, neu)
        with lock:
            alle = json_laden(REAKTIONEN, {})
            for k, v in teil.items():
                if k in alle and alle[k].get("zeit") == v.get("zeit"):  # inzwischen geänderte kommen beim nächsten Mal
                    alle[k].update(eingearbeitet=time.strftime("%Y-%m-%d %H:%M"), aenderung=aenderung)
            json_speichern(REAKTIONEN, alle)
        print(f"Anweisung {name} nach Rückmeldung verbessert")


def verbessern_anstossen(von_hand=False):
    if not an("verbessern") or not (von_hand or ki_anbieter.von_selbst("verbessern")):
        return

    def lauf():
        if not _auftrag.acquire(blocking=False):
            return  # läuft schon etwas: dann übernimmt es die Schleife später
        try:
            zustand["bericht"] = "Lokale KI verbessert ihre Anweisung"
            anweisung_verbessern()
            zustand["bericht"] = ""
        except (OSError, BuchFehler) as ex:
            zustand["bericht"] = f"Anweisung verbessern: {ex}"
            print(f"KI (Anweisung): {ex}")
        finally:
            _auftrag.release()
    threading.Thread(target=lauf, daemon=True).start()


def starten(funktion):
    """Knopf in Einstellungen → KI: eine Aufgabe jetzt machen."""
    if funktion not in ki_anbieter.FUNKTIONEN:
        raise BuchFehler("Unbekannte Aufgabe")
    if not an(funktion):
        raise BuchFehler(f"{ki_anbieter.FUNKTIONEN[funktion]}: {ki_anbieter.grund(funktion) or 'keine KI vorhanden'}")
    if funktion == "bank":
        bank_anstossen(von_hand=True)
    elif funktion == "verbessern":
        if laeuft():
            raise BuchFehler("Die KI ist gerade beschäftigt")
        verbessern_anstossen(von_hand=True)
    else:
        auftrag(_vormonat(date.today()) if funktion == "bericht" else funktion)


def status():
    if ki_anbieter.einstellungen()["ausgeblendet"]:
        return ""
    return " · ".join(t for t in (zustand["bank"], zustand["bericht"]) if t)
