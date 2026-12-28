# OpenPrint – automatischer Rollendruck für den Canon imagePROGRAF PRO-2600

Ersetzt den Layout-Teil einer kommerziellen RIP-Software durch ein eigenes, kostenloses Programm.
Bestellungen kommen in einen Ordner. Das Programm ordnet sie auf der Rolle an, rechnet die
Farben ins Papierprofil um, erzeugt ein PDF mit Schnittmarken und schickt es an den Drucker,
sobald sich ein Batch lohnt oder eine Bestellung zu lange wartet.

Stand: **Version 0.1, Kern fertig und getestet, ohne echten Drucker.** Der Teil, der das PDF
an den Drucker schickt, muss am Gerät noch geprüft werden (siehe Checkliste unten).

## Aufbau: Kern und Druckermodelle

Der Kern (`autoprint/`, `shop/`) ist druckerunabhängig. Alles Drucker-Spezifische liegt in
`printers/<modell>/`: Rollenbreiten, Ränder, Sendearten, Farbraum der Profile (`printer.toml`),
die Papiere (`papers.toml`) und ICC-Profile (`profiles/`). `config.toml` wählt das Modell mit
`printer_model`; im Admin («Druck» → «Drucker») lässt sich umstellen (`steuerung/drucker.json`). Zurzeit gibt es das Referenzmodell `canon-pro-2600`; wie ein weiterer Drucker
dazukommt, steht in [printers/README.md](printers/README.md).

## Ablauf

```
Shop ──► Google Drive: inbox/  (Bild + JSON)       Admin ──► Google Drive: steuerung/
            │  python -m autoprint run (Zeitplaner, z. B. alle 15 Min.)
            ▼
   Eingang prüfen ──► abgelehnt? → rejected/ mit Grund
            │
   «Jetzt drucken» oder «Bestellung sofort drucken» angefordert? ──► sofort drucken
            │
   Sonst nur zur Prüfzeit (täglich, Standard 09:00), für das eingelegte Papier:
     Drucklauf fällig (alle 7 Tage)?
       ja   ► alle offenen Drucke auf die kommenden Druckläufe verteilen (siehe unten)
              und den Anteil dieses Laufs drucken. Immer dabei: was vor dem NÄCHSTEN
              Drucklauf fertig sein muss (Abholtermin minus 2 Tage Puffer, oder kein Termin).
              Gar nichts da: Düsenpflege-Farbstreifen.
       nein ► nur drucken, wenn sonst ein Abholtermin verpasst würde (Sicherheitsnetz)
            │
   Nachfrist (30 Min.): späte Bestellungen kommen noch mit, dann:
   Anordnung auf 610 mm, Bilder zuschneiden, ins Papier-ICC umrechnen, PDF + Vorschau-PNG
   (passt nicht alles Fällige auf einen Bogen: weitere Batches im selben Lauf)
            │
   Senden (dryrun | windows | direct) ──► Status in SQLite
```

Automatisch gedruckt wird also nur einmal pro Woche; so trocknet die Tinte nicht ein, und jeder
Drucklauf hat möglichst etwas zu tun. Der Shop bietet Abholtermine frühestens 9 Tage nach der
Bestellung an (7 Tage Takt + 2 Tage Puffer); dann reicht der Wochentakt immer, und das
Sicherheitsnetz greift nur, wenn im Admin ein Termin vorverschoben wird.

### Verteilung auf mehrere Wochen

Liegen Abholtermine weit voraus (z. B. Ferien), plant jeder Drucklauf alle offenen Drucke auf
die Wochen bis zu ihrem Termin vor (`autoprint/distribute.py`). Jede Woche soll ungefähr ihren
fairen Anteil an Druckfläche bekommen (12 ähnliche Drucke über 4 Wochen: etwa 3 pro Woche) und
den Bogen dabei möglichst gut ausnutzen. Eine leere Woche ist teuer (dann gäbe es nur den Farbstreifen).

Der Bogen dieser Woche hat Vorrang: Er wird zuerst so voll wie möglich gemacht (wenig Abfall),
dann kommen die späteren Wochen (jede zählt 70 % der vorherigen). Dafür werden Drucke so lange
zwischen dieser und den späteren Wochen getauscht, wie dieser Bogen besser gefüllt wird, ohne dass
die späteren zu stark leiden. Er wird nie schlechter als bei einer reinen Gleichverteilung. Die
Rechnung dauert einige Sekunden; `status.txt` rechnet sie nur neu, wenn sich etwas geändert hat.

Bilder werden gedreht, wenn es passt. Die Anordnung probiert zwei Verfahren und nimmt das
kürzere: Streifen quer über die Rolle mit gestapelten Spalten, und freie Flächen, die immer weiter
geteilt werden (so passen z. B. zwei 10×15 nebeneinander unter ein 20×30). Beide lassen sich mit
geraden Schnitten durch die Zwischenräume trennen. Mehr als etwa 84–86 % Ausnutzung sind bei vielen
10×15 kaum möglich: Rand, Zwischenräume und Breiten, die nicht genau auf 600 mm aufgehen, kosten
den Rest.

Der Zwischenraum zwischen den Drucken (Standard 8 mm in `config.toml`, im Admin unter
«Druckplanung» änderbar, 4–20 mm) enthält Anschnitt, Schnittmarken und Beschriftung. Schnittmarken
und Schrift passen sich an: Unter 6 mm werden die Marken kürzer (bei 5 mm 1 mm lang), bei 4 mm wird
auch die Schrift kleiner (4 pt). Die Beschriftung liegt immer zwischen dem eigenen Anschnitt und dem
des nächsten Drucks. Weniger Zwischenraum spart vor allem Länge (pro Reihe die Differenz), quer
über die Rolle bringt er nur etwas, wenn dadurch ein Druck mehr nebeneinander passt.

Gedruckt wird nur der Anteil dieser Woche. Beim nächsten Drucklauf wird alles neu verteilt,
auch die inzwischen eingetroffenen Bestellungen: Sie landen dort, wo sie die Ausnutzung am
meisten verbessern, und bereits verplante Drucke dürfen dafür die Woche wechseln. Kein Druck wird
nach seinem Termin geplant. Die Vorschau im Admin («PDF-Layout bauen») und `status` zeigen die
geplanten Wochen mit Anzahl und Ausnutzung.

Ein Lauf ausserhalb der Prüfzeit macht fast nichts: Eingang annehmen und in `steuerung/` nachsehen,
ob «Jetzt drucken» gedrückt wurde. Er liest nur lokale (von Drive gespiegelte) Ordner und ruft
keinen Server auf. Wer «Jetzt drucken» nicht so schnell braucht, stellt den Zeitplaner auf
stündlich oder seltener.

## Lokal testen (Entwicklungs-Mac)

```
tools/demo.sh        # oder: tools/demo.sh 25   für 25 Testbestellungen
```
Legt beim ersten Mal eine Python-Umgebung in `~/.venvs/autoprint` an, erzeugt Testbestellungen,
baut einen Batch im Testmodus und öffnet PDF und Vorschau. Gedruckt wird nichts. Die alten
Testdaten werden jedes Mal gelöscht.

Tests: `~/.venvs/autoprint/bin/python -m unittest discover -s tests -v`

Testbestellungen im lokalen Shop: `~/.venvs/autoprint/bin/python tools/testbestellungen.py` legt 8 bezahlte
Bestellungen mit 3–10 Drucken an (vor allem 10×15, nur Canon-Papier), alle auf den letzten buchbaren Abholtag.

## Shop (Prototyp)

```
tools/shop.sh        # Shop: http://127.0.0.1:8600   Admin: http://127.0.0.1:8600/admin
```

### Konten, Stufen und Vorteile

Der Admin ist offen (nur lokal), bis es ein Admin-Konto mit Passwort gibt. Danach braucht alles ausser dem
Shop selbst und der Gästeseite (`/e/<code>`) eine Anmeldung als Admin. Das erste Konto legt man im Admin
unter «Personen» an oder mit:

```
~/.venvs/autoprint/bin/python -m shop admin du@example.ch     # auch, wenn sich niemand mehr anmelden kann
```

**Dev-Modus:** `python -m shop dev` (so startet auch `tools/shop.sh`) öffnet den Admin auf dem eigenen Computer ohne
Anmeldung, auch wenn es Admin-Konten gibt; oben rechts steht dann «Dev-Modus». Er gilt nur für den Browser auf
demselben Computer, nicht über Tunnel oder Proxy. Auf einem Server immer `python -m shop` ohne `dev` starten.
Die Anmeldung selbst ausprobieren: `tools/shop.sh --login`.

| Stufe | Wer | Kann |
|---|---|---|
| Kunde/Kundin | wer sich im Shop registriert | eigene Bestellungen sehen, Adresse speichern |
| Community-Mitglied | von einem Admin ernannt | dazu die Vorteile dieser Stufe |
| Admin | von einem Admin ernannt | alles im Admin, auch andere Admins ernennen und entfernen |

