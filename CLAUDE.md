# flip-scout – Projektstand und Regeln für Claude

Telegram-Bot, der Vinted (vinted.at) alle 3 Minuten durchsucht und neue passende Anzeigen
mit KI-Briefing meldet. Gekauft wird immer manuell. Der Besitzer (Colin, Wien) spricht
**Deutsch**: Antworten und Erklärungen auf Deutsch, einfach und Schritt für Schritt.
Code, Commits und README auf Englisch.

## Regeln für die Arbeit auf dem Server (1blu-VPS, Ubuntu 24.04)

- Auf dem Server läuft **ein weiteres Tool für die Uni**. Nichts davon ändern, verschieben,
  stoppen oder löschen. Vor jeder Änderung außerhalb von `/opt/flip-scout` fragen.
- flip-scout bleibt **komplett in `/opt/flip-scout`** (Code, `.venv`, `data/`, `.env`,
  `profiles.toml`). Einzige Ausnahme: die systemd-Dienstdatei
  `/etc/systemd/system/flip-scout.service`.
- flip-scout soll als eigener Systembenutzer `flipscout` laufen, nicht als root.
- Keine globalen pip-Installationen, nur die venv `/opt/flip-scout/.venv`.
- Geheimnisse (`.env`: Telegram-Token, Anthropic-Key) nie ausgeben, loggen oder committen.
  `.env` mit `chmod 600`, Besitzer `flipscout`.
- Der Bot darf mit demselben Telegram-Token **nur an einer Stelle** laufen. Wenn er auf dem
  Server läuft, muss er auf dem Windows-PC des Besitzers gestoppt sein.
- Vinted-Intervall nie unter 3 Minuten (Besitzer hat am 18.11.2026 von 5 auf 3 gesenkt;
  bei Block-Warnungen zurück auf 5). Einzelne Profile dürfen per `interval_minutes` öfter
  suchen, nie unter 1 Minute (iPhone: 1 Minute, Besitzer-Entscheidung 18.11.2026).
  Nicht mehr Suchbegriffe als nötig.

## Stand (November 2026)

- Code fertig, Offline-Tests (`pytest`), CI auf GitHub (Knollin420/flip-scout).
- Server (1blu-VPS): Bot läuft **nur noch hier** in `/opt/flip-scout` als Benutzer
  `flipscout`, systemd-Dienst `flip-scout` (Dienstdatei und Anleitung in `deploy/server/`,
  ProtectSystem/ProtectHome). `.env`, `profiles.toml` und `data/` vom PC übernommen,
  `--diagnose` und `--test-notify` grün. Updates als `flipscout`: `sudo -u flipscout git pull`.
- Windows-PC: Bot beendet und gelöscht.
- Dienst läuft (enabled), Vinted- und willhaben-Suchen (Stand 19.11.: 12 + 12) (seit 17.11.2026), Preise vom
  Besitzer in `profiles.toml` (seit 18.11.2026 auf Wunsch des Besitzers im öffentlichen Repo; Sicherungen in `data/profiles.toml.bak-*`):
  iPhone (Handys 3661 + Apple 54661, Preisliste pro Modell, nur iCloud-Sperre schließt aus),
  MacBook ab 2020 (Laptops 3580 + Apple, < 250 €), Nintendo Switch (Konsolen 3025 +
  Nintendo 77600; Lite 40, normal 70, OLED 90), Grafikkarten (3602; 1080 Ti 100,
  3060/3060 Ti 199, funktionsfähig), DDR4-RAM (3603; 8/16/32 GB = 10/30/60 €, Typ notfalls
  per Foto-Etikett PC4-...), Mini-PC (Desktop-Computer 3581; ≤ 100 €, nur Mobil-CPU
  ab N100-Niveau wegen < 20 W im Leerlauf, H-CPUs erlaubt, RAM/SSD dürfen fehlen, funktionsfähig).
- Das Uni-Tool liegt in `/root/tuwel` (vermutlich per Cron). Nicht anfassen.
  Weitere Dienste: apache2, exim4, xinetd (Standard des Hosters), ebenfalls nicht anfassen.
- Claude Code läuft auf dem Server als root (`claude remote-control` in tmux, Sitzung
  `claude`). Befehle für den Bot als `flipscout` ausführen (`sudo -u flipscout ...`),
  danach Rechte prüfen (`chown -R flipscout:flipscout /opt/flip-scout`, `.env` 600).

