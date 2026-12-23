---
name: scihub
description: Fetch one paper's PDF, or a list of them, from Sci-Hub (sci-hub.jp and sci-hub.kr, whichever is live, switched automatically) when no open-access copy exists, verify each file is the requested paper, and optionally attach it to a scira library item. Takes a DOI, doi.org or publisher URL, PMID or PMCID. Covers the Altcha browser gate, the not-in-database page, resumable batch runs from a TSV, failure kinds and where to route each, pdfinfo/pdftotext identity checks, and the optional scira add --to step. Use when the user asks for sci-hub ("用 sci-hub 下载这篇", "批量下载文献 PDF"), or when a paywalled PDF is needed and Unpaywall, Europe PMC and PMC have no copy. Comes before paid document-delivery services such as ablesci.
version: 1.0.0
license: LicenseRef-MITNC-1.0
homepage: https://github.com/Agents365-ai/scihub-skill
permissions: [env, file_read, file_write, network, shell]
metadata: {"openclaw":{"requires":{"bins":["python3","pdfinfo","pdftotext"]},"emoji":"📄","os":["darwin","linux"]}}
---

# Sci-Hub PDF fetch

`scihub.py` sits next to this file; `<skill-dir>` below is the directory that holds both. It runs on macOS and Linux (on Windows, inside WSL).

**Local conventions.** If `~/.config/scihub/local.md` exists, read it before the first run. It holds this user's own rules (job runner, log paths, where to send papers Sci-Hub lacks) and wins over the generic advice here. Keep personal paths and preferences there, not in this file.

Sci-Hub serves copies of paywalled papers without the publisher's permission. Say that once, plainly, when the user asks for it or when you propose it; then follow their decision. Do not raise it again inside the same task.

## Setup

| need | for | install |
|---|---|---|
| Python 3.9+ with `playwright` and Chromium | the browser gate | `python3 -m pip install playwright && python3 -m playwright install chromium` |
| `pdfinfo`, `pdftotext`, `pdftoppm` (poppler) | verification | `brew install poppler` / `apt install poppler-utils` |
| `tesseract` | optional: scanned PDFs with no text layer | `brew install tesseract` / `apt install tesseract-ocr` |
| `scira` | optional: only `--attach` and the item checks | without it, use everything else as documented |

A missing required tool stops the run with the install command.

## When to use it

- The paper is paywalled and no open-access copy exists.
- Unpaywall reports `oa_status: closed` with no `oa_locations`, so the green routes and PMC are dead ends.
- The user asks for sci-hub by name.

Order, cheapest first: the publisher's open-access PDF, Unpaywall repository copies, Europe PMC/PMC when the record is in the OA subset, then this skill, and only then routes that cost money or points (interlibrary loan, ablesci/科研通).

## Identifiers

The site answers DOIs only (`/PMC8526411` and `/37837262` return a 39-byte stub; `/10./PMC8526411` fails with `ERR_INVALID_REDIRECT`). The script turns these into a DOI before it touches the site:

| input | becomes |
|---|---|
| `10.1038/nature05850`, `https://doi.org/…`, a publisher URL with a DOI in it | that DOI |
| `nature.com/articles/<suffix>` | `10.1038/<suffix>` (the one publisher URL without a DOI) |
| `PMID:37837262`, `37837262`, `PMC8526411` | the DOI from Europe PMC; no DOI there means kind `bad-id` |

With scira, an item already stores its DOI, so prefer it: `scira get <item> --json` has `doi` and `title`.

## One paper

```bash
python3 <skill-dir>/scihub.py fetch 10.1038/s41586-022-05141-x --outdir <outdir>
```

