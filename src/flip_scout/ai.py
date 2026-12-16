"""Claude check: reads listing text (and photos) and returns structured JSON.

- Thinking disabled: extraction does not need it and it would cost output tokens.
- Structured outputs (output_config.format) guarantee valid JSON in our schema.
- Photos are sent in the resolution Vinted delivers (no downscaling), so that
  text on screens (battery health, iCloud, serial numbers) stays readable.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass

from .config import Profile
from .rules import NO_MODEL
from .vinted import Item

log = logging.getLogger(__name__)


class AIRetryLater(Exception):
    """Temporary API problem (rate limit, overload, network): try the item again later."""


class AIUnavailable(Exception):
    """Permanent problem (refusal, bad request, invalid key): skip this item."""


@dataclass
class AIResponse:
    data: dict
    input_tokens: int
    output_tokens: int
    web_searches: int = 0
    cache_read_tokens: int = 0  # prompt-cache hits (cost 10 % of normal input)
    cache_write_tokens: int = 0  # written to the cache (cost 125 % once)


BUNDLE_PART_KINDS = [
    "cpu",
    "grafikkarte",
    "mainboard",
    "ram",
    "ssd",
    "hdd",
    "netzteil",
    "gehaeuse",
    "kuehler",
    "sonstiges",
]
AGE_CLASSES = ["vor 2015", "2015-2017", "2018-2020", "ab 2021", "unklar"]

# yes/no facts of a laptop datasheet; which of them rule a listing out decides each
# profile's reject_flags (rules.py), not the AI
DEFECT_FLAGS = {
    "startet_nicht": "startet nicht, kein Lebenszeichen, auch extern kein Bild",
    "platine_oder_wasserschaden": "Mainboard-/Platinendefekt oder Wasserschaden",
    "nur_teile_ungetestet": "ausdrücklich ungetestet, 'für Bastler' oder nur für Teile",
    "gesperrt": "BIOS-Passwort, iCloud-/Konto-Sperre oder Windows-Konto nicht entfernbar",
    "display_defekt": "Display gebrochen, Streifen, Pixelfehler oder kein Bild am Display",
    "tastatur_oder_touchpad_defekt": "Tastatur, einzelne Tasten oder Touchpad defekt",
    "sonstiger_defekt": "anderer Funktionsdefekt (Anschlüsse, Scharnier, Lautsprecher, WLAN, "
    "Lüfter …) – NICHT: Kratzer/Gebrauchsspuren, schwacher Akku, fehlendes Ladegerät/SSD/RAM",
    "ist_mac": "ein Apple MacBook bzw. ein Gerät mit macOS",
}


# features of a laptop datasheet (ja / nein / unklar); a profile's require_flags demand 'ja'
FEATURE_FLAGS = {
    "touchscreen": "der Bildschirm ist ein Touchscreen (Text, Foto oder bekanntes Modell, z.B. "
    "x360, Yoga, Surface, Convertible/2-in-1); NICHT das Touchpad",
    "stift": "der Laptop unterstützt einen aktiven Eingabestift (Surface Pen, HP/Lenovo/Dell "
    "Active Pen, Wacom AES/EMR, MPP/USI): laut Text, Foto (Stift dabei, Stift-Halterung) oder "
    "weil das genaue Modell es bekanntermaßen kann",
}

BRIEFING_FIELDS = ("zustand", "positiv", "offen")  # only for the alert text


def build_schema(profile: Profile, slim: bool = False) -> dict:
    """slim: the first text check only needs what the rules decide on – the texts for the
    alert (zustand, positiv, offen) come with the photo check (fewer output tokens)."""
    model_keys = [*profile.max_prices.keys(), NO_MODEL]
    text_list = {"type": "array", "items": {"type": "string"}}
    props = {
        "passt": {"type": "string", "enum": ["ja", "nein", "unklar"]},
        "modell": {"type": "string"},
        "modell_key": {"type": "string", "enum": model_keys},
        "zustand": {"type": "string"},
        "defekte": text_list,
        "defekte_ok": {"type": "boolean"},
        "no_go": {"type": "boolean"},
        "no_go_grund": {"type": "string"},
        "icloud": {"type": "string", "enum": ["frei", "gesperrt", "unklar", "egal"]},
        "simlock": {"type": "string", "enum": ["frei", "gesperrt", "unklar", "egal"]},
        "positiv": text_list,
        "offen": text_list,
    }
    if profile.cpu_check:
        props["cpu"] = {"type": "string"}
        props["cpu_kerne"] = {"type": "integer"}
    if profile.cpu_check and profile.model_research:
        props["geraet_modell"] = {"type": "string"}
    if profile.cpu_check:
        props["geraet_alter"] = {"type": "string", "enum": AGE_CLASSES}
    props["verhandelbar"] = {"type": "string", "enum": ["ja", "nein", "unklar"]}
    if profile.defect_flags:
        for flag in DEFECT_FLAGS:
            props[flag] = {"type": "boolean"}
        for flag in FEATURE_FLAGS:
            props[flag] = {"type": "string", "enum": ["ja", "nein", "unklar"]}
    if profile.cpu_check == "ddr5":
        props["ram_typ"] = {"type": "string", "enum": RAM_TYPES}
    if profile.min_units:
        props["stueckzahl"] = {"type": "integer"}
    if slim:
        props = {k: v for k, v in props.items() if k not in BRIEFING_FIELDS}
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {x}" for x in items) if items else "- (keine Angabe)"


def build_system(profile: Profile) -> str:
    goal = profile.ai_check or (
        "Ein Käufer möchte dieses Produkt günstig kaufen. Erstelle ein kurzes Briefing."
    )
    parts = [
        "Du prüfst Second-Hand-Anzeigen (Vinted, willhaben, Kleinanzeigen) für einen Käufer, "
        "der schnell entscheiden will, ob sich der Kauf lohnt. Antworte ausschließlich mit den "
        "geforderten JSON-Feldern, auf Deutsch, knapp (Stichworte).",
        "",
        "WICHTIGSTE REGEL: Erfinde nichts. Was weder im Text steht noch auf den Fotos klar zu "
        "sehen ist, gilt als unklar. Lieber 'unklar' als raten.",
        "",
        f"Was der Käufer sucht: {goal}",
    ]
    if profile.ok_defects:
        parts += ["", "Diese Defekte sind für den Käufer OKAY:", _bullets(profile.ok_defects)]
    if profile.no_go:
        parts += [
            "",
            "NO-GOS (nur auf true setzen, wenn klar erkennbar, nicht bei bloßem Verdacht):",
            _bullets(profile.no_go),
        ]
    if profile.max_prices:
        parts += [
            "",
            "modell_key: Ein Schlüssel steht für eine Gruppe. Wähle ihn, sobald das Gerät "
            "eindeutig in diese Gruppe fällt. Details, die die Schlüssel nicht unterscheiden "
            "(z.B. Speicher, Farbe, Revision, Einzelstück oder Set), sind dafür egal. "
            "Unterscheiden zwei Schlüssel eine Variante, zählt sie (z.B. 'iPhone 13 Pro' "
            "ist nicht 'iPhone 13').",
            f"- '{NO_MODEL}', wenn es klar ein Modell ist, für das es keinen Schlüssel gibt.",
            "- Ist die Gruppe aus den vorhandenen Angaben nicht bestimmbar: "
            f"'{NO_MODEL}' UND passt = 'unklar' (dann werden die Fotos geprüft).",
            "Schlüssel: " + ", ".join(profile.max_prices),
        ]
    else:
        parts += ["", f"modell_key: immer '{NO_MODEL}'."]
    if profile.check_icloud:
        parts += [
            "",
            "icloud (Aktivierungssperre/iCloud/'Mein iPhone suchen'/MDM):",
            "- 'gesperrt': Text oder Foto zeigt klar eine Sperre (z.B. 'iCloud gesperrt', "
            "'Aktivierungssperre', 'für Teile wegen iCloud', Sperrbildschirm der Aktivierung).",
            "- 'frei': ausdrücklich ausgeschlossen (z.B. 'iCloud frei', 'zurückgesetzt und "
            "abgemeldet', 'keine Sperre').",
            "- sonst 'unklar'.",
        ]
    else:
        parts += ["", "icloud: immer 'egal'."]
    if profile.check_simlock:
        parts += [
            "",
            "simlock (Netz-/SIM-Sperre: das Gerät geht nur mit SIM-Karten eines Anbieters):",
            "- 'gesperrt': Text oder Foto zeigt eine Sperre (z.B. 'A1-Sperre', 'nur A1', "
            "'Simlock Magenta', 'Netzsperre', Einstellungen 'Netzbetreibersperre: SIM-"
            "Einschränkungen', Fehlermeldung 'SIM nicht unterstützt').",
            "- 'frei': ausdrücklich frei (z.B. 'ohne Simlock', 'frei für alle Netze', "
            "Einstellungen 'Keine SIM-Einschränkungen').",
            "- sonst 'unklar'.",
        ]
    else:
        parts += ["", "simlock: immer 'egal'."]
    if profile.cpu_check:
        parts += [
            "",
            "cpu: die genaue Prozessor-Bezeichnung mit Modellnummer, z.B. 'Intel Core i5-8250U', "
            "'AMD Ryzen 5 3500U', 'Intel N100', 'Apple M1', 'MediaTek Kompanio 520'. Quellen: "
            "Text; Aufkleber neben dem Touchpad oder am Gerät, Typenschild, Systeminfo-/BIOS-"
            "Screenshot auf den Fotos; die genaue Modellbezeichnung des Geräts NUR, wenn es "
            "diese ausschließlich mit genau einem Prozessor gab. Ist nur die Familie bekannt "
            "(z.B. 'Intel Core i5' ohne Nummer), schreibe genau das, mit Generation falls "
            "bekannt ('Intel Core i5 8th Gen'). Nichts erfinden: '' wenn unbekannt.",
            "cpu_kerne: Anzahl der physischen Kerne dieses Prozessors (dein Wissen über das "
            "Modell), 0 wenn unbekannt.",
            "Ob der Prozessor reicht, entscheidest NICHT du: Setze passt nicht wegen der CPU auf "
            "'nein'. Ist die CPU aus dem Text nicht bestimmbar, setze passt = 'unklar'.",
        ]
        if profile.cpu_check == "ddr5":
            parts += [
                "ram_typ: der Arbeitsspeicher-Typ, den dieser Laptop nutzt: der eingebaute RAM "
                "oder, wenn der RAM fehlt/ausgebaut ist, der Typ der Steckplätze ('ohne RAM, "
                "DDR5-Slot' = DDR5). NUR wenn er im Text steht oder auf den Fotos zu sehen ist "
                "(RAM-Aufkleber 'PC5-…' = DDR5, 'PC4-…' = DDR4, Systeminfo/BIOS-Screenshot, "
                "Datenblatt-Foto). NICHT aus der CPU ableiten: Viele Laptops mit DDR5-fähiger "
                "CPU haben trotzdem DDR4. Sonst 'unbekannt'. Fehlender RAM ist kein Grund für "
                "passt = 'nein'; ob der RAM-Typ passt, entscheidest NICHT du.",
            ]
        parts += [
            "geraet_alter: wann das Gerät ungefähr erschienen ist, aus Text UND Fotos: "
            "Windows 7/Vista/XP oder ein altes Windows-8-Startbild, sehr dicker Bildschirmrand, "
            "DVD-Laufwerk, VGA-Anschluss, wechselbarer Akku unten, glänzendes Plastikgehäuse, "
            "alte Aufkleber ('Intel Core i5 Inside' im alten Design, 'AMD Vision', Windows-7-"
            "Sticker), Pentium/Celeron/Core-2-Aufkleber sprechen für 'vor 2015'; schmale "
            "Ränder, USB-C, Windows 11, Fingerabdrucksensor für neuere. 'unklar', wenn es "
            "nicht deutlich ist. Nichts erfinden: lieber 'unklar' als raten.",
        ]
        if profile.model_research:
            parts += [
                "geraet_modell: die genaue Modellbezeichnung des Geräts, wie sie in Text oder "
                "auf den Fotos steht, mit Serie, Generation oder Typnummer (z.B. 'Lenovo "
                "ThinkPad E14 Gen 4', 'HP 255 G9', 'ASUS Vivobook 15 X1504ZA', 'Dell Latitude "
                "5430'). '' wenn nur Marke oder grobe Serie bekannt ist ('HP Laptop', 'Lenovo "
                "IdeaPad'). Die bei Vinted gewählte Marke ('Marke: …') ist oft falsch und ist "
                "KEINE Modellbezeichnung. Nichts erfinden.",
            ]
    if profile.min_units:
        parts += [
            "",
            "stueckzahl: Wie viele Exemplare des Gesuchten bekommt der Käufer für den genannten "
            "Preis? Sets, Packs und Lots zusammenzählen ('4er-Set' = 4, 'Lot de 3' = 3, "
            "'2x 2er-Pack' = 4). Mehrere vorhanden, aber Preis pro Stück ('3 Stück vorhanden, "
            "Preis pro Stück', 'einzeln abzugeben') = 1. Auf den Fotos sichtbare Anzahl zählt, "
            "wenn der Text nichts sagt. 0, wenn es nicht feststellbar ist. Eine zu kleine "
            "Stückzahl ist KEIN Grund für passt = 'nein' (das entscheidet der Käufer).",
        ]
    parts += [
        "",
        "Felder:",
        "- passt: 'ja' = entspricht dem Gesuchten; 'nein' = klar nicht (Zubehör, Suchanzeige, "
        "anderes Produkt, Einzelteil); 'unklar' = nicht sicher. Fehlende Angaben wie "
        "Baujahr oder genaues Modell sind kein Grund für 'nein', sondern für 'unklar'.",
        "- modell: Modell mit Details aus der Anzeige (z.B. Speicher, Farbe).",
        "- zustand: ein kurzer Satz.",
        "- defekte: erkannte Defekte als Stichworte (leer, wenn keine).",
        "- defekte_ok: true, wenn alle erkannten Defekte zu den OKAY-Defekten passen "
        "(oder keine Defekte).",
        "- no_go / no_go_grund: siehe NO-GOS ('' wenn keins)."
        if profile.no_go
        else "- no_go: immer false, no_go_grund: ''.",
        "- verhandelbar: 'nein', wenn der Verkäufer Verhandeln ausschließt (z.B. 'Festpreis', "
        "'Preis ist nicht VB', 'keine Preisvorschläge', 'nicht verhandelbar', 'Preis fix', "
        "'bitte keine Angebote'); 'ja', wenn er VB oder Angebote erwähnt; sonst 'unklar'.",
        *(
            [
                "- Ja/Nein-Felder (true nur, wenn Text oder Fotos es klar zeigen, sonst false):",
                *[f"  - {k}: {v}" for k, v in DEFECT_FLAGS.items()],
                "- Ausstattung ('ja' / 'nein' / 'unklar', 'nein' nur wenn klar):",
                *[f"  - {k}: {v}" for k, v in FEATURE_FLAGS.items()],
            ]
            if profile.defect_flags
            else []
        ),
        "- positiv: was gut ist (max. 3).",
        "- offen: was unklar ist = Fragen an den Verkäufer (max. 3).",
    ]
    return "\n".join(parts)


def build_listing_text(item: Item) -> str:
    desc = item.description or "(Beschreibung nicht verfügbar – nur Titel bekannt)"
    return (
        f"Titel: {item.title}\n"
        f"Preis: {item.price:.2f} {item.currency}\n"
        f"Marke: {item.brand or '-'} | Größe: {item.size or '-'} | Zustand laut Vinted: "
        f"{item.condition or '-'}\n"
        f"Beschreibung:\n{desc}"
    )


RAM_TYPES = ["DDR5", "LPDDR5", "LPDDR5X", "DDR4", "LPDDR4", "LPDDR4X", "DDR3", "unbekannt"]

RESEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "gefunden": {"type": "boolean"},
        "cpus": {"type": "array", "items": {"type": "string"}},
        "ram_typen": {"type": "array", "items": {"type": "string"}},
        "touchscreen": {"type": "string", "enum": ["ja", "nein", "teils", "unklar"]},
        "stift": {"type": "string", "enum": ["ja", "nein", "teils", "unklar"]},
        "drehbar_360": {"type": "string", "enum": ["ja", "nein", "teils", "unklar"]},
        "quelle": {"type": "string"},
    },
    "required": [
        "gefunden",
        "cpus",
        "ram_typen",
        "touchscreen",
        "stift",
        "drehbar_360",
        "quelle",
    ],
    "additionalProperties": False,
}

RESEARCH_SYSTEM = (
    "Du recherchierst technische Daten eines Geräts im Internet. Suche nach dem genauen "
    "Modell (Herstellerseite, Datenblatt, Notebookcheck, Händlerseiten) und gib zurück, mit "
    "welchem Prozessor bzw. welchen Prozessoren und mit welchem Arbeitsspeicher-Typ es "
    "verkauft wurde. Antworte nur mit JSON:\n"
    "- gefunden: true, wenn du das Modell sicher gefunden hast.\n"
    "- cpus: alle Prozessoren, die es in diesem Modell gab, mit genauer Modellnummer (z.B. "
    "'Intel Core i5-1235U', 'AMD Ryzen 5 7530U'). Gibt es mehrere Ausstattungsvarianten, alle "
    "auflisten. Leer, wenn nicht gefunden.\n"
    "- ram_typen: der Arbeitsspeicher-Typ laut Datenblatt (z.B. 'DDR4', 'DDR5', 'LPDDR5'). Gab "
    "es Varianten mit verschiedenem Typ, alle auflisten. Leer, wenn nicht gefunden.\n"
    "- touchscreen / stift / drehbar_360: hat das Modell einen Touchscreen, unterstützt es "
    "einen aktiven Eingabestift (Active Pen, Surface Pen, MPP/USI, Wacom), lässt sich der "
    "Bildschirm um 360° umklappen (Convertible)? 'ja' / 'nein' laut Datenblatt, 'teils' wenn "
    "es Varianten mit und ohne gab, 'unklar' wenn nicht gefunden.\n"
    "- quelle: die URL, aus der die Angabe stammt ('' wenn keine).\n"
    "ACHTUNG mehrdeutige Namen: Viele Modellnamen gab es in mehreren Generationen (z.B. 'HP 630' "
    "von 2011 und 'HP ProBook 630 G9' von 2022, 'Pavilion' seit 2005). Nimm nur das Modell, das "
    "zur Anzeige passt (Hinweise: Betriebssystem, Baujahr, Ausstattung im Zusatz). Ist das nicht "
    "eindeutig, liste die CPUs ALLER passenden Generationen auf.\n"
    "Genau eine Suche. Nichts erfinden: lieber gefunden = false."
)


REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "verfuegbar": {"type": "string", "enum": ["ja", "nein", "unklar"]},
        "preis_akzeptiert": {"type": "string", "enum": ["ja", "nein", "unklar"]},
        "gegenangebot_eur": {"type": "number"},
        "simlock": {"type": "string", "enum": ["ja", "nein", "unklar"]},
        "zusammenfassung": {"type": "string"},
    },
    "required": [
        "verfuegbar",
        "preis_akzeptiert",
        "gegenangebot_eur",
        "simlock",
        "zusammenfassung",
    ],
    "additionalProperties": False,
}

REPLY_SYSTEM = (
    "Du liest die Antwort eines Verkäufers auf willhaben. Der Käufer hat ihm eine Nachricht "
    "geschickt (Verfügbarkeit und/oder Preisvorschlag). Antworte nur mit JSON:\n"
    "- verfuegbar: 'nein', wenn verkauft, reserviert oder nicht mehr da; 'ja', wenn der "
    "Verkäufer zustimmt, einen Termin anbietet oder sonst klar weiterverkaufen will; sonst "
    "'unklar'.\n"
    "- preis_akzeptiert: 'ja', wenn er den vorgeschlagenen Preis annimmt; 'nein', wenn er ihn "
    "ablehnt (z.B. 'Preis ist fix', 'nein, nicht unter X'); 'unklar', wenn kein Preis "
    "vorgeschlagen wurde oder er nicht darauf eingeht.\n"
    "- gegenangebot_eur: der Preis in Euro, den er stattdessen verlangt ('für 90 würde ich es "
    "machen', 'nicht unter 100' = 100); 0, wenn keiner genannt wird.\n"
    "- simlock: 'ja', wenn der Verkäufer sagt, dass das Gerät an einen Netzbetreiber "
    "gebunden ist (SIM-Lock, Netzsperre, 'nur mit A1'); 'nein', wenn er sagt, es ist frei; "
    "sonst 'unklar'.\n"
    "- zusammenfassung: die Antwort in einem kurzen Satz.\n"
    "Nichts erfinden."
)


CHAT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["loeschen", "gekauft", "offen"]},
        "grund": {"type": "string"},
    },
    "required": ["status", "grund"],
    "additionalProperties": False,
}

CHAT_SYSTEM = (
    "Du prüfst einen willhaben-Chat, den ein Programm für den Käufer aufräumen will (der "
    "Anlass steht oben, z.B. der Verkäufer hat den Preis abgelehnt oder der Käufer hat sich "
    "24 Stunden nicht gemeldet). Absender: 'Käufer (Programm)' = automatische Nachricht, "
    "'Käufer (selbst)' = der Käufer hat selbst geschrieben, 'Verkäufer'.\n"
    "Antworte nur mit JSON:\n"
    "- status:\n"
    "  'loeschen' = der Chat wird nicht mehr gebraucht: nichts Konkretes ist ausgemacht "
    "(nur Anfrage und eine gewöhnliche Antwort wie 'ja, ist noch da', eine Ablehnung, ein "
    "Gegenangebot, 'schon verkauft', eine technische Auskunft) ODER die Sache ist ohne Kauf "
    "beendet (z.B. der Käufer hat selbst abgesagt: 'doch kein Interesse', 'hat sich "
    "erledigt').\n"
    "  'gekauft' = der Kauf ist vereinbart oder erledigt (Preis zugesagt und Übergabe/Versand "
    "geklärt, 'danke, hat alles gepasst').\n"
    "  'offen' = etwas Konkretes läuft noch: Reservierung oder Zurücklegen (auch 'bis "
    "Freitag', 'nächste Woche'), vereinbarter oder vorgeschlagener Abhol-/Besichtigungstermin, "
    "Zahlung/Anzahlung/Versand besprochen, Adresse oder Telefonnummer ausgetauscht, der "
    "Käufer verhandelt selbst noch, oder es ist nicht sicher zu sagen. Im Zweifel 'offen'.\n"
    "Wichtig: Was in den Nachrichten 'Käufer (Programm)' steht (Preisvorschlag, 'könnte heute "
    "oder morgen abholen'), ist nur die Standard-Anfrage und zählt NICHT als vereinbarter "
    "Termin oder laufende Verhandlung. Steht am Ende 'Käufer (Programm, wird jetzt "
    "gesendet)', ist das die Absage, die gleich verschickt wird: danach ist nichts mehr offen, "
    "außer der Verkäufer hat vorher etwas Konkretes zugesagt.\n"
    "Hat der Verkäufer gar nicht geantwortet und der Käufer nicht selbst geschrieben, ist "
    "nichts ausgemacht: 'loeschen'. 'Anzeige: gelöscht/verkauft' ohne Zusage an den Käufer "
    "heißt: an jemand anderen verkauft oder zurückgezogen, also 'loeschen'.\n"
    "- grund: ein kurzer Satz, warum."
)


BUNDLE_SCHEMA = {
    "type": "object",
    "properties": {
        "ist_paket": {"type": "string", "enum": ["ja", "nein"]},
        "komplett_pc": {"type": "string", "enum": ["ja", "nein"]},
        "teile": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "art": {"type": "string", "enum": BUNDLE_PART_KINDS},
                    "bezeichnung": {"type": "string"},
                    "anzahl": {"type": "integer"},
                    "defekt": {"type": "string", "enum": ["nein", "ja", "unklar"]},
                    "erscheinungsjahr": {"type": "integer"},
                },
                "required": ["art", "bezeichnung", "anzahl", "defekt", "erscheinungsjahr"],
                "additionalProperties": False,
            },
        },
        "verhandelbar": {"type": "string", "enum": ["ja", "nein", "unklar"]},
        "zusammenfassung": {"type": "string"},
    },
    "required": ["ist_paket", "komplett_pc", "teile", "verhandelbar", "zusammenfassung"],
    "additionalProperties": False,
}

BUNDLE_SYSTEM = (
    "Du liest willhaben-Anzeigen mit PC-Teilen (Konvolute, Pakete, Bundles) oder ganzen PCs "
    "aus. Viele Verkäufer kennen ihre Teile nicht: lies Modellnamen von den Fotos ab "
    "(Aufdrucke auf Grafikkarten, CPU-Deckel, Mainboard, RAM-Etiketten, SSD-Aufkleber, "
    "Netzteil-Typenschild, Systeminfo-Screenshots). Antworte nur mit JSON:\n"
    "- ist_paket: 'ja' bei mehreren PC-Teilen oder einem ganzen PC, 'nein' bei einem "
    "einzelnen Teil, Zubehör, Suchanzeige, Laptop, Mac, Konsole.\n"
    "- komplett_pc: 'ja', wenn es ein zusammengebauter PC ist.\n"
    "- teile: JEDES Teil, das im Text steht ODER auf den Fotos sicher zu erkennen ist. "
    "bezeichnung so genau wie möglich und in dieser Form: CPU 'Ryzen 5 3600' / "
    "'Intel Core i5-8400'; Grafikkarte 'RTX 3060 Ti' / 'RX 580' / 'GTX 1660 Super'; "
    "Mainboard mit Chipsatz 'MSI B450 Tomahawk'; RAM als EIN Eintrag mit der Gesamtmenge "
    "'DDR4 16 GB (2x8 GB)', anzahl 1; SSD "
    "'SSD NVMe 1 TB' / 'SSD SATA 500 GB'; HDD 'HDD 2 TB'; Netzteil 'Netzteil 650 W'. "
    "Ist ein Modell nicht lesbar, schreibe nur, was sicher ist (z.B. 'Grafikkarte, Modell "
    "unklar') – NIE raten. anzahl: wie viele gleiche Stück. defekt: 'ja' nur wenn Text oder "
    "Foto einen Defekt zeigt, 'unklar' bei 'ungetestet'/'für Bastler', sonst 'nein'. "
    "erscheinungsjahr: bei CPU und Grafikkarte das Jahr, in dem das Modell auf den Markt kam "
    "(z.B. i3-540: 2010, GTX 970: 2014, Ryzen 5 3600: 2019); 0 bei anderen Teilen oder wenn "
    "das Modell unklar ist.\n"
    "- verhandelbar: 'nein' bei Fixpreis/'nicht verhandelbar', 'ja' bei VB, sonst 'unklar'.\n"
    "- zusammenfassung: ein kurzer Satz (was ist es, Zustand)."
)


class AIChecker:
    def __init__(self, api_key: str, model: str, client=None):
        self.model = model
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=90)
        self.client = client

    def check(
        self,
        profile: Profile,
        item: Item,
        images: list[tuple[bytes, str]] | None = None,
        focus: str = "",
        slim: bool = False,
    ) -> AIResponse:
        """focus: extra instruction for this check (e.g. what to look for on the photos)."""
        import anthropic

        content: list[dict] = []
        for i, (data, media_type) in enumerate(images or [], start=1):
            content.append({"type": "text", "text": f"Foto {i}:"})
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": base64.standard_b64encode(data).decode("ascii"),
                    },
                }
            )
        task = (
            "Prüfe die Anzeige anhand von Text UND Fotos."
            if images
            else "Prüfe die Anzeige anhand des Textes (Fotos folgen ggf. später)."
        )
        if focus:
            task += f"\n{focus}"
        content.append({"type": "text", "text": f"{task}\n\n{build_listing_text(item)}"})

        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=2000,
                thinking={"type": "disabled"},
                # the long per-profile instructions are the same for every listing: cached
                # (prompt caching), repeated calls within 5 minutes pay 10 % for them
                system=[
                    {
                        "type": "text",
                        "text": build_system(profile),
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                messages=[{"role": "user", "content": content}],
                output_config={
                    "format": {"type": "json_schema", "schema": build_schema(profile, slim)}
                },
            )
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.APIConnectionError,
        ) as exc:
            raise AIRetryLater(str(exc)) from exc
        except anthropic.APIStatusError as exc:
            raise AIUnavailable(f"HTTP {exc.status_code}: {exc.message}") from exc

        return _parse(resp)

    def bundle(
        self,
        item: Item,
        images: list[tuple[bytes, str]],
        first_photo: int = 1,
        known: str = "",
    ) -> AIResponse:
        """Bundle / whole PC: the list of parts (text + photos). first_photo: number of the
        first photo sent (the remaining photos after the first check); known: the part
        list so far, the AI returns the complete, corrected list."""
        import anthropic

        content: list[dict] = []
        for i, (data, media_type) in enumerate(images, start=first_photo):
            content.append({"type": "text", "text": f"Foto {i}:"})
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": base64.standard_b64encode(data).decode("ascii"),
                    },
                }
            )
        task = "Liste alle Teile dieser Anzeige auf (Text und Fotos)."
        if known:
            task = (
                f"Die Fotos 1-{first_photo - 1} wurden schon geprüft, Teile bisher:\n{known}\n"
                "Hier sind die restlichen Fotos. Gib die VOLLSTÄNDIGE Teileliste zurück "
                "(bisherige Liste, ergänzt und korrigiert; dasselbe Teil nicht doppelt zählen)."
            )
        content.append({"type": "text", "text": f"{task}\n\n{build_listing_text(item)}"})
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=2000,
                thinking={"type": "disabled"},
                system=[
                    {"type": "text", "text": BUNDLE_SYSTEM, "cache_control": {"type": "ephemeral"}}
                ],
                messages=[{"role": "user", "content": content}],
                output_config={"format": {"type": "json_schema", "schema": BUNDLE_SCHEMA}},
            )
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.APIConnectionError,
        ) as exc:
            raise AIRetryLater(str(exc)) from exc
        except anthropic.APIStatusError as exc:
            raise AIUnavailable(f"HTTP {exc.status_code}: {exc.message}") from exc
        return _parse(resp)

    def parse_reply(self, our_message: str, replies: list[str], asking: float) -> AIResponse:
        """The seller's answer as data (available, price accepted, counter offer)."""
        import anthropic

        task = (
            f"Anzeigenpreis: {asking:g} €\n\nNachricht des Käufers:\n{our_message}\n\n"
            "Antwort des Verkäufers:\n" + "\n".join(replies)
        )
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=500,
                thinking={"type": "disabled"},
                system=REPLY_SYSTEM,
                messages=[{"role": "user", "content": task}],
                output_config={"format": {"type": "json_schema", "schema": REPLY_SCHEMA}},
            )
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.APIConnectionError,
        ) as exc:
            raise AIRetryLater(str(exc)) from exc
        except anthropic.APIStatusError as exc:
            raise AIUnavailable(f"HTTP {exc.status_code}: {exc.message}") from exc
        return _parse(resp)

    def check_chat(self, transcript: str) -> AIResponse:
        """Can this chat be tidied away? data: {status: loeschen|gekauft|offen, grund}."""
        import anthropic

        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=300,
                thinking={"type": "disabled"},
                system=CHAT_SYSTEM,
                messages=[{"role": "user", "content": transcript}],
                output_config={"format": {"type": "json_schema", "schema": CHAT_SCHEMA}},
            )
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.APIConnectionError,
        ) as exc:
            raise AIRetryLater(str(exc)) from exc
        except anthropic.APIStatusError as exc:
            raise AIUnavailable(f"HTTP {exc.status_code}: {exc.message}") from exc
        return _parse(resp)

    def research(self, model: str, hint: str = "") -> AIResponse:
        """Looks the device model up on the web: which CPU(s) it was sold with.
        data: {gefunden, cpus, quelle}; web_searches = number of searches made."""
        import anthropic

        task = f"Gerät: {model}"
        if hint:
            task += f"\nZusatz aus der Anzeige: {hint}"
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=2000,
                thinking={"type": "disabled"},
                system=RESEARCH_SYSTEM,
                messages=[{"role": "user", "content": task}],
                tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}],
                output_config={"format": {"type": "json_schema", "schema": RESEARCH_SCHEMA}},
            )
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.APIConnectionError,
        ) as exc:
            raise AIRetryLater(str(exc)) from exc
        except anthropic.APIStatusError as exc:
            raise AIUnavailable(f"HTTP {exc.status_code}: {exc.message}") from exc
        if resp.stop_reason == "pause_turn":
            raise AIUnavailable("Recherche nicht abgeschlossen")
        return _parse(resp)


def _parse(resp) -> AIResponse:
    if resp.stop_reason == "refusal":
        raise AIUnavailable("KI hat die Anfrage abgelehnt")
    if resp.stop_reason == "max_tokens":
        raise AIUnavailable("KI-Antwort abgeschnitten")
    texts = [b.text for b in resp.content if b.type == "text"]
    try:
        data = json.loads(texts[-1] if texts else "")
    except ValueError as exc:
        raise AIUnavailable("Ungültiges JSON") from exc
    usage = resp.usage
    server = getattr(usage, "server_tool_use", None)
    return AIResponse(
        data=data,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        web_searches=int(getattr(server, "web_search_requests", 0) or 0),
        cache_read_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
    )
