"""Prüft Buchhaltung, Dauerbuchungen und dass die Schnittstelle für Claude nur Ausgaben herausgibt.

Aufruf: python3 test_budget.py
"""
import gzip
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["BUDGET_DATA"] = str(TMP)

sys.path.insert(0, str(Path(__file__).with_name("desktop")))

import buch  # noqa: E402
import budget  # noqa: E402
import depot  # noqa: E402
import ausgaben  # noqa: E402
import bank  # noqa: E402
import tresor  # noqa: E402

NS = ('xmlns:gnc="http://www.gnucash.org/XML/gnc" xmlns:act="http://www.gnucash.org/XML/act" '
      'xmlns:book="http://www.gnucash.org/XML/book" xmlns:cd="http://www.gnucash.org/XML/cd" '
      'xmlns:cmdty="http://www.gnucash.org/XML/cmdty" xmlns:slot="http://www.gnucash.org/XML/slot" '
      'xmlns:split="http://www.gnucash.org/XML/split" xmlns:trn="http://www.gnucash.org/XML/trn" '
      'xmlns:ts="http://www.gnucash.org/XML/ts"')
ROOT, AKTIVA, GIRO, DEPOT, AUSG, LEB, EIN, EINK, EK, DEPOTORDNER, VERR = [f"{i:032x}" for i in range(1, 12)]


def konto(kid, name, typ, eltern=None, platzhalter=False):
    slots = ("<act:slots><slot><slot:key>placeholder</slot:key><slot:value type=\"string\">true</slot:value></slot></act:slots>"
             if platzhalter else "")
    obj = f'<act:parent type="guid">{eltern}</act:parent>' if eltern else ""
    wa = "<act:commodity><cmdty:space>CURRENCY</cmdty:space><cmdty:id>EUR</cmdty:id></act:commodity>" if typ != "ROOT" else ""
    return (f'<gnc:account version="2.0.0"><act:name>{name}</act:name><act:id type="guid">{kid}</act:id>'
            f"<act:type>{typ}</act:type>{wa}{slots}{obj}</gnc:account>\n")


def testbuch():
    konten = (konto(ROOT, "Root Account", "ROOT") + konto(AKTIVA, "Aktiva", "ASSET", ROOT, True)
              + konto(GIRO, "Girokonto", "BANK", AKTIVA) + konto(VERR, "Verrechnungskonto", "BANK", AKTIVA) + konto(DEPOTORDNER, "Depot", "ASSET", AKTIVA, True) + konto(DEPOT, "GEHEIMDEPOT", "ASSET", DEPOTORDNER)
              + konto(AUSG, "Ausgaben", "EXPENSE", ROOT, True) + konto(LEB, "Lebensmittel", "EXPENSE", AUSG)
              + konto(EIN, "Einnahmen", "INCOME", ROOT, True) + konto(EINK, "GEHEIMEINKOMMEN", "INCOME", EIN)
              + konto(EK, "Eroeffnung", "EQUITY", ROOT))
    start = buch.buchung_xml("a" * 32, date(2026, 10, 1), "GEHEIMSTART",
                             [(GIRO, 987654, ""), (DEPOT, 123456, ""), (EK, -1111110, "")])
    return (f'<?xml version="1.0" encoding="utf-8" ?>\n<gnc-v2 {NS}>\n<gnc:count-data cd:type="book">1</gnc:count-data>\n'
            f'<gnc:book version="2.0.0">\n<book:id type="guid">{"b" * 32}</book:id>\n'
            f'<gnc:count-data cd:type="account">10</gnc:count-data>\n<gnc:count-data cd:type="transaction">1</gnc:count-data>\n'
            f"{konten}{start}</gnc:book></gnc-v2>\n")


