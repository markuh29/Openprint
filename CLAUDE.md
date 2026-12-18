# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

OpenPrint: a free, self-built print pipeline for the Fotokommission's Canon imagePROGRAF PRO-2600 roll printer (instead of a commercial RIP). Shop orders → nesting on the roll → PDF with crop marks and labels → automatic printing. This Mac is for development only; production runs on a Windows PC or Raspberry Pi at the printer, with shared data on Google Drive. `README.md` (German) is the detailed reference.

User-facing text (UI, log/error messages, README) is German with Swiss spelling (always "ss", never "ß"); prices in CHF. Code identifiers and comments are English.

## Commands

The venv lives outside the synced folder: `~/.venvs/autoprint` (created by `tools/shop.sh` / `tools/demo.sh`).

```sh
PY=~/.venvs/autoprint/bin/python
$PY -m unittest discover -s tests                     # all tests (~25 s)
$PY -m unittest tests.test_autoprint -k reprint       # tests matching a name
$PY -m unittest tests.test_shop.ShopApiTests.test_full_purchase
$PY -m shop                                           # shop + admin on http://127.0.0.1:8600 (/admin)
$PY -m autoprint status | run [--force] | preview | papers | printers | cleanup --dry-run
$PY -m autoprint ui                                   # printer PC interface on http://127.0.0.1:8700
$PY tools/testbestellungen.py                         # 8 paid test orders in the local shop
```

- `tools/demo.sh` **deletes `./data` and the local database** before generating fake orders; don't run it on data the user is testing with.
- The shop does not reload Python changes: restart the server after editing `autoprint/` or `shop/*.py` (static files are served fresh).
- Env vars: `AUTOPRINT_CONFIG` (config path, default `./config.toml`), `PORT` (shop port). A sandbox = a copy of `config.toml` with absolute `shared_dir`/`local_dir`.
- There is no linter or build step; dependencies are Pillow, reportlab (core) and Flask (shop).

## Architecture

**Two directories** (`config.toml [paths]`):
- `shared_dir` (`data/`, Google Drive in production): `inbox/`, `store/`, `batches/`, `rejected/`, `steuerung/`, `profile/`, shop uploads.
- `local_dir` (default `~/.local/share/autoprint/`, never on a synced drive): `autoprint.sqlite`, the lock file, logs, tmp.

`data/`, databases and customer images must never be committed: the GitHub repo `markuh29/Openprint` is public.

**Core `autoprint/`**, driven by `runner.run_once()`. A scheduler calls `python -m autoprint run`, which runs these steps under `runner.lock()`:
- `intake` validates inbox JSON + image pairs into SQLite `items`.
- Reprint requests become new items.
- Admin requests in `steuerung/` are handled: print now, print an order, print a pickup date.
- At the daily check time, `planner` decides whether a print run is due (every `print_interval_days`). A run is also due when a pickup date (`due` minus `due_margin_days`) would otherwise be missed.
- `render` builds the PDF and preview PNG.
- `backends.send` sends the file: `dryrun`, `windows` or `direct`.

**Printer PC interface** (`autoprint/ui.py` + `ui.html`, `station.html`): a standard-library HTTP server, with no Flask on the printer PC. It reads the DB and reuses `cli`/`runner` helpers.
- Run, print now, preview and station prints are started as `python -m autoprint` subprocesses (`ui.Job`), so they take the same lock as the scheduler.
- `cli.cmd_run` records meta `last_tick_at`/`last_run_message`, and the page warns when scheduler runs stop.
- Access: without `local_dir/ui_passwort.txt` (set with `ui-password`) only loopback clients are allowed. With it, every client needs a session cookie (in-memory sessions).

**Events («Anlässe», `autoprint/manual.py`)**: edited online in the shop admin (`shop/events.py`, `/admin/anlaesse`), printed at the printer PC's «Druckstation» after someone there confirms. One writer per file:
- Online writes `shared/manuell/<job>/job.json` + photos, and releases as `steuerung/manuell/M<hex>.json` (a full snapshot: items, photo file names).
- The printer PC moves releases into its local queue (`local_dir/druckstation.json`, `take_requests`, also called from `run_once`) and reports back in `status/manuell/<id>.json`. It never writes job.json.
- Roll prints collect in each job's `pool` (all events, per paper) until «Rollendruck starten» (`release_roll`); the station nests them like a print run. Single sheets are laid out by hand on a grid (absolute positions) and released one by one.
- Printing inserts items straight as `batched` → `printed` (order_id `manuell-<job>`, ids `<entry>-<n>`). If sending fails they are deleted, so event prints never reach the planner's queue. A retry skips `sent_items`.
- `render.build(..., sheet=SheetGeometry, rows=dicts)` renders without the queue. `backends.send(..., sheet=, borderless=)` picks `windows_queue[_sheet][_borderless]`.
- Guests hand in photos at `/e/<code>` with the shop's `editor.js` (crop, border, orientation kept: `keep`). Only paper/size pairs that the stock can print are offered (`manual.usable_stock`, `targets`). The print master assigns each guest print in the «Eingang» to `roll` or `sheet:<format>` (`manual.inbox`, `assign`); papers without roll default to the smallest fitting sheet. Papers for events: the shop's paper `use` is `shop` or `intern` (`store.event_papers`).
- Papers can be added in the admin (`store.save_online_paper` → `steuerung/papiere.json`, merged by `config.load`; papers.toml wins). `roll_width_mm = 0` = sheets only (`Paper.roll` false): no pool, no shop use, no loaded roll.
- The shop admin has a login only when `OPENPRINT_ADMIN_PASSWORD` is set (`PUBLIC_PREFIXES` stay open).

