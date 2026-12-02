"""Welche KI welche Aufgabe macht, was sie dafür bekommt und wie die Anfrage hinausgeht.

Ohne Einstellung gilt: alles mit der lokalen KI (App „KI (colibri)“), ohne sie ist alles aus. Einstellbar ist je Aufgabe ein
Anbieter: lokal, Claude (Anthropic-API), ein eigener OpenAI-kompatibler Dienst (Ollama, LM Studio …) oder aus; den Monatsbericht
kann außerdem Claude selbst über die vorhandene Anbindung einreichen (claude_mcp, dafür fragt die App nichts).

- Claude und jeder fremde Dienst bekommen nur Ausgaben und Kategorien; jede weitere Datenart braucht eine eigene Freigabe.
- Als lokal gilt ein eigener Dienst nur, wenn alle Adressen seines Namens im eigenen Rechner oder Netz liegen. Geprüft wird
  bei jeder Anfrage, verbunden wird genau mit der geprüften Adresse. Weiterleitungen und Proxys werden nicht benutzt.
- Schlüssel stehen in einer eigenen Datei (Rechte 600, im Desktop-Programm mit Tresor verschlüsselt) und kommen nie zurück.
- Es gibt keinen Ausweich-Anbieter: Geht eine Anfrage schief, bleibt es beim Fehler.
"""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.parse
from dataclasses import dataclass

import buch
from buch import BuchFehler, DATA, json_laden, json_speichern, lock

EINSTELLUNGEN = DATA / "einstellungen.json"
SCHLUESSEL = DATA / "ki_schluessel.json"
GESENDET = DATA / "ki_gesendet.json"  # die letzten Anfragen an Claude und eigene Dienste, zum Ansehen
MAX_GESENDET = 10
MAX_ANTWORT = 4 * 1024 * 1024
CLAUDE_URL = "https://api.anthropic.com"
CLAUDE_MODELL = "claude-opus-5-5"
EIGENE_NETZE = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]

FUNKTIONEN = {"bericht": "Monatsbericht", "gesamt": "Gesamtfazit", "depot": "Depot-Update", "tipp": "Tagestipp",
              "bank": "Bankumsätze einordnen", "verbessern": "Anweisung verbessern"}
ANBIETER = ("aus", "lokal", "claude", "eigen", "claude_mcp")
STARTARTEN = ("auto", "knopf", "aus")
DIENSTE = ("claude", "eigen")  # haben Schlüssel und Freigaben
# Was über Ausgaben und Kategorien hinausgeht; jede Art einzeln, Vorgabe aus.
DATENARTEN = {
    "einnahmen": "Einnahmen und Sparquote",
    "salden": "Kontostände und Vermögen",
    "sparziel": "Sparziel",
    "depot": "Depot, Positionen und was als gespart zählt",
    "person": "„Über dich“, Hinweise, Rückmeldungen und eigene Anweisungen",
    "berichte": "frühere Berichte (dort können alle Zahlen stehen)",
    "bank": "Bankumsätze mit Empfänger und Zweck",
}
ALLES = frozenset(DATENARTEN)
NOETIG = {"depot": "depot", "verbessern": "person", "bank": "bank"}  # ohne diese Freigabe geht die Aufgabe nicht


class KIFehler(OSError):
    pass


@dataclass(frozen=True)
class Plan:
    """Womit eine Aufgabe läuft. Ändert sich daran etwas, bevor die Anfrage hinausgeht, wird sie nicht gesendet."""
    funktion: str
    anbieter: str = "lokal"
    fremd: bool = False
    frei: frozenset = ALLES
    modell: str = ""
    adresse: str = ""

    @property
    def name(self):
        return {"claude": "Claude (API)", "eigen": "Eigener Dienst"}.get(self.anbieter, "")


def lokal_da():
    import lokal_ki  # erst hier: lokal_ki importiert dieses Modul
    return bool(lokal_ki.URL)