## Kleinanzeigen (seit 07.12.2026)

- Quelle `kleinanzeigen` (`kleinanzeigen.py`, ohne Login, keine Nachrichten). robots.txt
  verbietet Umkreis (`r5`…`r200`), `/preis:`, `/sort…`: Suche = Kategorie-/Suchwort-Seite
  OHNE Ort, z.B. `{"path": "s-notebooks/macbook/k0c278", "plz": "38118", "radius_km": 40}`;
  Umkreis rechnet der Bot über PLZ-Koordinaten (`geo.py`, `data/plz_de.csv`, GeoNames CC BY 4.0),
  Preis/Wörter ebenfalls lokal. Verbotene Pfade lehnt `search_url` ab. Top-Anzeigen (ohne
  Uhrzeit) = beworben, „PRO“/gewerblich = Händler (übersprungen). Kein „Günstigste finden“
  (Sortieren verboten). Seite = 25 neueste bundesweit, reicht bei 3 Min. Takt.
- Suche „MacBook ab M1 · Kleinanzeigen“ (seit 08.12.2026): Profil `macbook_m`, Air/Pro mit
  Apple-Chip bis 350 €, auch defekt (nur iCloud-Sperre schließt aus), 40 km um 38118.

## Ein Preismodell (seit 09.12.2026, Wunsch des Besitzers: alles an einer Stelle)

- EINE Tabelle `listings` (`store.listing_upsert`, `store.listings`): jede Anzeige, die der Bot
  sieht – aus allen Suchen (Vinted, willhaben, Kleinanzeigen; mit Prüfergebnis `stage`/`reason`,
  `hit`, Verhandlung `deal`/`deal_price`) und aus dem willhaben-Marktscan (PC, PC-Teile, SSDs in
  Wien). Pro Anzeige ein Produktname (`product`): Katalogname aus dem Text (`components.toml`,
  z.B. „Ryzen 5 5600X“), sonst der KI-Modellschlüssel des Profils (z.B. „iPhone 13 Pro“).
  `ok = 1` = echtes Angebot des Produkts (Prüfungen bestanden oder klar erkanntes Einzelteil).
- `market.price_stats` / `verdict`: Preisbänder pro Produkt (willhaben Wien, privat, ok, nicht
  defekt, ohne Müll/Ausreißer): günstig ≤ günstigste 30 %, teuer ≥ teuerste 30 %, ab 5 Angeboten.
  `/markt rtx 3070 240` in Telegram, `--market-report 28` auf dem Server.
- Die 30-%-Regel liest dieselbe Tabelle (Produkt, unter dem Limit, Vinted + willhaben, 28 Tage).
- Die alten Tabellen `market` und `price_log` wurden am 09.12. übernommen und gelöscht
  (Sicherung `data/flip-scout.db.bak-*`).

## KI-Kosten (09.12.2026)

- „Alle Fotos prüfen“ nur auf willhaben (dort folgt die Nachfrage); Vinted: unklar = raus.
- Kostenloser CPU-Check im Titel auch für Laptop/Mini-PC (`rules.title_cpu_problem`).
- Prompt-Caching: der Prüfauftrag pro Profil (1.300–2.200 Tokens) ist gecacht (`cache_control`),
  Kosten in `/status` inkl. Cache-Lesen (10 %) und -Schreiben (125 %).
- NICHT gemacht (Besitzer): Vinted-Laptop-Suche pausieren, Fotos verkleinern.
- 10.12.2026: Web-Recherche erst NACH dem Foto-Check (Fotos zeigen oft CPU/Modell/Alter) und
  nur 1 Web-Suche pro Modell. Erste Text-Prüfung schlank (`build_schema(slim=True)`: ohne
  zustand/positiv/offen – die Alarmtexte kommen mit dem Foto-Check), ~40 % weniger Ausgabe.
- Gemeinsames Laptop-Datenblatt: „Laptop (sparsam)“ und „Laptop DDR5“ haben
  `ai_profile = "laptop_datenblatt"` (verstecktes Profil, `hidden`): die KI liest jede Anzeige
  EINMAL aus (Fakten + Ja/Nein-Felder `ai.DEFECT_FLAGS`, Zwischenspeicher 24 h pro Anzeige und
  Stufe), jede Suche entscheidet mit ihren `reject_flags` (Laptop: startet nicht, Platine/Wasser,
  nur Teile, Mac; DDR5: dazu gesperrt, Display, Tastatur/Touchpad, sonstiger Defekt).