- **Vorteile** stellt ihr unter «Personen» pro Stufe ein: Rabatt in Prozent und Gratisdrucke pro Monat, auf
  Wunsch nur für Drucke bis zu einem Preis oder in einem Grössenbereich (kleinste und grösste Grösse, z. B.
  `13 x 18` bis `A3`; leer = keine Grenze). Am Anfang stehen alle auf 0. Der Server rechnet sie beim Bestellen
  ab; kostet eine Bestellung nichts, geht sie ohne Zahlung in den Druck.
- **Neue Person:** Sie bekommt per E-Mail einen Link für ihr Passwort (7 Tage, einmal benutzbar). Ohne
  E-Mail-Versand, oder mit «Passwort-Link», steht der Link im Admin zum Weitergeben.
- **Passwort vergessen:** auf der Anmeldeseite, der Link kommt per E-Mail (2 Stunden gültig).
- **Adresse bestätigen:** Nach dem Registrieren kommt ein Link per E-Mail. Erst danach erscheinen auch
  Bestellungen im Konto, die mit dieser Adresse ohne Login gemacht wurden, und erst danach gelten Vorteile
  der Stufe «Kunde/Kundin» (ausser im Testbetrieb ohne E-Mail). Vorher übernimmt man eine Bestellung mit
  ihrem Link: «In mein Konto übernehmen». Unbestätigte Adressen sind unter «Personen» markiert.
- Der letzte Admin lässt sich nicht entfernen, sonst wäre der Admin wieder offen.
- Niemand sperrt sich selbst aus: Das eigene Admin-Konto kann nur ein anderer Admin herabstufen, sperren oder löschen.
  Solange der Admin noch offen ist, wird ein Konto mit Passwort nur dann zum ersten Admin, wenn du damit angemeldet bist.
  Passwort vergessen: `python -m shop admin <e-mail>` (steht auch auf der Anmeldeseite).
- Bestellen geht weiterhin ohne Konto.

`OPENPRINT_ADMIN_PASSWORD` (Umgebungsvariable) ist ein gemeinsames Admin-Passwort und geht auch neben den
Konten. Der Schlüssel für die Anmeldungen liegt im lokalen Ordner (`shop_secret.key`) oder in
`OPENPRINT_SECRET_KEY`. Nichts davon gehört in `config.toml` (öffentliches Repository).

### Auflösung und Betrachtungsabstand

Das Auge trennt Details von etwa einer Bogenminute. Ein Druck wirkt darum scharf ab `8733 / dpi` Zentimetern
(200 dpi: 44 cm, 100 dpi: 87 cm). Als üblicher Abstand gilt die Diagonale des Drucks, mindestens 40 cm.

| Stufe | Wann | |
|---|---|---|
| sehr gut / gut | ab 300 / ab 200 dpi (`warn_dpi`) | auch aus der Nähe scharf |
| nicht optimal | darunter | bestellbar, mit dem Abstand, ab dem der Druck scharf wirkt |
| zu gering | auch aus dem 1.5-Fachen der Diagonale nicht scharf | wird abgelehnt |

Das Minimum ist nie höher als `min_effective_dpi` (150) und nie tiefer als `min_far_dpi` (60): bis A4 150 dpi,
30×40 116, 50×70 68, 60×90 60 dpi. `min_far_dpi = 150` stellt die alte, für alle Grössen gleiche Grenze wieder her.
Beim Gestalten kann man den Abstand selbst wählen; das ändert nur den Hinweis, nicht das Minimum. Shop, Einlesen,
Anlässe und Druckeingang rechnen gleich (`autoprint/quality.py`), darum Shop und Druck-PC zusammen aktualisieren.

### E-Mails

Der Shop verschickt: Adresse bestätigen, Passwort, Einladung, Bestellbestätigung (nach der Zahlung),
abholbereit und verschobener Abholtermin. Einrichten in `config.toml` unter `[email]`: Mailserver, Benutzer,
Absender und die öffentliche Adresse des Shops. Das Passwort kommt aus der Umgebungsvariable
`OPENPRINT_SMTP_PASSWORD`, nie aus `config.toml` (öffentliches Repository). Danach unter «E-Mails» im Admin
eine Test-E-Mail senden.

- **Ohne Mailserver (Standard)** wird nichts verschickt; die E-Mails stehen im Admin unter «E-Mails» zum Lesen.
- Ein Ausfall des Mailservers hält keine Bestellung auf: Die E-Mails warten und werden später nochmals versucht.
- Verschickt wird nur verschlüsselt und nur, solange `python -m shop` läuft.

**Für Kundinnen und Kunden**
- Startseite mit Papieren, Preistabelle und häufigen Fragen
- **Gestalten:** Bild hochladen, Ausschnitt verschieben und zoomen, Papier, Fotoformat (10×15 bis 60×90)
  oder eigene Grösse, Hoch-/Querformat, «Zuschneiden» oder «Ganzes Bild», weisser Rand, Anzahl. Druckqualität
  und Preis werden laufend angezeigt; ist die Auflösung zu tief, geht es nicht in den Warenkorb.
  Die Beurteilung richtet sich nach dem **Betrachtungsabstand** (siehe unten).
  Nach «In den Warenkorb» geht es mit einem leeren Editor weiter («Weiteres Bild hochladen»).
- **Warenkorb:** Vorschaubilder, Anzahl ändern, bearbeiten, entfernen. Er bleibt im Browser gespeichert.
- **Kasse:** Kontakt, Rechnungsadresse (CH/LI), **Abholtermin** (Tag + Zeitfenster), Zahlung, AGB.
  Kein Versand, nur Abholung.
- **Zahlung:** vorerst eine Testzahlung (siehe unten).
- **Bestätigung und «Bestellung verfolgen»** (Bestellnummer + E-Mail): Bestellt → Bezahlt →
  Gedruckt → Abholbereit → Abgeholt, pro Druck mit Stand, dazu der Abholtermin.

**Für dich (`/admin`)** mit den Reitern Bestellungen, Druck, Papier & Lager, Preise & Kosten, Abholtermine, Anlässe,
Abgeschlossen, Personen und E-Mails
- Überblick mit Zahlen zuoberst; Bestellungen nach Stand filtern oder suchen.
- Bestellungen mit Vorschaubildern und Abholtermin; «abholbereit melden», sobald alle Drucke einer
  Bestellung gedruckt sind, danach «abgeholt». Den Termin einer Bestellung kannst du in der Liste
  verschieben (auch auf «Termin folgt»); der Drucker erfährt das neue Datum, der Kunde
  bekommt eine E-Mail.
- **Abholtermine:** Ihr tragt die konkreten Tage ein, an denen ihr vor Ort seid, mit Zeitfenstern
  (`10:00-12:00, 14:00-17:00`) und interner Notiz. Kunden sehen nur Tage, die mindestens die
  Vorlaufzeit (Standard 9 Tage = Drucklauf alle 7 Tage + 2 Tage Puffer) entfernt sind. Pro Tag steht, wie viele Bestellungen ihn gewählt haben.
  Vergangene Tage verschwinden von selbst. Ist kein Tag freigeschaltet, kann trotzdem bestellt
  werden: Die Bestellung kommt mit «Termin folgt» herein und ist im Admin markiert.
- **Papiere:** pro Papier «im Shop bestellbar», «nur intern (Anlässe)» oder «nicht verwendet», dazu
  Name, Beschreibung, Preis pro Format und der Grössenbereich im Shop (kleinste und grösste Grösse; gilt auch
  für eigene Grössen und für beide Seiten, 20×60 passt also nicht in «bis 30×40»). Interne Papiere (z. B. teures Fine-Art oder Einzelblätter)
  sieht kein Kunde, sie sind nur für Anlässe wählbar. In `papers.toml` gibt `intern = true` den Anfang vor.
  Gespeichert in `shop/papers.json` im lokalen Ordner; ohne Eintrag gelten die Werte aus
  `config.toml`.
- **Abgeschlossen** (`/admin/abgeschlossen`): Sobald eine Bestellung «abgeholt» (oder abgebrochen) ist,
  verschwindet sie aus «Bestellungen & Druck» und ihre Drucke aus der Liste «Drucke»; sie steht dann hier,
  mit Suche (Nr., Name, E-Mail) und Monatsfilter. Darüber das **Druckbuch**: pro Monat alle Drucke
  (Shop, Nachdrucke, Anlässe) nach Grösse, Papier und Rolle/Einzelblatt, dazu die Druckfläche, die
  verbrauchten Rollenmeter pro Papier und die Blätter pro Format (Düsenpflege separat). «CSV» lädt den
  Monat als Tabelle (Monat; Grösse; Papier; Medium; Drucke) für Excel.