# ---------- Einstellungen ----------

def _wahl(wert, erlaubt, vorgabe):
    return wert if isinstance(wert, str) and wert in erlaubt else vorgabe


def _text(wert, muster):
    return wert if isinstance(wert, str) and re.fullmatch(muster, wert) else ""


MODELL = r"[\w.:/@+-]{1,100}"


def _adresse(wert):
    """Geprüfte Adresse ohne Schrägstrich am Ende; leer, wenn sie nicht passt."""
    if not isinstance(wert, str) or len(wert) > 300 or not re.fullmatch(r"[\x21-\x7e]+", wert):
        return ""
    try:
        t = urllib.parse.urlsplit(wert)
        port = t.port
    except ValueError:
        return ""
    if t.scheme not in ("http", "https") or not t.hostname or t.username is not None or t.password is not None \
            or t.query or t.fragment or port == 0:
        return ""
    return wert.rstrip("/")


def einstellungen(e=None):
    """Alle KI-Einstellungen mit Vorgaben; Unlesbares fällt auf die Vorgabe zurück."""
    roh = (json_laden(EINSTELLUNGEN, {}) if e is None else e).get("ki_einstellungen")
    roh = roh if isinstance(roh, dict) else {}

    def ein(name):
        return roh[name] if isinstance(roh.get(name), dict) else {}
    aus = {"ausgeblendet": roh.get("ausgeblendet") is True, "anbieter": _wahl(roh.get("anbieter"), ANBIETER, "lokal"),
           "funktionen": {}, "claude": {"modell": _text(ein("claude").get("modell"), MODELL) or CLAUDE_MODELL},
           "eigen": {"adresse": _adresse(ein("eigen").get("adresse")), "modell": _text(ein("eigen").get("modell"), MODELL)},
           "freigabe": {}}
    for f in FUNKTIONEN:
        x = ein("funktionen").get(f)
        x = x if isinstance(x, dict) else {}
        aus["funktionen"][f] = {"anbieter": _wahl(x.get("anbieter"), (*ANBIETER, "standard"), "standard"),
                                "start": _wahl(x.get("start"), STARTARTEN, "auto"), "zeigen": x.get("zeigen") is not False}
    for d in DIENSTE:
        x = ein("freigabe").get(d)
        aus["freigabe"][d] = {a: isinstance(x, dict) and x.get(a) is True for a in DATENARTEN}
    return aus


def eingestellt():
    """Ob überhaupt etwas eingestellt ist; sonst verhält sich alles genau wie ohne diese Einstellungen."""
    return isinstance(json_laden(EINSTELLUNGEN, {}).get("ki_einstellungen"), dict)