## willhaben-PC-Markt (Idee des Besitzers, seit 04.12.2026)

- Plan, Stand und offene Fragen: `docs/pc-market.md`. Formel (Prioritäten je Komponente) und
  Preisliste entscheidet der Besitzer; NICHT selbst festlegen.
- Läuft schon: Marktscan (`market_log = true`) schreibt jede neue willhaben-Anzeige aus
  PC-Komponenten, PCs und internen Festplatten in die Tabelle `listings` (ohne KI, nur
  Wien/privat), erkannte Komponenten aus `components.toml` (Katalog = Mindestanforderungen).
  Auswertung: `.venv/bin/python -m flip_scout --market-report 28` oder `/markt` in Telegram.
- Formel (Besitzer 04./08.12.): Teilepreis = günstigste 10 % laut Log (genaue Preise, KEINE
  Mindestpreise; unbekanntes Teil = PC nicht bewertbar); PC günstig, wenn ≤ 85 % der
  Teilesumme. Pauschal (`[flat_prices]`): Netzteil 20 € (laufender PC, Watt egal), Gehäuse
  20 € (vielleicht 30), Kühlung: Wasser etwas mehr, sonst weniger (Beträge offen).
  Erst weiter sammeln (Preise noch ungenau), dann Startpreise für Einzelteile, später Gewichte
  und PCs. Statistik ignoriert leere OVP/Such-/Zubehöranzeigen (`market.JUNK`) und Preise
  unter 30 % des Medians. Speicher max. 30 GB (Log ~60 MB/Jahr).
- Einzelteil günstig = unter den günstigsten 5 % der geloggten Anzeigen (ab 20 Preisen). Nur
  Wien. Kein Intel Arc. Netzteile grob (Watt-Klassen), Gehäuse ein Schlüssel. Texte für
  Fragen/Absage stehen vorbereitet in `profiles.toml` (`willhaben_question(s)`,
  `willhaben_no_interest`), werden erst mit Cookie + Antwort-Lesen benutzt.
- Noch nicht: Bewertung ganzer PCs, Nachrichten an Verkäufer (braucht Cookie), Telegram.

## Nächste Schritte

1. Treffer der neuen Suchen mit dem Besitzer auswerten und Profile nachschärfen.
2. Später: Web-Dashboard (Trefferhistorie, Kosten), das der Besitzer sich gewünscht hat.

## Vinted-Schnittstelle (Stand September 2026)

- Suche: `GET https://api.vinted.at/svc-catalogue/items`. Die alte
  `/api/v2/catalog/items` liefert 404.
- Sitzung: Die Startseite liefert das Cookie `access_token_web` und den Header `x-anon-id`.
  Gesendet werden `X-Anon-Id`, optional `X-Csrf-Token`, `Authorization: Bearer <token>`,
  `Locale: de-AT`.
- Filter heißen `attribute_ids[catalog|brand|size|status|color|material]`. Gespeichert
  werden die alten Namen (`catalog_ids` …), übersetzt wird in `vinted.api_params`.
- Kein Upload-Zeitpunkt mehr. Schutz vor alten Anzeigen: Jeder neue Suchbegriff merkt
  sich beim ersten Lauf den Bestand, und nach einer Pause > 60 min wird neu gemerkt.
  `promoted`-Anzeigen werden übersprungen.
- Die Textsuche (`search_text`) ist sehr unscharf (bei „macbook“ ≤ 249 € nur 6 von 96
  Titeln passend). Darum Kategorie (+ Marke) ohne Suchbegriff verwenden. Kategorie- und
  Marken-IDs stehen in den eingebetteten Daten jeder Anzeigenseite (`catalog_id`, `brand_id`).
- Fotos: Suche liefert nur das Hauptfoto (signierte `full_size_url`, 1200x1600). Alle Fotos
  stehen in den eingebetteten Next.js-Daten der Anzeigenseite, aber nur als f800 (600x800).
- Die Detail-API ist blockiert. Beschreibung und Fotos kommen von der Anzeigenseite
  (JSON-LD / OpenGraph).

## willhaben.at (seit 19.11.2026)