- `--attach ITEM` (needs scira) first reads the item: if its stored DOI differs, the run stops with kind `mismatch` before any site request; otherwise the item's title becomes the reference title, and the verified file is attached.
- `--expect TITLE` sets the reference title by hand (wins over the item's).
- The file is named after the DOI (`10.1038_s41586-022-05141-x.pdf`); `--name` overrides.
- `--headed` shows the browser, for a gate that will not clear.

It prints one JSON report: `doi`, `path`, `bytes`, `http`, `page_title` (what the site says the paper is), `file_title` (what `pdfinfo` says, often `untitled`), `title_source`, `checks`, `ok`, `kind`, `error`, and with `--attach` also `attached` and `attach_log`. Exit 1 on any failure; the report is printed then too, with `kind` set. A file that fails verification is kept for inspection and nothing is attached.

Timing: 20-90 s per paper. The browser phase has a 240 s deadline (`SCIHUB_ITEM_TIMEOUT`) because `page.content()` and `page.title()` take no timeout and a stalled renderer behind a VPN or proxy can block them forever. The download has no total cap, only a stall timeout (`SCIHUB_STALL`, 90 s without a byte), since a 13.6 MB PDF once took longer than 240 s. Run anything beyond one paper as a background job.

## Many papers

Write a TSV, one row per paper: identifier, then optional scira item id (leave it empty without scira), then optional expected title, tab-separated; `#` starts a comment.

```
10.1038/s41586-022-04934-4	ITEM0001	ZBTB46 defines and regulates ILC3s that protect the intestine
10.1038/s41586-022-05141-x	ITEM0002
PMID:37837262
```

```bash
nohup python3 <skill-dir>/scihub.py batch <list.tsv> --outdir <outdir> [--attach] \
  > <outdir>/scihub-batch.log 2>&1 &
```

Create `<outdir>` first, because the log goes there. An agent's own background-job feature works as well as `nohup`. The log has one line per row with its time, and the JSON summary at the end.

- Sequential, one paper at a time, every row attempted; a failure is recorded, not fatal. Each row with an item gets the same DOI check and reference title as `fetch --attach`.
- `--attach` runs `scira add --to <item>` per verified file. That command takes an exclusive 10 s lease per external request, so the batch can run for a long time. A failed attach keeps the file and sets `attached: false`; it does not turn the row into a failure of the download.
- `<outdir>/batch-report.json` is rewritten after every row, so a killed job still leaves its record. Fields per row: `ident`, `doi`, `item`, `path`, `ok`, `kind`, `error`, `checks`, `title_source`, `attached`, `attach_log`.
- **Resume.** Run the same command again. Rows already verified (file still present) and rows with a final kind are taken from the report without a site request; a verified row that still needs attaching is attached. Everything else is fetched again. `--redo` ignores the old report.
- The summary printed at the end: `stopped` (set when DDoS-Guard ended the run), `total`, `ok`, `failed` grouped by kind, `retry` (the DOIs worth one more run), `attach_failed`. Exit 1 if anything failed.

## Failure kinds, and what to do with each

| kind | meaning | next step |
|---|---|---|
| `missing` | Sci-Hub has no copy | final: the user's institutional access, interlibrary loan or a paid service |
| `bad-id` | no DOI could be found for the input | final: find the DOI (scira item, Crossref), fix the row |
| `mismatch` | the item stores another DOI | final: the TSV row is wrong; fix it |
| `verify` | a PDF arrived but is not provably this paper | open it; if it is right, rerun with `--expect` holding the exact title |
| `blocked` | the site's DDoS-Guard answered 403 | back off; a batch pauses `SCIHUB_COOLDOWN` (600 s) after each block and stops after 3 in a row. Rerun hours later, not sooner. Never try to get past it |
| `gate`, `timeout`, `network`, `unexpected`, `not-pdf` | transient | rerun the batch once later (it resumes); for `gate`, try `fetch --headed` |
| `attach` | `scira add --to` failed (in `attach_log`) | the file is at `path`; attach it by hand or rerun with `--attach` |

Do not retry in a loop: one later rerun, then report what is left.

## Verification, and why it is not optional

An HTTP 200 from this site can be an HTML challenge or a stub, so a status code or content type proves nothing. The script requires all of:

1. a `%PDF-` header and at least 15 KB;
2. `pdfinfo` parses the file with one or more pages;
3. identity: the DOI printed on page 1 or 2 (page 1 can be a JSTOR or Taylor & Francis cover; whitespace and hyphens are ignored, because `pdftotext` drops the hyphen of a DOI broken across lines), or else page 1-2 agreeing with a reference title on at least half of its long words (at least 2). A scan with no text layer (1990s *Nature*, for one) is read by OCR (`pdftoppm` at 200 dpi, then `tesseract`) before either check, and `checks` says so.

The reference title comes from outside the file: `--expect`, then the scira item, then the Sci-Hub page title (`title_source` says which). The PDF's own metadata title is never used, because a wrong PDF agrees with itself. No DOI and no reference title means the check fails.

For an item that already holds a newer corrected PDF, keep that as `main`; the file-roles judge picks the publisher PDF ("its first page carries this item's DOI").

## Self-check

No network needed. It covers identifier parsing (including SICI DOIs and trailing brackets), page-title cleaning, the page-state rules that separate the article from the gate and the no-copy page, the deadline, verification on generated PDFs (DOI split across lines, title match, wrong title, no reference), TSV parsing, resume rules, the throttle and the Altcha hash rule:

```bash
python3 <skill-dir>/selftest.py
```

Run it after any change to `scihub.py`.

## What the site does, and why the script drives a browser

- **Mirrors, and the automatic switch.** The live host alternates between `sci-hub.jp` and `sci-hub.kr`; it swapped twice between 2026-12-21 and 2026-12-23. The dead one answers 200 with a ~610-byte ad page titled `Science Hub` (no hyphen, unlike the site's own `Sci-Hub` title). The script therefore holds both in `BASES`, reads that stub as page state `ad`, moves to the next base, and keeps the host that answers for the rest of the run, so one row pays the switch and a batch does not re-probe. `scihub.se` is a parked domain for sale; `sci-hub.st` answers 403. On 2026-12-23 `sci-hub.ru`, `.su`, `.red` and `.box` all 301 to `sci-hub.jp`.
- **When both are dead.** The run fails with kind `unexpected` and a message naming every base tried. That is a stale host list, not a missing paper: find the current host (`curl -sL https://sci-hub.ru/<a DOI>` prints the final URL and page title) and pass it with `--base` or `SCIHUB_BASE`, which take one host or several comma-separated and tried in order. Before the switch existed, a stale base failed all 14 rows of a batch with `title='Science Hub'`; the same list on the live host returned 11.
- **The Altcha gate.** The article page is replaced at random by "あなたはロボットですか？". The widget fetches `/captcha/challenge/<id>`, finds the smallest `n` with `sha256(salt+n)` starting `0000` (`maxNumber` 200000), and posts `base64(JSON{algorithm,challenge,number,salt,signature})` to `/captcha/solution/<id>`. Repeating that by hand in Python returns `{"success":false}` nearly every time and does not open the page; the id also changes on each load. Clicking `.question .answer` in a real Chromium lets the widget finish and the page reloads into the article, which worked on every attempt. Hence Playwright.
- **The gate marker lies.** The article page carries the widget again inside a hidden reporting dialog, so "ロボット" in the HTML is not a gate marker. The script calls a page with a `/download/` link the article.
- **No copy.** The page title becomes `Sci-Hub: リクエストに該当する論文が見つかりません`, or, seen first on 2026-12-16, `Sci-Hub: この論文はSci-Hubでは利用できません。どうすればよいですか？`; and recent papers it does not hold open a Sci-Net request page (title `Sci-Net: <paper title>`, seen first on 2026-12-17; it carries the Altcha widget too). When `sci-hub.kr` is the live host it serves the same pages in Korean: gate `로봇 확인`, no copy `논문을 찾을 수 없습니다`, and an HTTP 404 `페이지를 찾을 수 없습니다` for DOIs it never saw (2026-12-21). Both languages stay recognised, so a host swap needs no code change. The script reports kind `missing` for all of them instead of writing an HTML file.
- **Download.** The article carries `href="/download/<path>/<file>.pdf"`, and that path serves `application/pdf` without a cookie, so the bytes are streamed to `<file>.part`, checked, then renamed.

## Rules

- One request in flight, at least 10 s apart. Every site request takes an exclusive lock on `scihub-last-request.lock` in the state directory (`SCIHUB_STATE_DIR`, default `~/.local/state/scihub`) and waits out the stamp in `scihub-last-request`, so a second process simply queues behind the first. Still, do not start parallel fetches: they gain nothing. Change `SCIHUB_MIN_GAP` only for a deliberate one-off.
- Keep `scihub-browser-state.json` in the same directory; it carries the cleared session between runs and saves a gate round. Do not delete it.
- Default output directory: `SCIHUB_OUTDIR` if set, else `~/.scira/tmp/scihub-<date>/` when a scira library exists, else `~/Downloads/scihub-<date>/`.
- With scira, never touch `scira.db`; the only write path is `scira add`.
