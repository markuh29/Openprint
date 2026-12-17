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
`printer_model`. Zurzeit gibt es das Referenzmodell `canon-pro-2600`; wie ein weiterer Drucker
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

**Für Kundinnen und Kunden**
- Startseite mit Papieren, Preistabelle und häufigen Fragen
- **Gestalten:** Bild hochladen, Ausschnitt verschieben und zoomen, Papier, Fotoformat (10×15 bis 60×90)
  oder eigene Grösse, Hoch-/Querformat, «Zuschneiden» oder «Ganzes Bild», weisser Rand, Anzahl. Druckqualität
  und Preis werden laufend angezeigt; ist die Auflösung zu tief, geht es nicht in den Warenkorb.
  Nach «In den Warenkorb» geht es mit einem leeren Editor weiter («Weiteres Bild hochladen»).
- **Warenkorb:** Vorschaubilder, Anzahl ändern, bearbeiten, entfernen. Er bleibt im Browser gespeichert.
- **Kasse:** Kontakt, Rechnungsadresse (CH/LI), **Abholtermin** (Tag + Zeitfenster), Zahlung, AGB.
  Kein Versand, nur Abholung.
- **Zahlung:** vorerst eine Testzahlung (siehe unten).
- **Bestätigung und «Bestellung verfolgen»** (Bestellnummer + E-Mail): Bestellt → Bezahlt →
  Gedruckt → Abholbereit → Abgeholt, pro Druck mit Stand, dazu der Abholtermin.

**Für dich (`/admin`, ohne Login, nur lokal)**
- Bestellungen mit Vorschaubildern und Abholtermin; «abholbereit melden», sobald alle Drucke einer
  Bestellung gedruckt sind, danach «abgeholt». Den Termin einer Bestellung kannst du in der Liste
  verschieben (auch auf «Termin folgt»); der Drucker erfährt das neue Datum. Den Kunden musst du
  vorerst selbst informieren.
- **Abholtermine:** Ihr tragt die konkreten Tage ein, an denen ihr vor Ort seid, mit Zeitfenstern
  (`10:00-12:00, 14:00-17:00`) und interner Notiz. Kunden sehen nur Tage, die mindestens die
  Vorlaufzeit (Standard 9 Tage = Drucklauf alle 7 Tage + 2 Tage Puffer) entfernt sind. Pro Tag steht, wie viele Bestellungen ihn gewählt haben.
  Vergangene Tage verschwinden von selbst. Ist kein Tag freigeschaltet, kann trotzdem bestellt
  werden: Die Bestellung kommt mit «Termin folgt» herein und ist im Admin markiert.
- **Papiere im Shop:** pro Papier anbieten ja/nein, Name, Beschreibung und Preis pro Format.
  Gespeichert in `shop/papers.json` im lokalen Ordner; ohne Eintrag gelten die Werte aus
  `config.toml`. Ein neues Papier kommt zuerst in `printers/<modell>/papers.toml` (ICC-Profil, Druckerwarteschlange).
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
- **Sortierliste** pro Batch: Ein Batch mischt Drucke verschiedener Bestellungen. Die Liste zeigt,
  welche Drucke zu welcher Bestellung gehören und ob die Bestellung danach komplett ist.
  Auf dem Bogen steht unter jedem Druck, ausserhalb der Schnittmarken:
  `2612-0003-2-k1 · Anna Muster · Abholung 23.01. · 42×29.7 cm` = Bestellung 2612-0003, Position 2,
  Exemplar 1, Kunde, Abholtag, Format. Ist der Text zu lang, wird er kleiner (bis 4 pt) und dann gekürzt.
- **Papier wechseln:** Braucht ein Abholtermin in den nächsten Tagen ein anderes Papier als das
  eingelegte, steht das rot in der Druckerei, in `status.txt` und im Log.