def speichern(neu):
    """Übernimmt die genannten Teile; Unbekanntes oder Ungültiges wird abgelehnt."""
    if not isinstance(neu, dict) or not neu or not set(neu) <= {"ausgeblendet", "anbieter", "funktionen", "claude", "eigen", "freigabe"}:
        raise BuchFehler("Ungültige KI-Einstellung")

    def pruefen(ok, text="Ungültige KI-Einstellung"):
        if not ok:
            raise BuchFehler(text)
    with lock:
        e = json_laden(EINSTELLUNGEN, {})
        alt = einstellungen(e)
        ziel = json.loads(json.dumps(alt))
        if "ausgeblendet" in neu:
            pruefen(isinstance(neu["ausgeblendet"], bool))
            ziel["ausgeblendet"] = neu["ausgeblendet"]
        if "anbieter" in neu:
            pruefen(isinstance(neu["anbieter"], str) and neu["anbieter"] in ANBIETER)
            ziel["anbieter"] = neu["anbieter"]
        for f, x in _teile(neu, "funktionen", FUNKTIONEN).items():
            pruefen(isinstance(x, dict) and set(x) <= {"anbieter", "start", "zeigen"})
            for k, v in x.items():
                erlaubt = {"anbieter": (*ANBIETER, "standard"), "start": STARTARTEN}.get(k)
                pruefen(isinstance(v, bool) if k == "zeigen" else isinstance(v, str) and v in erlaubt)
                pruefen(k != "anbieter" or v != "claude_mcp" or f == "bericht", "Über die Claude-Anbindung geht nur der Monatsbericht")
                ziel["funktionen"][f][k] = v
        if "claude" in neu:
            x = _teile(neu, "claude", ("modell",))
            pruefen(_text(x.get("modell"), MODELL), "Modellname passt nicht")
            ziel["claude"]["modell"] = x["modell"]
        x = _teile(neu, "eigen", ("adresse", "modell"))
        if "adresse" in x:
            pruefen(x["adresse"] == "" or _adresse(x["adresse"]), "Adresse passt nicht (http://… oder https://…, ohne Zugangsdaten)")
            ziel["eigen"]["adresse"] = _adresse(x["adresse"])
        if "modell" in x:
            pruefen(x["modell"] == "" or _text(x["modell"], MODELL), "Modellname passt nicht")
            ziel["eigen"]["modell"] = x["modell"]
        for d, arten in _teile(neu, "freigabe", DIENSTE).items():
            pruefen(isinstance(arten, dict) and all(a in DATENARTEN and isinstance(v, bool) for a, v in arten.items()))
            ziel["freigabe"][d].update(arten)
        if _ursprung(alt["eigen"]["adresse"]) != _ursprung(ziel["eigen"]["adresse"]):
            # Schlüssel und Freigaben galten dem alten Dienst, nie dem neuen.
            schluessel_setzen("eigen", None)
            ziel["freigabe"]["eigen"] = {a: False for a in DATENARTEN}
        e["ki_einstellungen"] = ziel
        json_speichern(EINSTELLUNGEN, e)


def _teile(neu, name, erlaubt):
    x = neu.get(name, {})
    if not isinstance(x, dict) or not set(x) <= set(erlaubt):
        raise BuchFehler("Ungültige KI-Einstellung")
    return x


def _ursprung(adresse):
    if not adresse:
        return ""
    t = urllib.parse.urlsplit(adresse)
    return t.scheme, t.hostname, t.port or {"http": 80, "https": 443}[t.scheme]


def schluessel_setzen(dienst, wert):
    """None löscht. Der Wert wird nie zurückgegeben."""
    if dienst not in DIENSTE:
        raise BuchFehler("Unbekannter Dienst")
    if wert is not None and (not isinstance(wert, str) or not re.fullmatch(r"[\x21-\x7e]{8,400}", wert)):
        raise BuchFehler("Der Schlüssel hat nicht das richtige Format")
    with lock:
        alt = json_laden(SCHLUESSEL, {})
        alle = {k: v for k, v in alt.items() if k != dienst}
        if wert is not None:
            alle[dienst] = wert
        if alle != alt:
            buch.datei_schreiben(SCHLUESSEL, json.dumps(alle).encode(), nur_ich=True)


def _schluessel(dienst):
    return json_laden(SCHLUESSEL, {}).get(dienst) or ""


# ---------- Wer macht was ----------

def lage(adresse):
    """„lokal“, „fremd“ oder „unbekannt“ (Name lässt sich nicht auflösen; gilt wie fremd)."""
    try:
        return "lokal" if all(_eigen(ip) for ip in _aufloesen(adresse)) else "fremd"
    except KIFehler:
        return "unbekannt"


def _aufloesen(adresse):
    t = urllib.parse.urlsplit(adresse)
    try:
        treffer = socket.getaddrinfo(t.hostname, t.port or {"http": 80, "https": 443}[t.scheme], type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise KIFehler("KI: Adresse nicht gefunden") from None
    ips = list(dict.fromkeys(x[4][0].split("%")[0] for x in treffer))
    if not ips:
        raise KIFehler("KI: Adresse nicht gefunden")
    return ips


def _eigen(ip):
    ip = ipaddress.ip_address(ip)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip.version == n.version and ip in n for n in EIGENE_NETZE)


