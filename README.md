# Xerox Shop Automation — QR → Order → Operator PIN → GitHub queue → Print

A customer scans a QR code at the counter, uploads the PDF(s), **confirms the
detected page count**, then chooses the **payment type — cash at the counter or
UPI** (pay by QR and enter the 12-digit UTR). The order and its files are held
**locally** on the shop PC (`data/incoming/`) with status *received* — nothing
is uploaded and nothing prints yet. In the **last step** the operator presses
**🔓 Release & print** and enters the operator **PIN**; only a correct PIN
uploads the files to the `input/` folder of your GitHub repo. The backend
poller fetches them from the repo, prints on the xerox machine, deletes them
from GitHub, and writes them to **today's history** — which is automatically
purged at end of day. Files that fail to print are saved to `failed_print/` so
nothing is lost. The operator PIN is **changeable in the panel** and is not
tied to the payment — payment type/UTR are just details shown for reference.

```
Customer phone                    Shop PC (app.py)                 GitHub repo "xerox"
┌──────────────────┐               ┌─────────────────────┐           ┌─────────────────────┐
│ template/        │ 1. POST order │ data/incoming/      │ 3. upload │ input/<id>.json     │
│ index.html       │ ────────────► │ files kept LOCALLY  │ ────────► │ input/files/…       │
│ (LAN or Pages)   │               │ status: "received"  │           └─────────────────────┘
└──────────────────┘               │  2. operator PIN    │ 4. poller downloads ◄──────────
        (offline: browser          │     (last step →    │ ──────────────► prints, then
         queues / direct-          │     "release")      │                DELETES from repo
         uploads unreleased)       │  5. history + purge │
                                   └─────────────────────┘
```

## Files

| File | What it is |
| --- | --- |
| `app.py` | Flask backend: order intake, GitHub queue, poller, printer, history, EOD purge, operator API |
| `template/index.html` | Customer order page (upload → verify pages → cash/UPI; works offline — service worker + IndexedDB queue) |
| `template/operator.html` | Operator panel — no login screen; **Release & print** with PIN modal, **Change PIN**, retry/discard, purge, today's totals |
| `template/sw.js`, `manifest.json`, `icon.svg` | PWA support so the page loads offline |
| `make_qr.py` | Generates `shop_qr.png` (counter QR) and `template/upi_qr.png` (payment QR) |
| `config.example.json` | Configuration template — copy to `config.json` |
| `requirements.txt` | Python dependencies |