- Jede Suche hat eine Quelle (`searches.source`: `vinted` oder `willhaben`). Zu jeder
  Vinted-Suche gibt es eine Kopie „… · willhaben“ mit `params = {"path": "<kategorie-pfad>"}`.
- Suche nur über Kategorie + `areaId=900` (Wien) + `ISPRIVATE=1` + `sort=1`, Seitendaten aus
  `__NEXT_DATA__`. KEINE Suchbegriffe und KEIN Preisfilter in der URL (robots.txt schließt
  `keyword=`/`PRICE_FROM`/`PRICE_TO` aus); Preis/Modell/Größe filtert der Bot selbst.
  „Hochgeschobene“ Anzeigen sind Händler. Takt `willhaben_interval_minutes` (3 Min.).
- Zu Suchen mit Marken-Kategorie (iPhone, Pixel, Nothing, MacBook, Switch) gibt es eine zweite
  Suche „… · willhaben ohne Marke“: übergeordnete Kategorie + Suchwort. Das Suchwort wird NICHT
  an willhaben geschickt, sondern filtert Titel/Kurztext lokal. Was die Zwillings-Suche (gleiches
  Profil, willhaben) schon gesehen hat, wird übersprungen (`Store.seen_by_sibling`).
- Anzeigenseite liefert volle Beschreibung, große Fotos und Vornamen des Verkäufers
  (`advertDetails.sellerProfileUserData.name`).
- Preisgrenzen auf willhaben × `willhaben_price_factor` (1,2). Liegt ein Treffer über dem
  eigentlichen Limit, schlägt die Nachricht Angebotspreis −20 % vor (max. 50 € weniger, nie über
  dem Limit, auf 5 € abgerundet; `willhaben_haggle_*`).
- Automatische Nachricht (Wunsch des Besitzers): nach jedem willhaben-Treffer, nur Privat,
  nicht wenn die KI unsicher war, max. 1 pro Anzeige, Tageslimit, Telegram `/nachrichten an|aus`.
  Gesendet über `POST /webapi/iad-messaging/sendrequest` (gleiches JSON wie die Webseite) mit
  dem Login-Cookie des Besitzers (`WILLHABEN_COOKIE` in `.env`, nie anzeigen). Login hat
  reCAPTCHA: nie automatisch einloggen oder Captchas umgehen; bei abgelaufenem Cookie meldet
  der Bot das in Telegram, der Besitzer trägt ein neues ein. Gekauft wird weiterhin nie.

## Einmal-Suche „Günstigste finden“ (seit 29.11.2026)

- willhaben (seit 06.12.2026): Kategorie nach Preis aufsteigend (`sort=3`, 100 pro Seite,
  `&page=N`; Blättern/Sortieren ist laut robots.txt für Marktplatz-Kategorien erlaubt),
  bis `willhaben_cheapest_pages` Seiten oder bis die Preise über dem Limit (× 1,2) liegen;
  Suchwort filtert lokal. Schickt keine Nachrichten an Verkäufer.
- `/menu` → Suche → 💰: alle aktuellen Anzeigen nach Preis (`order=price_low_to_high`),
  gleiche Prüfstufen wie bei neuen Anzeigen, meldet die 3 günstigsten passenden
  (`Pipeline.report_cheapest`). Läuft im Haupt-Thread über eine Queue (`wait_for_jobs`), nie
  parallel zu den normalen Suchen. Merkt nichts als gesehen. Limits pro Profil
  (`cheapest_pages`, `cheapest_max_checks`, Standard 1 Seite / 40).
- Suche „Smarte Steckdosen (ab 3)“ (Kategorie 4060, Begriffe „wlan“, „zigbee“, „tapo“, Profil
  `smart_plug`) ist absichtlich pausiert und nur für die Einmal-Suche da. Besitzer will ein Set
  ab 3 Stück (`min_units = 3`, KI zählt `stueckzahl`; `min_units_in_title`: Titel muss Anzahl
  oder Set/Lot/Pack nennen). Steckertyp muss in Österreich passen.

## Konvolute und ganze PCs (seit 11.12.2026, nur willhaben Wien)

- Profil `konvolut` (`bundle = true`, `src/flip_scout/bundle.py`), Suchen „Konvolut · willhaben“
  (PC-Komponenten 5878) und „Komplett-PC · willhaben“ (PCs 5833). Höchstpreis 300 €.
