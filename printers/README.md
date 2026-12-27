# Druckermodelle

Alles, was vom Drucker abhängt, liegt hier in einem Ordner pro Modell. Der Rest von OpenPrint
(Shop, Planung, Anordnung, Farbumrechnung, PDF) weiss nicht, welcher Drucker dahinter steht.
In `config.toml` wählt `printer_model = "<ordner>"` das Modell.

```
printers/
  canon-pro-2600/          Referenzmodell, für das OpenPrint entwickelt wird
    printer.toml           was der Drucker kann und braucht
    papers.toml            Papiere für diesen Drucker (ICC-Profil, Druckerwarteschlange)
    profiles/              ICC-Profile, auf die papers.toml verweist
```

`python -m autoprint printers` zeigt alle Modelle, `python -m autoprint papers` die Papiere des
eingestellten Modells.

## Einen Drucker hinzufügen

1. Ordner `printers/<hersteller-modell>/` anlegen (Kleinbuchstaben, Bindestriche).
2. `printer.toml`:

   ```toml
   [printer]
   name = "Hersteller Modell"
   vendor = "Hersteller"
   roll_width_min_mm = 210
   roll_width_max_mm = 432
   color_space = "RGB"                 # was die Papierprofile erzeugen; zurzeit nur RGB
   backends = ["windows", "direct"]    # wie Aufträge zum Drucker kommen (dryrun geht immer)
   direct_format = "pdf"               # nur wenn der Drucker PDF direkt auf Port 9100 annimmt
   notes = "Treibereinstellungen, Besonderheiten"

   [layout]                            # Ränder und Längen, die dieser Drucker braucht
   side_margin_mm = 5
   lead_margin_mm = 15
   trail_margin_mm = 15
   min_length_mm = 200
   max_length_mm = 3000
   ```

   Optional unter `[printer]`: `borderless_roll_widths_mm = [610]`, die Rollenbreiten, auf denen
   der Drucker randlos druckt (für Anlässe).

   Optional, wenn der Drucker Einzelblätter nimmt (für Anlässe):

   ```toml
   [sheets]
   top_margin_mm = 3                   # was der Drucker auf einem Blatt nicht bedrucken kann
   bottom_margin_mm = 23
   side_margin_mm = 3
   borderless = true                   # druckt Einzelblätter auch randlos
   width_min_mm = 203                  # Grenzen für Blattgrössen (was der Drucker einzieht)
   width_max_mm = 610
   length_min_mm = 203                 # kleinere Drucke bietet der Shop nicht auf Einzelblatt an
   length_max_mm = 1600
   formats = [
     { id = "a4", name = "A4", width_mm = 210, height_mm = 297 },
   ]
   ```

   Optional, Richtwerte für die Kostenrechnung (bis eigene Werte und Einkäufe da sind):

   ```toml
   [ink]
   ml_a4 = 1.0                         # Tinte pro bedrucktem A4, mit Düsenreinigung
   tanks = [                           # Patronen, Preise in CHF ohne MWST; es gilt die grösste
     { name = "PFI-3700", ml = 700, chf = 280 },
   ]
   ```

   Optional, für die Papiereigenschaften im Admin:

   ```toml
   [media]
   file_ext = ".am1x"                  # Mediendateien der Papierhersteller; weglassen = keine
   file_tool = "Media Configuration Tool"   # Programm, das sie auf dem Drucker installiert
   foreign_file = 'pro-?1100'          # Regex: der Dateiname nennt ein anderes Modell (Warnung)
   types = ["Heavyweight Photo Paper"] # Medientypen im Treiber, als Vorschläge
   ```

3. `papers.toml` mit mindestens einem Papier (`name`, `roll_width_mm`, optional `icc`,
   `intent`, `bpc`, `windows_queue`, `windows_queue_sheet`, `windows_queue_borderless`,
   `windows_queue_sheet_borderless`, `description`, `intern` = nur für Anlässe, nicht im Shop). Die Rollenbreite muss in den Bereich aus
   `printer.toml` passen; `roll_width_mm = 0` heisst: dieses Papier gibt es nur als Einzelblätter.
   Papiere lassen sich auch im Admin anlegen (`steuerung/papiere.json`, gleiche Felder); bei gleichem
   Namen gilt `papers.toml`.
4. In `config.toml` `printer_model` setzen (oder im Admin unter «Druck» wählen) und mit `backend = "dryrun"` testen: Batches bauen,
   PDF ansehen, dann am Gerät prüfen.

Ein eigenes Modell kann auch neben der `config.toml` in einem Ordner `printers/` liegen; es geht
dem gleichnamigen im Repository vor. So lassen sich lokale Anpassungen machen, ohne das Repository
zu ändern.

## Was (noch) nicht geht

- Drucker, deren Profile CMYK oder mehr Kanäle erwarten (`color_space`): Die Farbumrechnung
  erzeugt zurzeit RGB.
- Eigene Sendearten: Bekannt sind `dryrun`, `windows` (Treiber über SumatraPDF) und `direct`
  (PDF auf Port 9100). Eine neue Sendeart kommt in `autoprint/backends.py` und in
  `KNOWN_BACKENDS` in `autoprint/printers.py`.
- Status vom Drucker lesen (Tinte, Papier): noch für kein Modell gebaut.