Runtime folders (created automatically, git-ignored): `data/` (order state),
`history/` (today's prints + `archive/`), `failed_print/`, `downloads/`,
`print_spool/` (manual fallback), `mock_repo/`, `mock_print_out/` (test mode).

## Setup (one-time)

### 1. Install

```bash
cd xerox
pip install -r requirements.txt        # Windows: also installs pywin32
cp config.example.json config.json     # Windows: copy instead of cp
```

### 2. GitHub repo + token

1. Create a **private** repo named `xerox` (or keep your existing one).
2. Commit the project so GitHub Pages can serve the frontend:

   ```bash
   git add .nojekyll template/ config.example.json make_qr.py README.md
   git commit -m "xerox frontend"
   git push
   ```

   `.nojekyll` is required so the `template/` folder is served as-is.
3. Create a **fine-grained personal access token**:
   GitHub → Settings → Developer settings → Fine-grained tokens → Generate.
   - **Repository access:** only the `xerox` repo
   - **Permissions:** Contents → *Read and write*
   - **Expiration:** 90 days (put a renewal reminder in your calendar)
4. Paste the token into `config.json` → `github.token`.
   Leave `token_env: GITHUB_TOKEN` if you prefer an environment variable.

> **Privacy note.** The frontend can upload orders *directly* to GitHub when
> your shop server is down (`github.browser_uploads: true`); the token it uses
> is fetched from your backend and cached in the customer's browser. Use a
> token scoped to **only this repo**, as above. If the repo is **public**,
> customer documents are briefly visible until the operator prints & deletes
> them — keep the repo **private** (GitHub Pages on a private repo needs a
> paid plan; you can then serve the page only from the shop PC — see step 4).

### 3. Fill in config.json

| Key | Meaning |
| --- | --- |
| `shop.upi_id` | Your UPI ID, e.g. `ganesh@okicici` — used for the payment QR |
| `shop.payee_name` / `shop.name` | Shown on the order page & UPI link |
| `github.owner` | Your GitHub username |
| `github.repo` / `branch` | `xerox` / `main` |
| `github.input_folder` | Where orders go — default `input` |
| `rates` | Document types & ₹ per page (labels are free text) |
| `operator.pin_sha256` | sha256 of the **first** operator PIN — see below |
| `poll_seconds` | How often the poller checks GitHub (default 20 s) |
| `printer_name` | Optional exact printer name; empty = system default |
| `purge` | End-of-day history purge (`hour`/`minute`, `archive_before_purge`) |
| `port` | Backend port (default 5000) |

**Operator PIN** (default is `1234` — do this before going live). Two ways:

- **From the panel (easiest):** open the operator panel → *Change PIN* → enter
  current PIN + new PIN (4-6 digits). The change is stored on the shop PC in
  `data/operator_pin.json` and overrides `config.json` from then on.
- **In config.json before first start:**

  ```bash
  python -c "import hashlib;print(hashlib.sha256(b'9999').hexdigest())"
  ```

  Paste the printed hash into `operator.pin_sha256`.

### 4. Choose where the QR points

- **Shop WiFi (recommended):** start the backend, find its address in the
  startup banner (e.g. `http://192.168.1.20:5000/`), and generate the QR:

  ```bash
  python make_qr.py --url http://192.168.1.20:5000/
  ```

  This works without GitHub Pages, has no mixed-content issues, and is fastest.
- **GitHub Pages:** repo → Settings → Pages → Deploy from branch → `main` / root.
  The page is then at
  `https://<username>.github.io/xerox/template/index.html` — put that in
  `frontend.public_url` and run `python make_qr.py`.
  ⚠️ A GitHub-Pages page (HTTPS) **cannot** call your plain-HTTP shop server
  from outside your LAN; in that setup orders go straight to GitHub when the
  server is unreachable, and drain to the server automatically when it is back
  on the shop WiFi.

`make_qr.py` also writes `template/upi_qr.png` — the payment QR customers see
on the order page. Re-run it whenever `shop.upi_id` changes and push to GitHub.

### 5. Start the backend

```bash
python app.py
```

Open `http://<shop-pc-ip>:5000/operator` on the shop PC. The panel needs no
login — sensitive actions are gated by the PIN modal itself. The panel shows
the repo/printer status — fix anything red before opening shop.

## Daily flow

1. Customer scans the counter QR → **uploads the PDF(s)** → the page count is
   detected automatically → customer **confirms the pages** (and print type +
   copies) → chooses **Cash** or **UPI** (UPI: pay by QR / app, enter the
   12-digit UTR) → *Place order* → shows the **Order ID** at the counter.
2. The order sits on the shop PC as *received* (`data/incoming/`) — nothing
   has been uploaded to GitHub and nothing prints yet.
3. Operator presses **🔓 Release & print** on the order and enters the
   **operator PIN** — the last step. (Tip: for UPI orders glance at the UTR in
   your UPI app first; for cash take the money. The PIN itself is not a
   payment check — it simply releases the job.)
4. PIN accepted → the file(s) are **uploaded to the repo** `input/` folder →
   the poller downloads them, **prints**, deletes them from GitHub and moves
   the order to history. **👁 View** opens the document to re-count pages
   before/while printing.
5. **Failed prints** (paper jam, no toner…) are saved in `failed_print/`;
   fix the machine and click **↻ Retry print** — or print the file manually.
6. End of day: history is archived to `history/archive/` and deleted
   automatically after midnight. You can also press **End-of-day purge**
   (PIN-protected).

## Offline behaviour (requirement built-in)

- The order page is cached by the service worker and keeps working even if the
  shop server is down.
- If neither the server nor GitHub is reachable, the order is stored in the
  phone's IndexedDB and auto-sent (every 45 s / when connectivity returns) —
  the customer still gets an Order ID to show at the counter.
- Orders uploaded straight to GitHub while the server was off appear in the
  operator panel as soon as the backend is back (the panel re-reads the repo).

## Printing notes

- **Windows:** `pywin32` sends the file to the printer with *printto*; set
  `printer_name` in config.json or leave empty for the default printer.
  Copies are sent as repeated jobs. Paper size / B&W / duplex presets must be
  configured once in the printer driver's *Printing Preferences*.
- **Linux / macOS:** uses CUPS `lp`; extra driver options can be put in
  `print_options`, e.g. `["sides=two-sided-long-edge", "ColorModel=Gray"]`.
- If printing fails completely, the file lands in `print_spool/` for manual
  printing — the order is marked failed and stays recoverable.
- Only PDF / JPG / PNG are accepted; ask customers to export Word → PDF.
- Use **mock mode** to test everything without GitHub or a printer:
  set `mock.github`, `mock.printer` to `true` in config.json (or env vars
  `XEROX_MOCK_GITHUB=1 XEROX_MOCK_PRINTER=1`). Files land in `mock_repo/`
  and `mock_print_out/`.

## Security checklist

- [ ] Change the default operator PIN (panel → *Change PIN*; stored in
      `data/operator_pin.json`).
- [ ] Keep the PIN to yourself — 5 wrong entries lock PIN entry for 10 minutes.
- [ ] Fine-grained token scoped to the `xerox` repo only, short expiry.
- [ ] `config.json` is git-ignored — never commit the token.
- [ ] Keep the repo private; don't expose the backend port outside your WiFi.
- [ ] Match the UTR in your UPI app / count the cash **before** releasing with
      the PIN — the PIN authorises printing, it does not check the payment.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Panel shows `repo: bad token (401)` | Token wrong/expired → regenerate, update config.json |
| `repo: repo not found (404)` | Check `github.owner` / `repo` spelling |
| Order stuck at *received* | Operator must press **🔓 Release & print** and enter the PIN — nothing prints before that |
| Order stuck at *approved* | Check printer is on & default; see notes in the queue row |
| Forgot the PIN | Delete `data/operator_pin.json`, set `operator.pin_sha256` in config.json, restart the backend |
| PIN temporarily locked | 5 wrong entries → 10-minute lockout; wait, or restart the backend (attempts are in-memory) |
| Page shows *offline mode* but server runs | QR points to GitHub Pages while server is on LAN http — expected; orders go via GitHub. Use the LAN URL QR instead |
| SW changes not picked up | Bump `CACHE` version in `template/sw.js` and push |