- **Papier hinzufügen:** im Admin unter «Papiere» als Rolle (mit Breite) oder «nur Einzelblätter»,
  dazu Beschreibung, Farbwiedergabe und bei Bedarf eigene Windows-Druckerwarteschlangen. Neue Papiere
  sind zuerst «nur intern».
- **Blattpapier im Shop:** Ein Papier nur als Einzelblatt kann auch «im Shop bestellbar» sein (Preise wie
  bei Rollenpapier). Kunden sehen dann nur die Grössen, für die ein Blattformat an Lager ist, das den Druck
  samt Schnittmarken fasst; ist kein passendes Blatt da, verschwindet das Papier aus dem Shop. Grössen
  unter dem kleinsten Blatt, das der Drucker einzieht (PRO-2600: 15,24 × 20,32 cm, 5 mm Spielraum, also
  ab 15 × 20 cm), gibt es auf Einzelblatt nie: 10×15 käme auf ein 15×20-Blatt, die Hälfte wäre Abfall.
  Das gilt auch für Gäste bei Anlässen und für die Zuordnung im Eingang. Solche
  Drucke kommen nie in einen Drucklauf: Der Drucker-PC legt sie (Status «station») auf das kleinste
  passende Blatt an Lager, mehrere auf einen Bogen, sobald sie da sind, und zeigt sie an der
  Druckstation als «Shop-Bestellung auf Einzelblatt» mit Abholtermin. Kommen weitere Bestellungen dazu,
  werden die wartenden Bogen neu gefüllt. Gedruckt wird erst, wenn dort jemand das Blatt einlegt und
  bestätigt; die Blätter werden vom Lager abgezogen. «Nicht drucken» stellt die Drucke zurück (in der
  Übersicht wieder freigeben); nach einem Fehler kommen sie von selbst wieder an die Druckstation.
  Gespeichert in `steuerung/papiere.json`; der Drucker-PC kennt sie ab seinem nächsten Lauf.
  Steht ein Name auch in `papers.toml`, gilt `papers.toml`. Danach ICC-Profil hochladen und im «Lager»
  den Bestand eintragen. Ein Papier kann eine Rolle und mehrere Blattformate haben (Bestand pro Format).
- Druckerei: eingelegtes Papier, «PDF-Layout bauen» (zeigt, was der nächste Drucklauf drucken würde),
  «Drucklauf simulieren» (nur Testmodus: stellt die Uhr auf den nächsten geplanten Drucklauf und druckt
  genau den Bogen aus der Vorschau; jeder weitere Klick simuliert den Lauf danach), **«Jetzt drucken»** (druckt den nächsten Batch auch bei schlechter Ausnutzung) und pro
  Bestellung **«sofort drucken»** (ihre Drucke kommen zuerst auf den Bogen; liegt das falsche Papier,
  steht «Papier wechseln» da, und sie wird gedruckt, sobald das Papier eingelegt ist).
  Beides legt eine Datei in `steuerung/` auf Drive; der Drucker-PC sieht sie beim nächsten Lauf.
  Eine Anforderung gilt einmal; «Jetzt drucken» verfällt nach 24 Stunden, «sofort drucken» nach 14 Tagen.
- **Batches:** «Geplant» zeigt nach «PDF-Layout bauen» jeden kommenden Drucklauf als Bogen (Bild und PDF),
  so wie er heute verteilt ist. «Erstellt» listet alle Batches, die der Drucker-PC gebaut hat (Datum, Status,
  Bestellungen, Ausnutzung, Grund), mit Bild und PDF, solange das Aufräumen sie nicht gelöscht hat.
- **Nachdruck nach Fehldruck:** Unter «Erstellt» das fehlgedruckte Bild direkt im Bogen anklicken: Der Bogen
  öffnet sich gross, das Bild ist schon gewählt. Weitere Bildfelder anklicken (nochmals klicken hebt die Wahl
  auf), optional einen Grund angeben und wahlweise «Sofort drucken» (sonst kommen sie in den nächsten
  Drucklauf). Schon nachgedruckte Bilder sind im Bogen gestrichelt markiert. Der Drucker-PC legt für jedes
  Bild einen neuen Druck `<Druck>-n1` (dann `-n2` …) an: gleiches Original, gleicher Ausschnitt, Rand und
  Abholtermin, auf dem Bogen mit «Nachdruck» beschriftet. Die Bestellung zeigt so lange «Wird gedruckt», bis
  der Nachdruck gedruckt ist. Das geht, solange das Original noch da ist (Aufräumen: 60 Tage); ist das Bild
  des Bogens schon gelöscht, zeigt der Bogen die Felder als Plan mit Druck-Nummer und Name. Bei Batches aus der
  Zeit vor dieser Funktion liest der Shop die Positionen einmal aus dem PDF (Schnittmarken und Beschriftung).
- **Druckplanung:** Drucklauf alle … Tage (Standard 7), Prüfzeit, Nachfrist, Puffer vor dem
  Abholtermin, Zwischenraum zwischen den Drucken, Düsenpflege an/aus; dazu wann der nächste Drucklauf ist. Gespeichert in
  `steuerung/einstellungen.json`, gilt ab dem nächsten Lauf und hat Vorrang vor `[triggers]` in `config.toml`.
- **Düsenpflege:** Hat ein Drucklauf gar nichts zu drucken (es kann gut mehrere Tage nichts kommen),
  druckt er einen Farbstreifen (alle Farbtöne, dunkle Töne, Primärfarben, Graukeil; 610 × 200 mm Papier).
  Der Drucker sollte trotzdem eingeschaltet bleiben: Canon reinigt die Düsen dann auch selbst.
- **ICC-Profile hochladen:** pro Papier im Bereich «Papiere im Shop». Angenommen werden nur
  RGB-Druckerprofile (.icc/.icm). Sie landen auf Drive in `profile/<papier>.icc` und haben Vorrang
  vor `papers.toml`; der Drucker-PC rechnet ab dem nächsten Lauf damit um.
- **Papierkatalog:** «Papier & Lager» → «Aus dem Katalog» enthält alle Photo-Rag-Papiere von Hahnemühle und die Reihe
  Ilford Galerie mit Gewicht, Dicke und Oberfläche (`printers/papierkatalog.toml`, Herstellerangaben Dezember 2026).
  Ausgewählte Papiere werden angelegt («nur intern») und stehen dann im Lager, für Anlässe und mit Preisen im Shop bereit.
  Beim «Einkauf erfassen» lassen sich Katalogpapiere direkt wählen; sie werden dabei angelegt. Für den Weg `windows`
  braucht jedes Papier noch seine Druckerwarteschlange.
- **ICC-Profile der Hersteller:** `tools/profile_holen.py` lädt die Profile und `.am1x`-Dateien von Hahnemühle und
  Ilford für den PRO-2600 nach `profile/hersteller/` (rund 190 MB, nur Fehlendes). Beim Anlegen aus dem Katalog bekommt
  das Papier sie automatisch, samt Medientyp und Schwarztinte dazu; ein eigenes Profil wird nie ersetzt. Welche Datei zu
  welchem Papier gehört, steht in `printers/canon-pro-2600/papierprofile.toml`. Die Dateien gehören den Herstellern und
  dürfen nicht ins öffentliche Repo. Ohne passendes Profil: Ilford Crystal Gloss, Gold Fibre Silk und Echizen 90.
- **Papiereigenschaften:** pro Papier Gewicht, Dicke, Medientyp im Treiber, Schwarztinte, Trocknungszeit, Schnitt,
  Rollenkern und eine Notiz (`steuerung/papiereigenschaften.json`), dazu die Mediendatei des Papierherstellers
  (Canon: `.am1x`, liegt als `profile/<papier>.am1x`). Das ist zum Nachschlagen beim Einrichten: OpenPrint schickt nichts
  davon an den Drucker. Die `.am1x`-Datei ist ein geschlossenes Canon-Format, OpenPrint liest keine Werte daraus;
  installiert wird sie mit Canons Media Configuration Tool. Sie gilt nur für ihr Druckermodell (eine Datei für den
  PRO-1100 passt nicht); nennt der Dateiname ein anderes Modell, warnt der Admin.
- **Sortierliste** pro Batch: Ein Batch mischt Drucke verschiedener Bestellungen. Die Liste zeigt,
  welche Drucke zu welcher Bestellung gehören und ob die Bestellung danach komplett ist.
  Auf dem Bogen steht unter jedem Druck, ausserhalb der Schnittmarken:
  `2612-0003-2-k1 · Anna Muster · Abholung 23.01. · 42×29.7 cm` = Bestellung 2612-0003, Position 2,
  Exemplar 1, Kunde, Abholtag, Format. Ist der Text zu lang, wird er kleiner (bis 4 pt) und dann gekürzt.
- **Obergrenze überall:** pro Papier zwei Regler (kurze und lange Seite) für den grössten Druck. Sie gilt im Shop,
  für Gäste, an Anlässen und beim Einlesen (`steuerung/grenzen.json`). Regler ganz rechts = was der Drucker kann.
  Schon bezahlte Bestellungen werden trotzdem gedruckt.