def anbieter_von(funktion, e):
    a = e["funktionen"][funktion]["anbieter"]
    a = e["anbieter"] if a == "standard" else a
    return "aus" if a == "claude_mcp" and funktion != "bericht" else a


def grund(funktion, e=None):
    """Warum die App diese Aufgabe gerade nicht selbst macht; leer, wenn sie geht."""
    e = e or einstellungen()
    if e["ausgeblendet"]:
        return "KI ist ganz ausgeblendet"
    a = anbieter_von(funktion, e)
    if a == "aus" or e["funktionen"][funktion]["start"] == "aus":
        return "ausgeschaltet"
    if a == "claude_mcp":
        return "Claude reicht den Bericht selbst über die vorhandene Anbindung ein"
    if a == "lokal":
        return "" if lokal_da() else "keine lokale KI vorhanden"
    if a == "claude" and not _schluessel("claude"):
        return "Schlüssel für Claude fehlt"
    if a == "eigen" and not (e["eigen"]["adresse"] and e["eigen"]["modell"]):
        return "Adresse oder Modell des eigenen Dienstes fehlt"
    art = NOETIG.get(funktion)
    if art and not e["freigabe"][a][art] and (a == "claude" or lage(e["eigen"]["adresse"]) != "lokal"):
        return f"braucht die Freigabe: {DATENARTEN[art]}"
    return ""


def plan(funktion):
    """Plan für die Aufgabe oder None, wenn sie nicht geht."""
    e = einstellungen()
    if grund(funktion, e):
        return None
    a = anbieter_von(funktion, e)
    if a == "lokal":
        return Plan(funktion)
    if a == "claude":
        return Plan(funktion, a, True, _frei(e, a), e["claude"]["modell"], CLAUDE_URL)
    fremd = lage(e["eigen"]["adresse"]) != "lokal"
    return Plan(funktion, a, fremd, _frei(e, a) if fremd else ALLES, e["eigen"]["modell"], e["eigen"]["adresse"])


def _frei(e, dienst):
    return frozenset(a for a, v in e["freigabe"][dienst].items() if v)


def von_selbst(funktion):
    """Ob die Aufgabe ohne Knopfdruck laufen darf."""
    e = einstellungen()
    return e["funktionen"][funktion]["start"] == "auto" and not grund(funktion, e)


def zeigen(funktion):
    e = einstellungen()
    return not e["ausgeblendet"] and e["funktionen"][funktion]["zeigen"]


def stand():
    """Für Einstellungen → KI, ohne Schlüssel."""
    e = einstellungen()
    da = json_laden(SCHLUESSEL, {})
    return {**e, "lokal_da": lokal_da(), "schluessel": {d: bool(da.get(d)) for d in DIENSTE}, "namen": FUNKTIONEN,
            "datenarten": DATENARTEN, "noetig": NOETIG, "gruende": {f: grund(f, e) for f in FUNKTIONEN},
            "eigen_lage": lage(e["eigen"]["adresse"]) if e["eigen"]["adresse"] else "", "claude_vorgabe": CLAUDE_MODELL}


# ---------- Anfragen ----------

class _Verbindung(http.client.HTTPConnection):
    """Verbindet mit genau der geprüften IP; Name und Zertifikat gehören weiter zum Host."""

    def __init__(self, ip, host, port, sicher, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip, self._sicher = ip, sicher

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), min(self.timeout, 15))
        self.sock.settimeout(self.timeout)
        if self._sicher:
            self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)