- Kostenlos: Konvolut-Wort im Titel oder ≥ 2 verschiedene Teile (in 5833 ist alles ein PC); Teile im
  Text über den Katalog. Nennt der Text eine konkrete CPU/GPU und verweist nicht auf die Fotos →
  Entscheidung nur nach Text (keine KI). Sonst KI (`AIChecker.bundle`, nur Teileliste als JSON):
  erst 3 Fotos; erreichen die Teile ≥ 40 % des Preises, auch die restlichen Fotos (bis 12).
- Wert pro Teil (`bundle.PriceBook`): p30 der letzten 3 Wochen (ab 4 Angeboten), sonst p30 des ganzen
  Logs (ab 2), sonst Besitzer-Preis `[profile.konvolut.part_prices]` (11.12.), sonst Limit der anderen
  Suchen (GPU, Ryzen-Gruppen, RAM, SSD ab 960 GB), sonst 0 €;
  RAM immer nur nach Gesamtmenge (`ram_per_16gb`: DDR4 30 €, DDR5 130 € pro 16 GB, Log zählt nicht);
  unbekannte Teile 0 €, defekte 0 €, Netzteil und Gehäuse IMMER 0 € (11.12.). Feste Preise
  `[profile.konvolut.fixed_prices]` gelten vor dem Log (GT 1030 10, SSD 1 TB 60, Ryzen 5 2600 15,
  RX 580 50 €). Die KI-Teileliste zählt pro Teileart vor dem Text (keine Doppelten); RAM ein Eintrag
  mit Gesamtmenge; SSD-Größe nur, wenn das nächste Speicherwort SSD/NVMe/M.2 ist (nicht HDD). CPU oder GPU vor 2016 = raus
  (Katalog: Intel 6. Gen = 2015; sonst KI-Feld `erscheinungsjahr`).
  Treffer, wenn Teilewert ≥ Preis + 40 €. willhaben-Limit für die Verhandlung = Teilewert − 40 €.
- Pakete zählen nicht mehr als Einzelteil-Preis (`market.BUNDLE_TITLE`, Titel mit ≥ 2 Teilen → ok = 0).

## OLED-Monitor (seit 06.12.2026)

- Nur willhaben (Besitzer): Kategorie Monitore `computer-tablets/monitore-lautsprecher/monitore-5849`
  (Achtung: willhaben richtet sich nur nach der Nummer; 5832 sind Laptoptaschen). Profil
  `oled_monitor`, bis 200 € (× 1,2 auf willhaben), „OLED“ muss im Text stehen (kostenlos vor
  der KI), funktionsfähig; Einbrennen wird als Defekt gemeldet, ist aber kein Ausschluss.

## Unklare CPU/RAM-Typen (seit 04.12.2026)

- Nur für Mini-PC, Laptop (sparsam, bis 100 €) und Laptop DDR5 (Besitzer-Entscheidung):
  `full_photo_check` – bleibt nach dem Foto-Check CPU oder RAM-Typ unklar, prüft die KI ALLE
  Fotos (bis `ai.max_full_photos` = 12) auf Aufkleber, Typenschild, Systeminfo; eine dort
  gelesene Modellnummer wird recherchiert (wenn `model_research`).
- Verkäufer fragen (seit 08.12.2026, nur willhaben, `ask_seller` bei Mini-PC, Laptop, Laptop
  DDR5): bleibt CPU/RAM-Typ nach allen Fotos unklar und die Anzeige ist privat, schickt der
  Bot `willhaben_question` (Zeilen aus `willhaben_questions`) und merkt sich die Anzeige
  (`kv` `wh_ask:<ad_id>`). Alle `willhaben_answer_check_minutes` liest er den Posteingang
  (nur lesend: GET `/webapi/chat-api/v1/conversations` und `…/<id>/messages`). Antwort:
  KI-Textprüfung mit Frage + Antwort, `rules.decide` entscheidet. Passt → Telegram mit
  „💬 Antwort von …“, danach keine Nachricht mehr (Besitzer schreibt selbst). Klar
  uninteressant → `willhaben_no_interest` (Text des Besitzers). Weiter unklar → Telegram mit
  Hinweis. Keine Antwort nach `willhaben_answer_wait_hours` (48 h) → vergessen. Zählt zum
  Tageslimit, `/nachrichten aus` schaltet auch die Fragen ab. Gesendet wird wie die erste
  Nachricht über `sendrequest` (die Webseite antwortet im Chat per WebSocket – nicht
  nachgebaut). Auf Vinted keine Nachrichten (Login, ToS).
