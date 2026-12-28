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
$PY -m shop dev                                       # the same without admin login (loopback only, app._dev); tools/shop.sh uses it
$PY -m shop admin <e-mail>                            # create or rescue an admin account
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

**File formats and colour** (`autoprint/colorpipe.py`): the single place for accepted formats (`FORMATS`, `accepts`, `formats_text`) and source colour spaces (`_source`). Every entry point uses `probe` (header only), `preview` (sRGB thumbnail) or `load`; do not call `Image.open` on customer files elsewhere.

**Resolution** (`autoprint/quality.py`): judged by viewing distance; the only place for dpi limits. `min_dpi` (intake and shop refuse below), `judge` (level + «nicht optimal» note). JS copies: `printQuality` in `shop/static/common.js`, `quality` in `autoprint/einlesen.html`; keep all three in step.

**Largest print** (`autoprint/limits.py`): `[short, long]` mm per paper, the smallest of physical / admin (`steuerung/grenzen.json`, `Config.print_limits`) / event (`submit.limits`). Use `largest`/`problem` at every way in. `intake` does not check the admin limit on purpose (paid orders still print). Sliders: `LimitBox` in `common.js`.

**Costs** (`autoprint/costs.py`, table `purchases`): one row per roll (`spare` → `active` → `used`, with `waste`), per sheet pack or ink (`open` → `used`, oldest first). Rappen, purchase prices without VAT. A new roll needs its price (`stock._need_price`). `book` notes the cost on a batch before the stock is reduced. It also stores the roll or pack in `batches.lot_id`: `costs.paper_book` («Papierbuch») is built from it, `correct` (kind `lot_price`) rewrites the cost of its batches, and `adopt` gives late prices (`roll_price`, `sheet_price`) to the last unassigned batches. Income is added in `shop/costs.py` (`paper_book`, `other_income`; table `other_money` = events/imports: by hand, from guests, expenses; it outlives the event). `print_cost` is the calculation per size and works on the prices in `status/lager.json`, so the shop (`shop/costs.py`, tab «Preise & Kosten», `kosten.js`) uses it too.

Paper cost on a roll = (print + gutter) / fill, capped at printing alone; `fills` measures the fill from the last roll batches (start value 70 %, meta `fill_start`).

**Selling prices**: `papers.json` `prices` = `[[short, long, CHF], …]` per paper (old files: `{price point id: CHF}`, read by `store._price_list`). `store.price_cents`: exact for listed sizes, by area between them, without VAT; `store.gross_cents` is the only place that adds VAT (5 rappen rounding), `unit_cents` and all after it include VAT. Edited only via `POST /api/admin/prices` (`preview: true` = calculate only).

**Import at the printer PC** (`autoprint/ingest.py`, page `/einlesen`, `cli import`): photos in `local_dir/einlesen` are checked with `intake.check` and then handed over through the inbox contract, order ids `lokal-…`.

**Crop editor**: `shop/static/crop.js` (dialog, no dependencies; served as `/crop.js` on the printer PC) for the events admin and `/einlesen`; customers and guests use `editor.js`. A crop is `{x,y,w,h}` in fractions of the original.

**Printer PC interface** (`autoprint/ui.py` + `ui.html`, `einlesen.html`, `station.html`): a standard-library HTTP server, with no Flask on the printer PC. It reads the DB and reuses `cli`/`runner` helpers.
- Run, print now, preview and station prints are started as `python -m autoprint` subprocesses (`ui.Job`), so they take the same lock as the scheduler.
- `cli.cmd_run` records meta `last_tick_at`/`last_run_message`, and the page warns when scheduler runs stop.
- The printer PC will be a Raspberry Pi with a small screen: `autoprint/klein.css` (all three pages, up to 1024 px wide or 620 px high) must work at 800×480 with a finger; new sections in `ui.html` need `data-in="status|papier|drucken|verlauf"`.
- Access: without `local_dir/ui_passwort.txt` (set with `ui-password`) only loopback clients are allowed. With it, every client needs a session cookie (in-memory sessions).