- **Lager:** «Einkauf erfassen» für Rollen, Blattware und Tinte, Restlänge jeder Rolle und pro Papier eine Liste
  aller Blattformate mit einem Feld für die Anzahl: Zahl = gezählter Bestand, «+10» / «−3» = dazu / weg,
  dann «Zählung speichern» (oder Enter). Geänderte Felder sind markiert. Pro Papier zeigen Tanks wie bei der Tinte
  den Füllstand: Voll = eine neue Rolle bzw. eine ganze Packung, orange = knapp, rot = Reserve oder leer. Siehe «Papierlager».
- **Preise & Kosten:** Verkaufspreise eintragen, was ein Druck kostet und was davon übrig bleibt, siehe «Kosten und Marge».
  Blattformate (printer.toml, gängig bis A2): 15×20, 20×25 (8×10″), Letter, 20×30 (8×12″), A4, 24×30,
  28×36 (11×14″), 30×40, 28×43 (11×17″), A3, 30×45, A3+ (13×19″), 40×50, 41×51 (16×20″), 40×60,
  43×56 (17×22″), A2. Schmaler als 152,4 mm (10×15, 13×18, A5) zieht der PRO-2600 nicht ein.
- **Papier wechseln:** Braucht ein Abholtermin in den nächsten Tagen ein anderes Papier als das
  eingelegte, steht das rot in der Druckerei, in `status.txt` und im Log.

**Anlässe (`/admin/anlaesse`)**

Für Drucke ausserhalb des Shops, z. B. an einem Event. Alles geschieht online; der Drucker-PC druckt
erst, wenn dort jemand bestätigt (siehe «Druckstation»).
- **Anlass:** ein Name, z. B. «Weihnachtsmarkt 2026». Er steht auf der Beschriftung.
- **Fotos:** hineinziehen oder auswählen. Vorher wählen: Grösse, Papier,
  «füllend» oder «ganz», Anzahl, randlos. Jedes Foto kann eine andere Grösse und ein anderes
  Papier haben. Ein Klick auf ein Foto plant es nochmals ein (z. B. eine zweite Grösse).
- **Papiere für diesen Anlass:** jedes Papier ein- oder ausschalten, gilt sofort. Daneben steht, was an
  Lager ist und welche Grössen Gäste sehen. Eingeschaltete Papiere wählen Gäste frei; ausgeschaltete, die
  an Lager sind, können sie nur **anfragen**. Eigene Fotos gehen nur auf eingeschaltete Papiere. Was schon
  eingeplant ist, bleibt. Zwei Regler pro Papier legen den grössten Druck an diesem Anlass fest (kurze und lange
  Seite), höchstens bis zur Obergrenze unter «Papier & Lager».
- **Freie Grösse auf der Rolle:** Gäste dürfen auf Rollenpapier jede Grösse von 5 cm bis zur Obergrenze eingeben. Abschaltbar.
- **Voreinstellungen:** Papiere, Obergrenzen, Grössen, freie Grösse, «Wenn beides geht» und Preise für Teilnehmer unter einem Namen speichern
  und auf andere Anlässe anwenden, auch gleich beim Anlegen.
- **Ausschnitt:** Der Knopf «Ausschnitt» (Anträge, Rolle, Blattware) öffnet das Bild zum
  Verschieben, Zoomen und Wechseln zwischen Hoch- und Querformat. Geht, bis der Druck freigegeben ist.
- **Rolle, Blattware, Anträge:** Zwischen den beiden Pools und den Anträgen wechselt man mit dem Umschalter oben.
  Drucke von Gästen ordnen sich von selbst zu: zur Rolle, wo es geht, sonst auf das kleinste passende Blatt an
  Lager. Unter «Einreichen durch Gäste» lässt sich «Wenn beides geht» auf Blattware oder «nachfragen» stellen.
  **Wechseln:** «Auf Blatt» bei einem Rollendruck (bei mehreren Stück alle oder «nur 1»), «Auf Rolle» in der Liste
  neben dem Bogen. Die Knöpfe erscheinen nur, wenn von diesem Papier Rolle und passende Blätter an Lager sind. Eigene Fotos kommen in den Pool, der offen ist.
- **Rolle:** Rollendrucke aller Anlässe sammeln sich, getrennt nach Papier. Zuoberst steht pro
  Papier, wie viele Drucke warten, wie viel Rolle das braucht und ob die Rolle reicht, darunter die **Anordnung auf der
  Rolle** mit Auslastung in Prozent: so, wie gedruckt würde, wenn man jetzt startet (ab 100 Drucken vorläufig).
  **«Rollendruck starten»** schickt alle wartenden Drucke dieses Papiers zusammen an die
  Druckstation; dort werden sie automatisch angeordnet (gleich wie die Druckläufe, bei Bedarf in
  mehrere Bogen). So wartet man, bis sich genug gesammelt hat, und nutzt die Rolle gut aus. Die
  wöchentlichen Druckläufe rühren den Pool nicht an.
- **Blattware:** A4, A3, A3+, A2, A1 oder eine eigene Grösse, jedes Blatt mit eigenem Papier.
  Fotos kommen an die nächste freie Stelle; ist ein Blatt voll, kommt ein neues dazu. Anordnen von
  Hand: Drucke ziehen (sie rasten im Raster ein), Pfeiltasten, R dreht, Entf entfernt. «Automatisch
  anordnen» ordnet ein Blatt platzsparend an. Rot heisst überlappend oder ausserhalb des
  bedruckbaren Bereichs, so geht es nicht; orange heisst zu wenig Abstand oder Auflösung «nicht optimal».
  **«Freigeben zum Drucken»** schickt das Blatt an die Druckstation. Danach ist es nicht mehr änderbar.
- **Randlos:** Einzelblätter, wenn `printer.toml [sheets] borderless = true`. Auf der Rolle nur bei
  Rollenbreiten aus `borderless_roll_widths_mm`, und eine Seite des Drucks muss die Rollenbreite sein
  (z. B. A1 auf der 610-mm-Rolle). Randlose Drucke haben keine Schnittmarken und keine Beschriftung.
- **Freigaben und Druckstatus:** pro Freigabe «unterwegs», «wartet am Drucker», «druckt»,
  «gedruckt», «Fehler» oder «abgebrochen». Ein abgebrochener Rollendruck lässt sich «zurück zur Rolle» legen.
- **Einreichen durch Gäste:** «Einreichen offen» gibt einen Code und den Link `/e/<code>`. Gäste
  gestalten dort vom eigenen Handy jeden Druck mit demselben Editor wie Kunden im Shop: Papier,
  Grösse, Ausrichtung, Ausschnitt (verschieben, zoomen) oder ganzes Bild, weisser Rand, Anzahl.
  Angeboten wird nur, was ihr erlaubt **und was an Lager ist**: eine Grösse auf einem Papier nur, wenn
  dessen Rolle genug hat (nicht in der Reserve) oder ein Blattformat mit Blättern an Lager sie samt
  Schnittmarken fasst (Einzelblatt erst ab dem kleinsten Blatt des Druckers, 15 × 20 cm). Ein Papier
  ohne Rolle und ohne passende Blätter ist nicht wählbar. Bei «(auf Anfrage)» sieht der Gast auf der
  gleichen Seite (im gleichen Browser), ob ihr zugesagt oder abgelehnt habt.
  Höchstens 40 Fotos pro Einreichung, je 80 MB, alle Dateiformate wie im Shop (siehe «Farben und Dateiformate»).
- **Anträge:** Was sich nicht von selbst zuordnen lässt, nach Person: angefragtes Papier, nichts Passendes an Lager
  oder «nachfragen». Jeder Druck ist so abgebildet, wie er gedruckt wird (Ausschnitt, Rand), mit Grösse, Papier,
  Anzahl und dpi. Bei angefragtem Papier sagt ihr **Ja** oder **Nein**; nach dem Ja geht der Druck von selbst
  in den passenden Pool, ein Nein lässt sich zurücknehmen. Sonst wählt ihr «Rolle» oder «Blattware». Darunter steht
  jede Einreichung mit dem, was schon zugeordnet ist. «neu» heisst: seit deinem letzten Besuch gekommen.
- **Reicht noch für:** links steht pro Papier, wie viele Drucke der gewählten Grösse etwa noch möglich sind (Rolle ohne
  Reserve und ohne schon verplante Drucke, dazu die Blätter). Einkauf und Zählung macht man unter «Papier & Lager».
- **Preise für Teilnehmer:** Community-Mitglieder (und Admins) melden sich auf der Gästeseite mit ihrem Konto an und drucken an
  Anlässen immer gratis; das zählt nicht zu ihren Gratisdrucken im Shop. Für alle anderen wählt ihr pro Anlass «drucken gratis» oder
  «bezahlen». Der Regler geht von kostendeckend (Papier und Tinte) bis zum normalen Preis im Shop, nie unter die Kosten.
  Gäste sehen den Preis (inkl. MWST) beim Gestalten und bezahlen am Anlass. Wer schon eingereicht hat, behält seinen Preis.