- Erst verhandeln, dann melden (Besitzer 09.12.2026, NUR willhaben): Treffer gehen nicht sofort
  nach Telegram. Preis ≤ Limit → Bot fragt nur „noch verfügbar?“ (`willhaben_message`); Preis über
  Limit → Preisvorschlag −20 % (`willhaben_message_offer`). Antwort: KI liest nur Daten
  (`AIChecker.parse_reply`), `rules.deal_outcome` entscheidet: angenommen / Gegenangebot ≤ Limit /
  verfügbar → Telegram mit „🤝 …“; Ablehnung oder Gegenangebot > Limit → `willhaben_no_interest`;
  verkauft → still; jede andere Antwort ohne Nein (z.B. Reservierung, Abholtermin) = Preis okay → melden
  (Besitzer 10.12.2026; „🤝 Kein Nein zu deinem Vorschlag …“).
  Anzeige gelöscht/verkauft ohne Antwort → sofort vergessen + Chat aufräumen (11.12.).
  Nach der Absage (Ablehnung/Gegenangebot über Limit) wird der Chat weiter beobachtet (16.12., RX 6900 XT:
  Verkäufer lenkte nach dem Nein auf 400 € ein): klares Ja oder Gegenangebot ≤ Limit → Meldung „🤝 Verkäufer
  lenkt nach deiner Absage ein“; sonst nach 48 h wie bisher KI-Chatprüfung und Löschen. Die KI-Chatprüfung
  sieht die geplante Absage als letzte Nachricht („Käufer (Programm, wird jetzt gesendet)“); der
  Standard-Text des Bots (Preisvorschlag, „heute oder morgen abholen“) zählt nicht als Termin. Offen in `kv` `wh_deal:<ad_id>`.
  Kann der Bot nicht schreiben (Nachrichten aus, Tageslimit, Login) → sofort melden mit
  „✉️ Nicht verhandelt: Grund“. Vinted/Kleinanzeigen melden weiter sofort.
- 30-%-Regel (Besitzer 09.12.2026): Profile mit `price_history` (GPU, Ryzen, iPhone, Pixel,
  Nothing, Switch, Xbox, RAM, SSD, Osiris – NICHT Laptop/Mini-PC/MacBook) schreiben jedes
  Angebot unter dem eigenen Limit mit (Vinted + willhaben, Tabelle `price_log`, pro Profil +
  Modellschlüssel). willhaben-Angebot unter dem Limit: gibt es ≥ 15 Angebote in 28 Tagen und
  liegt der Preis NICHT unter den günstigsten 30 % → −10 % vorschlagen und SOFORT melden;
  sonst (günstigste 30 % oder zu wenig Daten) → „noch verfügbar?“ und erst nach dem Ja melden.
- Nachfragen bei unklarer CPU/RAM: gute Antwort → Verhandlung starten („Danke für die Antwort!“),
  unklare Antwort → NICHT melden (Besitzer 09.12.).
- Laptop/Mini-PC: DDR3/DDR2 in der Beschreibung = raus, `model_research` an (Modellnummer im Web).
- Alt aussehende Laptops (Besitzer 10.12.2026): KI-Feld `geraet_alter` (vor 2015 / 2015-2017 /
  2018-2020 / ab 2021 / unklar) aus Text + Fotos; `rules.age_problem` (Laptop/Mini-PC: bis 2017
  zu alt, DDR5: bis 2020). Zu alt und CPU unbekannt oder nur recherchiert → raus, vor Recherche
  und ohne Nachfrage. Eine in der Anzeige genannte CPU zählt mehr als die Schätzung. Recherche
  bekommt Titel/Text als Hinweis; mehrdeutige Namen (HP 630 vs. ProBook 630 G9) → alle
  Generationen. Vinted-„Marke“ ist kein Modellname. CPU-Regel kennt AMD A/E-Serie in jeder
  Schreibweise („Quad-Core A8-4500M“, „PRO A10“) und Athlon 3015e/3020e/3050U/3150U.