**Regeln**
- Preise rechnet immer der Server, nie der Browser. Grundlage sind die Preise eurer Kalkulation für
  Postkarte, A4, A3, A2, A1 pro Papier (`[pricing] price_points` und `[pricing.prices]` in
  `config.toml`, im Admin änderbar). Jede Grösse, ob Fotoformat aus `[shop] sizes` oder eigene,
  wird nach ihrer Fläche auf der Geraden zwischen den zwei nächsten Kalkulationspreisen eingerechnet
  und auf 50 Rappen gerundet. Kleiner als eine Postkarte kostet den Postkartenpreis, grösser als A1
  wird mit dem A1-Preis pro m² weitergerechnet. Der Admin zeigt pro Papier, was im Shop herauskommt.
- Eine Bestellung geht erst **nach der Zahlung** in die Druck-Inbox. Abgebrochene Zahlungen drucken nichts.
- Der Shop prüft beim Bestellen alles, was auch der Druckeingang prüft (Auflösung, Grösse, Rand),
  damit keine bezahlte Bestellung abgelehnt wird.
- Bilder werden mit der Bestellung gespeichert. Hochgeladene Bilder ohne Bestellung werden nach
  7 Tagen gelöscht (alte Warenkörbe zeigen dann «Bild bitte neu hochladen»).

**Zahlung: Stripe kommt später.** `[payment] provider = "test"` zeigt eine Testseite mit
«Zahlung erfolgreich / abbrechen». Für Stripe (Karte, TWINT, Apple Pay) ist die Stelle vorbereitet,
der Ablauf steht in `shop/payments.py`: Checkout-Session erstellen → Stripe-Seite → Webhook
bestätigt die Zahlung → `store.pay()` → Inbox. Schlüssel kommen dann aus Umgebungsvariablen.

**Noch offen für den echten Betrieb:** Login für den Admin, Bestätigungs-E-Mails, echte AGB,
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
| `profile/` | im Admin hochgeladene ICC-Profile |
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
- Abgelehnt werden: fehlende Felder, unbekanntes Papier, zu grosse Formate, weniger als 150 dpi,
  CMYK ohne Profil, kaputte Dateien. Der Grund steht in `rejected/<id>.reason.txt`.

## Farben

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
  dann `mark-printed <batch>` oder `release <batch>`.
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

## Noch nicht gebaut

- Drucker-Status vor dem Druck (SNMP / Remote UI: Tinte, Papier, Wartungskassette)
- Benachrichtigung (Telegram/E-Mail) bei Druck, Fehler, «wartet auf Papier X»
- rclone-Befehle für den Pi in `run.sh`
- Shop: Stripe, Bestätigungs-E-Mails (auch bei verschobenem Termin), Admin-Login, Hosting (siehe «Shop»)
- Fernsteuerung vom Handy (Papierwechsel, Status)

## Dateien

```
autoprint/config.py     config.toml, Druckermodell und dessen papers.toml laden
autoprint/printers.py   Druckermodelle (printers/<modell>/printer.toml)
printers/               ein Ordner pro Druckermodell, siehe printers/README.md
autoprint/intake.py     Eingang prüfen, Bestellungen übernehmen
autoprint/nesting.py    Anordnung auf der Rolle (gerade Schnitte)
autoprint/planner.py    Auslöser, Auswahl der Drucke für den Batch
autoprint/colorpipe.py  ICC-Umrechnung
autoprint/render.py     PDF mit Schnittmarken + Vorschau-PNG
autoprint/backends.py   dryrun / windows / direct
autoprint/runner.py     ein Durchlauf, Sperre, Wiederaufnahme nach Absturz
autoprint/cleanup.py    alte Dateien auf Drive löschen
autoprint/db.py         SQLite
shop/app.py             Shop und Admin (Flask): Seiten und API
shop/store.py           Preise, Warenkorb-Prüfung, Bestellungen, Übergabe an die Inbox
shop/payments.py        Zahlung (test; Stripe vorbereitet)
shop/static/            Oberfläche: index.html + store.js (Shop), admin.html + admin.js, editor.js
tools/demo.sh           lokaler Testlauf mit Testbildern
tools/shop.sh           Shop starten
```