- **Abrechnung:** pro Teilnehmer der Betrag und «bezahlt». Darüber Einnahmen, Ausgaben (Papier und Tinte der gedruckten Bogen) und
  Gewinn ohne MWST. Weitere Einnahmen (Kasse, Spenden) und Ausgaben (Miete) lassen sich eintragen. Die Beträge bleiben auch,
  wenn der Anlass gelöscht wird, und zählen im Papierbuch und im Druckbuch.
- **Mehrere Geräte:** Mehrere Admins können gleichzeitig am selben Anlass arbeiten. Hat jemand
  inzwischen etwas geändert, lädt die Seite neu, statt es zu überschreiben.

Anlässe und ihre Fotos liegen auf Drive in `manuell/` und werden `manual_days` (60) Tage nach der
letzten Änderung gelöscht, ausser eine Freigabe daraus ist noch offen oder ein Nachdruck wartet.
Freigaben gehen über `steuerung/manuell/` an den Drucker-PC, Ergebnisse über `status/manuell/` zurück.

**Regeln**
- **MWST:** Alle eingetragenen Preise sind ohne MWST. Der Shop schlägt sie auf (`vat_percent`, auf 5 Rappen gerundet)
  und zeigt Kunden überall den Preis inkl. MWST. Sind eure Preise schon inklusive: `prices_include_vat = true`.
- Preise rechnet immer der Server, nie der Browser. Grundlage sind die Preise pro Papier und Grösse aus
  «Preise & Kosten» (Startwerte: `[pricing.prices]` in `config.toml`). Eine Grösse mit eigenem Preis kostet genau diesen.
  Jede andere wird nach ihrer Fläche auf der Geraden zwischen den zwei nächsten Preisen eingerechnet und auf 50 Rappen
  gerundet. Kleiner als die kleinste kostet deren Preis, grösser als die grösste wird mit deren Preis pro m² weitergerechnet.
  Der Admin zeigt pro Papier, was im Shop herauskommt.
- Eine Bestellung geht erst **nach der Zahlung** in die Druck-Inbox. Abgebrochene Zahlungen drucken nichts.
- Der Shop prüft beim Bestellen alles, was auch der Druckeingang prüft (Auflösung, Grösse, Rand),
  damit keine bezahlte Bestellung abgelehnt wird.
- Bilder werden mit der Bestellung gespeichert. Hochgeladene Bilder ohne Bestellung werden nach
  7 Tagen gelöscht (alte Warenkörbe zeigen dann «Bild bitte neu hochladen»).

**Zahlung: Stripe kommt später.** `[payment] provider = "test"` zeigt eine Testseite mit
«Zahlung erfolgreich / abbrechen». Für Stripe (Karte, TWINT, Apple Pay) ist die Stelle vorbereitet,
der Ablauf steht in `shop/payments.py`: Checkout-Session erstellen → Stripe-Seite → Webhook
bestätigt die Zahlung → `store.pay()` → Inbox. Schlüssel kommen dann aus Umgebungsvariablen.

**Noch offen für den echten Betrieb:** Mailserver eintragen, echte Abholadresse (`pickup_info`), echte AGB,
Impressum und Datenschutz, Hosting im Internet (der Shop läuft dann nicht auf dem Drucker-PC,
sondern auf einem Webserver und legt bezahlte Bestellungen in die Drive-Inbox).

## Aufräumen

Bei jedem `run` (und mit `python -m autoprint cleanup`) wird im geteilten Ordner aufgeräumt.
Die Fristen stehen in `config.toml` unter `[cleanup]`, `0` heisst «nie löschen»:

| Was | Standard |
|---|---|
| PDFs und Vorschauen gedruckter Batches | 30 Tage |
| Test-Layouts (`vorschau_*`) | 2 Tage |
| Originale gedruckter Bestellungen (danach kein Nachdruck mehr möglich) | 60 Tage |
| Abgelehnte Dateien | 30 Tage |
| Shop-Uploads ohne Bestellung | 3 Tage |

Nie gelöscht werden Originale, die noch nicht gedruckt sind, und Batches mit unklarem Status.
`python -m autoprint cleanup --dry-run` zeigt, was gelöscht würde.

## Google Drive

Alles Geteilte liegt auf Google Drive (`shared_dir`):

| Ordner | Inhalt |
|---|---|
| `inbox/` | hier legt der Shop Bestellungen ab |
| `store/` | Originale angenommener Bestellungen |
| `batches/` | fertige Batch-PDFs und Vorschauen |
| `rejected/` | abgelehnte Bestellungen mit Grund |
| `status/` | `status.txt` und `letzter_batch.png`, nach jedem Lauf neu, vom Handy lesbar |
| `steuerung/` | vom Admin: «Jetzt drucken», «sofort drucken», Termin-Druckfile, Nachdrucke, Einstellungen der Druckplanung |
| `profile/` | im Admin hochgeladene ICC-Profile und Mediendateien (`.am1x`) |
| `backup/` | Kopie der Datenbank nach jedem Lauf |

**Lokal** auf dem Drucker-PC bleiben nur Datenbank, Sperre, Log und Zwischendateien
(`local_dir`, Standard `%LOCALAPPDATA%\autoprint` bzw. `~/.local/share/autoprint`).
Eine SQLite-Datenbank in einem synchronisierten Ordner kann kaputtgehen. Fällt der PC aus,
liegt die Sicherung in `backup/`.

Dafür ist gesorgt:
- PDFs entstehen lokal und kommen erst fertig in den Drive-Ordner. Drive lädt also nie eine halbe Datei hoch.
- Kommt das JSON vor dem Bild an (Drive hält keine Reihenfolge ein), wartet das Programm bis zu
  24 Stunden auf das Bild, statt abzulehnen.

Anbindung:
- **Windows:** Google Drive for Desktop, Ordner auf «Spiegeln» stellen (nicht «Streamen»),
  `shared_dir` auf den gespiegelten Ordner setzen.
