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

3. `papers.toml` mit mindestens einem Papier (`name`, `roll_width_mm`, optional `icc`,
   `intent`, `bpc`, `windows_queue`, `description`). Die Rollenbreite muss in den Bereich aus
   `printer.toml` passen.
4. In `config.toml` `printer_model` setzen und mit `backend = "dryrun"` testen: Batches bauen,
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