**Events («Anlässe», `autoprint/manual.py`)**: edited online in the shop admin (`shop/events.py`, `/admin/anlaesse`), printed at the printer PC's «Druckstation» after someone there confirms. One writer per file:
- Online writes `shared/manuell/<job>/job.json` + photos, and releases as `steuerung/manuell/M<hex>.json` (a full snapshot: items, photo file names).
- The printer PC moves releases into its local queue (`local_dir/druckstation.json`, `take_requests`, also called from `run_once`) and reports back in `status/manuell/<id>.json`. It never writes job.json.
- Roll prints collect in each job's `pool` (all events, per paper) until «Rollendruck starten» (`release_roll`); the station nests them like a print run. Single sheets are laid out by hand on a grid (absolute positions) and released one by one.
- Printing inserts items straight as `batched` → `printed` (order_id `manuell-<job>`, ids `<entry>-<n>`). If sending fails they are deleted, so event prints never reach the planner's queue. A retry skips `sent_items`.
- `render.build(..., sheet=SheetGeometry, rows=dicts)` renders without the queue. `backends.send(..., sheet=, borderless=)` picks `windows_queue[_sheet][_borderless]`.
- Guests hand in photos at `/e/<code>` with the shop's `editor.js` (crop, border, orientation kept: `keep`). Only paper/size pairs that the stock can print are offered (`manual.usable_stock`, `targets`). Guest prints go to `roll` or `sheet:<format>` by themselves (`manual.auto_assign`, called by the shop routes); what needs a decision (paper asked for, nothing in stock, `submit.kind = "ask"` with both possible) waits under «Anträge» (`manual.inbox`, `assign`). Roll additions do not raise `layout_rev`; the page changes single pool rows with `pool` + `pool_remove`. Papers for events: the shop's paper `use` is `shop` or `intern` (`store.event_papers`).
- `submit.papers` = papers switched on for the event (None = all; `_need_active` for the admin's own photos). Guests can only ask for the others that are in stock: `request.ask` = `open` → `yes`/`no` (`manual.ask_state`, `answer_request`); `assign` refuses without a yes.
- `move_item` switches a print between roll and sheets (`copies` = only some of them); `view.switches` lists what can go where with the stock there is, the page shows the buttons only for those.
- Prices for guests: `submit.pay` (None = undecided) and `submit.margin` (0 = cost … 100 = normal price), calculated in `shop/costs.event_price`; the price is frozen in `request.price_cents`. Community members and admins logged in on the guest page print free (`submissions[].member`), without touching the shop allowance. `event_money` is the settlement; guests must never get cost figures. `manual.capacity` = what the stock is still good for (the events page shows the stock read-only).
- Guests may enter free sizes on rolls (`submit.free_size`). Presets (`manuell/voreinstellungen.json`, `PRESET_FIELDS`) carry papers, limits, sizes and kind to other events.
- Border and crop belong to the server: `manual.update` keeps them from the stored item (`_kept_look`), `manual.set_crop` changes the crop.
- Rolls are the normal medium; sheets are the exception (`submit.kind` defaults to `roll`).
- Papers can be added in the admin (`store.save_online_paper` → `steuerung/papiere.json`, merged by `config.load`; papers.toml wins). `roll_width_mm = 0` = sheets only (`Paper.roll` false): no pool, no shop use, no loaded roll.

**Stock panel**: `shop/static/lager.js` (`renderStock`) serves the admin and the printer PC (as `/lager.js`); it brings its own CSS.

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
- `[ink]` in `printer.toml`: guide values (`ml_a4`, `tanks`) until there are own ones; own values in meta `ink_use:<model>`, price order purchases → own → guide (`costs.ink_price`).
- `profiles/`: ICC profiles.
- `[media]` in `printer.toml`: what the paper properties offer (file extension, driver media types).

**Paper properties** (`autoprint/media.py`, `Paper.media`): weight, thickness, media type, drying, cutter … per paper in `steuerung/papiereigenschaften.json` (written only by the admin), plus the maker's media file `profile/<paper>.am1x`. A record only: nothing goes to the printer and `.am1x` is opaque (never parsed).

**Paper catalogue** (`autoprint/catalog.py`, `printers/papierkatalog.toml`): makers' papers to choose from; `add` creates online papers (`papiere.json`) plus their properties. Ids are the catalogue id, further widths `<id>-432` / `<id>-blatt`. The purchase form offers catalogue papers via `renderStock.catalog` (only `/admin`). Makers' ICC/`.am1x` files: mapping in `printers/<model>/papierprofile.toml`, fetched by `tools/profile_holen.py` into `profile/hersteller/` (makers' property, never commit), copied to the paper by `add` when it has none. Sheets per box: `packs` in the catalogue, own last purchase (`purchases.pack`, `costs.packs`) wins; `count` of `buy_sheets` stays the number of sheets.

`config.toml` selects the model with `printer_model`; the admin's choice in `steuerung/drucker.json` wins (`config.read_printer_choice`, falls back to config.toml if unusable; `/api/admin/printer`). `config.toml` `[layout]` overrides the model's values. `autoprint/printers.py` loads models; the core must stay printer-agnostic.

**Admin → printer PC:** the admin never prints directly. It writes JSON request files into `steuerung/`: `jetzt_drucken.json`, `bestellung_<no>.json`, `termin_<date>.json`, `nachdruck_<ts>.json` and `einstellungen.json`. The printer PC picks them up on its next run. `einstellungen.json` overrides `[triggers]` and the gutter, within the limits `config.TRIGGER_LIMITS` / `LAYOUT_LIMITS`. With `backend = "dryrun"` the shop runs the printer PC's part inline (test mode).

**Shop `shop/`:**
- Flask (`app.py` routes, `store.py` orders/cart/pricing) with its own `shop.sqlite`.
- Plain JS/HTML in `static/`: `index.html`/`store.js`/`editor.js` for the storefront, `admin.html`/`admin.js` for the admin.
- Paid orders are handed to the printer as inbox files: image first, then JSON. The JSON contract is documented in README «Schnittstelle zum Shop» and is the stable interface for a future Cloudflare Worker.
- Payment is a test stub until Stripe exists. Stripe keys only from env vars.
- Accounts (`shop/accounts.py`, table `users` in `shop.sqlite`): roles `customer` (self-registered), `community`, `admin` (both only given by an admin). `app.admin_gate` lets only admins past `PUBLIC_PREFIXES`; a new public route must be added there. The admin is open while there is neither an admin account with a password nor `OPENPRINT_ADMIN_PASSWORD`, so the last admin can never be removed (`_keep_an_admin`).
- Benefits per role (discount, free prints per month) live in the shop `settings` table and are applied only in `store.quote(…, benefit)`; `create_order` prices again inside its transaction so the monthly allowance cannot be spent twice. Total 0 = payment `free`, handed over at once.
- E-mails (`shop/mailer.py`): callers only queue rows in `mails`; a thread started by `app.main` delivers over SMTP with retries. Without `[email] host` they are recorded with status `test` and never sent. `mailer.send` is the only code that talks to the mail server. Links use `[email] shop_url`, never the request's host. Password: `OPENPRINT_SMTP_PASSWORD`.
- An address proves ownership only once a mailed link was used (`users.email_confirmed_at`); only then are orders placed without login attached (`accounts.confirm`), otherwise by their token (`accounts.claim`).
- Size limits are ranges `[short, long]` from/to, never lists (`store.parse_range`, `size_in_range`): per paper in the shop (`papers.json` `min_size`/`max_size`) and per role for free prints (`free_min_size`/`free_max_size`).
- Admin pages share `admin-nav.js`; `/admin` has tabs (`data-tab`, chosen by the URL hash).
- Finished orders (`store.DONE`: picked_up, cancelled) leave `/admin` (orders and the «Drucke» list) for `/admin/abgeschlossen`, which also shows the print book (`autoprint/stats.py`: per month by size, paper and `batches.medium` = `roll` | `sheet:<format>`).

**Reprints:**
- A new item `<id>-n<k>` gets the same image, crop and due date. Its `reprint_of` is the first print, its `reprint_from` the misprint it replaces.
- Each print can be reprinted only once. This is enforced in `runner.create_reprint`, `request_reprint` and the admin API.
- `batches.layout` stores the print positions so the admin can click prints in the sheet picture. Older batches recover it from the PDF via `render.layout_from_pdf`.

**DB schema changes:** add `ALTER TABLE … ADD COLUMN` entries to `db.MIGRATIONS`, which run on the first `db.connect`. There are no other migrations. Both `connect` functions check the schema once per process and file (`_prepared`). Connections are autocommit; use explicit `BEGIN`/`COMMIT`.

**Tests:** `tests/test_autoprint.py` (`PipelineTestBase`), `test_formats.py`, `test_shop.py`, `test_accounts.py`, `test_costs.py` and `test_mailer.py` build a temp copy of `config.toml` with `local_dir = "local"`. Scheduler settings are rewritten so every run is a check and print run. Tests that assert on config text replacements break when `config.toml` comments or defaults change.