def _post(adresse, pfad, kopf, koerper, timeout, nur_lokal):
    """POST ohne Weiterleitung und ohne Proxy. Fehlertexte enthalten nie Antwort, Schlüssel oder Daten."""
    t = urllib.parse.urlsplit(adresse)
    ips = _aufloesen(adresse)
    eigen = all(_eigen(ip) for ip in ips)
    if nur_lokal and not eigen:
        raise KIFehler("KI: Der Dienst liegt nicht mehr im eigenen Netz, nichts gesendet")
    if not eigen and t.scheme != "https":
        raise KIFehler("KI: Ein fremder Dienst braucht https, nichts gesendet")
    ende = time.monotonic() + timeout
    v = _Verbindung(ips[0], t.hostname, t.port or {"http": 80, "https": 443}[t.scheme], t.scheme == "https", timeout)
    try:
        v.request("POST", t.path.rstrip("/") + pfad, json.dumps(koerper).encode(), {"Content-Type": "application/json", **kopf})
        antwort = v.getresponse()
        if 300 <= antwort.status < 400:
            raise KIFehler("KI: Der Dienst leitet weiter, dem wird nicht gefolgt")
        if antwort.status != 200:
            raise KIFehler({401: "KI: Schlüssel abgelehnt", 403: "KI: Zugriff verweigert", 404: "KI: Adresse oder Modell nicht gefunden",
                            429: "KI: zu viele Anfragen oder Guthaben verbraucht"}.get(
                antwort.status, f"KI: Der Dienst antwortet mit Fehler {antwort.status}"))
        roh = b""
        while True:
            rest = ende - time.monotonic()
            if rest <= 0:
                raise TimeoutError
            if v.sock:
                v.sock.settimeout(rest)
            stueck = antwort.read1(65536)
            if not stueck:
                break
            roh += stueck
            if len(roh) > MAX_ANTWORT:
                raise KIFehler("KI: Antwort zu groß")
        return json.loads(roh)
    except KIFehler:
        raise
    except TimeoutError:
        raise KIFehler("KI: Zeitlimit überschritten") from None
    except ssl.SSLError:
        raise KIFehler("KI: Verschlüsselte Verbindung nicht möglich (Zertifikat)") from None
    except (OSError, http.client.HTTPException):
        raise KIFehler("KI: Dienst nicht erreichbar") from None
    except ValueError:
        raise KIFehler("KI: unerwartete Antwort") from None
    finally:
        v.close()


def _claude(adresse, modell, system, nutzer, max_tokens, timeout):
    """Anthropic Messages API. Ohne temperature und thinking: Beides nehmen nicht alle Modelle an, das Denken regelt das Modell."""
    koerper = {"model": modell, "max_tokens": max_tokens, "messages": [{"role": "user", "content": nutzer}]}
    if system:
        koerper["system"] = system
    d = _post(adresse, "/v1/messages", {"x-api-key": _schluessel("claude"), "anthropic-version": "2023-06-01"}, koerper, timeout, False)
    try:
        if d["stop_reason"] == "refusal":
            raise KIFehler("KI: Claude hat die Anfrage abgelehnt")
        if d["stop_reason"] == "max_tokens":
            raise KIFehler("KI: Antwort abgeschnitten")
        return "".join(b["text"] for b in d["content"] if b["type"] == "text")
    except (KeyError, TypeError):
        raise KIFehler("KI: unerwartete Antwort") from None


def _eigener(adresse, modell, system, nutzer, max_tokens, timeout, nur_lokal):
    pfad = "/chat/completions" if urllib.parse.urlsplit(adresse).path.rstrip("/").endswith("/v1") else "/v1/chat/completions"
    nachrichten = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": nutzer}]
    key = _schluessel("eigen")
    d = _post(adresse, pfad, {"Authorization": f"Bearer {key}"} if key else {},
              {"model": modell, "max_tokens": max_tokens, "stream": False, "messages": nachrichten}, timeout, nur_lokal)
    try:
        wahl = d["choices"][0]
        if wahl.get("finish_reason") == "length":
            raise KIFehler("KI: Antwort abgeschnitten")
        text = wahl["message"]["content"]
    except (KeyError, TypeError, IndexError, AttributeError):
        raise KIFehler("KI: unerwartete Antwort") from None
    if not isinstance(text, str):
        raise KIFehler("KI: unerwartete Antwort")
    return text