- **Raspberry Pi:** Es gibt keinen offiziellen Drive-Client. Dort synchronisiert
  [rclone](https://rclone.org) einen lokalen Ordner mit Drive (in `run.sh` vor und nach dem Lauf).

Programm und Python-Umgebung gehören auf den Drucker-PC selbst, nicht in den Drive-Ordner.

## Installation

Python 3.11 oder neuer.

**Windows**
```
cd C:\autoprint
py -3.11 -m venv venv
venv\Scripts\pip install -r requirements.txt
```
Aufgabenplanung, alle 15 Minuten (entschieden wird trotzdem nur zu den Prüfzeiten, siehe «Ablauf»):
```
schtasks /Create /SC MINUTE /MO 15 /TN autoprint /TR "C:\autoprint\run.bat"
```

**Raspberry Pi / Linux**
```
cd ~/autoprint
python3 -m venv venv && venv/bin/pip install -r requirements.txt
crontab -e     →   */15 * * * * /home/pi/autoprint/run.sh >/dev/null 2>&1
```

Pfade in `config.toml` unter `[paths]` einstellen (siehe Google Drive oben).

### Oberfläche am Druck-PC

Der Zeitplaner druckt ohne Oberfläche. Wer am Druck-PC nachschauen oder eingreifen will, startet
`ui.bat` (Windows; am besten als Verknüpfung auf den Desktop legen) bzw. `./ui.sh`. Das öffnet
http://127.0.0.1:8700 im Browser. Das Fenster offen lassen, solange man die Seite braucht; schliessen
beendet nur die Oberfläche, nicht das Drucken.

Die Seite «Übersicht» zeigt:
- Papier, letzten und nächsten Lauf, Rhythmus und offene Anforderungen aus dem Admin.
- Eine Warnung, wenn der Zeitplaner seit über 40 Minuten keinen Lauf gemacht hat.
- Das Lager (siehe «Papierlager») und eine Warnung, wenn ein Drucklauf auf Papier wartet.
- Warteschlange je Papier, die geplanten nächsten Druckläufe, die letzten Batches mit Bild und PDF.
- Das Protokoll.

Man kann dort:
- das eingelegte Papier setzen, beim Rollenwechsel gleich mit Länge und Einkaufspreis der neuen Rolle;
- Einkäufe erfassen und das Lager ändern (Rolle, gemessener Rest, Einzelblätter);
- zurückgestellte Drucke wieder einreihen;
- einen Batch mit unklarem Status als gedruckt bestätigen;
- einen Lauf starten, eine Vorschau bauen oder sofort drucken.

Läufe aus der Oberfläche nehmen dieselbe Sperre wie der Zeitplaner, es druckt also nie doppelt.

**Kleiner Bildschirm (Raspberry Pi):** Bis 1024 px Breite oder 620 px Höhe schalten die drei Seiten von selbst auf eine
Ansicht für den Finger um (`autoprint/klein.css`, ausgelegt ab 800 × 480): grosse Knöpfe, die Übersicht in Reitern, und an
der Druckstation bleibt «drucken» immer sichtbar. Als Vollbild ohne Browserleiste:
`./ui.sh --no-browser` starten, dann `chromium --kiosk http://127.0.0.1:8700/station`.

**Zugriff nur für Admins.** Ohne Passwort antwortet die Oberfläche nur auf dem Druck-PC selbst.
Ein Passwort setzt man am Druck-PC mit `python -m autoprint ui-password`. Danach muss sich jeder
anmelden, auch am Druck-PC. Wer sich angemeldet hat, bleibt es, solange er die Seite benutzt (12
Stunden ohne Benutzung melden ab). Nach fünf falschen Passwörtern muss man eine Minute warten.

Das Passwort liegt als Hash im lokalen Ordner (`ui_passwort.txt`), nie in `config.toml` und nie auf
Google Drive. Entfernen geht mit `python -m autoprint ui-password --remove`.

Von anderen Geräten im selben Netz (Laptop, Tablet am Event; Raspberry Pi ohne Bildschirm):
`ui.bat --host 0.0.0.0` bzw. `./ui.sh --host 0.0.0.0 --no-browser`, dann `http://<IP des Druck-PC>:8700`.
Das geht nur mit Passwort. Die Verbindung ist unverschlüsselt (http), darum nur in einem
vertrauenswürdigen Netz verwenden, nie direkt im Internet.

### Fotos einlesen

Unter «Einlesen» werden Fotos am Druck-PC ohne Shop zu Drucken, z. B. vom USB-Stick oder von der Kamera:

1. Fotos auf die Seite ziehen oder in den Einlese-Ordner kopieren (`einlesen/` im lokalen Ordner; die Seite
   zeigt den Pfad).
2. Fotos wählen, dann Papier, Grösse, Rand, Anzahl, Beschriftung und Termin einstellen. Die Auflösung für die
   gewählte Grösse steht bei jedem Foto.
3. «In die Warteschlange»: Sie liegen im Eingang wie Shop-Bestellungen (Nummer `lokal-…`), der nächste Lauf
   übernimmt sie. Was nicht geht, bleibt mit dem Grund liegen.

Zugeschnitten wird mittig; der Rahmen auf dem Foto zeigt, was gedruckt wird. Mit «Ausschnitt» lässt es sich pro
Foto verschieben, zoomen und zwischen Hoch- und Querformat wechseln. Auch über die Befehlszeile, die Originale bleiben dabei liegen:
`python -m autoprint import E:\DCIM --paper canon-pro-luster --size 20x30 --label Anna`

### Druckstation (Anlässe)

Die Seite «Druckstation» zeigt, was aus dem Online-Admin («Anlässe», siehe unten) zum Drucken
freigegeben wurde. Gedruckt wird erst, wenn jemand am Drucker bestätigt. Für den nächsten Auftrag steht dort:
- **was einzulegen ist:** welche Rolle oder welches Einzelblatt (Format, Papier, randlos), gross
  und deutlich. Ist schon das Richtige drin, steht das auch da;
- **was genau herauskommt:** jedes Foto mit Vorschaubild, Name, wer es eingereicht hat, Grösse,
  «füllend» oder «ganz», dpi und Anzahl. Bei einem Einzelblatt dazu ein Bild des Blatts;
- **ob genug Papier da ist** (siehe «Papierlager»). Wenn nicht, kann man den Bestand gleich dort eintragen.

Nach dem Einlegen drückt man den grossen Knopf («Blatt eingelegt – drucken» bzw. «Rolle … eingelegt
– drucken»). Bei einer Rolle wird sie damit auch zum eingelegten Papier. «Später» schiebt den Auftrag
ans Ende, «Als Nächstes» nach vorne, «Nicht drucken» gibt ihn als abgebrochen an den Admin zurück.
Nach einem Fehler druckt «Nochmals» nur, was noch nicht herausgekommen ist. Bei unklarem Status
zuerst am Drucker nachsehen, dann «Ist gedruckt» oder «Nochmals».

Das Ergebnis jeder Freigabe geht an den Online-Admin zurück (`status/manuell/`). Drucke aus Anlässen
kommen nie in die Warteschlange der Druckläufe. Schlägt das Senden fehl, werden sie wieder entfernt.
Ein Nachdruck daraus geht wie bei Shop-Drucken in die normale Warteschlange.

### Papierlager

OpenPrint führt Buch, wie viel Papier da ist:
- **Rollen:** die Restlänge der Rolle jedes Papiers. Jeder gedruckte Bogen wird abgezogen.
- **Einzelblätter:** die Anzahl je Papier und Format. Jedes gedruckte Blatt wird abgezogen.

Ist ein Bestand nie eingetragen worden, wird auf diesem Papier nichts gedruckt. Er muss also einmal
eingetragen werden: am Druck-PC (Übersicht, Druckstation), im Admin unter «Lager» oder mit `stock`.

**Die letzten 1 m einer Rolle** (`[stock] reserve_mm`) werden nicht automatisch bedruckt. Ein
Drucklauf, der nicht mehr ganz auf die Rolle passt, ohne in diese Reserve zu gehen, wird nicht
gedruckt und wartet. Er wird bei jedem Lauf neu versucht, bis:
- eine neue Rolle eingetragen ist, oder
- jemand den Rest gemessen und als **«geprüft»** eingetragen hat, z. B. «noch 0.90 m, geprüft». Das
  erlaubt genau einen Druck in die Reserve, solange `end_mm` (10 cm, das am Kern geklebte Ende) frei bleibt.

So bleibt am Ende einer Rolle möglichst wenig Abfall, und ein Bogen läuft nie ins Rollenende.

Der Canon zählt die Restlänge selbst mit, wenn am Drucker «Restmenge der Rolle verwalten» eingeschaltet
ist. Er druckt dann beim Herausnehmen einen Strichcode an den Rollenanfang und liest ihn beim nächsten
Einlegen. Den Wert zeigt er auf dem Display. Man trägt ihn beim Rollenwechsel in OpenPrint ein. Ob
OpenPrint ihn direkt vom Drucker lesen kann (SNMP / Remote UI), ist noch zu prüfen (Checkliste).

Der Druck-PC führt das Lager in seiner Datenbank. Änderungen aus dem Online-Admin gehen als Datei über
`steuerung/` und gelten ab dem nächsten Lauf. Der Stand geht über `status/lager.json` an den Admin zurück.

**Einkauf erfassen** (Admin «Papier & Lager», «Anlässe» und Übersicht am Druck-PC). Preise ohne MWST:
- **Rolle:** Papier, Länge, Preis pro Rolle, Anzahl. Jede Rolle hat ihren eigenen Preis. Rollen liegen «im Regal»,
  bis jemand auf «einlegen» klickt. Die alte Rolle geht zurück ins Regal oder ist fertig; ihr Rest zählt als Abfall.
  Eine neue Rolle ohne Preis nimmt OpenPrint nicht an.
- **Blattware:** Papier, Blattgrösse (Liste oder eigene), Anzahl Packungen, Blatt pro Packung, Preis pro Packung.
  Die Blattzahl wird vorgeschlagen: wie beim letzten Einkauf dieses Papiers und Formats, sonst laut Hersteller
  (`packs` im Papierkatalog, bisher Hahnemühle). Einzelne Blätter = 1 Packung mit so vielen Blatt. Die Blätter kommen zum Bestand dazu.
- **Tinte:** ml pro Patrone, Preis, Anzahl.

Rollen, die schon vorher eingetragen waren, zeigen «Einkaufspreis dieser Rolle fehlt»; dort lässt er sich nachtragen.

### Kosten und Marge

Im Reiter «Preise & Kosten» tragt ihr pro Papier die Verkaufspreise ein (ohne MWST), für jede Grösse, die ihr festlegen
wollt. Leere Felder rechnet der Shop nach der Fläche aus (siehe «Regeln» beim Shop). Daneben stehen Papier, Tinte, Kosten
und Marge, schon beim Tippen; gespeichert wird erst mit «Preise speichern». Gerechnet wird so (`autoprint/costs.py`):
- **Rolle:** (Druck + Sicherheitsrand) ÷ Platzausnutzung. Der Sicherheitsrand ist der Zwischenraum für Schnittmarken und
  Beschriftung. Die Platzausnutzung ist der Anteil der Rolle, den die Drucke samt Rand füllen; Seitenränder, Vor- und
  Nachlauf und Lücken sind darin enthalten. Startwert 70 %; ab 5 gedruckten Bogen gilt der Durchschnitt der letzten 30, zuerst
  von diesem Papier, sonst von allen Rollen. Es zählt der Preis der eingelegten Rolle. Nie mehr als «einzeln gedruckt».
- **Blattware:** Preis des kleinsten Blatts, das reicht. Haben mehrere Drucke Platz, wird er geteilt, mit dem Startwert der
  Platzausnutzung als Reserve.
- **Tinte:** bedruckte Fläche × ml pro A4 (ein Durchschnitt, pro Papier überschreibbar) × Preis pro ml. Bis ihr eigene Werte habt,
  gelten die Richtwerte des Druckers (`[ink]` in `printer.toml`): PRO-2600 1,0 ml pro A4 (geschätzt, mit Düsenreinigung) und
  CHF 280 für 700 ml. Beides lässt sich unter «Tinte» ändern; sobald Tinte als Einkauf erfasst ist, zählt deren Preis. Am genausten:
  über einige Wochen gekaufte ml durch die gedruckte Fläche teilen, dann ist die Düsenreinigung schon drin.
- **Marge:** Verkaufspreis ohne MWST minus Papier und Tinte. Arbeit, Strom, Druckkopf und Porto sind nicht drin.

**Papierbuch** (gleicher Reiter, auch als CSV): jede Rolle und jedes Paket Blattware mit Nummer, EKP, Preis pro Einheit, was
verbraucht, weggeworfen und noch da ist, was die Drucke darauf eingebracht haben und der Gewinn. Unter «Details» steht jeder
Bogen, der darauf gedruckt wurde, am Schluss die Summen pro Kaufjahr. «korrigieren» ändert EKP, Länge, Datum und Lieferant;
das gilt auch für alles, was schon darauf gedruckt ist. Den Preis der eingelegten Rolle kann man auch im «Lager» korrigieren.
- **Blattware, die nur gezählt wurde,** steht im «Lager» rot als «ohne Einkaufspreis». Menge und Preis nachtragen; war mehr
  gekauft, als noch da ist, gilt der Preis auch für die letzten Drucke auf diesem Format (bei Rollen gleich).
- **Einnahmen:** Shop-Drucke zählen mit dem bezahlten Preis nach Rabatt, ohne MWST und Porto. Nachdrucke bringen nichts ein.
  Was Gäste an Anlässen bezahlen, kommt aus deren Abrechnung; anderes tragt ihr von Hand ein (inkl. MWST). Es verteilt sich nach Fläche auf die Drucke.
- **Gewinn** = Einnahmen − verbrauchtes Papier − Abfall − Tinte.

Jeder gedruckte Bogen behält sonst seine Kosten vom Tag des Drucks. Das Druckbuch (`/admin/abgeschlossen`) stellt sie pro
Monat den Einnahmen des Shops gegenüber und meldet Bogen ohne Preis. Einnahmen eines Anlasses zählen im Monat seines letzten Drucks. Blätter und Tinte werden der Reihe nach verbraucht,
die ältesten zuerst; ihr Preis ist der Durchschnitt dessen, was noch da ist.

## Befehle

| Befehl | Zweck |
|---|---|
| `python -m autoprint run` | ein Durchlauf (für den Zeitplaner) |
| `python -m autoprint run --force` | jetzt drucken, auch ohne Auslöser |
| `python -m autoprint status` | Warteschlange, nächster Batch, letzte Batches |
| `python -m autoprint preview` | Layout als PDF/PNG erzeugen, ohne etwas zu ändern |
| `python -m autoprint set-paper <id>` | Papier gewechselt: neues Papier setzen |
| `python -m autoprint papers` | Papiere und ICC-Profile anzeigen |
| `python -m autoprint release <id>` | zurückgestellte Drucke wieder freigeben |
| `python -m autoprint mark-printed <batch>` | Batch mit unklarem Status als gedruckt bestätigen |
| `python -m autoprint cleanup [--dry-run]` | alte Dateien im geteilten Ordner löschen |
| `python -m autoprint ui [--port 8700] [--host …] [--no-browser]` | Oberfläche für den Druck-PC im Browser (siehe «Oberfläche am Druck-PC») |
| `python -m autoprint ui-password [--remove]` | Passwort der Oberfläche setzen (nötig für Zugriff von anderen Geräten) |
| `python -m autoprint import <dateien/ordner> --paper <id> --size 20x30` | Fotos in die Warteschlange einlesen (`--border`, `--whole`, `--copies`, `--due`, `--label`) |
| `python -m shop dev` | Shop starten, Admin auf diesem Computer ohne Anmeldung (nur Entwicklung) |
| `python -m shop admin <e-mail>` | Admin-Konto für den Shop anlegen oder sein Passwort neu setzen |
| `python -m autoprint stock` | Lager anzeigen |
| `python -m autoprint stock --roll <papier> <meter> [--new --price <CHF>] [--checked]` | Restlänge einer Rolle eintragen (neue Rolle mit Einkaufspreis; gemessener Rest erlaubt einen Druck in die Reserve) |
| `python -m autoprint stock --sheets <papier> <format> <anzahl> [--add]` | Einzelblätter zählen oder dazuzählen (`--add -5` zieht ab) |
| `python -m autoprint print-station <freigabe>` | bestätigte Freigabe der Druckstation drucken (macht sonst die Oberfläche) |


## Schnittstelle zum Shop

Der Shop legt pro Druck zwei Dateien in `inbox/`, **zuerst das Bild, dann das JSON**
(am besten unter einem temporären Namen schreiben und danach umbenennen):

```json
{
  "order_id": "A1042",
  "item_id": "A1042-1",
  "image": "A1042-1.tif",
  "width_mm": 300,
  "height_mm": 400,
  "paper": "hfa-photorag-308",
  "fit": "fill",
  "copies": 1,
  "created_at": "2026-12-17T10:00:00Z"
}
```

- `item_id` muss eindeutig sein. Wird dieselbe Bestellung doppelt geschickt, wird die zweite abgelehnt.
- `fit: "fill"` schneidet das Bild aufs Format zu, `"fit"` zeigt das ganze Bild mit weissem Rand.
- `border_mm` (optional): weisser Rand innerhalb des Druckformats. Das Bild füllt die Fläche innerhalb des Rands.
- `crop` (optional, nur mit `fill`): gewählter Bildausschnitt als Anteile des Bildes
  (`{"x":0.1,"y":0,"w":0.8,"h":1}`). Ohne `crop` wird mittig zugeschnitten.
- `due` (optional): Abholdatum `YYYY-MM-DD`. Gedruckt wird im letzten Drucklauf, der noch mindestens
  `due_margin_days` (Standard 2) Tage davor liegt; Drucke mit nahem Termin kommen zuerst auf den Bogen.
  Ohne `due` wird im nächsten Drucklauf gedruckt.
- `label` (optional): kurzer Text neben den Schnittmarken, z. B. der Kundenname (max. 80 Zeichen).
- Die Ausrichtung gilt so, wie sie bestellt ist. Mit `"auto_orient": true` wird das Format
  gedreht, wenn es nicht zum Bild passt (Querbild, aber 30×40 bestellt).
- Abgelehnt werden: fehlende Felder, unbekanntes Papier, zu grosse Formate, zu wenig Auflösung für die Grösse (siehe «Auflösung und Betrachtungsabstand»),
  CMYK ohne Profil, kaputte Dateien. Der Grund steht in `rejected/<id>.reason.txt`.

## Farben und Dateiformate

Shop, Anlässe, Gästeseite und «Einlesen» nehmen dieselben Dateien: JPEG, TIFF, PNG, HEIC (iPhone), WebP, AVIF,
JPEG 2000 und PSD (mit «Kompatibilität maximieren» gespeichert). HEIC braucht das Paket `pillow-heif` aus
`requirements.txt`, **auch auf dem Drucker-PC** (nach dem Update dort `pip install -r requirements.txt`).

| Datei | Behandlung |
|---|---|
| RGB, Graustufen mit Profil (sRGB, Adobe RGB, Display P3, ProPhoto …) | das eingebettete Profil gilt |
| Adobe RGB aus der Kamera, ohne Profil | am EXIF-Eintrag erkannt |
| sonst ohne Profil | sRGB angenommen |
| CMYK | nur mit eingebettetem CMYK-Profil, sonst abgelehnt |
| Lab | wird umgerechnet |
| 16 Bit | geht, gedruckt wird mit 8 Bit pro Kanal |
| 32-Bit-Gleitkomma (HDR), RAW | abgelehnt |


Der Treiber rechnet **keine** Farben um. Das Programm rechnet jedes Bild selbst mit LittleCMS
vom eingebetteten Profil (ohne Profil: sRGB) ins ICC-Profil des Papiers um, standardmässig
farbmetrisch relativ mit Tiefenkompensierung. Pro Papier in `printers/<modell>/papers.toml` einstellbar.
Dafür muss im Treiber die Farbkorrektur **ausgeschaltet** sein, sonst wird doppelt umgerechnet.

Profile lassen sich auch im Admin hochladen (siehe «Shop»); ein hochgeladenes gilt vor `papers.toml`.
Solange ein Papier kein Profil hat, wird nach sRGB umgerechnet. Das ist nur zum Testen
oder für den Druckweg `direct` gedacht.

## Was die Simulation zeigt

Mit 5 mm Seitenrand und 8 mm Abstand zwischen den Drucken sind auf 610 mm **600 mm nutzbar**.

- **Zwei 30-cm-Drucke passen nicht nebeneinander** (300 + 8 + 300 = 608 mm). Formate mit
  höchstens 296 mm kurzer Seite schon. Das lohnt sich bei der Wahl der Formate im Shop.
- **Die Ausnutzung erreicht 85 % kaum.** Bei gemischten Grössen liegt der Median bei etwa 79 %
  (30er-Formate) bzw. 82 % (29er-Formate), auch bei vielen Bestellungen. Deshalb druckt das
  Programm nicht mehr nach Ausnutzung, sondern im festen Wochentakt; spätere Abholtermine füllen
  dabei die Lücken auf dem Bogen.

## Fehler und Ausfälle

- Zwei Läufe gleichzeitig verhindert eine Sperrdatei.
- Stürzt ein Lauf ab, **bevor** gesendet wurde: Der Batch wird verworfen, die Drucke kommen
  zurück in die Warteschlange.
- Stürzt ein Lauf **während** dem Senden ab oder bricht die Übertragung mittendrin ab: Der Batch
  wird `unknown`, seine Drucke `held`. **Er wird nie automatisch nochmals gedruckt.** Nachschauen,
  dann `mark-printed <batch>` oder `release <batch>`, oder in der Oberfläche unter «Braucht dich».
- Drucker nicht erreichbar (es wurde sicher nichts gesendet): Der nächste Lauf versucht es wieder.
- Ein einzelnes kaputtes Bild wird zurückgestellt, der Rest des Batches druckt im nächsten Lauf.

Log: `autoprint.log` im lokalen Ordner.

## Zwei Druckwege

**`windows`, offizieller Canon-Treiber (empfohlen für beste Qualität)**
Den PRO-2600 in Windows **mehrmals als Drucker hinzufügen**, einmal pro Papier (gleicher Treiber,
gleicher Anschluss), z. B. «PRO-2600 PhotoRag», «PRO-2600 Luster». In den
*Druckeinstellungen* (Standardwerte) jeder Kopie fest einstellen: Medientyp, Qualität,
Farbkorrektur **aus**, automatischer Schnitt, Rollenpapier. Das Programm schickt den Batch mit
[SumatraPDF](https://www.sumatrapdfreader.org/) an die Warteschlange, die in `papers.toml`
unter `windows_queue` steht. So braucht es keine Treiber-Voreinstellungen per Befehl.
Für Einzelblätter (Anlässe) braucht jedes Papier eine weitere Kopie mit Papierquelle
«oberer Einzug», eingetragen als `windows_queue_sheet`, z. B. «PRO-2600 Luster Blatt». Für randlose
Drucke je eine Kopie mit Randlos-Einstellung: `windows_queue_borderless` (Rolle) und
`windows_queue_sheet_borderless` (Einzelblatt).

**`direct`, ohne Treiber (Raspberry Pi)**
Laut Canon versteht der PRO-2600 PDF direkt. Das Programm schickt das PDF auf Port 9100.
Medientyp und Qualität kommen dann aus den Einstellungen am Drucker. Wie gut dieser Weg die
Farben und die Qualität steuern lässt, ist offen und muss getestet werden.

## Checkliste, sobald der Drucker da ist

1. Canon-ICC-Profile der Papiere im Admin hochladen (oder in `printers/canon-pro-2600/profiles/` legen und in dessen `papers.toml` eintragen).
2. **Windows:** pro Papier eine Drucker-Kopie wie oben einrichten. Testen, ob SumatraPDF eine
   Seite von 610 × L mm in Originalgrösse auf die Rolle druckt (Länge, Ausrichtung, Schnitt).
3. **direct:** prüfen, ob ein PDF über Port 9100 druckt, ob die Länge stimmt und ob die
   Farbumrechnung des Druckers abschaltbar ist.
4. Kleinste Schnittlänge und unbedruckbare Ränder des Druckers messen und
   `min_length_mm`, `side_margin_mm`, `lead_margin_mm` anpassen.
5. Testbild mit bekannten Farben über den Treiber mit Photoshop/Lightroom und über autoprint
   drucken und vergleichen.
6. Prüfen, wie mehrere geschnittene Batches im Korb liegen bleiben.
7. **Einzelblätter:** die unbedruckbaren Ränder und Grenzen in `printer.toml [sheets]` messen
   (alle mit «prüfen» markiert). Mit einem A4-Bogen aus einem Anlass prüfen, ob Grösse,
   Lage und Schnittmarken stimmen (Windows: Kopie mit oberem Einzug; direct: wählt der Drucker
   den Einzug selbst?). Randlos auf Blatt und auf der Rolle testen (`borderless_roll_widths_mm`).
8. **Lager:** «Restmenge der Rolle verwalten» am Drucker einschalten. Prüfen, ob die gezählte
   Restlänge von OpenPrint nach ein paar Bogen zu der des Druckers passt (Vorschub und Schnitt
   zwischen den Bogen verbrauchen etwas mehr), und ob der Drucker sie per SNMP oder Remote UI
   herausgibt. `end_mm` am Ende einer Rolle messen.

## Noch nicht gebaut

- Drucker-Status vor dem Druck (SNMP / Remote UI: Tinte, Papier, Wartungskassette)
- Benachrichtigung (Telegram/E-Mail) bei Druck, Fehler, «wartet auf Papier X»
- rclone-Befehle für den Pi in `run.sh`
- Shop: Stripe, Hosting (siehe «Shop»)
- Restlänge der Rolle direkt vom Drucker lesen (statt eintragen)
- Fernsteuerung vom Handy (Papierwechsel, Status)

## Dateien

```
autoprint/config.py     config.toml, Druckermodell und dessen papers.toml laden
autoprint/printers.py   Druckermodelle (printers/<modell>/printer.toml)
printers/               ein Ordner pro Druckermodell, siehe printers/README.md
autoprint/intake.py     Eingang prüfen, Bestellungen übernehmen
autoprint/nesting.py    Anordnung auf der Rolle (gerade Schnitte)
autoprint/planner.py    Auslöser, Auswahl der Drucke für den Batch
autoprint/colorpipe.py  Dateiformate und ICC-Umrechnung
autoprint/quality.py    Auflösung nach Betrachtungsabstand beurteilen
autoprint/render.py     PDF mit Schnittmarken + Vorschau-PNG
autoprint/backends.py   dryrun / windows / direct
autoprint/runner.py     ein Durchlauf, Sperre, Wiederaufnahme nach Absturz
autoprint/cleanup.py    alte Dateien auf Drive löschen
autoprint/ui.py         Oberfläche für den Druck-PC (python -m autoprint ui), Login, Seiten ui.html, einlesen.html, station.html
autoprint/ingest.py     Fotos am Druck-PC einlesen
autoprint/manual.py     Anlässe: Fotos, Rollen-Pool, Einzelblätter, Freigaben, Druckstation
autoprint/stock.py      Papierlager: Restlänge der Rollen, Einzelblätter, Reserve
autoprint/costs.py      Einkäufe, Kosten pro Druck und pro Bogen
autoprint/limits.py     Obergrenze der Druckgrösse pro Papier
autoprint/catalog.py    Papierkatalog (printers/papierkatalog.toml), Profile der Hersteller
tools/profile_holen.py  lädt ICC-Profile und .am1x der Hersteller
autoprint/media.py      Papiereigenschaften und Mediendateien (.am1x)
autoprint/db.py         SQLite
shop/app.py             Shop und Admin (Flask): Seiten und API
shop/store.py           Preise, Warenkorb-Prüfung, Bestellungen, Übergabe an die Inbox
shop/accounts.py        Konten, Stufen, Vorteile
shop/mailer.py          E-Mails: Texte, Warteschlange, Versand
shop/payments.py        Zahlung (test; Stripe vorbereitet)
shop/events.py          Admin «Anlässe», Lager, Einreichen durch Gäste (/e/<code>)
shop/costs.py           Kosten, Marge, Einnahmen pro Monat
shop/static/            Oberfläche: index.html + store.js (Shop), admin.html + admin.js + kosten.js, editor.js,
                        anlaesse.html + anlaesse.js, einreichen.html, lager.js, login.html, account.js,
                        personen.html, emails.html, admin-nav.js (Kopf aller Admin-Seiten)
tools/demo.sh           lokaler Testlauf mit Testbildern
tools/shop.sh           Shop starten
run.bat / run.sh        ein Lauf, für den Zeitplaner
ui.bat / ui.sh          Oberfläche für den Druck-PC starten
```