- Festpreis: Wortliste (inkl. „nicht vb“) ODER KI-Feld `verhandelbar = nein` → kein
  Preisvorschlag (über Limit: nicht melden; unter Limit: nur „noch verfügbar?“). Derselbe Text
  geht nie zweimal an dieselbe Anzeige (`wh_sent`).
  MacBook ab 2020: 15 Zoll, DDR3 und alte Baujahre im Text = raus.
- Aufgeräumter willhaben-Posteingang (Besitzer 10.12.2026, `willhaben_delete_chats`): Chats von
  Anzeigen, die NICHT gemeldet werden, löscht der Bot sofort (Ablehnung/Gegenangebot über
  Limit/unpassende oder unklare Antwort: erst `willhaben_no_interest`, dann löschen; verkauft
  oder keine Antwort in 48 h: nur löschen). Gemeldete Anzeigen (`kv` `wh_watch:<ad_id>`): hat der
  Besitzer nach `willhaben_followup_hours` (24 h) nicht selbst im Chat geschrieben → Absage
  (nur wenn Anzeige noch `active`) und Chat löschen; schreibt er selbst → bleibt. Löschen =
  `DELETE /webapi/chat-api/v1/conversations` mit `{"ids": [...]}` (wie der Papierkorb-Knopf).
- Äußerste Vorsicht beim Löschen (Besitzer 10.12.): Vor jedem Absagen/Löschen liest die KI den
  ganzen Chat (`AIChecker.check_chat`) mit Anlass und Absendern („Käufer (Programm)“ = Texte aus
  `kv` `wh_sent:<ad_id>`, „Käufer (selbst)“, „Verkäufer“): `loeschen` (nichts ausgemacht oder
  schon ohne Kauf beendet, auch wenn der Besitzer selbst abgesagt hat), `gekauft` (bleibt, als
  Kauf vermerkt), `offen` (Reservierung, Termin, laufende Verhandlung, Zweifel → bleibt).
  Hat der Besitzer selbst geschrieben, schickt der Bot KEINE eigene Absage. Gemeldete Chats
  werden alle 24 h erneut geprüft (höchstens 30 Tage).
- Ergebnis pro Anzeige in `listings.chat` („gelöscht“/„behalten“/„gekauft“), `chat_reason`, `chat_ts` –
  für die spätere Auswertung, was der Besitzer tatsächlich kauft.
- Cookie NICHT wachhalten (Besitzer 08.12.): keine Extra-Anfragen. Aber (15.12.) der Bot übernimmt wie ein
  Browser die Set-Cookie-Antworten von willhaben und speichert die erneuerte Sitzung in
  `data/willhaben_session.json` (600). Trägt der Besitzer ein neues Cookie in `.env` ein, gilt das neue. Beim Erneuern auf doppeltes Einfügen achten
  (zwei `BBX_JSESSIONID`: die spätere gilt).

## Hardware-Suchen (Besitzer 08.12.2026, Vinted + willhaben, „ganz normale Suchen“)

- NVIDIA (`gpu`): 1080 Ti 100, 3060 199, 3060 Ti 230, 3070 260, 3080 350, 4060 300, 4060 Ti 300,
  4070 450. AMD (`gpu_amd`, kein Suchwort mehr): 5700 90, 5700 XT 130, 6600 130, 6700 200,
  6700 XT 220, 6800 300, 6800 XT 350, 6900 XT 400. Varianten (Ti/Super/XT/GRE) = eigene Modelle.
- Ryzen 7 7800X3D 200 im Profil `ryzen` (eigener Schlüssel vor „Ryzen X3D“ 130).
- SSD (NVMe/SATA, intern) ab 960 GB bis 50 €: nur willhaben (`ssd`, interne Festplatten 5869);
  kleinere/unklare Größe nie melden (`min_capacity_gb`, kostenlose Titelprüfung + KI).
- In ca. 2 Wochen (Desktop-PC-Suche mit Bauchgefühl-Preisen + Gewichten) alle Preise neu besprechen;
  wo unsicher: günstigste 5 % laut Log, ggf. etwas abziehen.

## SIM-Lock (seit 12.12.2026)

- Handys (`check_simlock`: iPhone, Pixel, Nothing): SIM-/Netzsperre (z.B. „A1-Sperre“, „nur A1“) = raus.
  Kostenlos im Titel/Text (`rules.simlock_problem`, Verneinungen wie „ohne Simlock“/„simlockfrei“ zählen
  nicht), sonst KI-Feld `simlock` (Text + Fotos, z.B. Einstellungen „Netzbetreibersperre“), und in der
  Verkäufer-Antwort (`parse_reply` Feld `simlock` = ja → Absage).