def senden(p, system, nutzer, max_tokens, timeout):
    """Schickt eine Anfrage an Claude oder den eigenen Dienst; vorher wird festgehalten, was hinausgeht."""
    if plan(p.funktion) != p:
        raise KIFehler("KI: Einstellungen inzwischen geändert, nichts gesendet")
    # Fremde Dienste antworten in Minuten; ein eigener Rechner darf länger brauchen.
    timeout = min(timeout, 900 if p.fremd else 4 * 3600)
    max_tokens = max(max_tokens, 16000) if p.anbieter == "claude" else max_tokens
    nr = f"{time.time():.6f}"
    _festhalten({"nr": nr, "zeit": time.strftime("%Y-%m-%d %H:%M:%S"), "funktion": FUNKTIONEN[p.funktion], "anbieter": p.name,
                 "ziel": urllib.parse.urlsplit(p.adresse).hostname, "fremd": p.fremd, "modell": p.modell,
                 "arten": ["Ausgaben und Kategorien", *(DATENARTEN[a] for a in DATENARTEN if a in p.frei)],
                 "system": system, "nutzer": nutzer, "ergebnis": "unterwegs"})
    try:
        if p.anbieter == "claude":
            text = _claude(p.adresse, p.modell, system, nutzer, max_tokens, timeout)
        else:
            text = _eigener(p.adresse, p.modell, system, nutzer, max_tokens, timeout, not p.fremd)
    except KIFehler as ex:
        _ergebnis(nr, str(ex))
        raise
    _ergebnis(nr, "beantwortet")
    return text


def _festhalten(eintrag):
    with lock:
        alle = json_laden(GESENDET, [])
        buch.datei_schreiben(GESENDET, json.dumps(([eintrag] + alle)[:MAX_GESENDET], ensure_ascii=False).encode(), nur_ich=True)


def _ergebnis(nr, text):
    with lock:
        alle = json_laden(GESENDET, [])
        for x in alle:
            if x.get("nr") == nr:
                x["ergebnis"] = text
        buch.datei_schreiben(GESENDET, json.dumps(alle, ensure_ascii=False).encode(), nur_ich=True)


def gesendet_leeren():
    with lock:
        buch.datei_schreiben(GESENDET, b"[]", nur_ich=True)


def testen(dienst):
    """Eine kurze Probe ohne jede Finanzangabe."""
    e = einstellungen()
    if e["ausgeblendet"]:
        raise BuchFehler("KI ist ganz ausgeblendet, es wird nichts gesendet")
    frage, start = "Antworte nur mit dem Wort OK.", time.monotonic()
    try:
        if dienst == "claude":
            if not _schluessel("claude"):
                raise BuchFehler("Schlüssel für Claude fehlt")
            _claude(CLAUDE_URL, e["claude"]["modell"], "", frage, 1024, 60)
        elif dienst == "eigen":
            if not (e["eigen"]["adresse"] and e["eigen"]["modell"]):
                raise BuchFehler("Adresse oder Modell fehlt")
            _eigener(e["eigen"]["adresse"], e["eigen"]["modell"], "", frage, 1024, 60, False)
        elif dienst == "lokal":
            import lokal_ki
            if not lokal_ki.URL:
                raise BuchFehler("Keine lokale KI vorhanden")
            lokal_ki.frage("", frage, max_tokens=20, timeout=300)
        else:
            raise BuchFehler("Unbekannter Dienst")
    except OSError as ex:
        raise BuchFehler(str(ex) if isinstance(ex, KIFehler) or str(ex).startswith("KI:") else "KI: Dienst nicht erreichbar")
    return {"ok": True, "sekunden": round(time.monotonic() - start, 1)}