**Paper stock** (`autoprint/stock.py`, tables `stock`/`stock_log`): roll rest in mm and sheet counts per format, owned by the printer PC DB. Every printed batch/sheet is subtracted. `runner._print` refuses a batch that would cut into `[stock] reserve_mm` (returns «Wartet auf Papier», meta `print_waiting_mode` retries at every tick) unless a measured rest (`checked_mm`, one print) allows it. Unknown stock blocks printing when `required`. Online changes go via `steuerung/lager_*.json`, the state back via `status/lager.json`. Tests set 100 m on every roll in `setUp`.

**Item states:** `queued` → `batched` → `printed`, or `held` when broken. Shop prints on papers without roll go `queued` → `station` (never planned) and are laid out on the smallest stocked sheet by `manual.take_shop_sheets` (station entries with `source: "shop"`, rebuilt while waiting; printed via `_print_plan(existing=True)`; failure → back to `station`).

**Batch states:** `building` → `sending` → `sent`; also `failed`, `unknown` and `discarded`. `runner.recover()` handles batches left mid-way by a crash.

**Planning** (`planner` + `distribute` + `nesting`):
- All queued prints for the loaded paper are distributed over the coming weekly runs.
- The current run's sheet is weighted most and gets simulated annealing to fill it. Later runs keep enough to stay efficient.
- `nesting` tries a shelf packer and a guillotine packer and keeps the shorter layout. Prints may rotate. The gutter between prints holds the crop marks and the label (`render.gap_geometry`).
- Planning is slow (~6 s); `cli status` caches its result in meta `status_plan`.
- The admin "PDF-Layout bauen" preview and the test-mode "Drucklauf simulieren" must produce the same sheet. Both plan with `now = run time` (`planner.preview_plan`, `planner.simulated_run_time`).

**Printer models:** `printers/<model>/` holds the printer-specific parts.
- `printer.toml`: roll width range, margins, min/max length, backends, color space.
- `papers.toml`: the papers.
- `profiles/`: ICC profiles.

`config.toml` selects the model with `printer_model`, and its `[layout]` overrides the model's values. `autoprint/printers.py` loads models; the core must stay printer-agnostic.

**Admin → printer PC:** the admin never prints directly. It writes JSON request files into `steuerung/`: `jetzt_drucken.json`, `bestellung_<no>.json`, `termin_<date>.json`, `nachdruck_<ts>.json` and `einstellungen.json`. The printer PC picks them up on its next run. `einstellungen.json` overrides `[triggers]` and the gutter, within the limits `config.TRIGGER_LIMITS` / `LAYOUT_LIMITS`. With `backend = "dryrun"` the shop runs the printer PC's part inline (test mode).

**Shop `shop/`:**
- Flask (`app.py` routes, `store.py` orders/cart/pricing) with its own `shop.sqlite`.
- Plain JS/HTML in `static/`: `index.html`/`store.js`/`editor.js` for the storefront, `admin.html`/`admin.js` for the admin.
- Paid orders are handed to the printer as inbox files: image first, then JSON. The JSON contract is documented in README «Schnittstelle zum Shop» and is the stable interface for a future Cloudflare Worker.
- Payment is a test stub until Stripe exists. Stripe keys only from env vars.
- The admin has no login and is local only.
- Finished orders (`store.DONE`: picked_up, cancelled) leave `/admin` (orders and the «Drucke» list) for `/admin/abgeschlossen`, which also shows the print book (`autoprint/stats.py`: per month by size, paper and `batches.medium` = `roll` | `sheet:<format>`).

**Reprints:**
- A new item `<id>-n<k>` gets the same image, crop and due date. Its `reprint_of` is the first print, its `reprint_from` the misprint it replaces.
- Each print can be reprinted only once. This is enforced in `runner.create_reprint`, `request_reprint` and the admin API.
- `batches.layout` stores the print positions so the admin can click prints in the sheet picture. Older batches recover it from the PDF via `render.layout_from_pdf`.

**DB schema changes:** add `ALTER TABLE … ADD COLUMN` entries to `db.MIGRATIONS`, which run on every `db.connect`. There are no other migrations. Connections are autocommit; use explicit `BEGIN`/`COMMIT`.

**Tests:** `tests/test_autoprint.py` (`PipelineTestBase`) and `tests/test_shop.py` build a temp copy of `config.toml` with `local_dir = "local"`. Scheduler settings are rewritten so every run is a check and print run. Tests that assert on config text replacements break when `config.toml` comments or defaults change.