## Laptop DDR5 Touch + Stift (seit 16.12.2026, nur willhaben)

- Profil `laptop_ddr5_touch`: wie „Laptop DDR5“ (gleiches Datenblatt `laptop_datenblatt`, DDR5-Regeln,
  Recherche, alle Fotos, Nachfrage), aber bis 400 € und `require_flags = [touchscreen, stift]`
  (KI-Felder `ai.FEATURE_FLAGS`: ja/nein/unklar; nein = raus). Nach den Fotos noch unklar und Modell
  bekannt → Web-Recherche (gleicher Aufruf/Cache wie die RAM-Recherche, Felder touchscreen/stift/
  drehbar_360 = ja/nein/teils); 'teils' (nur manche Varianten) oder weiter unklar = raus.
  Kostenlose Vorprüfung `require_any` (touch, x360, yoga, 2-in-1, stift …). Hat eine andere Suche
  die willhaben-Anzeige schon angeschrieben, meldet die zweite nichts (keine Doppelten).

## Pausierte Vinted-Suchen (Besitzer-Entscheidung 04.12.2026)

- Auf Vinted pausiert: iPhone, Google Pixel, Nothing Phone (3), MacBook ab 2020, Nintendo
  Switch, RAM. Die willhaben-Suchen dazu laufen weiter. Nicht ohne Rückfrage fortsetzen.

## Laptop mit DDR5 (seit 04.12.2026)

- Läuft nur auf willhaben (Besitzer 04.12.: Vinted-Suche „Laptop DDR5“ pausiert lassen).
- Profil `laptop_ddr5` (bis 300 €, willhaben Notebooks), `cpu_check =
  "ddr5"`. Besitzer-Entscheidung 04.12.: Der Laptop muss **für DDR5/LPDDR5 gebaut** sein; eine
  DDR5-fähige CPU allein reicht NICHT (z.B. HP ProBook 440 G9: i5-1235U, aber DDR4). Fehlender
  RAM ist ausdrücklich okay (dann zählt der Typ der Steckplätze bzw. des Modells).
- Regeln (`rules.cpu_check_problem`): CPU ohne DDR5-Fähigkeit (`cpu.ddr5_problem`) schließt
  aus. RAM-Typ aus dem Text (`ram_from_text`, nicht verneint; DDR4 im Text = kostenlos raus,
  noch vor der KI), sonst KI-Feld `ram_typ` (Text/Fotos, nie aus der CPU abgeleitet), sonst
  Recherche. RAM-Typ unklar = nicht melden.
- `model_research`: Nur wenn die Anzeige es nicht entscheidet, aber `geraet_modell` bekannt
  ist, sucht die KI das Modell im Web (`AIChecker.research`: CPUs + RAM-Typen,
  web_search_20250305, max. 2 Suchen, ca. 1,2 Cent). Pro Modell in `kv` gecacht
  (`research2:<modell>`), Tageslimit `ai.max_research_per_day`. Varianten mit DDR4 und DDR5:
  nur die Fotos können entscheiden.
- Guthaben-Warnung: Bei „credit balance too low“ schickt der Bot einmal pro Tag eine
  Telegram-Nachricht (30.11.–04.12.2026 war das Guthaben leer, der Bot war 4 Tage blind).

## Architektur-Prinzipien (nicht ohne Rückfrage ändern)

- Die KI (Claude Haiku 5.5, Thinking aus, Structured Outputs) liefert nur JSON. Ob eine
  Anzeige gemeldet wird, entscheidet `rules.py`.
- Erst die kostenlosen Filter, dann Beschreibung, Stichwörter, KI-Text-Check und zuletzt
  der Foto-Check in voller Auflösung.
- Suchen werden per Telegram verwaltet (Link schicken, `/menu`). Profile stehen in
  `profiles.toml`.

## Befehle

```bash
.venv/bin/python -m flip_scout --diagnose      # Vinted-Verbindung prüfen
.venv/bin/python -m flip_scout --test-notify   # Telegram-Test
.venv/bin/python -m flip_scout --once          # ein Durchlauf
.venv/bin/pip install -e ".[dev]" && .venv/bin/pytest -q && .venv/bin/ruff check src tests
```