def starten(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def anfrage(url, daten=None, methode=None):
    roh = None if daten is None else json.dumps(daten).encode()
    req = urllib.request.Request(url, data=roh, method=methode)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as ex:
        with ex:
            return ex.code, ex.read().decode()


def modus(desktop):
    """Add-on (aus) oder Desktop-Programm (an): nur dort läuft der Dateizugriff über den Tresor."""
    depot.FLACHES_DEPOT = desktop
    if desktop:
        tresor.einhaengen()
    else:
        buch.datei_lesen, buch.datei_schreiben = DATEI_LESEN, DATEI_SCHREIBEN


try:
    import cryptography  # noqa: F401
    MIT_KRYPTO = True
except ImportError:
    MIT_KRYPTO = False

DATEI_LESEN, DATEI_SCHREIBEN = buch.datei_lesen, buch.datei_schreiben


class Basis(unittest.TestCase):
    desktop = False

    def setUp(self):
        modus(self.desktop)
        for f in TMP.iterdir():
            shutil.rmtree(f) if f.is_dir() else f.unlink()
        buch.importieren(testbuch().encode())


class Buchhaltung(Basis):
    def test_ausgabe_mit_splits_geht_auf_und_zaehlt(self):
        buch.buchen("ausgabe", "2026-11-03", "Laden & Co", GIRO, [{"konto": LEB, "betrag": 1050, "memo": "A<B"}])
        konten, buchungen = buch.lesen()
        self.assertEqual(len(buchungen), 2)
        text = buch.BUCH.read_text()
        ET.fromstring(text)
        self.assertIn('cd:type="transaction">2<', text)
        self.assertEqual(budget.stand()["vermoegen"], 1111110 - 1050)

    def test_einnahme_und_umbuchung_vorzeichen(self):
        buch.buchen("einnahme", "2026-10-30", "Unterstützung", GIRO, [{"konto": EINK, "betrag": 80000}])
        buch.buchen("umbuchung", "2026-10-31", "Sparen", GIRO, [{"konto": DEPOT, "betrag": 5000}])
        m = budget.monat("2026-10")
        self.assertEqual(m["einnahmen"], 80000)
        self.assertEqual(m["ausgaben"], 0)
        salden = {k["pfad"]: k["saldo"] for k in budget.stand()["konten"]}
        self.assertEqual(salden["Aktiva:Girokonto"], 987654 + 80000 - 5000)
        self.assertEqual(salden["Aktiva:Depot:GEHEIMDEPOT"], 123456 + 5000)

    def test_falsche_konten_abgelehnt(self):
        for art, k, p in (("ausgabe", GIRO, EINK), ("einnahme", GIRO, LEB), ("ausgabe", GIRO, AUSG), ("umbuchung", GIRO, GIRO)):
            with self.assertRaises(buch.BuchFehler):
                buch.buchen(art, "2026-11-01", "x", k, [{"konto": p, "betrag": 100}])

    def test_aendern_und_loeschen(self):
        kid = buch.buchen("ausgabe", "2026-11-03", "alt", GIRO, [{"konto": LEB, "betrag": 100}])
        neu = buch.buchen("ausgabe", "2026-11-03", "neu", GIRO, [{"konto": LEB, "betrag": 200}], ersetzt=kid)
        _, b = buch.lesen()
        self.assertEqual([x["beschreibung"] for x in b if x["id"] != "a" * 32], ["neu"])
        buch.loeschen(neu)
        self.assertIn('cd:type="transaction">1<', buch.BUCH.read_text())
        self.assertTrue(list(buch.VERSIONEN.iterdir()))

    def test_import_gepackt_und_kaputt(self):
        self.assertEqual(buch.importieren(gzip.compress(testbuch().encode()))[1], 1)
        with self.assertRaises(buch.BuchFehler):
            buch.importieren(testbuch().replace("-1111110/100", "-1/100").encode())

    def test_betraege(self):
        self.assertEqual(buch.cent("12,50"), 1250)
        self.assertEqual(buch.cent("1.234,50"), 123450)
        self.assertEqual(buch.cent(12.5), 1250)
        for falsch in ("1,234", "abc", "NaN"):
            with self.assertRaises(buch.BuchFehler):
                buch.cent(falsch)

    def test_zeitumstellung(self):
        self.assertTrue(buch.zeitstempel(date(2026, 10, 24)).endswith("+0200"))
        self.assertTrue(buch.zeitstempel(date(2026, 10, 25)).endswith("+0100"))
        self.assertEqual(buch.lokales_datum("2026-10-06 22:30:00 +0000"), date(2026, 10, 7))


class Auswertung(Basis):
    """Tage, Jahr, Budgets und Darstellung: überall."""

    def test_jahresuebersicht_je_monat(self):
        buch.buchen("einnahme", "2026-10-30", "Unterstützung", GIRO, [{"konto": EINK, "betrag": 80000}])
        buch.buchen("umbuchung", "2026-10-31", "Sparen", GIRO, [{"konto": DEPOT, "betrag": 5000}])
        buch.buchen("ausgabe", "2026-11-03", "LADEN", GIRO, [{"konto": LEB, "betrag": 1050}])
        j = budget.jahr("2026")
        okt, nov = j["monate"][9], j["monate"][10]
        self.assertEqual((okt["einnahmen"], okt["ins_depot"], okt["uebrig"]), (80000, 5000, 80000))
        self.assertEqual((nov["ausgaben"], nov["kategorien"]), (1050, {"Ausgaben:Lebensmittel": 1050}))
        self.assertEqual((j["einnahmen"], j["ausgaben"], j["ins_depot"]), (80000, 1050, 5000))
        self.assertEqual(len(j["monate"]), 12)
        with self.assertRaises(buch.BuchFehler):
            budget.jahr("26")
        # Vermögen je Monatsende: Oktober enthält Unterstützung, November zusätzlich den Einkauf.
        v = {x["monat"]: x["gesamt"] for x in j["vermoegen"]["monate"]}
        self.assertEqual(v["2026-11"] - v["2026-10"], -1050)
        self.assertEqual(nov["fest"] + nov["alltag"] + nov["gross"], 1050)

    def test_tage_fix_verteilt(self):
        budget.json_speichern(budget.EINSTELLUNGEN, {"fix_kategorien": ["Ausgaben:Lebensmittel"]})
        buch.buchen("ausgabe", "2026-11-01", "Miete-Ersatz", GIRO, [{"konto": LEB, "betrag": 30000}])
        budget.json_speichern(budget.EINSTELLUNGEN, {"fix_kategorien": []})
        buch.buchen("ausgabe", "2026-11-05", "LADEN", GIRO, [{"konto": LEB, "betrag": 1050}])
        t = {x["datum"]: x for x in budget.tage("2026-11", 1)["tage"]}
        # Ohne Fix-Kategorie zählt alles am Buchungstag: 300 € am 1., 10,50 € am 5.
        self.assertEqual((t["2026-11-01"]["gross"], t["2026-11-05"]["alltag"], t["2026-11-03"]["fix"]), (30000, 1050, 0))
        # Als Fixkosten markiert: 300 € / 30 Tage = 10 € an jedem Tag im November.
        budget.json_speichern(budget.EINSTELLUNGEN, {"fix_kategorien": ["Ausgaben:Lebensmittel"]})
        t = {x["datum"]: x for x in budget.tage("2026-11", 1)["tage"]}
        self.assertEqual((t["2026-11-01"]["fix"], t["2026-11-03"]["fix"], t["2026-11-01"]["gross"]), (1035, 1035, 0))
        # Daten reichen nur bis zur letzten Buchung (5.11.): Tage danach zählen nicht als 0 €,
        # die Liste endet dort und Fixkosten zählen je Kategorie zu 5/30.
        d = budget.tage("2026-11", 1)
        self.assertEqual(d["tage"][-1]["datum"], "2026-11-05")
        # „bis“ nach dem Datenstand rückt auf dessen Monat; vor der ersten Buchung beginnt nichts.
        d3 = budget.tage("2027-02", 3)
        self.assertEqual((d3["bis"], d3["von"], d3["tage"][-1]["datum"]), ("2026-11", "2026-11-01", "2026-11-05"))
        self.assertEqual(d3["rand"], {"vor": []})  # vor dem 1.11. gibt es keine Daten
        # Ansicht ab 1.12.: die 6 importierten Tage davor liefert „rand“ für den Ø der letzten 7 Tage.
        buch.buchen("ausgabe", "2026-12-02", "Später", GIRO, [{"konto": LEB, "betrag": 100}])
        self.assertEqual(len(budget.tage("2026-12", 1)["rand"]["vor"]), 6)
        self.assertEqual([(x["pfad"], x["summe"]) for x in d["kategorien"]], [("Ausgaben:Lebensmittel", round(31050 * 5 / 30))])
        # Monat und Jahr nennen die Fix-Kategorien für „Was dich ein Tag kostet“.
        self.assertEqual(budget.monat("2026-11")["fix_kategorien"], ["Ausgaben:Lebensmittel"])
        self.assertEqual(budget.jahr("2026")["fix_kategorien"], ["Ausgaben:Lebensmittel"])
        self.assertEqual(budget.monat("gesamt")["fix_kategorien"], ["Ausgaben:Lebensmittel"])
        with self.assertRaises(buch.BuchFehler):
            budget.tage("2026-13", 1)

    def test_budget_je_kategorie(self):
        budget.json_speichern(budget.EINSTELLUNGEN, {"budgets": {"Ausgaben:Lebensmittel": 30000}})
        buch.buchen("ausgabe", "2026-11-03", "LADEN", GIRO, [{"konto": LEB, "betrag": 1050}])
        k = {x["pfad"]: x for x in budget.monat("2026-11")["kategorien"]}
        self.assertEqual(k["Ausgaben:Lebensmittel"]["budget"], 30000)

    def test_analyse_und_ki_rechnen_bis_heute(self):
        import lokal_ki
        # Letzte Buchung im Oktober: das Panel rechnet bis dahin, Analyse und Berichte wie bisher bis heute.
        for d in ("2026-08-05", "2026-09-05", "2026-10-05"):
            buch.buchen("ausgabe", d, "Laden", GIRO, [{"konto": LEB, "betrag": 3000}])
        jetzt = date.today().strftime("%Y-%m")
        self.assertEqual(budget.analyse("gesamt")["monate"][0], jetzt)
        self.assertNotIn("2026-10", budget.monat("gesamt")["schnitt_monate"])
        if jetzt > "2026-10":
            self.assertIn("2026-10", budget.gesamtmonat()["schnitt_monate"])
            self.assertIn(f"bis {jetzt}", lokal_ki.gesamt_eingabe())

    def test_reiter_und_modus(self):
        url = starten(budget.Handler)
        e = f"{url}/api/einstellungen"
        self.assertEqual(anfrage(e, {"reiter_aus": ["depot", "analyse"]}, "PUT")[0], 200)
        self.assertEqual(anfrage(e, {"reiter_aus": ["konten"]}, "PUT")[0], 400)
        self.assertEqual(anfrage(e, {"modus": "grau"}, "PUT")[0], 400)
        self.assertIn('data-modus="dunkel"', budget.mit_design('<html lang="de">'))
        self.assertEqual(anfrage(e, {"modus": "hell"}, "PUT")[0], 200)
        self.assertIn('data-modus="hell"', budget.mit_design('<html lang="de">'))
        self.assertEqual(json.loads(anfrage(e)[1])["reiter_aus"], ["analyse", "depot"])


class Oberflaeche(Basis):
    """Eigene Anordnung von Reitern und Karten: speichern, laden, kaputte Anordnung."""

    def setUp(self):
        super().setUp()
        self.url = f"{starten(budget.Handler)}/api/einstellungen"
        self.wert = {"reiter": ["jahr", "uebersicht", "einstellungen"], "reiter_weg": ["depot"], "start": "jahr",
                     "karten": [{"id": "kat", "b": 6, "h": 8}, {"id": "zeit", "b": 12, "h": 4}], "karten_weg": ["trend"]}

    def setzen(self, geraet, wert):
        return anfrage(self.url, {"oberflaeche": {"geraet": geraet, "wert": wert}}, "PUT")[0]

    def holen(self):
        return json.loads(anfrage(self.url)[1])["oberflaeche"]

    def test_speichern_laden_je_geraet_und_zuruecksetzen(self):
        self.assertEqual(self.holen(), {"laptop": None, "handy": None})
        anfrage(self.url, {"sparziel": "10", "sparziel_datum": "2027-01-01"}, "PUT")
        buch_vorher = buch.BUCH.read_bytes()
        self.assertEqual(self.setzen("laptop", self.wert), 200)
        self.assertEqual(self.holen(), {"laptop": self.wert, "handy": None})
        handy = {**self.wert, "start": ""}
        self.assertEqual(self.setzen("handy", handy), 200)
        self.assertEqual(self.holen(), {"laptop": self.wert, "handy": handy})
        self.assertEqual(self.setzen("laptop", None), 200)
        self.assertEqual(self.holen(), {"laptop": None, "handy": handy})
        # Andere Einstellungen und das Buch bleiben, Design und Farben laufen weiter getrennt.
        self.assertEqual(json.loads(anfrage(self.url)[1])["sparziel"], 1000)
        anfrage(self.url, {"design": "standard"}, "PUT")
        self.assertEqual(self.holen()["handy"], handy)
        self.assertEqual(buch.BUCH.read_bytes(), buch_vorher)

    def test_einstellungen_nie_ausblendbar(self):
        self.assertEqual(self.setzen("laptop", {**self.wert, "reiter_weg": ["einstellungen", "bank"]}), 200)
        self.assertEqual(self.holen()["laptop"]["reiter_weg"], ["bank"])

    def test_ungueltiges_wird_abgelehnt(self):
        self.assertEqual(self.setzen("laptop", self.wert), 200)
        k = self.wert["karten"]
        for kaputt in ("x", [1], {"reiter": []}, {**self.wert, "karten": "x"}, {**self.wert, "karten": [{"id": "kat"}]},
                       {**self.wert, "karten": [{"id": "kat", "b": 99, "h": 2}]}, {**self.wert, "karten": [{"id": "kat", "b": True, "h": 2}]},
                       {**self.wert, "karten": [{"id": "<b>", "b": 1, "h": 2}]}, {**self.wert, "karten": k + k[:1]},
                       {**self.wert, "reiter": [1]}, {**self.wert, "reiter": ["a"] * 101}, {**self.wert, "start": "<x>"}):
            self.assertEqual(self.setzen("laptop", kaputt), 400, kaputt)
        self.assertEqual(self.setzen("fernseher", self.wert), 400)
        self.assertEqual(self.holen()["laptop"], self.wert)

    def test_kaputte_datei_fuehrt_zur_vorgabe(self):
        for kaputt in ("x", 5, [], {"laptop": "x"}, {"laptop": {"reiter": None}}, {"laptop": {**self.wert, "karten": [None]}}):
            buch.json_speichern(budget.EINSTELLUNGEN, {"oberflaeche": kaputt, "sparziel": 5})
            self.assertEqual(self.holen(), {"laptop": None, "handy": None}, kaputt)
        # Unbekannte Reiter und Karten (neuere oder ältere Fassung) sind erlaubt; das Panel übergeht sie.
        fremd = {**self.wert, "reiter": ["gibtsnicht"], "karten": [{"id": "neu", "b": 2, "h": 2}]}
        buch.json_speichern(budget.EINSTELLUNGEN, {"oberflaeche": {"laptop": fremd, "handy": "kaputt"}})
        self.assertEqual(self.holen(), {"laptop": fremd, "handy": None})
        self.assertEqual(self.setzen("handy", self.wert), 200)
        self.assertEqual(self.holen(), {"laptop": fremd, "handy": self.wert})

    def test_altes_ausblenden_bleibt_lesbar(self):
        self.assertEqual(anfrage(self.url, {"reiter_aus": ["depot"]}, "PUT")[0], 200)
        e = json.loads(anfrage(self.url)[1])
        self.assertEqual((e["reiter_aus"], e["oberflaeche"]), (["depot"], {"laptop": None, "handy": None}))

    def test_nichts_davon_fuer_claude(self):
        self.setzen("laptop", self.wert)
        c = starten(ausgaben.Handler)
        self.assertEqual(anfrage(f"{c}/api/einstellungen", {"oberflaeche": {}}, "PUT")[0], 501)
        self.assertNotIn("karten_weg", anfrage(f"{c}/werkzeug/kategorien_und_zahlkonten", {})[1])


class Dienst:
    """Nachgestellter KI-Dienst: Claude-API und OpenAI-kompatibel; hält jede Anfrage fest."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler
        self.anfragen, self.status, self.antwort, self.kopf, self.warten = [], 200, None, {}, 0
        dienst = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                k = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                dienst.anfragen.append({"pfad": self.path, "kopf": dict(self.headers), "koerper": k})
                time.sleep(dienst.warten)
                if dienst.antwort is not None:
                    roh = dienst.antwort if isinstance(dienst.antwort, bytes) else json.dumps(dienst.antwort).encode()
                else:
                    text = dienst.text(k)
                    roh = json.dumps({"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]}
                                     if self.path == "/v1/messages" else
                                     {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}).encode()
                self.send_response(dienst.status)
                for n, w in dienst.kopf.items():
                    self.send_header(n, w)
                self.send_header("Content-Length", str(len(roh)))
                self.end_headers()
                try:
                    self.wfile.write(roh)
                except OSError:
                    pass
        self.url = starten(H)

    @staticmethod
    def system(k):
        return k.get("system") or "".join(n["content"] for n in k["messages"] if n["role"] == "system")

    def text(self, k):
        s = self.system(k)
        if s.startswith("Du gibst einen kurzen Spartipp"):
            return json.dumps(Tagestipp.GUT)
        if "Kategorie" in s and "Frühere" in s:
            return "1: Ausgaben:Lebensmittel"
        if "Depot-Update" in s:
            return "Ruhige Woche."
        return '{"fazit": "FREMDFAZIT", "punkte": [], "vorschlaege": [], "depot": "erfunden", "achten": []}'

    def gesendet(self):
        """Alles, was inhaltlich hinausging."""
        return "\n".join(self.system(a["koerper"]) + "\n" + a["koerper"]["messages"][-1]["content"] for a in self.anfragen)


class KIEinstellen(Basis):
    """Einstellungen → KI: wer was macht, was hinausgeht, Schlüssel, Fehler."""

    KEY = "sk-GEHEIMSCHLUESSEL-123456"

    def setUp(self):
        super().setUp()
        import ki_anbieter
        import lokal_ki
        self.a, self.ki = ki_anbieter, lokal_ki
        self.lokal, self.dienst = FalscheKI, Dienst()
        FalscheKI.anfragen.clear()
        FalscheKI.tipp = json.dumps(Tagestipp.GUT)
        alt = lokal_ki.URL, ki_anbieter.CLAUDE_URL, ki_anbieter.EIGENE_NETZE, socket.getaddrinfo
        self.addCleanup(lambda: (setattr(lokal_ki, "URL", alt[0]), setattr(ki_anbieter, "CLAUDE_URL", alt[1]),
                                 setattr(ki_anbieter, "EIGENE_NETZE", alt[2]), setattr(socket, "getaddrinfo", alt[3])))
        lokal_ki.URL = starten(FalscheKI.handler())
        ki_anbieter.CLAUDE_URL = self.dienst.url
        self.frei_konto = buch.konto_anlegen("Freizeit", AUSG)
        for m in ("09", "10", "11"):
            buch.buchen("einnahme", f"2026-{m}-01", "GEHEIMLOHN", GIRO, [{"konto": EINK, "betrag": 345678}])
            buch.buchen("umbuchung", f"2026-{m}-02", "GEHEIMSPAREN", GIRO, [{"konto": DEPOT, "betrag": 5713}])
            buch.buchen("ausgabe", f"2026-{m}-05", "Laden", GIRO, [{"konto": LEB, "betrag": 9100}])
            buch.buchen("ausgabe", f"2026-{m}-28", "Kino", GIRO, [{"konto": self.frei_konto, "betrag": 1820}])
        buch.json_speichern(budget.EINSTELLUNGEN, {
            "sparziel": 7654321, "sparziel_datum": "2030-01-01", "ki_profil": "GEHEIMPERSON", "ki_hinweise": "GEHEIMHINWEIS",
            "ki_anweisungen": {"bericht": "GEHEIMANWEISUNG", "gesamt": "GEHEIMANWEISUNG", "depot": "GEHEIMANWEISUNG", "pruefung": "GEHEIMANWEISUNG"}})
        buch.json_speichern(ausgaben.BERICHTE, {"2026-09": {"lokal": {"text": "GEHEIMBERICHT", "vorschlaege": [{"titel": "GEHEIMVORSCHLAG", "betrag": 100}]}},
                                                "2026-10": {"lokal": {"text": "GEHEIMBERICHT", "vorschlaege": [{"titel": "GEHEIMVORSCHLAG", "betrag": 100}]}}})
        self.url = starten(budget.Handler)

    def setzen(self, wert, pfad="api/ki", erwartet=200):
        code, roh = anfrage(f"{self.url}/{pfad}", wert, "PUT")
        self.assertEqual(code, erwartet, roh)
        return json.loads(roh)

    def claude(self, **freigabe):
        self.setzen({"anbieter": "claude", "freigabe": {"claude": freigabe}} if freigabe else {"anbieter": "claude"})
        self.setzen({"dienst": "claude", "schluessel": self.KEY}, "api/ki/schluessel")

    def eigen(self, **k):
        self.setzen({"anbieter": "eigen", "eigen": {"adresse": self.dienst.url, "modell": "test-modell"}})
        self.setzen({"dienst": "eigen", "schluessel": self.KEY}, "api/ki/schluessel")

    def fremd_machen(self):
        """Der nachgestellte Dienst soll als fremd gelten (kein eigenes Netz)."""
        self.a.EIGENE_NETZE = []

    def warten(self):
        for _ in range(300):
            if not self.ki.laeuft():
                return
            time.sleep(0.02)

    def alles_laufen_lassen(self):
        for f in (lambda: self.ki.bericht_erstellen("2026-11"), self.ki.gesamt_erstellen, self.ki.tipp_erstellen):
            f()

    # ---------- Vorgabe ----------

    def test_ohne_einstellung_wie_bisher(self):
        self.assertFalse(self.a.eingestellt())
        s = json.loads(anfrage(f"{self.url}/api/ki")[1])
        self.assertEqual((s["anbieter"], s["ausgeblendet"], set(s["gruende"].values())), ("lokal", False, {""}))
        self.assertEqual({tuple(x.values()) for x in s["funktionen"].values()}, {("standard", "auto", True)})
        self.assertFalse(any(v for d in s["freigabe"].values() for v in d.values()))
        a = json.loads(anfrage(f"{self.url}/api/analyse")[1])
        self.assertNotIn("ki_an", a)
        self.alles_laufen_lassen()
        self.assertEqual(self.dienst.anfragen, [])
        self.assertIn("GEHEIMDEPOT", FalscheKI.anfragen[0][1])  # die lokale KI bekommt wie bisher alles
        self.assertNotIn("von", buch.json_laden(ausgaben.BERICHTE, {})["2026-11"]["lokal"])
        self.assertFalse(self.a.GESENDET.exists() or self.a.SCHLUESSEL.exists())
        # Desktop ohne lokale KI: aus, wie bisher.
        self.ki.URL = ""
        self.assertFalse(self.ki.an())
        self.assertEqual(self.a.grund("bericht"), "keine lokale KI vorhanden")

    def test_mit_vorgabe_gespeichert_gleiche_anfragen(self):
        self.alles_laufen_lassen()
        ohne = list(FalscheKI.anfragen)
        FalscheKI.anfragen.clear()
        b = buch.json_laden(ausgaben.BERICHTE, {})
        b.pop("2026-11")
        buch.json_speichern(ausgaben.BERICHTE, b)
        self.ki.TIPP.unlink()
        self.setzen({"anbieter": "lokal"})
        self.alles_laufen_lassen()
        self.assertEqual(FalscheKI.anfragen, ohne)

    # ---------- Aus und Ausblenden ----------

    def test_aus_und_ausgeblendet_machen_keine_anfrage(self):
        self.alles_laufen_lassen()
        berichte = buch.json_laden(ausgaben.BERICHTE, {})
        self.claude()
        FalscheKI.anfragen.clear()
        for wert in ({"anbieter": "aus"}, {"anbieter": "claude", "ausgeblendet": True}):
            self.setzen(wert)
            self.ki.monatliches()
            self.ki.bank_anstossen(von_hand=True)
            self.ki.reagieren("2026-11", 1, "Gut")
            for f in self.a.FUNKTIONEN:
                self.assertEqual(anfrage(f"{self.url}/api/ki/start", {"funktion": f})[0], 400, f)
            for pfad, d in (("analyse/neu", {"ziel": "2026-11"}), ("analyse/neu", {"ziel": "gesamt"}), ("tagestipp/neu", {})):
                self.assertEqual(anfrage(f"{self.url}/api/{pfad}", d)[0], 400, pfad)
            self.warten()
            self.assertEqual((FalscheKI.anfragen, self.dienst.anfragen), ([], []), wert)
        self.assertEqual(anfrage(f"{self.url}/api/ki/test", {"dienst": "claude"})[0], 400)
        self.assertEqual(self.dienst.anfragen, [])
        # Ausgeblendet: keine KI-Texte, aber alles noch da.
        a = json.loads(anfrage(f"{self.url}/api/analyse?k=2026-11")[1])
        self.assertEqual((a["monat"]["lokal"]["text"], a["monat"]["vorschlaege"], a["ki"]), ("", [], False))
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/analyse")[1])["gesamt"], {})
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/tagestipp")[1]), {"tipp": None})
        self.assertEqual(budget.stand()["vorschlaege"], [])
        self.assertEqual(buch.json_laden(ausgaben.BERICHTE, {}), berichte)
        self.setzen({"ausgeblendet": False, "anbieter": "lokal"})
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/analyse?k=2026-11")[1])["monat"]["lokal"]["text"], "GEHEIMFAZIT lokal")

    def test_einzeln_ausblenden(self):
        self.alles_laufen_lassen()
        self.setzen({"funktionen": {"tipp": {"zeigen": False}, "gesamt": {"zeigen": False}}})
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/tagestipp")[1]), {"tipp": None})
        a = json.loads(anfrage(f"{self.url}/api/analyse")[1])
        self.assertEqual((a["gesamt"], a["ki_zeigen"]["bericht"]), ({}, True))
        self.assertTrue(json.loads(anfrage(f"{self.url}/api/analyse?k=2026-11")[1])["monat"]["lokal"]["text"])
        self.assertTrue(self.ki.TIPP.exists() and self.ki.GESAMT.exists())

    def test_nur_eine_analyse_und_nur_auf_knopfdruck(self):
        alt = self.ki.bericht_faellig, self.ki.depot_update_faellig, self.ki.tipp_faellig, self.ki.gesamt_faellig
        self.addCleanup(lambda: [setattr(self.ki, n, f) for n, f in zip(("bericht_faellig", "depot_update_faellig", "tipp_faellig", "gesamt_faellig"), alt)])
        self.ki.bericht_faellig, self.ki.depot_update_faellig, self.ki.tipp_faellig = lambda j: "2026-11", lambda j: True, lambda j: True
        # Nur das Gesamtfazit, alles andere aus.
        self.setzen({"anbieter": "aus", "funktionen": {"gesamt": {"anbieter": "lokal"}}})
        self.assertTrue(alt[3](datetime(2026, 12, 2)))
        self.assertFalse(alt[3](datetime(2026, 12, 9)))
        self.ki.gesamt_faellig = lambda j: True
        self.ki.monatliches()
        self.assertEqual([("Gesamtfazit" in s or s.startswith("GEHEIMANWEISUNG")) for s, _ in FalscheKI.anfragen], [True])
        FalscheKI.anfragen.clear()
        # Nur auf Knopfdruck: von selbst nichts, mit Knopf schon, und danach kein Gesamtfazit.
        self.setzen({"anbieter": "lokal", "funktionen": {f: {"anbieter": "standard", "start": "knopf"} for f in self.a.FUNKTIONEN}})
        self.ki.gesamt_faellig = alt[3]
        self.ki.monatliches()
        self.ki.bank_anstossen()
        self.ki.reagieren("2026-11", 1, "Gut")
        self.warten()
        self.assertEqual(FalscheKI.anfragen, [])
        self.assertEqual(anfrage(f"{self.url}/api/analyse/neu", {"ziel": "2026-11"})[0], 200)
        self.warten()
        self.assertEqual(len(FalscheKI.anfragen), 2)  # Entwurf und Prüfung

    def test_claude_reicht_selbst_ein(self):
        self.setzen({"funktionen": {"bericht": {"anbieter": "claude_mcp"}}})
        self.assertIn("selbst", self.a.grund("bericht"))
        self.assertEqual(anfrage(f"{self.url}/api/ki/start", {"funktion": "bericht"})[0], 400)
        c = starten(ausgaben.Handler)
        self.assertEqual(anfrage(f"{c}/werkzeug/monatsbericht_speichern", {"monat": "2026-11", "text": "Von Claude", "vorschlaege": []})[0], 200)
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/analyse?k=2026-11")[1])["monat"]["claude"]["text"], "Von Claude")
        self.assertEqual(FalscheKI.anfragen, [])
        self.setzen({"funktionen": {"tipp": {"anbieter": "claude_mcp"}}}, erwartet=400)
        self.setzen({"anbieter": "claude_mcp", "funktionen": {"bericht": {"anbieter": "standard"}}})
        self.assertEqual(self.a.grund("tipp"), "ausgeschaltet")

    # ---------- Was hinausgeht ----------

    GEHEIM = ("GEHEIM", "3456.78", "57.13", "76543.21", "Sparziel:", "Vermögen:", "Kontostände heute", "Einnahmen im Monat", "Sparquote -",
              "9876", "1234.56", "Girokonto", "Verrechnungskonto")

    def test_claude_bekommt_ohne_freigabe_nur_ausgaben(self):
        self.claude()
        self.alles_laufen_lassen()
        self.assertEqual(FalscheKI.anfragen, [])
        self.assertEqual({a["pfad"] for a in self.dienst.anfragen}, {"/v1/messages"})
        k = self.dienst.anfragen[0]
        self.assertEqual((k["kopf"]["x-api-key"], k["kopf"]["anthropic-version"]), (self.KEY, "2023-06-01"))
        self.assertEqual(set(k["koerper"]), {"model", "max_tokens", "messages", "system"})
        self.assertEqual((k["koerper"]["model"], k["koerper"]["max_tokens"]), ("claude-opus-5-5", 16000))
        text = self.dienst.gesendet()
        for geheim in self.GEHEIM:
            self.assertNotIn(geheim, text, geheim)
        for erlaubt in ("Laden", "91.00", "Ausgaben:Lebensmittel"):
            self.assertIn(erlaubt, text)
        # Der Bericht ist als Claudes Werk gekennzeichnet; ein erfundener Depot-Teil fällt weg.
        b = buch.json_laden(ausgaben.BERICHTE, {})["2026-11"]["lokal"]
        self.assertEqual((b["text"], b["von"], "depot" in b), ("FREMDFAZIT", "Claude (API)", False))
        self.assertEqual(buch.json_laden(self.ki.GESAMT, {})["von"], "Claude (API)")
        self.assertEqual(buch.json_laden(self.ki.TIPP, {})["schreiber"], "Claude (API)")

    def test_jede_freigabe_oeffnet_nur_ihre_datenart(self):
        zeichen = {"einnahmen": "3456.78", "salden": "Girokonto", "sparziel": "76543.21", "depot": "57.13", "person": "GEHEIMPERSON",
                   "berichte": "GEHEIMBERICHT"}
        for art, zeigt in zeichen.items():
            frei = frozenset([art])
            text = self.ki.bericht_eingabe("2026-11", frei) + self.ki.gesamt_eingabe(frei) + self.ki.tipp_eingabe(self.ki.tipp_daten(), frei)
            self.assertIn(zeigt, text, art)
            for andere, geheim in zeichen.items():
                if andere != art:
                    self.assertNotIn(geheim, text, (art, geheim))
            if art != "person":
                self.assertNotIn("GEHEIMANWEISUNG", text + self.ki.anweisung("bericht", frei) + self.ki.anweisung("gesamt", frei))
            if art != "salden":
                self.assertNotIn("Vermögen:", text)
            if art != "depot":
                self.assertNotIn("GEHEIMDEPOT", text)  # auch nicht als Kontostand
        self.assertEqual(self.ki.bericht_eingabe("2026-11", self.a.ALLES), self.ki.bericht_eingabe("2026-11"))
        self.assertEqual(self.ki.gesamt_eingabe(self.a.ALLES), self.ki.gesamt_eingabe())

    def test_freigabe_wirkt_bis_zum_dienst(self):
        self.claude(einnahmen=True, person=True)
        self.ki.bericht_erstellen("2026-11")
        text = self.dienst.gesendet()
        for da in ("3456.78", "GEHEIMPERSON", "GEHEIMANWEISUNG"):
            self.assertIn(da, text)
        for weg in ("GEHEIMDEPOT", "76543.21", "GEHEIMBERICHT", "Kontostände heute", "57.13"):
            self.assertNotIn(weg, text, weg)
        self.setzen({"freigabe": {"claude": {"einnahmen": False}}})
        self.dienst.anfragen.clear()
        self.ki.bericht_erstellen("2026-11")
        self.assertNotIn("3456.78", self.dienst.gesendet())

    def test_aufgaben_ohne_noetige_freigabe_sagen_das(self):
        self.claude()
        for f in ("depot", "bank", "verbessern"):
            self.assertIn("braucht die Freigabe", self.a.grund(f))
            code, roh = anfrage(f"{self.url}/api/ki/start", {"funktion": f})
            self.assertEqual(code, 400)
            self.assertIn("braucht die Freigabe", roh)
        self.assertEqual(self.dienst.anfragen, [])
        self.setzen({"freigabe": {"claude": {"depot": True}}})
        alt = self.ki.depot_zeilen
        self.addCleanup(setattr, self.ki, "depot_zeilen", alt)
        self.ki.depot_zeilen = lambda: ["Depot: Testfonds 12.00 EUR"]
        self.assertTrue(self.ki.depot_update_erstellen())
        self.assertIn("Testfonds", self.dienst.gesendet())
        self.assertNotIn("GEHEIMANWEISUNG", self.dienst.gesendet())

    def test_bankumsaetze(self):
        bank.einstellungen_speichern({"konten": {"gls": GIRO}, "automatik": False})
        bank.einreichen("gls", [{"datum": "2026-11-29", "betrag": "-9.99", "name": "Neu GmbH", "zweck": "Karte"},
                                {"datum": "2026-11-29", "betrag": "777.77", "name": "GEHEIMEINGANG", "zweck": "x"}])
        self.claude()
        self.ki.bank_einordnen()
        self.assertEqual(self.dienst.anfragen, [])
        self.setzen({"freigabe": {"claude": {"bank": True}}})
        self.ki.bank_einordnen()
        text = self.dienst.gesendet()
        self.assertIn("Neu GmbH", text)
        for geheim in ("GEHEIM", "777.77", "Einnahmen:"):
            self.assertNotIn(geheim, text, geheim)
        u = {x["name"]: x for x in bank.offene()}
        self.assertEqual((u["Neu GmbH"]["ki_vorschlag"], u["GEHEIMEINGANG"]["ki"]), (LEB, "fertig"))
        self.assertNotIn("ki_vorschlag", u["GEHEIMEINGANG"])

    def test_ansehen_was_gesendet_wurde(self):
        self.claude(einnahmen=True)
        self.ki.bericht_erstellen("2026-11")
        liste = json.loads(anfrage(f"{self.url}/api/ki/gesendet")[1])["liste"]
        self.assertEqual(len(liste), len(self.dienst.anfragen))
        erste, gesendet = liste[-1], self.dienst.anfragen[0]["koerper"]
        self.assertEqual((erste["system"], erste["nutzer"]), (gesendet["system"], gesendet["messages"][0]["content"]))
        self.assertEqual((erste["arten"], erste["fremd"], erste["ergebnis"], erste["modell"]),
                         (["Ausgaben und Kategorien", "Einnahmen und Sparquote"], True, "beantwortet", "claude-opus-5-5"))
        for _ in range(12):
            self.ki.tipp_erstellen()
        self.assertEqual(len(json.loads(anfrage(f"{self.url}/api/ki/gesendet")[1])["liste"]), 10)
        self.assertEqual(anfrage(f"{self.url}/api/ki/gesendet/leeren", {})[0], 200)
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/ki/gesendet")[1])["liste"], [])

    # ---------- Eigener Dienst ----------

    def test_eigener_dienst_im_eigenen_netz(self):
        self.eigen()
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/ki")[1])["eigen_lage"], "lokal")
        self.ki.bericht_erstellen("2026-11")
        k = self.dienst.anfragen[0]
        self.assertEqual((k["pfad"], k["kopf"]["Authorization"], k["koerper"]["model"]), ("/v1/chat/completions", f"Bearer {self.KEY}", "test-modell"))
        self.assertIn("GEHEIMDEPOT", self.dienst.gesendet())
        self.assertEqual(buch.json_laden(ausgaben.BERICHTE, {})["2026-11"]["lokal"]["von"], "Eigener Dienst")
        self.setzen({"eigen": {"adresse": self.dienst.url + "/v1/"}})
        self.ki.tipp_erstellen()
        self.assertEqual(self.dienst.anfragen[-1]["pfad"], "/v1/chat/completions")

    def test_fremd_braucht_https_und_freigabe(self):
        self.eigen()
        self.fremd_machen()
        self.assertTrue(self.a.plan("bericht").fremd)
        self.assertEqual(self.a.plan("bericht").frei, frozenset())
        with self.assertRaisesRegex(OSError, "https"):
            self.ki.bericht_erstellen("2026-11")
        self.assertEqual(self.dienst.anfragen, [])
        code, roh = anfrage(f"{self.url}/api/ki/test", {"dienst": "eigen"})
        self.assertEqual((code, "https" in roh, self.dienst.anfragen), (400, True, []))

    def test_wechsel_nach_draussen_waehrend_der_arbeit(self):
        """Der Name zeigt erst ins eigene Netz, dann nach draußen: nichts darf hinausgehen."""
        self.eigen()
        p = self.a.plan("bericht")
        self.fremd_machen()
        with self.assertRaisesRegex(OSError, "geändert"):
            self.ki.frage("s", "GEHEIM", plan=p)
        with self.assertRaisesRegex(OSError, "nicht mehr im eigenen Netz"):
            self.a._post(self.dienst.url, "/x", {}, {}, 5, nur_lokal=True)
        self.assertEqual(self.dienst.anfragen, [])

    def test_was_als_eigenes_netz_gilt(self):
        def zeigt_auf(*ips):
            socket.getaddrinfo = lambda *a, **k: [(0, 0, 0, "", (ip, 80)) for ip in ips]
            return self.a.lage("http://name.example")
        for ip in ("127.0.0.1", "10.1.2.3", "172.30.32.1", "192.168.1.5", "::1", "fd00::1", "::ffff:192.168.1.5"):
            self.assertEqual(zeigt_auf(ip), "lokal", ip)
        for ip in ("8.8.8.8", "100.64.0.1", "169.254.169.254", "0.0.0.0", "172.32.0.1", "fe80::1", "2001:db8::1", "::ffff:8.8.8.8"):
            self.assertEqual(zeigt_auf(ip), "fremd", ip)
        self.assertEqual(zeigt_auf("127.0.0.1", "8.8.8.8"), "fremd")  # eine fremde Adresse reicht
        self.assertEqual(zeigt_auf(), "unbekannt")

    def test_neue_adresse_loescht_schluessel_und_freigaben(self):
        self.eigen()
        self.setzen({"freigabe": {"eigen": {"salden": True}}})
        self.setzen({"eigen": {"modell": "anderes"}})
        self.assertTrue(json.loads(anfrage(f"{self.url}/api/ki")[1])["schluessel"]["eigen"])
        s = self.setzen({"eigen": {"adresse": "http://127.0.0.1:9"}, "freigabe": {"eigen": {"depot": True}}})
        self.assertEqual((s["schluessel"]["eigen"], any(s["freigabe"]["eigen"].values())), (False, False))

    # ---------- Fehler ----------

    def test_weiterleitung_wird_nicht_gefolgt(self):
        ziel = Dienst()
        self.eigen()
        for status in (301, 302, 307, 308):
            self.dienst.status, self.dienst.kopf = status, {"Location": ziel.url + "/v1/chat/completions"}
            with self.assertRaisesRegex(OSError, "leitet weiter"):
                self.ki.tipp_erstellen()
        self.assertEqual(ziel.anfragen, [])

    def test_proxy_wird_nicht_benutzt(self):
        proxy = Dienst()
        for n in ("http_proxy", "HTTP_PROXY", "all_proxy"):
            alt = os.environ.get(n)
            os.environ[n] = proxy.url
            self.addCleanup(lambda n=n, alt=alt: os.environ.__setitem__(n, alt) if alt is not None else os.environ.pop(n, None))
        self.eigen()
        self.ki.tipp_erstellen()
        self.assertEqual((len(self.dienst.anfragen), proxy.anfragen), (1, []))

    def test_fehler_ohne_ausweichen_und_ohne_schluessel(self):
        self.claude()
        self.ki.gesamt_erstellen()
        alt = buch.json_laden(self.ki.GESAMT, {})
        faelle = [(401, {"error": self.KEY}, "Schlüssel abgelehnt"), (404, {}, "nicht gefunden"), (429, {}, "zu viele"), (500, b"kaputt", "Fehler 500"),
                  (200, b"kein json", "unerwartete"), (200, [], "unerwartete"), (200, {}, "unerwartete"), (200, {"stop_reason": "end_turn", "content": 5}, "unerwartete"),
                  (200, {"stop_reason": "refusal", "content": []}, "abgelehnt"), (200, {"stop_reason": "max_tokens", "content": []}, "abgeschnitten")]
        for status, antwort, text in faelle:
            self.dienst.status, self.dienst.antwort = status, antwort
            with self.assertRaisesRegex(OSError, text) as f:
                self.ki.gesamt_erstellen()
            self.assertNotIn(self.KEY, str(f.exception))
        self.assertEqual((FalscheKI.anfragen, buch.json_laden(self.ki.GESAMT, {})), ([], alt))
        self.eigen()
        for antwort, text in ((b"{", "unerwartete"), ({"choices": []}, "unerwartete"), ({"choices": [{"message": {"content": None}}]}, "unerwartete"),
                              ({"choices": [{"finish_reason": "length", "message": {"content": "x"}}]}, "abgeschnitten")):
            self.dienst.status, self.dienst.antwort = 200, antwort
            with self.assertRaisesRegex(OSError, text):
                self.ki.gesamt_erstellen()
        self.setzen({"eigen": {"adresse": "http://127.0.0.1:9"}})
        with self.assertRaisesRegex(OSError, "nicht erreichbar"):
            self.ki.gesamt_erstellen()
        self.assertEqual(FalscheKI.anfragen, [])

    def test_zeitlimit(self):
        self.dienst.warten = 1.5
        start = time.monotonic()
        with self.assertRaisesRegex(OSError, "Zeitlimit"):
            self.a._post(self.dienst.url, "/v1/messages", {}, {"messages": []}, 0.4, False)
        self.assertLess(time.monotonic() - start, 1.2)

    def test_aendern_waehrend_der_arbeit(self):
        self.claude(einnahmen=True)
        p = self.a.plan("bericht")
        self.setzen({"freigabe": {"claude": {"einnahmen": False}}})
        with self.assertRaisesRegex(OSError, "geändert"):
            self.ki.frage("s", "n", plan=p)
        p = self.a.Plan("bericht")  # lokal, inzwischen Claude
        with self.assertRaisesRegex(OSError, "geändert"):
            self.ki.frage("s", "n", plan=p)
        self.assertEqual((self.dienst.anfragen, FalscheKI.anfragen), ([], []))

    def test_verbindung_testen_ohne_finanzdaten(self):
        self.claude()
        self.assertEqual(anfrage(f"{self.url}/api/ki/test", {"dienst": "claude"})[0], 200)
        self.assertEqual(self.dienst.anfragen[-1]["koerper"]["messages"], [{"role": "user", "content": "Antworte nur mit dem Wort OK."}])
        self.eigen()
        self.assertEqual(anfrage(f"{self.url}/api/ki/test", {"dienst": "eigen"})[0], 200)
        self.assertEqual(len(self.dienst.anfragen[-1]["koerper"]["messages"]), 1)
        self.assertEqual(anfrage(f"{self.url}/api/ki/test", {"dienst": "lokal"})[0], 200)
        self.dienst.status = 401
        code, roh = anfrage(f"{self.url}/api/ki/test", {"dienst": "claude"})
        self.assertEqual((code, "Schlüssel abgelehnt" in roh), (400, True))
        self.assertEqual(anfrage(f"{self.url}/api/ki/test", {"dienst": "x"})[0], 400)
        self.assertFalse(self.a.GESENDET.exists())

    # ---------- Schlüssel ----------

    def test_schluessel_taucht_nirgends_auf(self):
        import contextlib
        import io
        aus = io.StringIO()
        with contextlib.redirect_stdout(aus), contextlib.redirect_stderr(aus):
            self.claude()
            self.eigen()
            self.ki.tipp_erstellen()
            self.dienst.status, self.dienst.antwort = 500, {"fehler": self.KEY}
            anfrage(f"{self.url}/api/tagestipp/neu", {})
            self.warten()
            antworten = [anfrage(f"{self.url}/{p}")[1] for p in (
                "", "api/ki", "api/ki/gesendet", "api/einstellungen", "api/analyse", "api/analyse?k=2026-11", "api/stand", "api/tagestipp", "api/bank",
                "api/export", "api/daten/export", "api/bericht?k=gesamt")]
            antworten.append(anfrage(f"{self.url}/api/ki", {"anbieter": "lokal"}, "PUT")[1])
            antworten.append(anfrage(f"{self.url}/api/ki/schluessel", {"dienst": "claude", "schluessel": self.KEY}, "PUT")[1])
        for roh in antworten + [aus.getvalue(), str(self.ki.zustand)]:
            self.assertNotIn(self.KEY, roh)
        for pfad in TMP.rglob("*"):
            if pfad.is_file() and pfad != self.a.SCHLUESSEL:
                self.assertNotIn(self.KEY.encode(), pfad.read_bytes(), pfad)
        if os.name != "nt":
            for pfad in (self.a.SCHLUESSEL, self.a.GESENDET):
                self.assertEqual(pfad.stat().st_mode & 0o777, 0o600, pfad)
        c = starten(ausgaben.Handler)
        for pfad in ("/api/ki", "/api/ki/gesendet", "/werkzeug/ki"):
            self.assertEqual(anfrage(f"{c}{pfad}", {})[0], 404)
        # Löschen.
        s = self.setzen({"dienst": "claude", "schluessel": None}, "api/ki/schluessel")
        self.assertFalse(s["schluessel"]["claude"])
        self.setzen({"anbieter": "claude"})
        self.assertEqual(self.a.grund("bericht"), "Schlüssel für Claude fehlt")

    @unittest.skipUnless(MIT_KRYPTO, "cryptography fehlt")
    def test_schluessel_im_tresor_verschluesselt(self):
        modus(True)
        tresor.aktiv = True
        self.addCleanup(lambda: (setattr(tresor, "aktiv", False), tresor.sperren()))
        tresor.entsperren_mit(tresor.neuer_schluessel(), buch.DATA)
        self.claude()
        self.ki.tipp_erstellen()
        for pfad in (self.a.SCHLUESSEL, self.a.GESENDET):
            self.assertTrue(tresor.verschluesselt(pfad.read_bytes()))
            if os.name != "nt":
                self.assertEqual(pfad.stat().st_mode & 0o777, 0o600)
        self.dienst.anfragen.clear()
        tresor.alles_verschluesseln(buch.DATA)
        tresor.sperren()
        with self.assertRaises(buch.Gesperrt):
            self.ki.tipp_erstellen()
        self.assertEqual(anfrage(f"{self.url}/api/ki")[0], 423)
        self.assertEqual(self.dienst.anfragen, [])

    # ---------- Eingaben ----------

    def test_ungueltiges_und_kaputte_datei(self):
        self.setzen({"anbieter": "aus"})
        davor = buch.json_laden(budget.EINSTELLUNGEN, {})
        for kaputt in ({}, [], "x", {"fremd": 1}, {"anbieter": "x"}, {"anbieter": ["aus"]}, {"ausgeblendet": 1}, {"funktionen": {"x": {}}}, {"funktionen": {"tipp": {"start": "x"}}},
                       {"funktionen": {"tipp": {"zeigen": 1}}}, {"funktionen": []}, {"claude": {"modell": "a b"}}, {"claude": {"modell": "x\r\ny"}}, {"claude": {"schluessel": "x"}},
                       {"eigen": {"adresse": "ftp://x"}}, {"eigen": {"adresse": "http://nutzer:wort@x"}}, {"eigen": {"adresse": "http://x/?a=1"}},
                       {"eigen": {"adresse": "http://x:99999"}}, {"eigen": {"adresse": "http://x\r\nHost: y"}}, {"eigen": {"adresse": 5}},
                       {"freigabe": {"claude": {"x": True}}}, {"freigabe": {"claude": {"depot": 1}}}, {"freigabe": {"lokal": {}}}):
            self.setzen(kaputt, erwartet=400)
        for kaputt in ({"dienst": "lokal", "schluessel": "x" * 20}, {"dienst": "claude", "schluessel": "kurz"}, {"dienst": "claude", "schluessel": "mit leer zeichen"},
                       {"dienst": "claude", "schluessel": "zeile\r\nHost: x"}, {"dienst": "claude", "schluessel": 5}):
            self.setzen(kaputt, "api/ki/schluessel", 400)
        self.assertEqual(buch.json_laden(budget.EINSTELLUNGEN, {}), davor)
        for kaputt in ("x", 5, [], {"anbieter": 5, "funktionen": "x", "freigabe": {"claude": {"depot": "ja"}}, "eigen": {"adresse": "kaputt"}}):
            buch.json_speichern(budget.EINSTELLUNGEN, {"ki_einstellungen": kaputt})
            s = self.a.einstellungen()
            self.assertEqual((s["anbieter"], s["eigen"]["adresse"], any(s["freigabe"]["claude"].values())), ("lokal", "", False), kaputt)
            self.assertEqual(anfrage(f"{self.url}/api/ki")[0], 200)

    def test_gemischt_je_aufgabe(self):
        self.claude()
        self.setzen({"anbieter": "lokal", "funktionen": {"tipp": {"anbieter": "claude"}}})
        self.ki.gesamt_erstellen()
        self.ki.tipp_erstellen()
        self.assertEqual((len(FalscheKI.anfragen), len(self.dienst.anfragen)), (1, 1))
        self.assertNotIn("GEHEIM", self.dienst.gesendet())
        self.assertIn("GEHEIMDEPOT", FalscheKI.anfragen[0][1])


class Tagestipp(Basis):
    """Der Tipp der lokalen KI: Die KI nennt Kategorie und Anteil, alle Beträge rechnet die App."""

    GUT = {"tipp": "Viele kleine Schritte helfen. Kauf einmal pro Woche weniger ein.",
           "schritte": [{"kategorie": "Ausgaben:Lebensmittel", "anteil": 10, "was": "Plan die Einkäufe."},
                        {"kategorie": "ausgaben:freizeit", "anteil": 20, "was": "Einmal mehr zu Hause."}]}

    def setUp(self):
        super().setUp()
        import lokal_ki
        self.ki = lokal_ki
        lokal_ki.URL = starten(FalscheKI.handler())
        self.addCleanup(setattr, lokal_ki, "URL", "")
        FalscheKI.anfragen.clear()
        self.antwort(self.GUT)
        self.frei = buch.konto_anlegen("Freizeit", AUSG)
        self.wohn = buch.konto_anlegen("Wohnen", AUSG)
        for m in ("09", "10", "11"):
            buch.buchen("ausgabe", f"2026-{m}-01", "Wohnung", GIRO, [{"konto": self.wohn, "betrag": 30000}])
            buch.buchen("ausgabe", f"2026-{m}-05", "Laden", GIRO, [{"konto": LEB, "betrag": 9100}])
            buch.buchen("ausgabe", f"2026-{m}-30", "Kino", GIRO, [{"konto": self.frei, "betrag": 1820}])
        self.url = starten(budget.Handler)

    @staticmethod
    def antwort(wert):
        FalscheKI.tipp = wert if isinstance(wert, str) else json.dumps(wert)

    def stand(self):
        return json.loads(anfrage(f"{self.url}/api/tagestipp")[1])

    def warten(self):
        for _ in range(200):
            if not self.ki.laeuft():
                return
            time.sleep(0.02)

    def test_guter_tipp(self):
        self.assertEqual(self.stand(), {"tipp": None})
        self.assertTrue(self.ki.tipp_erstellen())
        t = self.stand()["tipp"]
        self.assertEqual((t["von"], t["bis"], t["tage"]), ("2026-09-01", "2026-11-30", 91))
        # 3 × 91 € / 91 Tage = 3,00 €; 3 × 18,20 € / 91 Tage = 0,60 €. Summe aus den gezeigten Beträgen.
        self.assertEqual([(s["kategorie"], s["heute"], s["anteil"], s["betrag"]) for s in t["schritte"]],
                         [("Ausgaben:Lebensmittel", 300, 10, 30), ("Ausgaben:Freizeit", 60, 20, 12)])
        self.assertEqual(t["summe"], 42)
        self.assertEqual(t["text"], self.GUT["tipp"])

    def test_was_die_ki_bekommt(self):
        buch.json_speichern(budget.EINSTELLUNGEN, {"ki_profil": "Testperson", "ki_hinweise": "Kino bleibt.",
                                                   "ki_anweisungen": {"bericht": "Einkäufe im Laden sind kein Sparpotenzial."}})
        self.ki.bewerten("2026-10", "Weniger Snacks", -1)
        self.ki.tipp_erstellen()
        self.ki.tipp_bewerten(self.stand()["tipp"]["erstellt"], "Ausgaben:Freizeit", -1)
        self.ki.tipp_erstellen()
        system, nutzer = FalscheKI.anfragen[-1]
        for teil in ("Testperson", "Kino bleibt.", "Einkäufe im Laden sind kein Sparpotenzial.", "Weniger Snacks", "nicht passten",
                     "- Ausgaben:Lebensmittel: 3.00", "- Ausgaben:Wohnen: ", "- 2026-10: Lebensmittel 91, Freizeit 18",
                     "| 2026-11-05 | Laden | 91.00"):
            self.assertIn(teil, nutzer)
        for geheim in ("GEHEIM", "9876", "Vermögen", "Kontostände"):
            self.assertNotIn(geheim, system + nutzer)

    def test_erfundenes_und_unmoegliches_faellt_weg(self):
        self.antwort({"tipp": "Du sparst 500 € im Jahr. Das sind 12 Prozent. Geh langsam vor.", "schritte": [
            {"kategorie": "Ausgaben:Erfunden", "anteil": 10, "was": "x"}, {"kategorie": "Ausgaben:Wohnen", "anteil": 10, "was": "fix"},
            {"kategorie": "Ausgaben:Lebensmittel", "anteil": 10, "was": "Das bringt 3 Euro. Koch öfter selbst."},
            {"kategorie": "Ausgaben:Lebensmittel", "anteil": 20, "was": "doppelt"}, "quatsch", {"kategorie": "Ausgaben:Freizeit", "anteil": 500},
            {"kategorie": "Ausgaben:Freizeit", "anteil": True}, {"kategorie": "Ausgaben:Freizeit", "anteil": "20"},
            {"kategorie": "Ausgaben:Freizeit", "anteil": -5}, {"kategorie": "Ausgaben:Freizeit", "anteil": 12.4, "was": 7}]})
        self.ki.tipp_erstellen()
        t = self.stand()["tipp"]
        self.assertEqual(t["text"], "Geh langsam vor.")
        self.assertEqual([(s["kategorie"], s["was"]) for s in t["schritte"]],
                         [("Ausgaben:Lebensmittel", "Koch öfter selbst."), ("Ausgaben:Freizeit", "7")])
        self.assertEqual(t["summe"], sum(s["betrag"] for s in t["schritte"]))

    def test_unbrauchbares_laesst_den_alten_tipp_stehen(self):
        self.ki.tipp_erstellen()
        alt = self.stand()["tipp"]
        eins = self.GUT["schritte"][:1]
        for kaputt in ("", "kein JSON", "{", "[]", "null", {"tipp": "x"}, {"tipp": 5, "schritte": []}, {"tipp": "x", "schritte": "y"},
                       {"tipp": "Nur eine Stelle.", "schritte": eins}, {"tipp": "Nur 5 €.", "schritte": self.GUT["schritte"]},
                       {"tipp": "Ungleich.", "schritte": eins + [{"kategorie": "Ausgaben:Freizeit", "anteil": 60, "was": "x"}]}):
            self.antwort(kaputt)
            with self.assertRaises(OSError, msg=kaputt):
                self.ki.tipp_erstellen()
            self.assertEqual(self.stand()["tipp"], alt)

    def test_zu_wenig_daten_oder_nur_fixkosten(self):
        buch.importieren(testbuch().encode())
        self.assertFalse(self.ki.tipp_erstellen())
        buch.buchen("ausgabe", "2026-11-03", "Laden", GIRO, [{"konto": LEB, "betrag": 800}])
        buch.buchen("ausgabe", "2026-11-20", "Laden", GIRO, [{"konto": LEB, "betrag": 800}])
        self.assertFalse(self.ki.tipp_erstellen())  # nur eine variable Kategorie
        self.assertEqual(FalscheKI.anfragen, [])

    def test_wann_er_entsteht(self):
        montag = datetime(2026, 11, 30, 4)
        jahr, woche, _ = date.today().isocalendar()
        self.assertTrue(self.ki.tipp_faellig(montag))
        self.assertFalse(self.ki.tipp_faellig(datetime(2026, 11, 30, 2)))  # nachts erst ab 3 Uhr
        self.ki.tipp_lauf()
        heute = datetime.now().replace(hour=12)
        self.assertFalse(self.ki.tipp_faellig(heute))
        z = buch.json_laden(self.ki.ZUSTAND, {})
        buch.json_speichern(self.ki.ZUSTAND, {**z, "tipp_versuch": 0})
        self.assertFalse(self.ki.tipp_faellig(heute))  # diese Woche schon da
        buch.json_speichern(self.ki.ZUSTAND, {**z, "tipp_versuch": 0, "tipp_offen": True})
        self.assertTrue(self.ki.tipp_faellig(heute))  # nach dem Monatsbericht
        buch.json_speichern(self.ki.ZUSTAND, {"tipp_offen": True, "tipp_versuch": time.time() - 3600})
        self.assertFalse(self.ki.tipp_faellig(heute))  # nach einem Versuch Abstand
        # Ein Fehlversuch zählt als Versuch, der Wunsch bleibt offen.
        buch.json_speichern(self.ki.ZUSTAND, {"tipp_offen": True})
        self.antwort("kaputt")
        with self.assertRaises(OSError):
            self.ki.tipp_lauf()
        z = buch.json_laden(self.ki.ZUSTAND, {})
        self.assertTrue(z["tipp_offen"] and z["tipp_versuch"])
        self.assertEqual(jahr, date.today().isocalendar()[0])

    def test_nach_dem_monatsbericht_und_im_ablauf(self):
        alt = self.ki.bericht_faellig, self.ki.depot_update_faellig, self.ki.tipp_faellig
        self.addCleanup(lambda: [setattr(self.ki, n, f) for n, f in zip(("bericht_faellig", "depot_update_faellig", "tipp_faellig"), alt)])
        self.ki.bericht_faellig, self.ki.depot_update_faellig = lambda j: "2026-11", lambda j: False
        self.ki.tipp_faellig = lambda j: buch.json_laden(self.ki.ZUSTAND, {}).get("tipp_offen", False)
        self.ki.monatliches()
        self.assertTrue(FalscheKI.anfragen[-1][0].startswith("Du gibst einen kurzen Spartipp"))
        self.assertTrue(self.stand()["tipp"])
        self.assertNotIn("tipp_offen", buch.json_laden(self.ki.ZUSTAND, {}))

    def test_oeffnen_startet_nichts_und_knopf(self):
        for pfad in ("/", "/api/tagestipp", "/api/stand", "/api/analyse", "/api/tage", "/api/jahr"):
            anfrage(f"{self.url}{pfad}")
        self.assertEqual(FalscheKI.anfragen, [])
        # Nie gleichzeitig mit einem anderen Lauf.
        with self.ki._auftrag:
            self.assertEqual(anfrage(f"{self.url}/api/tagestipp/neu", {})[0], 400)
        self.assertEqual(anfrage(f"{self.url}/api/tagestipp/neu", {})[0], 200)
        self.warten()
        self.assertEqual((len(FalscheKI.anfragen), bool(self.stand()["tipp"])), (1, True))
        self.ki.URL = ""
        self.assertEqual(anfrage(f"{self.url}/api/tagestipp/neu", {})[0], 400)
        self.assertEqual(self.stand(), {"tipp": None})  # ohne KI fehlt er, die Datei bleibt
        self.assertTrue(self.ki.TIPP.exists())

    def test_daumen(self):
        self.ki.tipp_erstellen()
        t = self.stand()["tipp"]

        def daumen(**k):
            return anfrage(f"{self.url}/api/tagestipp/bewertung", {"erstellt": t["erstellt"], "kategorie": "Ausgaben:Freizeit", "wert": 1, **k})[0]
        self.assertEqual(daumen(), 200)
        self.assertEqual(self.stand()["bewertungen"], {"Ausgaben:Freizeit": 1})
        for kaputt in ({"wert": 5}, {"wert": True}, {"kategorie": "Ausgaben:Wohnen"}, {"erstellt": "x"}):
            self.assertEqual(daumen(**kaputt), 400, kaputt)
        self.assertEqual(daumen(wert=0), 200)
        self.assertEqual(self.stand()["bewertungen"], {})

    def test_claude_analyse_und_berichte_unveraendert(self):
        c = starten(ausgaben.Handler)

        def alles():
            return ([anfrage(f"{c}/werkzeug/{w}", {}) for w in ("kategorien_und_zahlkonten", "ausgaben_lesen", "wiederkehrende_ausgaben")],
                    self.ki.bericht_eingabe("2026-11"), self.ki.gesamt_eingabe(), anfrage(f"{self.url}/api/analyse")[1],
                    anfrage(f"{self.url}/api/analyse?k=2026-11")[1])
        vorher = alles()
        self.ki.tipp_erstellen()
        self.ki.tipp_bewerten(self.stand()["tipp"]["erstellt"], "Ausgaben:Freizeit", 1)
        self.assertEqual(alles(), vorher)
        for pfad in ("/api/tagestipp", "/werkzeug/tagestipp"):
            self.assertEqual(anfrage(f"{c}{pfad}", {})[0], 404)


class Gespart(Basis):
    """Was als gespart zählt: je Konto einstellbar, ohne Auswahl wie bisher (Add-on und Desktop je eigene Regel)."""

    def setUp(self):
        super().setUp()
        self.url = f"{starten(budget.Handler)}/api/einstellungen"
        n = buch.konto_anlegen("Bank X", AKTIVA, "ordner")
        self.flach = buch.konto_anlegen("Depot", n)
        buch.buchen("ausgabe", "2026-10-10", "Laden", GIRO, [{"konto": LEB, "betrag": 100}])
        for konto, betrag in ((DEPOT, 5000), (self.flach, 700), (VERR, 3000)):
            buch.buchen("umbuchung", "2026-10-15", "Sparen", GIRO, [{"konto": konto, "betrag": betrag}])

    def zahlen(self):
        """Erspartes, Monat, Gesamt und Jahr müssen dieselbe Regel nehmen; die KI bekommt dieselben Zahlen."""
        import lokal_ki
        ein = [budget.bericht("2026-10")["ins_depot"], budget.bericht("gesamt")["ins_depot"], budget.jahr("2026")["ins_depot"]]
        self.assertEqual(len(set(ein)), 1, ein)
        e = budget.stand()["erspartes"]
        text = lokal_ki.bericht_eingabe("2026-10")
        self.assertIn(f": {ein[0] / 100:.2f} EUR; Sparquote", text)
        self.assertIn(f": {e / 100:.2f} EUR.", text)
        return e, ein[0]

    def setzen(self, wert):
        code, roh = anfrage(self.url, {"gespart": wert}, "PUT")
        return code, json.loads(roh)

    def liste(self):
        g = json.loads(anfrage(self.url)[1])["gespart"]
        return g["eigen"], {k["id"]: k["an"] for k in g["konten"]}

    def test_vorgabe_je_modus(self):
        self.assertEqual(self.zahlen(), (128456, 5000))  # Add-on: nur unter „…:Depot:…“
        depot.FLACHES_DEPOT = True
        self.assertEqual(self.zahlen(), (129156, 5700))  # Desktop: dazu das Konto „…:Depot“
        depot.FLACHES_DEPOT = False
        self.assertEqual(self.liste(), (False, {GIRO: False, VERR: False, DEPOT: True, self.flach: False}))
        self.assertFalse(budget.stand()["gespart_eigen"])
        import lokal_ki
        self.assertIn("davon im Depot (zählt als erspart): 1284.56 EUR.", lokal_ki.gesamt_eingabe())
        self.assertIn("ins Depot: 50.00 EUR", lokal_ki.bericht_eingabe("2026-10"))

    def test_erster_schalter_uebernimmt_die_regel(self):
        for desktop, flach in ((False, False), (True, True)):
            depot.FLACHES_DEPOT = desktop
            self.assertEqual(self.setzen(None)[0], 200)
            self.assertEqual(self.setzen({VERR: True})[0], 200)
            self.assertEqual(self.liste(), (True, {GIRO: False, VERR: True, DEPOT: True, self.flach: flach}))
            self.assertEqual(self.zahlen(), (128456 + 3000 + 700 * flach, 5000 + 3000 + 700 * flach))
        # Danach gilt die Auswahl unabhängig vom Modus.
        depot.FLACHES_DEPOT = False
        self.assertEqual(self.zahlen(), (132156, 8700))
        self.assertEqual(self.setzen({DEPOT: False})[0], 200)
        self.assertEqual(self.zahlen(), (3700, 3700))
        self.assertTrue(budget.stand()["gespart_eigen"])
        # Alles aus ist auch eine Auswahl; Umbuchen zwischen gesparten Konten zählt nicht doppelt.
        self.setzen({VERR: False, self.flach: False})
        self.assertEqual(self.zahlen(), (0, 0))
        self.setzen({VERR: True, DEPOT: True})
        vorher = self.zahlen()
        buch.buchen("umbuchung", "2026-10-20", "Kauf", VERR, [{"konto": DEPOT, "betrag": 1000}])
        self.assertEqual(self.zahlen(), vorher)
        # Zurück zur Vorgabe.
        self.assertEqual(self.setzen(None)[1]["gespart"]["eigen"], False)
        self.assertEqual(self.zahlen(), (129456, 6000))

    def test_bewertung_und_vermoegen_bleiben(self):
        vorher = depot.uebersicht(warten=False), budget.stand()["vermoegen"]
        self.setzen({DEPOT: False, GIRO: True})
        self.assertEqual((depot.uebersicht(warten=False), budget.stand()["vermoegen"]), vorher)
        self.assertTrue(depot.ist_position(buch.lesen()[0][DEPOT]))

    def test_umbenannt_geloescht_neu_und_kaputt(self):
        self.setzen({VERR: True, DEPOT: False})
        # Umbenannt: die ID zählt.
        text = buch.BUCH.read_text().replace("<act:name>Verrechnungskonto</act:name>", "<act:name>Tagesgeld</act:name>")
        buch.schreiben(text)
        self.assertEqual(self.zahlen(), (3000, 3000))
        # Neues Konto: die Regel. Gelöschtes oder fremdes Konto in der Datei: wird übergangen.
        neu = buch.konto_anlegen("Neuer ETF", DEPOTORDNER)
        e = buch.json_laden(budget.EINSTELLUNGEN, {})
        e["gespart_konten"].update({"f" * 32: True, GIRO: "kaputt"})
        buch.json_speichern(budget.EINSTELLUNGEN, e)
        self.assertEqual(self.liste(), (True, {GIRO: False, VERR: True, DEPOT: False, self.flach: False, neu: True}))
        self.assertEqual(self.zahlen(), (3000, 3000))
        for kaputt in ("x", 5, [], {}, {"a": "b"}, None):
            buch.json_speichern(budget.EINSTELLUNGEN, {"gespart_konten": kaputt, "sparziel": 7})
            self.assertEqual((self.liste()[0], self.zahlen()), (False, (128456, 5000)), kaputt)

    def test_ungueltiges_wird_abgelehnt(self):
        self.setzen({VERR: True})
        davor = buch.json_laden(budget.EINSTELLUNGEN, {})
        for kaputt in ({}, "x", [], {LEB: True}, {"gibtsnicht": True}, {AKTIVA: True}, {VERR: 1}, {VERR: None}):
            self.assertEqual(self.setzen(kaputt)[0], 400, kaputt)
        self.assertEqual(buch.json_laden(budget.EINSTELLUNGEN, {}), davor)
        anfrage(self.url, {"sparziel": "10", "sparziel_datum": "2027-01-01"}, "PUT")
        self.assertEqual(self.liste()[1][VERR], True)

    def test_claude_sieht_nichts_davon(self):
        c = starten(ausgaben.Handler)
        werkzeuge = ("kategorien_und_zahlkonten", "ausgaben_lesen", "wiederkehrende_ausgaben")
        vorher = [anfrage(f"{c}/werkzeug/{w}", {}) for w in werkzeuge]
        self.setzen({VERR: True, DEPOT: False})
        self.assertEqual([anfrage(f"{c}/werkzeug/{w}", {}) for w in werkzeuge], vorher)
        self.assertNotIn("gespart", "".join(t for _, t in vorher))


class AddonOhneTresor(Basis):
    """Dasselbe Panel überall; Tresor und Sperre gibt es nur im Desktop-Programm."""

    def test_kein_tresor_im_addon(self):
        url = starten(budget.Handler)
        seite = anfrage(f"{url}/")[1]
        for wort in ("api/tresor", "trSperren", "Wiederherstellungsschl", "BUDGET_DESKTOP = true"):
            self.assertNotIn(wort, seite)
        self.assertEqual(anfrage(f"{url}/api/tresor")[0], 404)
        for pfad in ("sperren", "einrichten", "entsperren", "schluessel"):
            self.assertEqual(anfrage(f"{url}/api/tresor/{pfad}", {})[0], 404)
        for pfad in ("tage", "jahr", "daten/zaehlen"):
            self.assertEqual(anfrage(f"{url}/api/{pfad}")[0], 200, pfad)

    def test_startet_ohne_desktop_ordner(self):
        import subprocess
        with tempfile.TemporaryDirectory() as ziel:
            for f in ("budget.py", "buch.py", "ausgaben.py", "bank.py", "csvdaten.py", "depot.py", "ki_anbieter.py", "lokal_ki.py", "panel.html"):
                shutil.copy(Path(__file__).with_name(f), ziel)
            code = ("import budget, sys; s = budget.stand(); assert 'tresor' not in sys.modules; print(s['vermoegen'])")
            r = subprocess.run([sys.executable, "-B", "-c", code], cwd=ziel, capture_output=True, text=True,
                               env={**os.environ, "BUDGET_DATA": str(TMP)})
            self.assertEqual(r.stdout.strip(), "1111110", r.stderr)

    def test_claude_kommt_nicht_an_die_neuen_wege(self):
        buch.json_speichern(budget.EINSTELLUNGEN, {"budgets": {"Ausgaben:Lebensmittel": 4321}})
        url = starten(ausgaben.Handler)
        for pfad in ("/api/tage", "/api/jahr", "/api/daten/export", "/werkzeug/jahr", "/werkzeug/tage", "/werkzeug/export"):
            self.assertEqual(anfrage(f"{url}{pfad}", {})[0], 404, pfad)
        for w in ("kategorien_und_zahlkonten", "ausgaben_lesen", "wiederkehrende_ausgaben"):
            self.assertNotIn("43.21", anfrage(f"{url}/werkzeug/{w}", {})[1])

    def test_gespeicherte_daten_von_0_26(self):
        alt = {"sparziel": 1000, "sparziel_datum": "2027-01-01", "design": "custom", "farben": {"akzent": "#123456"},
               "ki_hinweise": "Kurz.", "ki_anweisungen": {"depot": "Kurz."}}
        buch.json_speichern(budget.EINSTELLUNGEN, alt)
        e = json.loads(anfrage(f"{starten(budget.Handler)}/api/einstellungen")[1])
        self.assertEqual({k: e[k] for k in alt}, alt)


class Wiederkehrend(Basis):
    def eintrag(self, **mehr):
        return budget.wiederkehrend_pruefen({"art": "ausgabe", "name": "Miete", "betrag": "400,00", "konto": GIRO, "gegenkonto": LEB,
                                             "tag": 31, "alle_monate": 1, "naechste": "2026-08-31", **mehr})

    def test_nachholen_ohne_doppelte_und_monatsende(self):
        buch.json_speichern(ausgaben.WIEDERKEHREND, [self.eintrag()])
        self.assertEqual(budget.faellige_buchen(date(2026, 10, 31)), 3)
        self.assertEqual(budget.faellige_buchen(date(2026, 10, 31)), 0)
        daten = [z["datum"] for z in buch.ausgabezeilen()]
        self.assertEqual(daten, ["2026-08-31", "2026-09-30", "2026-10-31"])
        self.assertEqual(buch.json_laden(ausgaben.WIEDERKEHREND, [])[0]["naechste"], "2026-11-30")

    def test_absturz_zwischen_buch_und_zaehler(self):
        w = self.eintrag(naechste="2026-10-31")
        buch.json_speichern(ausgaben.WIEDERKEHREND, [w])
        budget.faellige_buchen(date(2026, 10, 31))
        buch.json_speichern(ausgaben.WIEDERKEHREND, [w])
        self.assertEqual(budget.faellige_buchen(date(2026, 10, 31)), 0)

    def test_pause_und_ende(self):
        buch.json_speichern(ausgaben.WIEDERKEHREND, [self.eintrag(aktiv=False), self.eintrag(ende="2026-08-31")])
        self.assertEqual(budget.faellige_buchen(date(2026, 12, 31)), 1)


class Schnittstelle(Basis):
    def setUp(self):
        super().setUp()
        self.url = starten(ausgaben.Handler)

    def rufe(self, name, **argumente):
        code, roh = anfrage(f"{self.url}/werkzeug/{name}", argumente)
        self.assertEqual(code, 200)
        return json.loads(roh), roh

    def bon(self, **mehr):
        return {"datum": "2026-11-03", "beschreibung": "Discounter", "zahlkonto": "Aktiva:Girokonto",
                "positionen": [{"kategorie": "Ausgaben:Lebensmittel", "betrag": "3,00"}], **mehr}

    def test_vorschlag_erst_nach_ok_und_nicht_doppelt(self):
        v, _ = self.rufe("ausgabe_vorschlagen", **self.bon(bonsumme="3,00"))
        self.assertTrue(v["ok"])
        self.assertEqual(buch.ausgabezeilen(), [])
        self.rufe("ausgabe_bestaetigen", vorschlag_id=v["vorschlag_id"])
        self.rufe("ausgabe_bestaetigen", vorschlag_id=v["vorschlag_id"])
        self.assertEqual(len(buch.ausgabezeilen()), 1)
        v2, _ = self.rufe("ausgabe_vorschlagen", **self.bon(datum="2026-11-04"))
        self.assertEqual(len(v2["duplikate"]), 1)
        self.assertFalse(self.rufe("ausgabe_bestaetigen", vorschlag_id=v2["vorschlag_id"])[0]["ok"])
        self.assertTrue(self.rufe("ausgabe_bestaetigen", vorschlag_id=v2["vorschlag_id"], trotz_duplikat=True)[0]["ok"])
        self.assertEqual(len(buch.ausgabezeilen()), 2)

    def test_einnahme_buchen_nach_ok(self):
        e = {"datum": "2026-11-03", "beschreibung": "Lohn", "zahlkonto": "Aktiva:Girokonto",
             "kategorie": "Einnahmen:GEHEIMEINKOMMEN", "betrag": "300,00"}
        v, _ = self.rufe("einnahme_vorschlagen", **e)
        self.assertEqual((v["art"], v["gesamt"], v["duplikate"]), ("einnahme", 300.0, []))
        self.assertEqual(budget.monat("2026-11")["einnahmen"], 0)
        self.rufe("ausgabe_bestaetigen", vorschlag_id=v["vorschlag_id"])
        self.assertEqual(budget.monat("2026-11")["einnahmen"], 30000)
        self.assertEqual(buch.ausgabezeilen(), [])
        v2, _ = self.rufe("einnahme_vorschlagen", **e)
        self.assertEqual(len(v2["duplikate"]), 1)
        self.assertFalse(self.rufe("ausgabe_bestaetigen", vorschlag_id=v2["vorschlag_id"])[0]["ok"])
        # Kurze Namen und andere Schreibweise gehen auch.
        for kurzname in ("GEHEIMEINKOMMEN", "einnahmen:geheimeinkommen"):
            self.assertTrue(self.rufe("einnahme_vorschlagen", **{**e, "kategorie": kurzname, "datum": "2026-10-20"})[0]["ok"], kurzname)
        # Über ausgabe_vorschlagen mit Einnahmekategorie wird es eine Einnahme (falls das Handy das neue Skript nicht kennt).
        f = self.rufe("ausgabe_vorschlagen", **self.bon(positionen=[{"kategorie": "GEHEIMEINKOMMEN", "betrag": "3"}]))[0]
        self.assertEqual((f["ok"], f["art"]), (True, "einnahme"))
        for mehr in ({"kategorie": "Ausgaben:Lebensmittel"}, {"betrag": "-5"}, {"zahlkonto": "Aktiva:Depot:GEHEIMDEPOT"}):
            self.assertFalse(self.rufe("einnahme_vorschlagen", **{**e, **mehr})[0]["ok"], mehr)
        # Gebuchte Einnahmen bleiben unsichtbar.
        self.assertNotIn("Lohn", self.rufe("ausgaben_lesen")[1] + self.rufe("monatsauswertung", monat="2026-11")[1])

    def test_umbuchung_nach_ok(self):
        u = {"datum": "2026-11-03", "beschreibung": "Aufs Verrechnungskonto", "von": "Girokonto", "auf": "Verrechnungskonto", "betrag": "50"}
        v, roh = self.rufe("umbuchung_vorschlagen", **u)
        self.assertEqual((v["art"], v["gesamt"], v["zahlkonto"]), ("umbuchung", 50.0, "Aktiva:Girokonto"))
        self.rufe("ausgabe_bestaetigen", vorschlag_id=v["vorschlag_id"])
        _, buchungen = buch.lesen()
        b = next(x for x in buchungen if x["beschreibung"] == "Aufs Verrechnungskonto")
        self.assertEqual(sorted((s["konto"], s["betrag"]) for s in b["splits"]), sorted([(GIRO, -5000), (VERR, 5000)]))
        self.assertEqual(buch.ausgabezeilen(), [])
        self.assertEqual(len(self.rufe("umbuchung_vorschlagen", **u)[0]["duplikate"]), 1)
        # Auch über ausgabe_vorschlagen mit einem Zahlkonto als Kategorie.
        f = self.rufe("ausgabe_vorschlagen", **self.bon(positionen=[{"kategorie": "Verrechnungskonto", "betrag": "7"}]))[0]
        self.assertEqual((f["ok"], f["art"]), (True, "umbuchung"))
        for mehr in ({"auf": "Girokonto"}, {"auf": "Aktiva:Depot:GEHEIMDEPOT"}, {"betrag": "-5"}, {"auf": "Lebensmittel"}):
            self.assertFalse(self.rufe("umbuchung_vorschlagen", **{**u, **mehr})[0]["ok"], mehr)

    def test_positionen_als_json_text_wie_aus_dem_skript(self):
        text = json.dumps([{"kategorie": "Ausgaben:Lebensmittel", "betrag": "2,50", "memo": "Äpfel"},
                           {"kategorie": "Ausgaben:Lebensmittel", "betrag": "0,50"}])
        v, _ = self.rufe("ausgabe_vorschlagen", **self.bon(positionen=text, bonsumme=3.0))
        self.assertEqual(v["gesamt"], 3.0)

    def test_falsche_eingaben_abgelehnt(self):
        self.assertFalse(self.rufe("ausgabe_vorschlagen", **self.bon(bonsumme="9,99"))[0]["ok"])
        self.assertFalse(self.rufe("ausgabe_vorschlagen", **self.bon(positionen="kein json"))[0]["ok"])
        # Gemischt aus Einnahme und Ausgabe geht nicht.
        for mehr in ({"positionen": [{"kategorie": "Einnahmen:GEHEIMEINKOMMEN", "betrag": "3"}, {"kategorie": "Lebensmittel", "betrag": "1"}]},
                     {"zahlkonto": "Aktiva:Depot:GEHEIMDEPOT"},
                     {"positionen": [{"kategorie": "Ausgaben:Lebensmittel", "betrag": "-3,00"}]},
                     {"datum": "2099-01-01"}):
            self.assertFalse(self.rufe("ausgabe_vorschlagen", **self.bon(**mehr))[0]["ok"], mehr)

    def test_keine_saldo_oder_einnahmedaten_nach_aussen(self):
        buch.buchen("einnahme", "2026-11-01", "GEHEIMEINGANG", GIRO, [{"konto": EINK, "betrag": 64377, "memo": "GEHEIMMEMO"}])
        buch.buchen("umbuchung", "2026-11-01", "GEHEIMSPARPLAN", GIRO, [{"konto": DEPOT, "betrag": 5011}])
        buch.buchen("ausgabe", "2026-11-02", "Erlaubt", GIRO, [{"konto": LEB, "betrag": 300}])
        buch.json_speichern(ausgaben.WIEDERKEHREND, [
            {"id": "x", "art": "einnahme", "name": "GEHEIMDAUER", "betrag": 64399, "konto": GIRO, "gegenkonto": EINK, "tag": 1, "alle_monate": 1, "naechste": "2030-01-01", "ende": "", "aktiv": True},
            {"id": "y", "art": "ausgabe", "name": "Abo", "betrag": 1700, "konto": GIRO, "gegenkonto": LEB, "tag": 1, "alle_monate": 1, "naechste": "2030-01-01", "ende": "", "aktiv": True}])
        k = self.rufe("kategorien_und_zahlkonten")[0]
        self.assertEqual(k["einnahmekategorien"], ["Einnahmen:GEHEIMEINKOMMEN"])
        for geheim in ("9876", "1234", "1111", "643", "50.11", "saldo", "vermoegen", "GEHEIMDEPOT"):
            self.assertNotIn(geheim, json.dumps(k), geheim)
        gesamt = ""
        for name, a in (("ausgaben_lesen", {}), ("monatsauswertung", {"monat": "2026-11"}),
                        ("wiederkehrende_ausgaben", {}), ("ausgabe_vorschlagen", self.bon(beschreibung="B"))):
            gesamt += self.rufe(name, **a)[1]
        self.assertIn("Erlaubt", gesamt)
        self.assertIn("Abo", gesamt)
        # Zufällige Nummern ausblenden, in denen die gesuchten Ziffern sonst gelegentlich vorkommen.
        gesamt = re.sub(r'"v?[0-9a-f]{16,32}"', '"…"', gesamt)
        for geheim in ("GEHEIM", "9876", "1234", "1111", "643", "50.11", "saldo", "vermoegen"):
            self.assertNotIn(geheim, gesamt, geheim)
        # Auch Einnahmen und Umbuchungen lassen sich nicht stornieren.
        _, buchungen = buch.lesen()
        for b in buchungen:
            if b["beschreibung"].startswith("GEHEIM"):
                self.assertFalse(self.rufe("ausgabe_stornieren", id=b["id"])[0]["ok"])

    def test_monats_und_wochenbericht(self):
        for kennung in ("2026-10", "2026-W45"):
            self.assertTrue(self.rufe("monatsbericht_speichern", monat=kennung, text="Bericht")[0]["ok"], kennung)
        self.rufe("monatsbericht_speichern", monat="2026-W46", text="Neu")
        self.assertEqual(sorted(buch.json_laden(ausgaben.BERICHTE, {})), ["2026-10", "2026-W46"])
        self.rufe("monatsbericht_speichern", monat="2026-10", text="B", vorschlaege='[{"titel": "Abo", "betrag": "17,00"}]')
        self.assertTrue(self.rufe("monatsbericht_speichern", monat="2026-10", text="B", vorschlaege='[{"titel": "Abo", "betrag": "17,00", "kategorie": "Lebensmittel"}]')[0]["ok"])
        self.assertEqual(buch.json_laden(ausgaben.BERICHTE, {})["2026-10"]["vorschlaege"][0]["kategorie"], "Ausgaben:Lebensmittel")
        self.assertFalse(self.rufe("monatsbericht_speichern", monat="2026-10", text="B", vorschlaege='[{"titel": "Abo", "betrag": "17,00", "kategorie": "Gibtsnicht"}]')[0]["ok"])
        self.rufe("monatsbericht_speichern", monat="2026-10", text="B", vorschlaege='[{"titel": "Abo", "betrag": "17,00"}]')
        self.assertEqual(buch.json_laden(ausgaben.BERICHTE, {})["2026-10"]["vorschlaege"], [{"titel": "Abo", "betrag": 1700}])
        for falsch in ("2026-13", "2026-W54", "2026-W00", "letzte Woche"):
            self.assertFalse(self.rufe("monatsbericht_speichern", monat=falsch, text="Bericht")[0]["ok"], falsch)

    def test_panel_wege_gibt_es_hier_nicht(self):
        for pfad in ("/werkzeug/stand", "/api/stand", "/api/export", "/"):
            self.assertEqual(anfrage(f"{self.url}{pfad}", {})[0], 404, pfad)
            self.assertEqual(anfrage(f"{self.url}{pfad}")[0], 501, pfad)

    def test_fremde_adresse_abgewiesen(self):
        alt = ausgaben.ERLAUBT
        ausgaben.ERLAUBT = {"172.30.32.1"}
        try:
            self.assertEqual(anfrage(f"{self.url}/werkzeug/ausgaben_lesen", {})[0], 403)
        finally:
            ausgaben.ERLAUBT = alt


class Depot(Basis):
    def setUp(self):
        super().setUp()
        self.kurs = 12.0
        self.abrufe = []
        self.alt = depot.kurs_holen

        def holen(isin):
            self.abrufe.append(isin)
            return {"kurs": self.kurs, "vortag": 10.0, "quelle": "Test", "zeit": 1.0}
        depot.kurs_holen = holen
        depot.eintragen(DEPOT, {"isin": "IE00B4L5Y983", "stueck": "10,5", "kaufkurs": "10,00"})

    def tearDown(self):
        depot.kurs_holen = self.alt

    def test_gewinn_zum_kaufpreis(self):
        d = depot.uebersicht()
        p = d["positionen"][0]
        self.assertEqual((p["einstand"], p["wert"], p["gewinn"]), (10500, 12600, 2100))
        self.assertAlmostEqual(p["prozent"], 20.0)
        self.assertAlmostEqual(p["heute"], 20.0)
        self.assertEqual(d["gewinn"], 2100)

    def test_kurs_nur_einmal_pro_minute_und_letzter_bleibt(self):
        depot.uebersicht()
        depot.uebersicht()
        self.assertEqual(len(self.abrufe), 1)
        kurse = buch.json_laden(depot.KURSE, {})
        kurse["IE00B4L5Y983"]["abgerufen"] = 0
        buch.json_speichern(depot.KURSE, kurse)
        depot.kurs_holen = lambda isin: None
        self.assertEqual(depot.uebersicht()["positionen"][0]["kurs"], 12.0)

    def test_buchungen_werden_einmal_nachgezogen(self):
        morgen = date.fromordinal(date.today().toordinal() + 1)
        buch.buchen("umbuchung", morgen, "Sparplan", GIRO, [{"konto": DEPOT, "betrag": 6000}])
        depot.uebersicht()
        p = depot.uebersicht()["positionen"][0]
        self.assertEqual(p["einstand"], 16500)
        self.assertAlmostEqual(p["stueck"], 15.5)
        self.assertTrue(p["geschaetzt"])
        buch.buchen("umbuchung", morgen, "Verkauf", DEPOT, [{"konto": GIRO, "betrag": 9300}])
        p = depot.uebersicht()["positionen"][0]
        self.assertAlmostEqual(p["stueck"], 7.75)
        self.assertEqual(p["einstand"], 8250)

    def test_vermoegen_rechnet_mit_aktuellem_wert(self):
        depot.uebersicht()
        s = budget.stand()
        self.assertEqual(s["vermoegen"], 987654 + 12600)
        self.assertEqual(buch.lesen()[1][0]["splits"][1]["betrag"], 123456)

    def test_geldkurs_zuerst_sonst_mittelkurs(self):
        depot.kurs_holen = self.alt
        echt = depot.json_holen
        ls = [{"isin": "AT000000STR1", "instrumentId": 7}]
        chart = {"info": {"plotlines": [{"id": "previousDay", "value": 100.0}]},
                 "series": {"intraday": {"data": [[1793809140000, 103.2]]}}}

        def tradegate_ok(url):
            return {"bid": "1.102,80", "ask": "1.103,20", "last": "1.103,00", "close": 1101.5}
        depot.json_holen = tradegate_ok
        try:
            k = depot.kurs_holen("AT000000STR1")
            self.assertEqual((k["kurs"], k["vortag"], k["quelle"]), (1102.8, 1101.5, "Geldkurs Tradegate"))

            def ohne_tradegate(url):
                if "tradegate" in url:
                    return {"bid": 0, "close": 1}
                return ls if "search" in url else chart
            depot.json_holen = ohne_tradegate
            k = depot.kurs_holen("AT000000STR1")
            self.assertEqual((k["kurs"], k["quelle"]), (103.2, "Mittelkurs Lang & Schwarz"))
            self.assertEqual(k["zeit"], 1793809140 - 3600)

            def alles_kaputt(url):
                raise OSError("weg")
            depot.json_holen = alles_kaputt
            self.assertIsNone(depot.kurs_holen("AT000000STR1"))
        finally:
            depot.json_holen = echt

    def test_falsche_eingaben(self):
        for falsch in ({"isin": "ABC", "stueck": "1", "kaufkurs": "1"}, {"isin": "IE00B4L5Y983", "stueck": "0", "kaufkurs": "1"},
                       {"isin": "IE00B4L5Y983", "stueck": "x", "kaufkurs": "1"}, {"isin": "IE00B4L5Y983", "stueck": "1", "kaufkurs": "0"}):
            with self.assertRaises(buch.BuchFehler):
                depot.eintragen(DEPOT, falsch)
        with self.assertRaises(buch.BuchFehler):
            depot.eintragen(GIRO, {"isin": "IE00B4L5Y983", "stueck": "1", "kaufkurs": "1"})

    def test_claude_kommt_nicht_ans_depot(self):
        depot.uebersicht()
        url = starten(ausgaben.Handler)
        self.assertEqual(anfrage(f"{url}/api/depot")[0], 501)
        gesamt = ""
        for name in ausgaben.WERKZEUGE:
            if name in ("kategorien_und_zahlkonten", "ausgaben_lesen", "wiederkehrende_ausgaben"):
                gesamt += anfrage(f"{url}/werkzeug/{name}", {})[1]
        for geheim in ("IE00B4L5Y983", "12600", "GEHEIMDEPOT"):
            self.assertNotIn(geheim, gesamt)
        self.assertNotIn("depot", Path(ausgaben.__file__).read_text().replace("Depot", ""))


class Darstellung(Basis):
    def setUp(self):
        super().setUp()
        self.url = starten(budget.Handler)

    def test_design_und_farben(self):
        code, roh = anfrage(f"{self.url}/api/einstellungen")
        self.assertEqual(json.loads(roh)["design"], "custom")
        self.assertEqual(anfrage(f"{self.url}/api/einstellungen", {"sparziel": "10", "sparziel_datum": ""}, "PUT")[0], 200)
        self.assertEqual(anfrage(f"{self.url}/api/einstellungen", {"design": "standard"}, "PUT")[0], 200)
        self.assertEqual(anfrage(f"{self.url}/api/einstellungen", {"farben": {"akzent": "#123456"}}, "PUT")[0], 200)
        self.assertEqual(anfrage(f"{self.url}/api/einstellungen", {"design": "bunt"}, "PUT")[0], 400)
        self.assertEqual(anfrage(f"{self.url}/api/einstellungen", {"farben": {"akzent": "red;x"}}, "PUT")[0], 400)
        self.assertEqual(anfrage(f"{self.url}/api/einstellungen", {"farben": {"fremd": "#000000"}}, "PUT")[0], 400)
        e = json.loads(anfrage(f"{self.url}/api/einstellungen")[1])
        self.assertEqual((e["design"], e["farben"], e["sparziel"]), ("standard", {"akzent": "#123456"}, 1000))
        self.assertEqual(e["modus"], "dunkel")
        seite = anfrage(f"{self.url}/")[1]
        self.assertIn('data-design="standard" data-modus="dunkel" style="--c-akzent: #123456;"', seite)
        anfrage(f"{self.url}/api/einstellungen", {"sparziel": "", "sparziel_datum": ""}, "PUT")
        self.assertEqual(json.loads(anfrage(f"{self.url}/api/einstellungen")[1])["farben"], {"akzent": "#123456"})
        anfrage(f"{self.url}/api/einstellungen", {"farben": None}, "PUT")
        self.assertIsNone(json.loads(anfrage(f"{self.url}/api/einstellungen")[1])["farben"])


class Panel(Basis):
    def test_bericht_zahlen(self):
        buch.json_speichern(ausgaben.WIEDERKEHREND, [
            {"id": "y", "art": "ausgabe", "name": "Miete", "betrag": 40000, "konto": GIRO, "gegenkonto": LEB, "tag": 1, "alle_monate": 1, "naechste": "2030-01-01", "ende": "", "aktiv": True}])
        buch.buchen("ausgabe", "2026-09-30", "Davor", GIRO, [{"konto": LEB, "betrag": 500}])
        buch.buchen("ausgabe", "2026-10-02", "Miete", GIRO, [{"konto": LEB, "betrag": 40000}])
        buch.buchen("ausgabe", "2026-10-03", "Gerät Kauf", GIRO, [{"konto": LEB, "betrag": 18000}])
        buch.buchen("ausgabe", "2026-10-31", "Discounter Süd Weg (x)", GIRO, [{"konto": LEB, "betrag": 700}])
        buch.buchen("ausgabe", "2026-10-31", "Kiosk & Co", GIRO, [{"konto": LEB, "betrag": 100}])
        buch.buchen("einnahme", "2026-10-30", "Unterstützung", GIRO, [{"konto": EINK, "betrag": 80000}])
        buch.json_speichern(ausgaben.BERICHTE, {"2026-10": {"text": "Kurz", "vorschlaege": [{"titel": "A", "betrag": 100}], "erstellt": "x"}})
        d = budget.bericht("2026-10")
        self.assertEqual((d["gesamt"], d["fix"], d["gross"], d["alltag"], d["vergleich"]), (58800, 40000, 18000, 800, 500))
        self.assertEqual(d["einnahmen"], 80000)
        self.assertEqual([q["betrag"] for q in d["einnahmequellen"]], [80000])
        self.assertEqual(len(d["verlauf"]), 31)
        self.assertEqual(d["verlauf"][30], 800)
        self.assertEqual(len(d["vergleich_verlauf"]), 30)
        k = {a["name"]: a for a in d["kuchen"]}
        self.assertEqual({n: a["betrag"] for n, a in k.items()}, {"Fest": 40000, "Alltag": 800, "Große Posten": 18000})
        self.assertEqual([h["name"] for h in k["Alltag"]["kategorien"][0]["haendler"]], ["Discounter Süd", "Weitere"])
        self.assertEqual(budget.kuchen_bauen({"A": {"K": {"Rest": -100, "X": 500}}}, 400)[0]["betrag"], 400)
        self.assertEqual(budget.kuchen_bauen({"A": {"K": {"Erstattung": -100, "X": 100}}}, 0), [])
        self.assertEqual(budget.stand()["vorschlaege"][0]["titel"], "A")
        self.assertEqual(d["trend"][-1]["ausgaben"], 58800)
        self.assertEqual(d["vorschlaege"][0]["titel"], "A")
        self.assertEqual(d["fest"], [{"beschreibung": "Miete", "betrag": 40000, "anzahl": 1}])
        self.assertNotIn("Miete", [x["beschreibung"] for x in d["posten"]])
        self.assertEqual(d["einnahmen_verlauf"][29], 80000)
        self.assertEqual(d["schnitt_monate"][0], "2026-09")
        self.assertEqual(sum(d["schnitt_verlauf"]), round(500 / len(d["schnitt_monate"])))
        self.assertEqual(sum(d["schnitt_einnahmen"]), 0)
        g = budget.bericht("gesamt")
        monate = budget.messmonate(*buch.lesen(), budget.datenstand(*buch.lesen()))
        self.assertEqual(monate[:2], ["2026-09", "2026-10"])
        self.assertEqual([t["titel"] for t in g["trend"]], monate)
        self.assertEqual((g["gesamt"], g["einnahmen"], g["vergleich"], g["verlauf"]), (58800 + 500, 80000, 0, []))
        self.assertEqual({k: g["trend"][1][k] for k in ("Fest", "Alltag", "Große Posten")}, {"Fest": 40000, "Alltag": 800, "Große Posten": 18000})
        buch.buchen("umbuchung", "2026-10-15", "Kauf", GIRO, [{"konto": DEPOT, "betrag": 5000}])
        self.assertEqual(budget.bericht("2026-10")["ins_depot"], 5000)
        self.assertEqual(budget.stand()["erspartes"], 123456 + 5000)
        self.assertEqual((g["vorschlaege"][0]["titel"], g["vorschlaege_aus"], g["text"]), ("A", "2026-10", ""))
        self.assertEqual([q["betrag"] for q in g["einnahmequellen"]], [80000])
        with self.assertRaises(buch.BuchFehler):
            budget.bericht("quatsch")

    def test_kategorien_mit_durchschnitt_der_messzeit(self):
        buch.buchen("ausgabe", "2026-08-05", "Discounter", GIRO, [{"konto": LEB, "betrag": 3000}])
        buch.buchen("ausgabe", "2026-10-05", "Discounter", GIRO, [{"konto": LEB, "betrag": 6000}])
        buch.buchen("ausgabe", "2026-10-06", "Discounter", GIRO, [{"konto": LEB, "betrag": 1000}])
        laufend = date.today().strftime("%Y-%m")
        buch.buchen("ausgabe", f"{laufend}-01", "Discounter", GIRO, [{"konto": LEB, "betrag": 99900}])
        m = budget.monat("2026-10")
        # August, September (leer) zählen mit, Oktober (gezeigt) und der laufende Monat nicht.
        self.assertEqual(m["schnitt_monate"][:2], ["2026-08", "2026-09"])
        self.assertNotIn("2026-10", m["schnitt_monate"])
        self.assertNotIn(laufend, m["schnitt_monate"])
        n = len(m["schnitt_monate"])
        self.assertEqual(m["kategorien"][0]["schnitt"], round(3000 / n))
        self.assertEqual(m["kategorien"][0]["betrag"], 7000)
        g = budget.monat("gesamt")
        self.assertEqual((g["ausgaben"], g["von"], g["buchungen"]), (3000 + 7000 + 99900, "2026-08", []))
        self.assertEqual(g["kategorien"][0]["schnitt"], round(10000 / len(g["schnitt_monate"])))
        aktuell = budget.monat(laufend)
        self.assertEqual(aktuell["kategorien"][0]["schnitt"], round(10000 / len(aktuell["schnitt_monate"])))

    def test_bericht_laufender_monat_endet_heute(self):
        heute = date.today()
        d = budget.bericht(heute.strftime("%Y-%m"))
        self.assertEqual(len(d["verlauf"]), heute.day)

    def test_api_ablauf(self):
        url = starten(budget.Handler)
        code, roh = anfrage(f"{url}/api/buchungen", {"art": "ausgabe", "datum": "2026-11-03", "beschreibung": "Bäcker", "konto": GIRO,
                                                         "positionen": [{"konto": LEB, "betrag": "2,40"}]})
        self.assertEqual(code, 200)
        kid = json.loads(roh)["id"]
        m = json.loads(anfrage(f"{url}/api/monat?m=2026-11")[1])
        self.assertEqual(m["ausgaben"], 240)
        self.assertTrue(m["buchungen"][0]["bearbeitbar"])
        self.assertEqual(anfrage(f"{url}/api/buchungen/{kid}", methode="DELETE")[0], 200)
        self.assertEqual(anfrage(f"{url}/api/buchungen", {"art": "ausgabe", "beschreibung": "x"})[0], 400)
        self.assertIn("Budget", anfrage(f"{url}/")[1])


class Bankumsaetze(Basis):
    """Umsätze aus der Chromium-Erweiterung: ablegen, einordnen, buchen; nach außen nur die Anzahl."""

    def umsaetze(self):
        return [{"datum": "2026-11-03", "betrag": "-12.50", "name": "Frisch Markt", "zweck": "Karte"},
                {"datum": "2026-11-03", "betrag": "-12.50", "name": "Frisch Markt", "zweck": "Karte"},
                {"datum": "2026-11-04", "betrag": 520, "name": "GEHEIMAMT", "zweck": "Foerderung"},
                {"datum": "2026-11-05", "betrag": "-100", "name": "Trade Republic", "zweck": "Sparen"},
                {"datum": "2026-11-06", "betrag": -3, "name": "Bäcker", "zweck": ""}]

    def test_einreichen_einordnen_und_buchen(self):
        buch.buchen("ausgabe", "2026-10-20", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 800}])
        buch.buchen("ausgabe", "2026-11-06", "Bäcker vom Bon", GIRO, [{"konto": LEB, "betrag": 300}])
        bank.einstellungen_speichern({"konten": {"gls": GIRO}, "automatik": False})  # hier: alles von Hand
        url = starten(ausgaben.Handler)
        r, roh = json.loads(anfrage(f"{url}/werkzeug/bank_einreichen", {"bank": "gls", "umsaetze": self.umsaetze()})[1]), None
        self.assertEqual(r, {"ok": True, "neu": 5})
        roh = anfrage(f"{url}/werkzeug/bank_einreichen", {"bank": "gls", "umsaetze": self.umsaetze()})[1]
        self.assertEqual(json.loads(roh), {"ok": True, "neu": 0})  # zweimal geschickt, nichts doppelt
        self.assertFalse(json.loads(anfrage(f"{url}/werkzeug/bank_einreichen", {"bank": "x", "umsaetze": []})[1])["ok"])
        u = bank.offene()
        self.assertEqual([x["betrag"] for x in u], [-1250, -1250, 52000, -10000, -300])
        self.assertNotEqual(u[0]["id"], u[1]["id"])
        self.assertEqual((u[0]["vorschlag"], u[1]["vorschlag"]), (LEB, LEB))
        self.assertEqual(u[4]["duplikat"]["beschreibung"], "Bäcker vom Bon")
        bank.umsatz_buchen(u[0]["id"], LEB)
        bank.umsatz_buchen(u[2]["id"], EINK)
        bank.umsatz_buchen(u[3]["id"], VERR)
        bank.umsatz_ignorieren(u[4]["id"])
        with self.assertRaises(buch.BuchFehler):
            bank.umsatz_buchen(u[0]["id"], LEB)
        _, buchungen = buch.lesen()
        salden = {}
        for b in buchungen:
            for s in b["splits"]:
                salden[s["konto"]] = salden.get(s["konto"], 0) + s["betrag"]
        self.assertEqual((salden[VERR], salden[LEB], salden[EINK]), (10000, 800 + 300 + 1250, -52000))
        self.assertEqual(len(bank.offene()), 1)
        # Für Claude bleiben Einnahmen unsichtbar.
        self.assertNotIn("GEHEIMAMT", anfrage(f"{url}/werkzeug/ausgaben_lesen", {})[1])

    def test_ordergebuehr(self):
        def salden():
            werte = {}
            for b in buch.lesen()[1]:
                for sp in b["splits"]:
                    werte[sp["konto"]] = werte.get(sp["konto"], 0) + sp["betrag"]
            return werte
        url = starten(budget.Handler)
        kauf = {"art": "umbuchung", "datum": "2026-11-03", "beschreibung": "Kauf Apple", "konto": VERR,
                "positionen": [{"konto": DEPOT, "betrag": "100,00"}], "gebuehr": "1,00"}
        vorher = salden()
        code, roh = anfrage(f"{url}/api/buchungen", kauf)
        self.assertEqual(code, 400, roh)  # noch keine Gebühren-Kategorie: gar nichts buchen
        self.assertEqual(salden(), vorher)
        geb = buch.konto_anlegen("Ordergebühren", AUSG)
        self.assertEqual(anfrage(f"{url}/api/buchungen", kauf)[0], 200)
        jetzt = salden()
        self.assertEqual((jetzt[DEPOT] - vorher[DEPOT], jetzt[geb], jetzt[VERR] - vorher.get(VERR, 0)), (10000, 100, -10100))
        self.assertEqual(anfrage(f"{url}/api/buchungen", {**kauf, "art": "ausgabe", "positionen": [{"konto": LEB, "betrag": "1"}]})[0], 400)
        bank.einstellungen_speichern({"konten": {"gls": GIRO}})
        bank.einreichen("gls", self.umsaetze())
        u = bank.offene()
        with self.assertRaises(buch.BuchFehler):
            bank.umsatz_buchen(u[0]["id"], LEB, gebuehr=100)
        bank.umsatz_buchen(u[0]["id"], DEPOT, gebuehr=100)
        danach = salden()
        self.assertEqual((danach[DEPOT] - jetzt[DEPOT], danach[geb] - jetzt[geb]), (1150, 100))

    def test_kennung_der_bank_und_kontowahl(self):
        mit_id = [{"id": "tr-1", "datum": "2026-11-03", "betrag": -5, "name": "A"}]
        self.assertEqual(bank.einreichen("tr", mit_id), 1)
        self.assertEqual(bank.einreichen("tr", [{**mit_id[0], "name": "A geändert"}]), 0)
        # Nach einem Abruf zählt nur noch, was höchstens ein paar Tage vor ihm liegt.
        heute = date.today()
        alt = [{"datum": (heute - __import__("datetime").timedelta(days=d)).isoformat(), "betrag": -1, "name": f"Alt {d}"} for d in (30, 6, 4, 0)]
        self.assertEqual(bank.einreichen("tr", alt), 2)
        self.assertEqual(sorted(u["name"] for u in bank.offene() if u["name"].startswith("Alt")), ["Alt 0", "Alt 4"])
        for u in bank.offene():
            if u["name"].startswith("Alt"):
                bank.umsatz_ignorieren(u["id"])
        # Ohne Wahl wird das Zahlkonto genommen, dessen Name passt; hier gibt es keins.
        self.assertEqual(bank.buchkonten()["tr"], "")
        with self.assertRaises(buch.BuchFehler):
            bank.umsatz_buchen(bank.offene()[0]["id"], LEB)
        with self.assertRaises(buch.BuchFehler):
            bank.einstellungen_speichern({"konten": {"tr": LEB}})
        bank.einstellungen_speichern({"konten": {"tr": VERR}})
        bank.umsatz_buchen(bank.offene()[0]["id"], LEB)
        for kaputt in ([{"datum": "quatsch", "betrag": 1}], [{"datum": "2026-11-03", "betrag": "1,234"}], "keine Liste"):
            with self.assertRaises((buch.BuchFehler, ValueError)):
                bank.einreichen("tr", kaputt)
        url = starten(budget.Handler)
        g = json.loads(anfrage(f"{url}/api/bank")[1])
        self.assertEqual(g["konten"]["tr"], VERR)


class Kreditkarte(Basis):
    """TF Bank Karte: Kreditkartenkonto (CREDIT), Käufe als Ausgabe, Rechnung als Umbuchung vom Giro."""

    def test_karte_anlegen_kaufen_und_zahlen(self):
        tf = buch.konto_anlegen("TF Bank", AKTIVA, "ordner")
        karte = buch.konto_anlegen("Karte", tf, "kreditkarte")
        konten, _ = buch.lesen()
        self.assertEqual((konten[tf]["typ"], konten[tf]["platzhalter"], konten[karte]["typ"]), ("ASSET", True, "CREDIT"))
        with self.assertRaises(buch.BuchFehler):
            buch.konto_anlegen("Karte", AUSG, "kreditkarte")
        with self.assertRaises(buch.BuchFehler):
            buch.konto_anlegen("x", AKTIVA, "quatsch")
        vorher = budget.stand()["vermoegen"]
        buch.buchen("ausgabe", "2026-11-03", "Hotel", karte, [{"konto": LEB, "betrag": 12000}])
        stand = budget.stand()
        salden = {k["pfad"]: k["saldo"] for k in stand["konten"]}
        self.assertEqual(salden["Aktiva:TF Bank:Karte"], -12000)
        self.assertEqual(stand["vermoegen"], vorher - 12000)
        self.assertEqual(budget.monat("2026-11")["ausgaben"], 12000)
        # Die Rechnung vom Giro ausgleichen: keine neue Ausgabe, Karte wieder bei null.
        buch.buchen("umbuchung", "2026-11-20", "TF Bank Kartenrechnung", GIRO, [{"konto": karte, "betrag": 12000}])
        stand = budget.stand()
        self.assertEqual({k["pfad"]: k["saldo"] for k in stand["konten"]}["Aktiva:TF Bank:Karte"], 0)
        self.assertEqual(stand["vermoegen"], vorher - 12000)
        self.assertEqual(budget.monat("2026-11")["ausgaben"], 12000)
        # Claude kann die Karte als Zahlkonto nehmen, sieht aber keinen Saldo.
        url = starten(ausgaben.Handler)
        roh = anfrage(f"{url}/werkzeug/kategorien_und_zahlkonten", {})[1]
        self.assertIn("Aktiva:TF Bank:Karte", json.loads(roh)["zahlkonten"])
        self.assertNotIn("12000", roh)

    def test_tf_umsaetze_einreichen_und_doppelte_zahlung(self):
        tf = buch.konto_anlegen("TF Bank", AKTIVA, "ordner")
        karte = buch.konto_anlegen("Karte", tf, "kreditkarte")
        self.assertEqual(bank.buchkonten()["tf"], karte)  # automatisch über den Namen
        self.assertEqual(bank.buchkonten()["gls"], "")
        # Zahlung schon vom Giro aus gebucht: kommt bei der Karte als „Schon drin“.
        buch.buchen("umbuchung", "2026-11-20", "TF Bank", GIRO, [{"konto": karte, "betrag": 5000}])
        self.assertEqual(bank.einreichen("tf", [
            {"id": "tf-1", "datum": "2026-11-03", "betrag": "-50.00", "name": "Hotel", "zweck": "Kauf"},
            {"id": "tf-2", "datum": "2026-11-21", "betrag": "50.00", "name": "Zahlung", "zweck": ""}]), 2)
        # Die Zahlung steht schon im Buch: das erledigt die Automatik selbst.
        kauf, = bank.offene()
        zahlung, = bank.automatisch_erledigt()
        self.assertEqual((zahlung["status"], zahlung["duplikat"]["beschreibung"]), ("ignoriert", "TF Bank"))
        bank.umsatz_buchen(kauf["id"], LEB)
        self.assertEqual({k["pfad"]: k["saldo"] for k in budget.stand()["konten"]}["Aktiva:TF Bank:Karte"], 0)

    def test_konto_art_ueber_die_api(self):
        url = starten(budget.Handler)
        code, roh = anfrage(f"{url}/api/konten", {"name": "TF Bank Karte", "eltern": AKTIVA, "art": "kreditkarte"})
        self.assertEqual(code, 200, roh)
        konten, _ = buch.lesen()
        self.assertEqual(konten[json.loads(roh)["id"]]["typ"], "CREDIT")


class FalscheKI:
    """Antwortet wie die App „KI (colibri)“, je nach Aufgabe im Systemtext."""
    anfragen = []
    tipp = ""

    @staticmethod
    def handler():
        from http.server import BaseHTTPRequestHandler

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                k = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                system, nutzer = k["messages"][0]["content"], k["messages"][1]["content"]
                FalscheKI.anfragen.append((system, nutzer))
                if system.startswith("Du verbesserst die Anweisung"):
                    text = ('<think>…</think>{"anweisung": "VERBESSERT ' + "x" * 300 + '", '
                            '"aenderung": "Mehr Beispiele aus dem Alltag."}')
                elif "Buchstabe" in system:
                    text = "\n".join(f"{i + 1}: {'a' if 'CAFE MUSTER' in z else 'keine'}"
                                      for i, z in enumerate(l for l in nutzer.splitlines() if "Umsatz:" in l))
                elif system.startswith("Du gibst einen kurzen Spartipp"):
                    text = FalscheKI.tipp
                elif "Gesamtfazit" in system:
                    text = "<think>…</think>GEHEIMGESAMT: läuft."
                elif "Depot-Update" in system:
                    text = "<think>…</think>Ruhige Woche, nichts Wichtiges."
                elif "Kategorie" in system and "Frühere" in system:
                    text = "\n".join(f"{i + 1}: {'Ausgaben:Lebensmittel' if 'Markt' in z else 'Erfunden'}"
                                      for i, z in enumerate(nutzer.splitlines()))
                else:
                    text = ('<think>rechnen …</think>{"fazit": "GEHEIMFAZIT lokal", "punkte": ['
                            '{"titel": "Lebensmittel günstiger", "art": "gut", "text": "Weniger als im Ø.", '
                            '"beispiele": [{"datum": "2026-11-03", "beschreibung": "Frisch Markt"}, '
                            '{"datum": "2026-11-04", "beschreibung": "Erfunden GmbH"}]}, '
                            '{"titel": "Komisch", "art": "quatsch", "text": "Ohne Beispiel."}, {"titel": "", "text": "weg"}], '
                            '"rezept": "Linsen-Dal mit Reis.", "vorschlaege": '
                            '[{"titel": "Weniger Snacks", "betrag": 15, "kategorie": "Lebensmittel"}], '
                            '"depot": "Nichts Wichtiges."}')
                roh = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(roh)))
                self.end_headers()
                self.wfile.write(roh)
        return H


class BankAutomatik(Basis):
    """Was sicher ist, erledigt die App selbst; den Rest beantwortet die lokale KI."""

    def setUp(self):
        super().setUp()
        import lokal_ki
        self.ki = lokal_ki
        self.ki.URL = starten(FalscheKI.handler())
        FalscheKI.anfragen.clear()
        self.tr = buch.konto_anlegen("Trade Republic", AKTIVA)
        bank.einstellungen_speichern({"konten": {"gls": GIRO, "tr": self.tr}})

    def tearDown(self):
        self.ki.URL = ""

    def salden(self):
        werte = {}
        for b in buch.lesen()[1]:
            for sp in b["splits"]:
                werte[sp["konto"]] = werte.get(sp["konto"], 0) + sp["betrag"]
        return werte

    def test_umbuchung_zwischen_banken_und_rueckgaengig(self):
        vorher = self.salden()
        bank.einreichen("gls", [{"datum": "2026-11-10", "betrag": "-200", "name": "Trade Republic Bank", "zweck": "Einzahlung"}])
        bank.einreichen("tr", [{"id": "t1", "datum": "2026-11-11", "betrag": "200", "name": "Einzahlung", "zweck": ""}])
        self.assertEqual(bank.offene(), [])
        ab, zu = sorted(bank.automatisch_erledigt(), key=lambda u: u["bank"])
        self.assertEqual(ab["buchung_id"], zu["buchung_id"])
        self.assertIn("Umbuchung GLS Bank → Trade Republic", ab["auto"])
        self.assertEqual(self.salden()[self.tr], 20000)
        url = starten(budget.Handler)
        self.assertEqual(anfrage(f"{url}/api/bank/umsaetze/{ab['id']}/zuruecksetzen", {})[0], 200)
        self.assertEqual(len(bank.offene()), 2)
        self.assertEqual(self.salden().get(self.tr, 0), vorher.get(self.tr, 0))
        # Zurückgenommenes bleibt von Hand: nichts wird erneut automatisch gebucht.
        bank.einreichen("gls", [{"datum": "2026-11-12", "betrag": "-1", "name": "x", "zweck": ""}])
        self.assertEqual(len([u for u in bank.offene() if u["betrag"] == -20000 or u["betrag"] == 20000]), 2)
        # Bucht man eine Seite als Umbuchung auf die andere Bank, ist das Gegenstück mit erledigt.
        offen = {u["bank"]: u for u in bank.offene() if abs(u["betrag"]) == 20000}
        bank.umsatz_buchen(offen["gls"]["id"], self.tr)
        self.assertEqual([u for u in bank.offene() if abs(u["betrag"]) == 20000], [])

    def test_bekannt_doppelt_und_ki(self):
        buch.buchen("ausgabe", "2026-10-20", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 800}])
        buch.buchen("ausgabe", "2026-11-06", "Bäcker vom Bon", GIRO, [{"konto": LEB, "betrag": 300}])
        buch.buchen("ausgabe", "2026-11-07", "Cafe Muster", VERR, [{"konto": LEB, "betrag": 1000}])
        neu = bank.einreichen("gls", [
            {"datum": "2026-11-03", "betrag": "-12.50", "name": "Frisch Markt", "zweck": "Karte"},
            {"datum": "2026-11-06", "betrag": "-3", "name": "Bäcker", "zweck": ""},
            {"datum": "2026-11-08", "betrag": "-11.50", "name": "CAFE MUSTER STADT", "zweck": ""},
            {"datum": "2026-11-09", "betrag": "-7.20", "name": "Neuer Markt", "zweck": ""},
            {"datum": "2026-11-09", "betrag": "-30", "name": "Unbekannt GmbH", "zweck": ""}])
        self.assertEqual(neu, 5)
        erledigt = {u["name"]: u for u in bank.automatisch_erledigt()}
        self.assertEqual(erledigt["Frisch Markt"]["auto"], "Bekannter Empfänger: Lebensmittel")
        self.assertEqual(erledigt["Bäcker"]["status"], "ignoriert")
        offen = {u["name"]: u for u in bank.offene()}
        self.assertEqual(offen["CAFE MUSTER STADT"]["kandidaten"][0]["beschreibung"], "Cafe Muster")
        self.assertEqual({u["ki"] for u in offen.values()}, {"wartet"})
        self.ki.bank_einordnen()
        offen = {u["name"]: u for u in bank.offene()}
        # Bon mit anderem Betrag auf anderem Konto: die KI erkennt ihn, der Umsatz bleibt zum Abhaken.
        self.assertEqual(offen["CAFE MUSTER STADT"]["ki_duplikat"]["beschreibung"], "Cafe Muster")
        # Erfundene Kategorie: kein Vorschlag, bleibt offen.
        self.assertNotIn("ki_vorschlag", offen["Unbekannt GmbH"])
        self.assertEqual({u["name"]: u for u in bank.automatisch_erledigt()}["Neuer Markt"]["auto"], "Kategorie von der KI: Lebensmittel")
        self.assertEqual(set(offen), {"CAFE MUSTER STADT", "Unbekannt GmbH"})
        # An die KI gehen Umsätze, Kategorien und frühere Zuordnungen, aber keine Salden oder Depot.
        gesendet = json.dumps(FalscheKI.anfragen)
        for geheim in ("GEHEIMSTART", "GEHEIMDEPOT", "9876", "1234"):
            self.assertNotIn(geheim, gesendet)

    def test_haendler_mit_anderer_nummer(self):
        for d in ("2026-10-02", "2026-10-09"):
            buch.buchen("ausgabe", d, f"Frisch Markt GmbH {d[-2:]}11", GIRO, [{"konto": LEB, "betrag": 800}])
        bank.einreichen("gls", [{"datum": "2026-11-03", "betrag": "-9", "name": "Frisch Markt GmbH 4799", "zweck": ""}])
        self.assertEqual(bank.automatisch_erledigt()[0]["auto"], "Bekannter Empfänger: Lebensmittel")
        self.assertEqual(bank.haendler("FRISCH SAGT DANKE 4711"), "frisch")
        # Hinter PayPal stecken wechselnde Händler: nur vorschlagen, nie automatisch.
        for d in ("2026-10-02", "2026-10-09"):
            buch.buchen("ausgabe", d, "PayPal Europe", GIRO, [{"konto": LEB, "betrag": 500}])
        bank.einreichen("gls", [{"datum": date.today().isoformat(), "betrag": "-20", "name": "PayPal Europe", "zweck": "Spiel"}])
        paypal, = [u for u in bank.offene() if u["name"] == "PayPal Europe"]
        self.assertEqual((paypal["vorschlag"], paypal["sicher"], paypal["ki"]), (LEB, False, "wartet"))

    def test_automatik_aus(self):
        buch.buchen("ausgabe", "2026-10-20", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 800}])
        bank.einstellungen_speichern({"konten": {"gls": GIRO}, "automatik": False})
        bank.einreichen("gls", [{"datum": "2026-11-03", "betrag": "-12.50", "name": "Frisch Markt", "zweck": ""}])
        self.ki.bank_einordnen()
        self.assertEqual(len(bank.offene()), 1)
        self.assertEqual(bank.automatisch_erledigt(), [])

    def test_depot_update_sonntags(self):
        sonntag = datetime(2026, 11, 22, 4)
        self.assertFalse(self.ki.depot_update_faellig(datetime(2026, 11, 21, 4)))
        self.assertTrue(self.ki.depot_update_faellig(sonntag))
        self.assertFalse(self.ki.depot_update_erstellen())  # ohne Depot nichts
        orig = self.ki.depot_zeilen
        self.ki.depot_zeilen = lambda: ["Depot: Wert 100.00 EUR. Positionen:", "- Test ETF (IE00TEST): 100.00 EUR"]
        try:
            self.assertTrue(self.ki.depot_update_erstellen())
        finally:
            self.ki.depot_zeilen = orig
        self.assertIn("Depot-Update", FalscheKI.anfragen[-1][0])
        url = starten(budget.Handler)
        self.assertTrue(json.loads(anfrage(f"{url}/api/depot")[1])["update"]["text"])
        jahr, woche, _ = date.today().isocalendar()
        self.assertEqual(json.loads(anfrage(f"{url}/api/depot")[1])["update"]["woche"], f"{jahr}-W{woche:02d}")

    def test_lokaler_monatsbericht(self):
        buch.buchen("ausgabe", "2026-11-03", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 800}])
        buch.buchen("ausgabe", "2026-09-03", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 900}])
        self.assertEqual(self.ki.bericht_faellig(datetime(2026, 12, 1, 3)), "2026-11")
        self.assertIsNone(self.ki.bericht_faellig(datetime(2026, 12, 9, 3)))
        self.ki.bericht_erstellen("2026-11")
        self.assertIsNone(self.ki.bericht_faellig(datetime(2026, 12, 1, 3)))
        # Zweiter Durchgang prüft den Entwurf gegen die Daten.
        self.assertTrue(FalscheKI.anfragen[-1][0].startswith("Du prüfst den Entwurf"))
        self.assertIn("Entwurf:", FalscheKI.anfragen[-1][1])
        self.assertIn("Händler je Kategorie", FalscheKI.anfragen[-1][1])
        self.assertIn("Rückblick der letzten 12 Monate", FalscheKI.anfragen[-1][1])
        # Die lokale KI darf (anders als Claude) Einnahmen und Kontostände sehen.
        self.assertIn("GEHEIMDEPOT: 1234.56", FalscheKI.anfragen[-1][1])
        self.assertIn("Vermögen:", FalscheKI.anfragen[-1][1])
        self.assertEqual(budget.stand()["vorschlaege"][0]["titel"], "Weniger Snacks")
        d = budget.bericht("2026-11")
        self.assertEqual((d["text"], d["text_lokal"], d["depot_text"]), ("GEHEIMFAZIT lokal", "", "Nichts Wichtiges."))
        self.assertEqual(d["vorschlaege"][0]["kategorie"], "Ausgaben:Lebensmittel")
        # Claudes Bericht kommt dazu, der lokale bleibt daneben.
        ausgaben.w_bericht({"monat": "2026-11", "text": "Von Claude", "vorschlaege": []})
        d = budget.bericht("2026-11")
        self.assertEqual((d["text"], d["text_lokal"]), ("Von Claude", "GEHEIMFAZIT lokal"))
        self.assertEqual(d["vorschlaege"][0]["titel"], "Weniger Snacks")
        # Rückmeldung: 👍/👎 und Hinweise gehen in den nächsten Bericht.
        url = starten(budget.Handler)
        self.assertEqual(anfrage(f"{url}/api/bericht/bewertung", {"monat": "2026-11", "titel": "Weniger Snacks", "wert": -1})[0], 200)
        self.assertEqual(anfrage(f"{url}/api/bericht/bewertung", {"monat": "2026-11", "titel": "x", "wert": 5})[0], 400)
        self.assertEqual(anfrage(f"{url}/api/einstellungen", {"ki_hinweise": "Sportverein bleibt."}, "PUT")[0], 200)
        self.assertEqual(budget.bericht("2026-11")["bewertungen"], {"Weniger Snacks": -1})
        self.assertEqual(json.loads(anfrage(f"{url}/api/einstellungen")[1])["ki_hinweise"], "Sportverein bleibt.")
        eingabe = self.ki.bericht_eingabe("2026-12")
        self.assertIn("Sportverein bleibt.", eingabe)
        self.assertIn("unpassend fand (so etwas nicht mehr vorschlagen): Weniger Snacks (2026-11)", eingabe)
        # Das Sparziel bleibt dabei erhalten.
        anfrage(f"{url}/api/einstellungen", {"sparziel": "100", "sparziel_datum": "2027-01-01"}, "PUT")
        self.assertEqual(json.loads(anfrage(f"{url}/api/einstellungen")[1])["ki_hinweise"], "Sportverein bleibt.")
        # Mit der Suche: allgemeine Fragen und Treffer gehen mit, keine Beträge in die Anfragen.
        gefragt = []
        class Suche(__import__("http.server").server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                gefragt.append(urllib.parse.unquote_plus(self.path))
                roh = json.dumps({"results": [{"title": "Zinsen", "content": "Tagesgeld 2,5 %", "url": "https://x.example"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(roh)))
                self.end_headers()
                self.wfile.write(roh)
        self.ki.SUCHE = starten(Suche)
        try:
            self.ki.bericht_erstellen("2026-11")
        finally:
            self.ki.SUCHE = ""
        self.assertIn("Aus dem Netz", FalscheKI.anfragen[-2][1])
        self.assertIn("Tagesgeld 2,5 %", FalscheKI.anfragen[-2][1])
        self.assertTrue(gefragt and not any("8.00" in g or "9868" in g for g in gefragt))
        # Die Anweisung kommt aus der Konfiguration der App, das Antwortformat bleibt fest dran.
        buch.json_speichern(TMP / "options.json", {"bericht_anweisung": "Sei streng."})
        self.ki.bericht_erstellen("2026-11")
        self.assertTrue(FalscheKI.anfragen[-2][0].startswith("Sei streng.\n\nAntworte nur mit JSON"))
        self.assertIn("Sei streng.", FalscheKI.anfragen[-1][0])
        self.assertEqual(budget.bericht("2026-11")["text"], "Von Claude")

    def test_bericht_punkte_und_reaktion(self):
        buch.buchen("ausgabe", "2026-11-03", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 800}])
        self.ki.bericht_erstellen("2026-11")
        # Die Eingabe hat jede Ausgabe des Monats als Quelle für Beispiele.
        self.assertIn("- 2026-11-03 | Frisch Markt | 8.00 EUR | Lebensmittel", FalscheKI.anfragen[-2][1])
        url = starten(budget.Handler)
        m = json.loads(anfrage(f"{url}/api/analyse?k=2026-11")[1])["monat"]["lokal"]
        self.assertEqual(m["rezept"], "Linsen-Dal mit Reis.")
        # Punkte ohne Titel fallen weg, unbekannte Art wird „hinweis“, erfundene Beispiele fallen weg,
        # Betrag und Kategorie kommen aus dem Buch.
        self.assertEqual([(p["titel"], p["art"]) for p in m["punkte"]], [("Lebensmittel günstiger", "gut"), ("Komisch", "hinweis")])
        self.assertEqual(m["punkte"][0]["beispiele"], [{"datum": "2026-11-03", "beschreibung": "Frisch Markt", "betrag": 800, "kategorie": "Lebensmittel"}])
        # Reaktion: 👍/👎 mit Text, die KI baut sie in ihre Anweisung ein.
        self.assertEqual(anfrage(f"{url}/api/analyse/reaktion", {"kennung": "2026-11", "wert": 5})[0], 400)
        self.assertEqual(anfrage(f"{url}/api/analyse/reaktion", {"kennung": "quatsch", "wert": 1})[0], 400)
        self.assertEqual(anfrage(f"{url}/api/analyse/reaktion", {"kennung": "2026-11", "wert": -1, "text": "Mehr Alltag."})[0], 200)
        for _ in range(100):
            if self.ki.reaktionen()["2026-11"].get("eingearbeitet"):
                break
            time.sleep(0.05)
        r = json.loads(anfrage(f"{url}/api/analyse?k=2026-11")[1])["reaktion"]
        self.assertEqual((r["wert"], r["text"], r["aenderung"]), (-1, "Mehr Alltag.", "Mehr Beispiele aus dem Alltag."))
        system, nutzer = [a for a in FalscheKI.anfragen if a[0].startswith("Du verbesserst")][-1]
        self.assertIn("Monatsbericht", system)
        self.assertIn("👎 zum Bericht 2026-11: Mehr Alltag.", nutzer)
        self.assertIn("Bisherige Anweisung:\n" + self.ki.ANWEISUNG, nutzer)
        self.assertTrue(self.ki.anweisung().startswith("VERBESSERT"))
        self.assertTrue(self.ki.anweisung("gesamt").startswith("Du schreibst das Gesamtfazit"))
        # Die Reaktion geht auch direkt in den nächsten Bericht.
        self.assertIn("👎 Bericht 2026-11: Mehr Alltag.", self.ki.bericht_eingabe("2026-12"))
        # Zurücknehmen
        self.assertEqual(anfrage(f"{url}/api/analyse/reaktion", {"kennung": "2026-11", "wert": 0, "text": ""})[0], 200)
        self.assertNotIn("2026-11", self.ki.reaktionen())
        self.ki.anweisung_speichern("bericht", "")

    def test_gesamtfazit_mit_punkten(self):
        buch.buchen("ausgabe", "2026-11-03", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 800}])
        orig = self.ki.frage
        self.ki.frage = lambda system, nutzer, **k: ('{"fazit": "Alles ruhig.", "punkte": [{"titel": "Einkauf", "art": "spar", '
                                                    '"text": "Frisch dominiert.", "beispiele": [{"datum": "2026-11-03", '
                                                    '"beschreibung": "Frisch Markt"}]}], "achten": ["Snacks", ""]}')
        try:
            self.assertIn("Auffällige Buchungen", self.ki.gesamt_eingabe())
            self.assertIn("Häufigste Händler", self.ki.gesamt_eingabe())
            self.ki.gesamt_erstellen()
        finally:
            self.ki.frage = orig
        g = buch.json_laden(self.ki.GESAMT, {})
        self.assertEqual((g["text"], g["achten"], g["punkte"][0]["art"], g["punkte"][0]["beispiele"][0]["betrag"]),
                         ("Alles ruhig.", ["Snacks"], "spar", 800))

    def test_analyse_gesamtfazit_und_anweisungen(self):
        buch.buchen("ausgabe", "2026-10-03", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 900}])
        buch.buchen("ausgabe", "2026-11-03", "Frisch Markt", GIRO, [{"konto": LEB, "betrag": 800}])
        ausgaben.w_bericht({"monat": "2026-10", "text": "Oktober von Claude", "vorschlaege": []})
        url = starten(budget.Handler)
        a = json.loads(anfrage(f"{url}/api/analyse")[1])
        self.assertEqual((a["gesamt"], a["laeuft"], a["ki"]), ({}, False, True))
        self.assertEqual([w["name"] for w in a["anweisungen"]], ["bericht", "pruefung", "gesamt", "depot"])
        self.assertIn("2026-10", a["monate"])
        m = json.loads(anfrage(f"{url}/api/analyse?k=2026-10")[1])["monat"]
        self.assertEqual((m["claude"]["text"], m["lokal"]["text"]), ("Oktober von Claude", ""))
        self.assertEqual(anfrage(f"{url}/api/analyse?k=quatsch")[0], 400)
        # Gesamtfazit von Hand: bekommt den ganzen Zeitraum, die Monatsfazits und das Vermögen.
        self.assertEqual(anfrage(f"{url}/api/analyse/neu", {"ziel": "gesamt"})[0], 200)
        for _ in range(100):
            if not self.ki.laeuft():
                break
            time.sleep(0.05)
        system, nutzer = FalscheKI.anfragen[-1]
        self.assertTrue(system.endswith(self.ki.GESAMT_FORMAT))
        self.assertIn("Jeder Monat", nutzer)
        self.assertIn("- 2026-10: Oktober von Claude", nutzer)
        self.assertIn("Vermögen:", nutzer)
        self.assertEqual(json.loads(anfrage(f"{url}/api/analyse")[1])["gesamt"]["text"], "GEHEIMGESAMT: läuft.")
        self.assertEqual(anfrage(f"{url}/api/analyse/neu", {"ziel": "2026-13"})[0], 400)
        # Monat von Hand: Monatsbericht, danach Gesamtfazit.
        FalscheKI.anfragen.clear()
        self.assertEqual(anfrage(f"{url}/api/analyse/neu", {"ziel": "2026-10"})[0], 200)
        # Solange einer läuft, kein zweiter.
        self.assertEqual(anfrage(f"{url}/api/analyse/neu", {"ziel": "gesamt"})[0], 400)
        for _ in range(100):
            if not self.ki.laeuft():
                break
            time.sleep(0.05)
        self.assertEqual(len(FalscheKI.anfragen), 3)
        self.assertEqual(budget.bericht("2026-10")["text_lokal"], "GEHEIMFAZIT lokal")
        # Die ganze Anweisung ist änderbar; das Format bleibt dran, leer holt die Vorgabe zurück.
        self.assertEqual(anfrage(f"{url}/api/analyse/anweisung", {"name": "gesamt", "text": "Nur ein Satz."}, "PUT")[0], 200)
        self.assertEqual(anfrage(f"{url}/api/analyse/anweisung", {"name": "bericht", "text": "Sei knapp."}, "PUT")[0], 200)
        self.assertEqual(anfrage(f"{url}/api/analyse/anweisung", {"name": "depot", "text": "Kurz."}, "PUT")[0], 200)
        self.assertEqual(anfrage(f"{url}/api/analyse/anweisung", {"name": "gibtsnicht", "text": "x"}, "PUT")[0], 400)
        self.assertEqual(anfrage(f"{url}/api/analyse/anweisung", {"name": "gesamt", "text": "x" * 9000}, "PUT")[0], 400)
        self.ki.gesamt_erstellen()
        self.assertEqual(FalscheKI.anfragen[-1][0], "Nur ein Satz.\n\n" + self.ki.GESAMT_FORMAT)
        self.ki.bericht_erstellen("2026-10")
        self.assertTrue(FalscheKI.anfragen[-2][0].startswith("Sei knapp.\n\nAntworte nur mit JSON"))
        self.assertIn("Anweisung:\nSei knapp.", FalscheKI.anfragen[-1][0])
        liste = {w["name"]: w for w in self.ki.anweisungen_liste()}
        self.assertTrue(liste["gesamt"]["eigen"] and liste["bericht"]["eigen"])
        self.assertEqual(liste["depot"]["text"], "Kurz.")
        # Das Sparziel und die Hinweise bleiben dabei erhalten.
        anfrage(f"{url}/api/einstellungen", {"ki_hinweise": "Sportverein bleibt."}, "PUT")
        self.assertEqual(anfrage(f"{url}/api/analyse/anweisung", {"name": "gesamt", "text": ""}, "PUT")[0], 200)
        a = json.loads(anfrage(f"{url}/api/analyse")[1])
        self.assertEqual(a["hinweise"], "Sportverein bleibt.")
        liste = {w["name"]: w for w in a["anweisungen"]}
        self.assertEqual((liste["gesamt"]["eigen"], liste["gesamt"]["text"]), (False, self.ki.GESAMT_ANWEISUNG))
        self.assertIn("Sportverein bleibt.", self.ki.gesamt_eingabe())

    def test_neutrale_vorgabe_und_profil(self):
        umsatz = [{"id": "u", "datum": "2026-11-03", "name": "Laden", "zweck": "", "betrag": -500}]
        konten, buchungen = buch.lesen()
        # Ohne Angaben steht nichts über die Person in den Texten; die leere Option der App gilt wie keine.
        buch.json_speichern(TMP / "options.json", {"bericht_anweisung": ""})
        self.assertEqual(self.ki.anweisung(), self.ki.ANWEISUNG)
        self.ki.kategorien_fragen(umsatz, konten, buchungen)
        self.assertNotIn("Angaben zur Person", FalscheKI.anfragen[-1][0])
        self.assertEqual(self.ki.rueckmeldung_zeilen(), [])
        url = starten(budget.Handler)
        self.assertEqual(anfrage(f"{url}/api/einstellungen", {"ki_hinweise": "Kurz."}, "PUT")[0], 200)
        self.assertEqual(anfrage(f"{url}/api/einstellungen", {"ki_profil": "x" * 501}, "PUT")[0], 400)
        self.assertEqual(anfrage(f"{url}/api/einstellungen", {"ki_profil": " Testperson in Teststadt "}, "PUT")[0], 200)
        a = json.loads(anfrage(f"{url}/api/analyse")[1])
        self.assertEqual((a["profil"], a["hinweise"]), ("Testperson in Teststadt", "Kurz."))
        # Mit Angaben gehen sie an Einordnung und Berichte.
        self.ki.kategorien_fragen(umsatz, konten, buchungen)
        self.assertIn("Angaben zur Person: Testperson in Teststadt", FalscheKI.anfragen[-1][0])
        self.assertIn("Angaben zur Person: Testperson in Teststadt", self.ki.bericht_eingabe("2026-11"))
        # Claude kommt nicht daran.
        c = starten(ausgaben.Handler)
        for w in ("kategorien_und_zahlkonten", "ausgaben_lesen", "wiederkehrende_ausgaben"):
            self.assertNotIn("Testperson", anfrage(f"{c}/werkzeug/{w}", {})[1])


class NeuesBuch(unittest.TestCase):
    def setUp(self):
        for f in TMP.iterdir():
            shutil.rmtree(f) if f.is_dir() else f.unlink()

    def test_leeres_buch_mit_startwerten(self):
        url = starten(budget.Handler)
        code, text = anfrage(f"{url}/api/neu", {"giro": "1.234,56", "bargeld": "40"})
        self.assertEqual(code, 200, text)
        konten, buchungen = buch.lesen()
        pfade = {k["pfad"]: k for k in konten.values()}
        for p in ("Aktiva:Girokonto", "Aktiva:Bargeld", "Ausgaben:Lebensmittel", "Einnahmen:Gehalt", "Eigenkapital:Anfangsbestand"):
            self.assertIn(p, pfade)
        stand = budget.stand()
        salden = {k["pfad"]: k["saldo"] for k in stand["konten"]}
        self.assertEqual(salden["Aktiva:Girokonto"], 123456)
        self.assertEqual(salden["Aktiva:Bargeld"], 4000)
        self.assertEqual(len(buchungen), 1)
        # Danach läuft alles wie gewohnt; ein zweites Anlegen überschreibt nichts.
        self.assertEqual(anfrage(f"{url}/api/neu", {})[0], 400)
        buch.buchen("ausgabe", "2026-11-01", "Bäcker", pfade["Aktiva:Bargeld"]["id"],
                    [{"konto": pfade["Ausgaben:Lebensmittel"]["id"], "betrag": 350}])
        self.assertEqual(budget.bericht("2026-11")["gesamt"], 350)

    def test_leeres_buch_ohne_startwerte(self):
        buch.neu_anlegen()
        self.assertEqual(buch.lesen()[1], [])


class Desktop(Basis):
    desktop = True

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(Path(__file__).with_name("desktop")))
        import budget_desktop
        self.d = budget_desktop
        self.d.DesktopHandler.token = "t" * 40
        self.url = starten(self.d.DesktopHandler)

    def test_ohne_keks_kein_zugriff(self):
        self.assertEqual(anfrage(f"{self.url}/api/stand")[0], 403)
        self.assertEqual(anfrage(f"{self.url}/")[0], 403)
        self.assertEqual(anfrage(f"{self.url}/start?t=falsch")[0], 403)

    def test_start_setzt_keks_und_panel_ohne_bank(self):
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        with opener.open(f"{self.url}/start?t={'t' * 40}") as r:
            panel = r.read().decode()
        self.assertIn("#bankReiter { display: none; }", panel)
        self.assertIn("Sie bleibt auf diesem Rechner.", panel)
        self.assertIn('data-t="jahr"', panel)
        self.assertNotIn("Claude bekommt", panel)
        with opener.open(f"{self.url}/api/stand") as r:
            self.assertEqual(r.status, 200)
        req = urllib.request.Request(f"{self.url}/api/stand", headers={"Cookie": "budget_sitzung=falsch"})
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(req)


class ClaudeDesktop(Basis):
    desktop = True

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(Path(__file__).with_name("desktop")))
        import claude_mcp
        self.c = claude_mcp
        self.konfig = TMP / "Claude" / "claude_desktop_config.json"
        self.konfig.parent.mkdir()
        self.konfig.write_text(json.dumps({"mcpServers": {"anderer": {"command": "x"}}, "sonst": 1}))
        self.alt = claude_mcp.claude_konfigurationen
        claude_mcp.claude_konfigurationen = lambda: [self.konfig]

    def tearDown(self):
        self.c.claude_konfigurationen = self.alt

    def rpc(self, schluessel, methode, params=None, kennung=1):
        return self.c.bearbeiten({"jsonrpc": "2.0", "id": kennung, "method": methode, "params": params or {}}, schluessel)

    def aufruf(self, schluessel, name, argumente=None):
        r = self.rpc(schluessel, "tools/call", {"name": name, "arguments": argumente or {}})["result"]
        return r["isError"], r["content"][0]["text"]

    def test_ohne_anmeldung_nur_hinweis(self):
        init = self.rpc("", "initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        namen = {w["name"] for w in self.rpc("", "tools/list")["result"]["tools"]}
        self.assertIn("ausgabe_vorschlagen", namen)
        self.assertNotIn("bank_einreichen", namen)
        fehler, text = self.aufruf("irgendwas", "kategorien_und_zahlkonten")
        self.assertTrue(fehler)
        self.assertIn("nicht mit Claude verbunden", text)
        self.assertIsNone(self.c.bearbeiten({"jsonrpc": "2.0", "method": "notifications/initialized"}, ""))

    def test_anmelden_buchen_abmelden(self):
        s = self.c.anmelden()
        eintrag = json.loads(self.konfig.read_text())
        self.assertEqual(eintrag["sonst"], 1)
        self.assertIn("anderer", eintrag["mcpServers"])
        args = eintrag["mcpServers"]["budget"]["args"]
        schluessel = args[args.index("--schluessel") + 1]
        self.assertTrue(s["angemeldet"])
        fehler, text = self.aufruf(schluessel, "kategorien_und_zahlkonten")
        self.assertFalse(fehler, text)
        self.assertNotIn("GEHEIMDEPOT", text)  # Einnahmekategorien dürfen mit Namen drin sein, das Depot nicht
        fehler, text = self.aufruf(schluessel, "ausgabe_vorschlagen", {
            "datum": "2026-11-02", "beschreibung": "Frisch", "zahlkonto": "Girokonto", "bonsumme": 4.5,
            "positionen": [{"kategorie": "Lebensmittel", "betrag": "4,50", "memo": "Brot"}]})
        self.assertFalse(fehler, text)
        vid = json.loads(text)["vorschlag_id"]
        self.assertEqual(buch.ausgabezeilen("2026-11-02", "2026-11-02"), [])
        fehler, text = self.aufruf(schluessel, "ausgabe_bestaetigen", {"vorschlag_id": vid})
        self.assertFalse(fehler, text)
        self.assertEqual(buch.ausgabezeilen("2026-11-02", "2026-11-02")[0]["gesamt"], 450)
        fehler, text = self.aufruf(schluessel, "ausgabe_vorschlagen", {"datum": "2026-11-02", "beschreibung": "x",
                                                                       "zahlkonto": "Girokonto", "positionen": []})
        self.assertTrue(fehler)
        self.c.abmelden()
        self.assertNotIn("budget", json.loads(self.konfig.read_text())["mcpServers"])
        self.assertTrue(self.aufruf(schluessel, "kategorien_und_zahlkonten")[0])

    def test_stdio_dienst(self):
        import subprocess
        self.c.anmelden()
        args = json.loads(self.konfig.read_text())["mcpServers"]["budget"]["args"]
        befehl = [sys.executable, str(Path(__file__).with_name("desktop") / "budget_desktop.py"), *args[1:]]
        eingabe = "\n".join(json.dumps(n) for n in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "monatsauswertung", "arguments": {"monat": "2026-10"}}})) + "\n"
        r = subprocess.run(befehl, input=eingabe.encode(), capture_output=True, timeout=30,
                           env={**os.environ, "BUDGET_DATA": str(TMP), "BUDGET_TRESOR": "0"})
        zeilen = [json.loads(z) for z in r.stdout.decode().splitlines()]
        self.assertEqual([z["id"] for z in zeilen], [1, 2], r.stderr.decode())
        self.assertFalse(zeilen[1]["result"]["isError"], zeilen[1])

    def test_sperre_ueber_prozesse(self):
        import subprocess
        code = ("import os,sys,time; sys.path.insert(0, sys.argv[1]); import buch\n"
                "with buch.lock:\n    print('drin', flush=True); time.sleep(1.5)")
        p = subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).parent)], stdout=subprocess.PIPE,
                             env={**os.environ, "BUDGET_DATA": str(TMP)})
        self.assertEqual(p.stdout.readline().strip(), b"drin")
        start = time.monotonic()
        with buch.lock:
            gewartet = time.monotonic() - start
        p.wait()
        p.stdout.close()
        self.assertGreater(gewartet, 0.8)





@unittest.skipUnless(MIT_KRYPTO, "cryptography fehlt (nur das Desktop-Programm verschlüsselt)")
class Verschluesselung(Basis):
    desktop = True

    def tearDown(self):
        tresor.aktiv = False
        tresor.sperren()

    def test_alles_verschluesselt_und_gesperrt_unlesbar(self):
        import tresor as t
        budget.json_speichern(budget.EINSTELLUNGEN, {"sparziel": 100})
        schluessel = t.neuer_schluessel()
        t.aktiv = True
        t.entsperren_mit(schluessel, buch.DATA)
        self.assertGreaterEqual(t.alles_verschluesseln(buch.DATA), 2)
        roh = buch.BUCH.read_bytes()
        self.assertTrue(t.verschluesselt(roh))
        self.assertNotIn(b"GEHEIM", roh)
        self.assertNotIn(b"sparziel", budget.EINSTELLUNGEN.read_bytes())
        # Entsperrt: Buchen und Lesen wie immer, auch alte Versionen landen verschlüsselt.
        buch.buchen("ausgabe", "2026-11-03", "LADEN", GIRO, [{"konto": LEB, "betrag": 1050}])
        self.assertEqual(budget.monat("2026-11")["ausgaben"], 1050)
        for v in buch.VERSIONEN.glob("*.gnucash"):
            self.assertTrue(t.verschluesselt(v.read_bytes()))
        # Gesperrt: weder lesen noch schreiben, auch nicht als Klartext.
        t.sperren()
        with self.assertRaises(t.Gesperrt):
            buch.lesen()
        with self.assertRaises(t.Gesperrt):
            budget.json_speichern(budget.EINSTELLUNGEN, {"x": 1})
        self.assertEqual(budget.design()["design"], budget.DESIGN_STANDARD)
        # Falscher Schlüssel passt nicht, der richtige (auch als Text) schon.
        with self.assertRaises(t.Gesperrt):
            t.entsperren_mit(t.neuer_schluessel(), buch.DATA)
        t.entsperren_mit(t.aus_text(t.als_text(schluessel)), buch.DATA)
        self.assertEqual(json.loads(t.lesen(budget.EINSTELLUNGEN))["sparziel"], 100)

    def test_gesperrt_gibt_423(self):
        import tresor as t
        t.aktiv = True
        t.entsperren_mit(t.neuer_schluessel(), buch.DATA)
        t.alles_verschluesseln(buch.DATA)
        t.sperren()
        basis = starten(budget.Handler)
        code, _ = anfrage(f"{basis}/api/stand")
        self.assertEqual(code, 423)
        code, text = anfrage(f"{basis}/")
        self.assertEqual(code, 200)

    def test_klartext_dateien_bleiben_lesbar(self):
        import tresor as t
        t.aktiv = True
        t.entsperren_mit(t.neuer_schluessel(), buch.DATA)
        budget.json_speichern(buch.DATA / "instanz.json", {"port": 1})
        t.alles_verschluesseln(buch.DATA)
        self.assertEqual(json.loads((buch.DATA / "instanz.json").read_text()), {"port": 1})

    def test_schluessel_muss_zu_allen_dateien_passen(self):
        # Buch aus einem Backup im Klartext, Einstellungen noch verschlüsselt: ein fremder Schlüssel darf nicht gelten.
        import tresor as t
        k = t.neuer_schluessel()
        t.aktiv = True
        t.entsperren_mit(k, buch.DATA)
        budget.json_speichern(budget.EINSTELLUNGEN, {"sparziel": 7})
        t.sperren()
        self.assertTrue(t.daten_verschluesselt(buch.DATA))
        with self.assertRaises(t.Gesperrt):
            t.entsperren_mit(t.neuer_schluessel(), buch.DATA)
        t.entsperren_mit(k, buch.DATA)
        # Reste eines abgebrochenen Schreibens verschwinden, Versionen sind verschlüsselt.
        (TMP / "bank.json.tmp").write_text("KLARTEXT")
        buch.buchen("ausgabe", "2026-11-03", "Laden", GIRO, [{"konto": LEB, "betrag": 100}])
        self.assertTrue(all(t.verschluesselt(v.read_bytes()) for v in buch.VERSIONEN.glob("*.gnucash")))
        t.alles_verschluesseln(buch.DATA)
        self.assertFalse((TMP / "bank.json.tmp").exists())

    def test_claude_bei_gesperrtem_tresor(self):
        import tresor as t
        sys.path.insert(0, str(Path(__file__).with_name("desktop")))
        import claude_mcp
        t.aktiv = True
        t.entsperren_mit(t.neuer_schluessel(), buch.DATA)
        t.alles_verschluesseln(buch.DATA)
        budget.json_speichern(claude_mcp.ANMELDUNG, {"schluessel": "s"})
        t.sperren()

        def falscher_schluessel():
            t.entsperren_mit(t.neuer_schluessel(), buch.DATA)
        alt = claude_mcp.vorab
        try:
            for vorab in (None, lambda: "Gesperrt", falscher_schluessel):
                claude_mcp.vorab = vorab
                fehler, text = claude_mcp.werkzeug_ausfuehren("s", "monatsauswertung", {"monat": "2026-10"})
                self.assertTrue(fehler)
                self.assertNotIn("Lebensmittel", text)
        finally:
            claude_mcp.vorab = alt

    def gesperrt_vorbereiten(self):
        """Echter Desktop-Server mit entsperrtem Tresor; die Uhr lässt sich über _bedient zurückstellen."""
        import budget_desktop as d
        tresor.aktiv = True
        k = tresor.neuer_schluessel()
        tresor.entsperren_mit(k, buch.DATA)
        tresor.alles_verschluesseln(buch.DATA)
        d.bedienung()
        d.DesktopHandler.token = "t" * 40
        url = starten(d.DesktopHandler)
        buch.json_speichern(d.INSTANZ, {"port": int(url.rsplit(":", 1)[1]), "token": "t" * 40})
        alt = tresor.schluesselbund_lesen
        tresor.schluesselbund_lesen = lambda: k
        self.addCleanup(setattr, tresor, "schluesselbund_lesen", alt)
        self.addCleanup(d.bedienung)

        def holen(pfad, bedient=False, daten=None):
            req = urllib.request.Request(url + pfad, data=None if daten is None else json.dumps(daten).encode(),
                                         headers={"Cookie": "budget_sitzung=" + "t" * 40, **({} if bedient is False else {d.BEDIENT: str(bedient)})})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as ex:
                with ex:
                    return ex.code, json.loads(ex.read())
        return d, k, holen

    @staticmethod
    def vorspulen(d, sekunden, uhren=(0, 1)):
        d._bedient = tuple(w - (sekunden if i in uhren else 0) for i, w in enumerate(d._bedient))

    def test_auto_sperre_ohne_bedienung(self):
        d, k, holen = self.gesperrt_vorbereiten()
        self.vorspulen(d, d.SPERRE_NACH - 60)
        self.assertFalse(d.sperren_wenn_abgelaufen())
        self.assertFalse(holen("/api/tresor")[1]["gesperrt"])
        # Claude, Statusfragen und das Neuladen im Hintergrund verlängern nichts, Bedienung schon.
        vorher = d._bedient
        self.assertIsNone(d.mcp_vorab())
        for pfad in ("/api/stand", "/api/puls", "/api/status"):
            self.assertEqual(holen(pfad)[0], 200)
        self.assertEqual(d._bedient, vorher)
        self.assertEqual(holen("/api/puls", bedient=0)[0], 200)
        self.assertNotEqual(d._bedient, vorher)
        # Nach Ablauf sperrt die Wache ganz ohne Anfrage; jede der zwei Uhren reicht (Ruhezustand).
        for uhr in (0, 1):
            d.bedienung()
            self.vorspulen(d, d.SPERRE_NACH + 1, (uhr,))
            self.assertTrue(d.sperren_wenn_abgelaufen())
            self.assertTrue(tresor.gesperrt())
            tresor.entsperren_mit(k, buch.DATA)

    def test_gemeldete_ruhe_verlaengert_nur_bis_zur_eingabe(self):
        d, k, holen = self.gesperrt_vorbereiten()
        # Letzte Eingabe vor 50 s: die Frist läuft ab dieser Eingabe, nicht ab der Anfrage.
        self.vorspulen(d, 300)
        holen("/api/stand", bedient=50)
        self.assertAlmostEqual(time.monotonic() - d._bedient[0], 50, delta=5)
        self.assertAlmostEqual(time.time() - d._bedient[1], 50, delta=5)
        stand = d._bedient
        for wert in (500, -5, "nan", "inf", "x"):  # älter oder Unsinn: ändert nichts
            holen("/api/stand", bedient=wert)
            self.assertEqual(d._bedient, stand, wert)

    def test_echter_dienst_mit_verschluesseltem_ordner(self):
        """Der Claude-Dienst als eigener Prozess: zwei Aufrufe, danach claude.json und Daten heil."""
        import subprocess
        import claude_mcp
        d, k, holen = self.gesperrt_vorbereiten()
        buch.buchen("ausgabe", "2026-11-03", "Laden", GIRO, [{"konto": LEB, "betrag": 1234}])
        budget.json_speichern(claude_mcp.ANMELDUNG, {"schluessel": "s", "seit": "2026-11-01 10:00"})
        tresor.alles_verschluesseln(buch.DATA)
        ordner = tempfile.TemporaryDirectory()
        self.addCleanup(ordner.cleanup)
        datei = Path(ordner.name) / "schluessel"
        datei.write_text(tresor.als_text(k))
        code = ("import sys; sys.argv = ['b', '--mcp', '--schluessel', 's']; sys.path.insert(0, %r)\n"
                "import budget_desktop as b; sys.platform = 'darwin'; b.main()" % str(Path(__file__).with_name("desktop")))
        eingabe = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
            "name": "monatsauswertung", "arguments": {"monat": "2026-11"}}}) + "\n" for i in (1, 2))
        umgebung = {**os.environ, "BUDGET_DATA": str(TMP), "BUDGET_SCHLUESSEL_DATEI": str(datei)}
        umgebung.pop("BUDGET_TRESOR", None)

        def dienst():
            r = subprocess.run([sys.executable, "-B", "-c", code], input=eingabe.encode(), capture_output=True, timeout=60, env=umgebung)
            return [json.loads(z)["result"] for z in r.stdout.decode().splitlines()], r.stderr.decode()
        antworten, fehler = dienst()
        self.assertEqual([a["isError"] for a in antworten], [False, False], fehler)
        self.assertIn("12.34", antworten[1]["content"][0]["text"])
        a = json.loads(claude_mcp.ANMELDUNG.read_text())  # bleibt Klartext, Schlüssel und Datum erhalten
        self.assertEqual((a["schluessel"], a["seit"]), ("s", "2026-11-01 10:00"))
        self.assertTrue(a["zuletzt"])
        self.assertTrue(tresor.verschluesselt(buch.BUCH.read_bytes()))
        # Nach Ablauf der Frist: nur der Hinweis, nichts verändert.
        self.vorspulen(d, d.SPERRE_NACH + 1)
        antworten, fehler = dienst()
        self.assertEqual([a["isError"] for a in antworten], [True, True], fehler)
        self.assertIn("gesperrt", antworten[0]["content"][0]["text"])
        self.assertEqual(json.loads(claude_mcp.ANMELDUNG.read_text()), a)

    def test_claude_und_bedienung_nach_ablauf(self):
        d, k, holen = self.gesperrt_vorbereiten()
        self.vorspulen(d, d.SPERRE_NACH + 1)
        self.assertIn("gesperrt", d.mcp_vorab())  # fragt /api/tresor, das sperrt selbst
        self.assertTrue(tresor.gesperrt())
        # Auch eine Bedienung nach Ablauf öffnet nichts.
        self.assertEqual(holen("/api/stand", bedient=0)[0], 423)
        tresor.entsperren_mit(k, buch.DATA)
        self.assertEqual(holen("/api/stand", bedient=0)[0], 423)
        # Entsperren beginnt die Zeit neu.
        alt = tresor.schluesselbund_schreiben
        tresor.schluesselbund_schreiben = lambda s: None
        self.addCleanup(setattr, tresor, "schluesselbund_schreiben", alt)
        self.assertEqual(holen("/api/tresor/entsperren", daten={"wiederherstellung": tresor.als_text(k)})[0], 200)
        self.assertFalse(d.abgelaufen())
        self.assertEqual(holen("/api/stand")[0], 200)

    def test_sperre_wartet_auf_laufendes_schreiben(self):
        d, k, holen = self.gesperrt_vorbereiten()
        self.vorspulen(d, d.SPERRE_NACH + 1)
        with buch.lock:
            faden = threading.Thread(target=d.sperren_wenn_abgelaufen)
            faden.start()
            time.sleep(0.2)
            self.assertFalse(tresor.gesperrt())
            buch.buchen("ausgabe", "2026-11-03", "Laden", GIRO, [{"konto": LEB, "betrag": 100}])
        faden.join(5)
        self.assertTrue(tresor.gesperrt())
        tresor.entsperren_mit(k, buch.DATA)
        self.assertEqual(budget.monat("2026-11")["ausgaben"], 100)
        # Bedienung während des Wartens hebt die Sperre auf.
        with buch.lock:
            faden = threading.Thread(target=d.sperren_wenn_abgelaufen)
            faden.start()
            time.sleep(0.2)
            d.bedienung()
        faden.join(5)
        self.assertFalse(tresor.gesperrt())

    def test_dienst_vergisst_schluessel_und_falscher_schluessel_meldet(self):
        import claude_mcp
        d, k, holen = self.gesperrt_vorbereiten()
        budget.json_speichern(claude_mcp.ANMELDUNG, {"schluessel": "s"})
        claude_mcp.danach = tresor.sperren
        try:
            self.assertFalse(claude_mcp.werkzeug_ausfuehren("s", "monatsauswertung", {"monat": "2026-10"})[0])
            self.assertTrue(tresor.gesperrt())
        finally:
            claude_mcp.danach = None
        for text in (tresor.als_text(tresor.neuer_schluessel()), "quatsch"):
            code, antwort = holen("/api/tresor/entsperren", daten={"wiederherstellung": text})
            self.assertNotEqual(code, 200)
            self.assertRegex(antwort["fehler"], "passt nicht|kein gültiger")
            self.assertTrue(tresor.gesperrt())

    def test_entsperren_nur_nach_bestaetigung(self):
        import tresor as t
        sys.path.insert(0, str(Path(__file__).with_name("desktop")))
        import budget_desktop as d
        t.aktiv = True
        alt = t.touch_id, t.schluesselbund_lesen
        t.schluesselbund_lesen = lambda: b"x" * 32
        try:
            for antwort in (None, False):  # nicht verfügbar, abgelehnt
                t.touch_id = lambda grund, a=antwort: a
                self.assertEqual(d.tresor_anfrage("/api/tresor/entsperren", {})[0], 401)
                self.assertTrue(t.gesperrt())
        finally:
            t.touch_id, t.schluesselbund_lesen = alt


class CsvDaten(Basis):
    """Import/Export als CSV im GnuCash-Format, auf den Tag genau."""

    def setUp(self):
        super().setUp()
        import csvdaten
        self.c = csvdaten
        self.a = buch.buchen("ausgabe", "2026-11-03", "LADEN; \"Markt\"", GIRO, [{"konto": LEB, "betrag": 1050, "memo": "Brot"}])
        self.b = buch.buchen("ausgabe", "2026-11-04", "Bäcker", GIRO, [{"konto": LEB, "betrag": 320}])
        self.d = buch.buchen("einnahme", "2026-11-30", "Unterstützung", GIRO, [{"konto": EINK, "betrag": 80000}])

    def test_zahlen_und_daten_lesen(self):
        from fractions import Fraction
        self.assertEqual(self.c.zahl_lesen("-1.234,50"), Fraction(-246900, 200))
        self.assertEqual(self.c.zahl_lesen("1234.5"), Fraction(24690, 20))
        self.assertEqual(self.c.zahl_lesen("12,50 €"), Fraction(25, 2))
        self.assertIsNone(self.c.zahl_lesen(""))
        self.assertEqual(self.c.datum_lesen("03.11.2026"), date(2026, 11, 3))
        self.assertEqual(self.c.datum_lesen("2026-11-03"), date(2026, 11, 3))
        self.assertEqual(self.c.datum_lesen("11/03/2026"), date(2026, 11, 3))
        self.assertEqual(self.c.zahl_text(Fraction(-1050, 100)), "-10,50")
        self.assertEqual(self.c.zehner_bruch(Fraction(1, 8)), "125/1000")

    def test_export_tagesgenau_und_wieder_einlesen(self):
        text, n, _ = self.c.exportieren("2026-11-03", "2026-11-04")
        zeilen = text.splitlines()
        self.assertEqual(n, 2)
        self.assertEqual(len(zeilen), 1 + 4)  # Kopf und je zwei Splits
        self.assertTrue(zeilen[0].startswith('"Datum";"BuchungsID";"Nummer";"Beschreibung"'))
        self.assertIn('"03.11.2026";"' + self.a + '"', text)
        self.assertIn('"LADEN; ""Markt"""', text)  # Trennzeichen und Anführungszeichen sauber maskiert
        self.assertNotIn("Unterstützung", text)  # 30.11. liegt außerhalb
        # Dieselbe Datei steht schon komplett im Buch.
        r = self.c.pruefen(text.encode())
        self.assertEqual((r["format"], r["neu"], r["vorhanden"], r["fehler"]), ("gnucash", 0, 2, 0))
        # Eine Buchung löschen: beim Import kommt genau sie zurück, mit ihrer ID, Memo und Betrag.
        buch.loeschen(self.a)
        r = self.c.importieren(text.encode())
        self.assertEqual((r["gebucht"], r["vorhanden"]), (1, 1))
        _, liste = buch.lesen()
        zurueck = next(b for b in liste if b["id"] == self.a)
        self.assertEqual((zurueck["datum"], zurueck["beschreibung"]), ("2026-11-03", 'LADEN; "Markt"'))
        self.assertEqual(sorted((s["konto"], s["betrag"], s["memo"]) for s in zurueck["splits"]),
                         sorted([(LEB, 1050, "Brot"), (GIRO, -1050, "")]))
        self.assertEqual(self.c.importieren(text.encode())["gebucht"], 0)  # zweimal importieren bucht nichts doppelt
        # Ohne Buchungs-ID (z. B. von Hand gebaut): Zeilen mit gleichen Angaben werden eine Buchung, solange sie
        # noch nicht aufgeht; zwei gleiche, je für sich aufgehende Buchungen bleiben getrennt.
        ohne = "\n".join([zeilen[0]] + [z.replace(f'"{self.b}"', '""').replace("04.11.2026", "07.11.2026")
                                        for z in zeilen[1:] if self.b in z] * 2) + "\n"
        r = self.c.pruefen(ohne.encode())
        self.assertEqual((r["neu"], r["fehler"]), (2, 0))

    def test_einfaches_format_wie_gnucash_import(self):
        datei = ("Datum;Beschreibung;Notiz;Konto;Gegenkonto;Betrag\n"
                 "2026-11-03;LADEN;;Aktiva:Girokonto;Ausgaben:Lebensmittel;-10,50\n"      # steht schon drin
                 "2026-11-05;Imbiss;Karte;Aktiva:Girokonto;Ausgaben:Lebensmittel;-4,20\n"
                 "2026-11-05;Imbiss;Karte;Aktiva:Girokonto;Ausgaben:Lebensmittel;-4,20\n"  # zweimal am selben Tag: beides neu
                 "2026-11-06;Kino;;Aktiva:Girokonto;Ausgaben:Freizeit;-9,00\n"           # Kategorie fehlt im Buch
                 "2026-12-01;Später;;Aktiva:Girokonto;Ausgaben:Lebensmittel;-1,00\n").encode("utf-8")
        r = self.c.pruefen(datei, "2026-11-01", "2026-11-30")
        self.assertEqual((r["format"], r["neu"], r["vorhanden"], r["fehler"], r["ausserhalb"]), ("einfach", 2, 1, 1, 1))
        self.assertIn("Ausgaben:Freizeit", next(x for x in r["liste"] if x["status"] == "fehler")["grund"])
        self.assertEqual(self.c.importieren(datei, "2026-11-01", "2026-11-30")["gebucht"], 2)
        _, liste = buch.lesen()
        imbiss = [b for b in liste if b["beschreibung"] == "Imbiss"]
        self.assertEqual([s["betrag"] for s in imbiss[0]["splits"]], [-420, 420])
        self.assertEqual(len(imbiss), 2)
        # Und das einfache Format exportiert genau so zurück (Betrag aus Sicht des Girokontos).
        text, n, _ = self.c.exportieren("2026-11-05", "2026-11-05", "einfach", "iso")
        self.assertEqual(text.splitlines(), ["Datum;Beschreibung;Notiz;Konto;Gegenkonto;Betrag"]
                         + ["2026-11-05;Imbiss;Karte;Aktiva:Girokonto;Ausgaben:Lebensmittel;-4,20"] * 2)

    def test_uneindeutiger_betrag(self):
        for text in ("1.500", "-1,500 €"):
            datei = f"Datum;Beschreibung;Konto;Gegenkonto;Betrag\n2026-11-05;x;Aktiva:Girokonto;Ausgaben:Lebensmittel;{text}\n"
            self.assertEqual(self.c.importieren(datei.encode())["gebucht"], 0)
        datei = "Datum;Beschreibung;Konto;Gegenkonto;Betrag\n2026-11-05;x;Aktiva:Girokonto;Ausgaben:Lebensmittel;-1.500,00\n"
        self.assertEqual(self.c.importieren(datei.encode())["gebucht"], 1)

    def test_loeschen_laesst_anfangsbestand_und_sichert_version(self):
        vorher = buch.BUCH.read_bytes()
        v = self.c.loeschen_vorschau("2026-01-01", "2026-12-31")
        self.assertEqual((v["anzahl"], v["eroeffnung_bleibt"]), (3, 1))
        self.c.loeschen("2026-01-01", "2026-12-31", v["anzahl"])
        self.assertEqual([b["beschreibung"] for b in buch.lesen()[1]], ["GEHEIMSTART"])
        self.assertEqual(sorted(buch.VERSIONEN.glob("*.gnucash"))[-1].read_bytes(), vorher)

    def test_fehlerhafte_dateien(self):
        with self.assertRaises(buch.BuchFehler):
            self.c.pruefen(b"a;b;c\n1;2;3\n")
        with self.assertRaises(buch.BuchFehler):
            self.c.exportieren("2026-12-01", "2026-11-01")
        # Geht nicht auf: wird gemeldet, nicht gebucht.
        text, _, _ = self.c.exportieren("2026-11-04", "2026-11-04")
        kaputt = text.replace('"-3,20"', '"-3,00"')
        buch.loeschen(self.b)
        r = self.c.pruefen(kaputt.encode())
        self.assertEqual((r["neu"], r["fehler"]), (0, 1))
        self.assertEqual(self.c.importieren(kaputt.encode())["gebucht"], 0)

    def test_schnittstelle(self):
        url = starten(budget.Handler)
        code, text = anfrage(f"{url}/api/daten/export?von=2026-11-01&bis=2026-11-30&format=einfach&datum=de")
        self.assertEqual(code, 200)
        self.assertEqual(len(text.splitlines()), 4)
        self.assertEqual(json.loads(anfrage(f"{url}/api/daten/zaehlen?von=2026-11-04&bis=2026-11-30")[1])["anzahl"], 2)
        req = urllib.request.Request(f"{url}/api/daten/pruefen?von=&bis=", data=text.encode(), method="POST")
        with urllib.request.urlopen(req) as r:
            self.assertEqual(json.loads(r.read())["vorhanden"], 3)

    def test_zeitraum_loeschen(self):
        v = self.c.loeschen_vorschau("2026-11-04", "2026-11-30")
        self.assertEqual((v["anzahl"], v["ausgaben"], v["einnahmen"]), (2, 1, 1))
        with self.assertRaises(buch.BuchFehler):  # Anzahl passt nicht zur Vorschau: nichts passiert
            self.c.loeschen("2026-11-04", "2026-11-30", 3)
        with self.assertRaises(buch.BuchFehler):
            self.c.loeschen_vorschau("", "2026-11-30")
        url = starten(budget.Handler)
        self.assertEqual(json.loads(anfrage(f"{url}/api/daten/loeschen?von=2026-11-04&bis=2026-11-30")[1])["anzahl"], 2)
        req = urllib.request.Request(f"{url}/api/daten/loeschen", method="POST",
                                     data=json.dumps({"von": "2026-11-04", "bis": "2026-11-30", "anzahl": 2}).encode())
        with urllib.request.urlopen(req) as r:
            self.assertEqual(json.loads(r.read())["geloescht"], 2)
        _, liste = buch.lesen()
        self.assertEqual([b["id"] for b in liste if b["id"] in (self.a, self.b, self.d)], [self.a])
        self.assertIn('cd:type="transaction">' + str(len(liste)) + "<", buch.buch_text())


if __name__ == "__main__":
    try:
        unittest.main(verbosity=1, exit=False)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
