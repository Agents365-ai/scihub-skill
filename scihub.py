#!/usr/bin/env python3
"""Fetch a paper PDF from Sci-Hub, verify it, and optionally attach it to a scira item.

Runs on macOS and Linux (WSL on Windows). Measured on 2026-12-11; every design
decision below comes from it.

  * Mirrors. The live host alternates between sci-hub.jp and sci-hub.kr, and it
    swapped twice between 2026-12-21 and 2026-12-23; the dead one answers 200
    with a ~610-byte ad page titled "Science Hub". BASES therefore holds both,
    page_state reports that stub as "ad", and read_article moves to the next
    base and keeps the one that answers, so a swap needs no edit. On 2026-12-23
    sci-hub.ru, .su, .red and .box all 301-redirect to sci-hub.jp, the live one.
    scihub.se is a parked domain for sale and sci-hub.st answers 403. Both
    languages are recognised: gate "ロボット"/"로봇", no copy "見つかりません",
    "利用できません"/"찾을 수 없습니다", unknown DOI HTTP 404.
  * The Altcha gate. The article page is replaced at random by a
    "あなたはロボットですか？" page. Its widget fetches
    /captcha/challenge/<id>, finds the smallest n with sha256(salt+n) starting
    "0000" (maxNumber 200000), and posts
    base64(JSON{algorithm,challenge,number,salt,signature}) to
    /captcha/solution/<id>. Solving that by hand in Python answers
    {"success":false} nearly every time and does not open the page, and the id
    changes with each page load. Clicking ".question .answer" in a real
    Chromium lets the widget finish its own proof-of-work and the page reloads
    into the article, which worked on every attempt. Hence Playwright.
  * The gate marker lies. The article page also carries the Altcha widget
    inside a hidden reporting dialog, so "ロボット" in the HTML does not mean
    gated. A page with a /download/ link is the article, whatever else it holds.
  * Identifiers. Only a DOI works. /PMC8526411 and /37837262 (PMID) answer a
    39-byte stub, and /10./PMC8526411 fails with ERR_INVALID_REDIRECT, so a
    PMID or PMCID is resolved to its DOI through Europe PMC first.
  * Not in the database. The page title becomes
    "Sci-Hub: リクエストに該当する論文が見つかりません".
  * The download. The article carries href="/download/<path>/<file>.pdf" and
    that path serves application/pdf without a cookie, so the bytes are fetched
    separately and checked before anything is attached. A 13.6 MB PDF took
    longer than 240 s on 2026-12-11, so the download has a stall timeout
    (no byte for SCIHUB_STALL s), not a total cap.

Every request to the site takes an exclusive lock and one throttle stamp on
disk, so "one request in flight, 10 s apart" holds across processes and jobs.
Override the gap only for a deliberate one-off: SCIHUB_MIN_GAP=<seconds>.

Nothing here is tied to one user: paths come from SCIHUB_STATE_DIR and
SCIHUB_OUTDIR or the defaults below, and scira is needed only for --attach.
"""
import argparse
import contextlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

try:
    import fcntl
except ImportError:  # native Windows: no flock, no SIGALRM
    raise SystemExit("error: scihub.py needs macOS or Linux; on Windows run it inside WSL")


def default_state_dir(env=os.environ):
    """SCIHUB_STATE_DIR, else the XDG state directory."""
    base = env.get("XDG_STATE_HOME") or "~/.local/state"
    return os.path.expanduser(env.get("SCIHUB_STATE_DIR") or os.path.join(base, "scihub"))


def default_outdir(env=os.environ, scira_root="~/.scira"):
    """SCIHUB_OUTDIR, else scira's tmp directory when there is a scira library,
    else ~/Downloads. The last two get a dated subdirectory."""
    if env.get("SCIHUB_OUTDIR"):
        return env["SCIHUB_OUTDIR"]
    root = (os.path.join(scira_root, "tmp") if os.path.isdir(os.path.expanduser(scira_root))
            else "~/Downloads")
    return os.path.join(root, time.strftime("scihub-%Y%m%d"))


# The live host moves between sci-hub.jp and sci-hub.kr; the dead one answers 200
# with an ad page. Keep both and switch on that page, so a swap needs no edit.
BASES = [b.strip().rstrip("/") for b in
         os.environ.get("SCIHUB_BASE", "https://sci-hub.jp,https://sci-hub.kr").split(",")
         if b.strip()]
BASE = BASES[0]
STATE_DIR = default_state_dir()
LAST_REQ = os.path.join(STATE_DIR, "scihub-last-request")
LOCK = LAST_REQ + ".lock"
BROWSER_STATE = os.path.join(STATE_DIR, "scihub-browser-state.json")
MIN_GAP = float(os.environ.get("SCIHUB_MIN_GAP", "10"))
ITEM_TIMEOUT = float(os.environ.get("SCIHUB_ITEM_TIMEOUT", "240"))  # browser phase
STALL = float(os.environ.get("SCIHUB_STALL", "90"))  # download: seconds with no byte
COOLDOWN = float(os.environ.get("SCIHUB_COOLDOWN", "600"))  # pause after a DDoS-Guard block
MAX_BLOCKS = 3  # consecutive blocks that end a batch
UA_OS = "Macintosh; Intel Mac OS X 10_15_7" if sys.platform == "darwin" else "X11; Linux x86_64"
UA = (f"Mozilla/5.0 ({UA_OS}) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36")
PDF_MIN = 15 * 1024  # a Sci-Hub PDF below this size is a stub or an error page
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

NATURE_RE = re.compile(r"nature\.com/articles/([a-z0-9.\-]+)", re.I)
DOWNLOAD_RE = re.compile(r'href\s*=\s*["\'](/download/[^"\']+)')
DOI_RE = re.compile(r'10\.\d{4,9}/[^\s"\'&]+')
PMCID_RE = re.compile(r"^(?:pmcid:?\s*)?(PMC\d+)$", re.I)
PMID_RE = re.compile(r"^(?:pmid:?\s*)?(\d{5,9})$", re.I)
# "no paper matching the request" and, since 2026-12-16, "this paper is not
# available on Sci-Hub" (title: この論文はSci-Hubでは利用できません。どうすればよいですか？).
# sci-hub.kr (2026-12-21): "논문을 찾을 수 없습니다" (paper not found) and its
# HTTP 404 page "페이지를 찾을 수 없습니다" (page not found) for DOIs it never saw.
NOT_FOUND = ("見つかりません", "利用できません", "찾을 수 없습니다")
# Recent papers the site does not hold open a Sci-Net page instead (title
# "Sci-Net: <paper title>", seen 2026-12-17): a request board, not a copy.
SCINET_RE = re.compile(r"<title[^>]*>\s*Sci-Net\b", re.I)
# The dead host's stub: HTTP 200, ~610 bytes, titled "Science Hub" (no hyphen).
AD_RE = re.compile(r"<title[^>]*>\s*Science Hub\s*</title>", re.I)
GATE_MARKS = ("ロボット", "로봇")  # "are you a robot?" on sci-hub.jp / sci-hub.kr

# Failure kinds. FINAL ones will not change on a retry, so a resumed batch skips
# them and the agent routes them elsewhere; the rest are worth one more run.
FINAL_KINDS = {"bad-id", "missing", "mismatch"}
RETRY_KINDS = {"gate", "blocked", "network", "timeout", "unexpected", "not-pdf"}


class FetchError(Exception):
    """One paper failed; a batch records it and moves on to the next."""

    def __init__(self, msg, kind="unexpected"):
        super().__init__(msg)
        self.kind = kind


class Deadline:
    """Abort the browser phase of one paper after n seconds.

    page.content() and page.title() accept no timeout of their own, and a
    renderer stuck behind a VPN or proxy can block them indefinitely. This is the only
    backstop that always fires; it needs the main thread, which is where the
    sync Playwright API runs anyway. After it fires the browser is suspect, so
    a batch relaunches it.
    """

    def __init__(self, seconds, what="the browser phase"):
        self.seconds, self.what = seconds, what

    def __enter__(self):
        self.prev = signal.signal(signal.SIGALRM, self._fire)
        signal.setitimer(signal.ITIMER_REAL, self.seconds)
        return self

    def __exit__(self, *exc):
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, self.prev)
        return False

    def _fire(self, signum, frame):
        raise FetchError(f"{self.what} gave up after {self.seconds:g} s "
                         f"(a Playwright call stalled)", "timeout")


def die(msg, code=1):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


@contextlib.contextmanager
def site_turn():
    """Hold the site for one request: lock, wait out the gap, stamp the end.

    The stamp records the end of a response, not the start of a request, because
    the rule is one request in flight with a 10 s gap between responses. The
    lock makes "one in flight" true across processes, not only a convention.
    """
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(LOCK, "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            try:
                last = float(open(LAST_REQ).read().strip())
            except (OSError, ValueError):
                last = 0.0
            wait = MIN_GAP - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
            yield
        finally:
            with open(LAST_REQ, "w") as f:
                f.write(str(time.time()))


# ---------------------------------------------------------------- identifiers

def _clean_doi(raw):
    doi = raw.split("?")[0].split("#")[0].rstrip(".,;")
    # Strip a closing bracket only when it is unbalanced: 10.1016/S0140-6736(20)30001-1
    # keeps its parentheses, "(see 10.1038/x)" loses the last one.
    while doi.endswith(")") and doi.count(")") > doi.count("("):
        doi = doi[:-1].rstrip(".,;")
    return doi


def resolve_pubmed(kind, value):
    """PMID or PMCID -> DOI through Europe PMC (covers all of PubMed, not only PMC)."""
    q = f"EXT_ID:{value} AND SRC:MED" if kind == "pmid" else f"PMCID:{value}"
    url = EPMC + "?" + urllib.parse.urlencode(
        {"query": q, "format": "json", "resultType": "lite"})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            hits = json.load(r)["resultList"]["result"]
    except Exception as e:
        raise FetchError(f"Europe PMC lookup of {value} failed: {e}", "network")
    for h in hits:
        if h.get("doi"):
            return h["doi"]
    raise FetchError(f"{kind.upper()} {value} has no DOI in Europe PMC; "
                     f"Sci-Hub takes DOIs only", "bad-id")


def normalize_ident(ident, resolve=True):
    """Return a DOI for a DOI, a doi.org or publisher URL, a nature.com URL,
    or (with resolve=True, which needs the network) a PMID or PMCID."""
    text = urllib.parse.unquote(ident.strip())
    m = DOI_RE.search(text)
    if m:
        return _clean_doi(m.group(0))
    # nature.com article URLs carry the suffix only; 10.1038 is the prefix.
    m = NATURE_RE.search(text)
    if m:
        return "10.1038/" + m.group(1).removesuffix(".pdf")
    for kind, rx in (("pmcid", PMCID_RE), ("pmid", PMID_RE)):
        m = rx.match(text)
        if m:
            if not resolve:
                raise FetchError(f"{ident!r} is a {kind.upper()}; resolve it to a DOI",
                                 "bad-id")
            return resolve_pubmed(kind, m.group(1).upper())
    raise FetchError(f"no DOI in {ident!r}: pass a DOI, a doi.org or publisher URL, "
                     f"a PMID or a PMCID", "bad-id")


def safe_name(doi):
    """A filename that cannot collide between two papers of one batch."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", doi).strip("_") + ".pdf"


def clean_page_title(title):
    """'Sci-Hub. Symbolic arithmetic ... / Nature, 2007' -> the paper title."""
    t = re.sub(r"^\s*Sci-Hub\s*[.:|\-]\s*", "", title or "")
    t = re.sub(r"\s+/\s+[^/]*,\s*\d{4}\s*$", "", t)
    return t.strip()


# ---------------------------------------------------------------- scira (optional)

def need_scira():
    if not shutil.which("scira"):
        die("--attach needs the scira command on PATH; run without --attach to only "
            "download and verify")


def scira_item(item):
    """(title, doi) of a scira item, or (None, None) when it cannot be read."""
    try:
        r = subprocess.run(["scira", "get", item, "--json"],
                           capture_output=True, text=True, errors="replace", timeout=120)
        d = json.loads(r.stdout) if r.returncode == 0 else {}
    except Exception:
        d = {}
    return d.get("title") or None, (d.get("doi") or None)


def check_item(item, doi):
    """Refuse to fetch for an item whose stored DOI names a different paper:
    a swapped TSV row would otherwise attach the wrong PDF."""
    title, item_doi = scira_item(item)
    if item_doi and item_doi.lower() != doi.lower():
        raise FetchError(f"item {item} stores DOI {item_doi}, not {doi}; "
                         f"fix the row", "mismatch")
    return title


def attach(path, item):
    """scira add --to takes a 10 s lease per external request, so allow it to be slow."""
    try:
        r = subprocess.run(["scira", "add", "--to", item, path],
                           capture_output=True, text=True, errors="replace", timeout=1800)
    except subprocess.TimeoutExpired:
        raise FetchError(f"scira add --to {item} hit the 30 min cap", "attach")
    out = (r.stdout or r.stderr).strip()
    if r.returncode != 0:
        raise FetchError(f"scira add --to {item} exited {r.returncode}: {out[-300:]}",
                         "attach")
    return out


# ---------------------------------------------------------------- the site

def page_state(pg):
    """One of article, missing, blocked, gate, ad, nav, unknown.

    A page with a /download/ link is the article even when it also carries the
    Altcha widget in its hidden reporting dialog.
    """
    try:
        html = pg.content()
    except FetchError:
        raise  # the deadline fired: never swallow it
    except Exception:
        return "nav"
    if DOWNLOAD_RE.search(html):
        return "article"
    if any(m in html for m in NOT_FOUND) or SCINET_RE.search(html):
        return "missing"
    # The site's DDoS-Guard front answers 403 with its own page (seen 2026-12-16).
    # Back off; never try to get past it.
    if "ddos-guard" in html.lower():
        return "blocked"
    if "captcha/solution/" in html or any(m in html for m in GATE_MARKS):
        return "gate"
    # This host is not serving the site any more; the caller tries the next base.
    if AD_RE.search(html):
        return "ad"
    return "unknown"


def wait_state(pg, want, timeout_s=40):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        pg.wait_for_timeout(1000)
        st = page_state(pg)
        if st in want:
            return st
    return page_state(pg)


def solve_gate(pg, timeout_s=45):
    """Click the Altcha widget's "no" button; the widget runs its own proof-of-work."""
    try:
        pg.click(".question .answer", timeout=8000)
    except FetchError:
        raise
    except Exception:
        return "gate"
    return wait_state(pg, {"article", "missing"}, timeout_s)


def read_article(ctx, doi):
    """Open the article page on a live host. Returns (download url, page title).

    A host that has stopped serving the site answers 200 with an ad page; that is
    not a fact about this paper, so the next base is tried and the one that works
    is kept for the rest of the run.
    """
    order = [BASE] + [b for b in BASES if b != BASE]
    for i, base in enumerate(order):
        try:
            out = read_article_at(ctx, doi, base)
        except FetchError as e:
            if e.kind != "ad":
                raise
            if i + 1 >= len(order):
                raise FetchError(
                    f"every base serves the ad page, so none is live: {', '.join(order)}; "
                    f"find the current host and set SCIHUB_BASE", "unexpected")
            log(f"  {base} serves the ad page; switching to {order[i + 1]}")
            continue
        if base != BASE:
            globals()["BASE"] = base  # the rest of the run skips the dead host
        return out


def read_article_at(ctx, doi, base):
    """Open the article page on one base, clearing the gate."""
    url = f"{base}/{urllib.parse.quote(doi, safe='/():;')}"
    pg = ctx.new_page()
    pg.set_default_timeout(45000)
    pg.set_default_navigation_timeout(60000)
    try:
        with site_turn():
            try:
                r = pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            except FetchError:
                raise
            except Exception as e:
                first = str(e).splitlines()[0]
                if "Download is starting" in first:  # redirected straight to a PDF
                    return url, ""
                raise FetchError(f"navigation to {url} failed: {first}", "network")
        if r and "pdf" in r.headers.get("content-type", "").lower():
            return url, ""
        status = r.status if r else None
        st = wait_state(pg, {"article", "gate", "missing", "blocked", "ad"}, timeout_s=15)
        if st == "ad":
            raise FetchError(f"{base} serves the ad page, not the site", "ad")
        if st == "blocked":
            raise FetchError(f"DDoS-Guard refused {url} (HTTP {status}); "
                             f"back off before the next request", "blocked")
        if st == "gate":
            with site_turn():  # the widget posts its solution and reloads the page
                st = solve_gate(pg)
            if st not in ("article", "missing"):
                raise FetchError(f"the Altcha gate did not clear at {url} (HTTP {status}); "
                                 f"retry later, or add --headed to watch", "gate")
        title = pg.title()
        if st == "missing":
            raise FetchError(f"Sci-Hub has no copy of {doi} (page title: {title[:70]!r})",
                             "missing")
        if st != "article":
            raise FetchError(f"unexpected page for {doi}: state={st}, HTTP {status}, "
                             f"title={title[:60]!r}", "unexpected")
        html = pg.content()
    finally:
        try:
            pg.close()
        except Exception:
            pass
    links = DOWNLOAD_RE.findall(html)
    if not links:
        raise FetchError(f"article page for {doi} carries no /download/ link", "unexpected")
    return urllib.parse.urljoin(base + "/", links[0]), title


def download(url, referer, path):
    """Stream the PDF to path. Times out only on a stall, so a large file can finish."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
    part = path + ".part"
    t0 = time.time()
    with site_turn():
        try:
            with urllib.request.urlopen(req, timeout=STALL) as r, open(part, "wb") as f:
                status, ctype = r.status, r.headers.get("Content-Type", "")
                shutil.copyfileobj(r, f, 1 << 16)
        except Exception as e:
            with contextlib.suppress(OSError):
                os.remove(part)
            # A 403 here came right before a DDoS-Guard page on 2026-12-16: same front.
            kind = "blocked" if getattr(e, "code", None) == 403 else "network"
            raise FetchError(f"download of {url} failed after {time.time() - t0:.0f} s: "
                             f"{str(e).splitlines()[0]}", kind)
    with open(part, "rb") as f:
        head = f.read(200)
    size = os.path.getsize(part)
    if not head.startswith(b"%PDF-"):
        os.remove(part)
        raise FetchError(f"got {size} B of {ctype!r} instead of a PDF (HTTP {status}): "
                         f"{head[:60]!r}", "not-pdf")
    os.replace(part, path)
    return status, size


# ---------------------------------------------------------------- verification

def pdf_info(path):
    out = {}
    p = subprocess.run(["pdfinfo", path], capture_output=True, text=True, errors="replace", timeout=60)
    if p.returncode == 0:
        for line in p.stdout.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                out[k.strip()] = v.strip()
        out["_pages"] = int(out.get("Pages", "0") or 0)
    return out


def ocr_text(path, pages=2, dpi=200):
    """OCR the first pages of a scanned PDF (no text layer). '' if it cannot."""
    if not (shutil.which("pdftoppm") and shutil.which("tesseract")):
        return ""
    import tempfile
    out = []
    with tempfile.TemporaryDirectory() as d:
        try:
            subprocess.run(["pdftoppm", "-r", str(dpi), "-gray", "-png", "-f", "1",
                            "-l", str(pages), path, os.path.join(d, "p")],
                           capture_output=True, timeout=180, check=True)
            for img in sorted(os.listdir(d)):
                r = subprocess.run(["tesseract", os.path.join(d, img), "-", "--psm", "1"],
                                   capture_output=True, text=True, errors="replace", timeout=180)
                out.append(r.stdout)
        except (subprocess.SubprocessError, OSError):
            return ""
    return "\n".join(out)


def title_words(title):
    seen = []
    for w in re.split(r"\W+", (title or "").lower()):
        if len(w) > 4 and w not in seen:
            seen.append(w)
    return seen[:8]


def verify(path, doi, ref_title=None):
    """Check the bytes are a real PDF of the requested paper. Returns (ok, notes).

    Identity: the DOI printed on page 1 or 2 (page 1 may be a JSTOR or T&F
    cover), or else agreement with a reference title from outside the file:
    --expect, the scira item, or the Sci-Hub page. The file's own metadata
    title is never the reference, because a wrong PDF agrees with itself.
    """
    with open(path, "rb") as f:
        head = f.read(5)
    if head != b"%PDF-":
        return False, [f"not a PDF: file starts {head!r}"]
    size = os.path.getsize(path)
    if size < PDF_MIN:
        return False, [f"only {size} B, below the {PDF_MIN} B floor"]
    info = pdf_info(path)
    if not info.get("_pages"):
        return False, ["pdfinfo cannot read the file: truncated or broken"]
    notes = [f"{info['_pages']} pages, {size} B"]
    p = subprocess.run(["pdftotext", "-f", "1", "-l", "2", path, "-"],
                       capture_output=True, text=True, errors="replace", timeout=120)
    raw = p.stdout
    # Scans from the 1990s carry no text layer: read the page images instead.
    if len(raw.strip()) < 50:
        ocr = ocr_text(path)
        notes.append(f"little or no text layer; OCR read {len(ocr.strip())} chars")
        raw += "\n" + ocr  # keep the short text: OCR is optional and may read nothing
    # A DOI broken across lines ("s41586-\n022-05141-x") comes out of pdftotext
    # with the hyphen dropped, so whitespace and hyphens are ignored on both sides.
    if re.sub(r"[\s-]", "", doi.lower()) in re.sub(r"[\s-]", "", raw.lower()):
        return True, notes + ["DOI printed on page 1-2"]
    text = re.sub(r"\s+", " ", re.sub(r"-\s*\n\s*", "", raw)).lower()
    words = title_words(ref_title)
    if not words:
        return False, notes + ["DOI not on page 1-2 and no reference title to compare; "
                               "pass --expect TITLE"]
    hits = sum(1 for w in words if w in text)
    need = min(len(words), max(2, math.ceil(len(words) / 2)))
    notes.append(f"DOI not on page 1-2; title words matched {hits}/{len(words)}")
    if hits < need:
        return False, notes + [f"page 1 does not look like the paper: {text[:120]!r}"]
    return True, notes


# ---------------------------------------------------------------- one paper

def fetch_one(ctx, doi, outdir, name=None, expect=None, item_title=None):
    """Download and verify one paper. Returns a report dict; raises FetchError."""
    with Deadline(ITEM_TIMEOUT):
        url, page_title = read_article(ctx, doi)
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, name or safe_name(doi))
    if not path.lower().endswith(".pdf"):
        path += ".pdf"
    status, size = download(url, f"{BASE}/{doi}", path)
    refs = [(expect, "expect"), (item_title, "scira"),
            (clean_page_title(page_title), "sci-hub page")]
    ref, source = next(((t, s) for t, s in refs if t), (None, None))
    ok, notes = verify(path, doi, ref)
    return {"doi": doi, "path": path, "bytes": size, "http": status,
            "page_title": page_title, "file_title": pdf_info(path).get("Title", ""),
            "title_source": source, "checks": notes, "ok": ok,
            "kind": None if ok else "verify", "error": None}


class Browser:
    """One Chromium for the whole run; relaunched after a stalled paper."""

    def __init__(self, pw, headed):
        self.pw, self.headed = pw, headed
        self.browser = self.ctx = None
        self.launch()

    def launch(self):
        self.browser = self.pw.chromium.launch(headless=not self.headed)
        self.ctx = self.browser.new_context(
            user_agent=UA,
            storage_state=BROWSER_STATE if os.path.exists(BROWSER_STATE) else None)

    def save(self):
        with contextlib.suppress(Exception):
            self.ctx.storage_state(path=BROWSER_STATE)

    def close(self):
        try:
            with Deadline(30, "closing the browser"):
                self.save()
                self.browser.close()
        except Exception:
            pass

    def restart(self):
        self.close()
        self.launch()


# ---------------------------------------------------------------- commands

def load_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        die("playwright is not installed for this Python; run: "
            "python3 -m pip install playwright && python3 -m playwright install chromium")
    return sync_playwright


def cmd_fetch(a):
    sync_playwright = load_playwright()

    outdir = os.path.abspath(os.path.expanduser(a.outdir))
    rep = {"ident": a.ident, "ok": False}
    try:
        doi = rep["doi"] = normalize_ident(a.ident)
        item_title = check_item(a.attach, doi) if a.attach else None
        with sync_playwright() as pw:
            br = Browser(pw, a.headed)
            try:
                rep = fetch_one(br.ctx, doi, outdir, a.name, a.expect, item_title)
            finally:
                br.close()
    except FetchError as e:
        rep.update(kind=e.kind, error=str(e))
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        raise SystemExit(1)

    if not rep["ok"] and not a.no_verify:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        raise SystemExit("verification failed; the file is kept in place, nothing attached")
    if a.attach:
        try:
            rep["attached"], rep["attach_log"] = True, attach(rep["path"], a.attach)
        except FetchError as e:
            rep["attached"], rep["attach_log"] = False, str(e)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    if a.attach and not rep["attached"]:
        raise SystemExit(1)


def read_batch(path):
    """One row per line: id [tab scira-item [tab expected title]]. '#' is a comment."""
    rows = []
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"\t|\s\|\s", line)]
        parts += [""] * (3 - len(parts))
        rows.append({"line": n, "doi": parts[0], "item": parts[1] or None,
                     "expect": parts[2] or None})
    return rows


def load_report(path):
    try:
        # Reports written before 2026-12-16 carry no "ident"; their "doi" is it.
        recs = json.load(open(path, encoding="utf-8"))
        return {(r.get("ident") or r["doi"]): r for r in recs}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def write_report(path, results):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def reusable(old):
    """What a resumed batch may keep from the previous report: 'file', 'final' or None."""
    if not old:
        return None
    if old.get("ok") and old.get("path") and os.path.exists(old["path"]):
        return "file"
    if old.get("kind") in FINAL_KINDS:
        return "final"
    return None


def run_row(br, row, outdir, prev, a):
    ident = row["doi"]
    old = None if a.redo else prev.get(ident)
    keep = reusable(old)
    if keep == "final":
        return dict(old, resumed=True)
    if keep == "file":
        rep = dict(old, resumed=True)
    else:
        doi = normalize_ident(ident)
        item_title = check_item(row["item"], doi) if row["item"] else None
        try:
            rep = fetch_one(br.ctx, doi, outdir, None, row["expect"], item_title)
        except FetchError as e:
            if e.kind == "timeout":
                log("  browser stalled; relaunching it")
                br.restart()
            raise
    if rep["ok"] and row["item"] and a.attach and rep.get("attached") is not True:
        try:
            rep["attached"], rep["attach_log"] = True, attach(rep["path"], row["item"])
        except FetchError as e:
            rep["attached"], rep["attach_log"] = False, str(e)
    if not isinstance(rep.get("attached"), bool):
        rep["attached"] = None
    return rep


def cmd_batch(a):
    sync_playwright = load_playwright()

    rows = read_batch(a.file)
    if not rows:
        die(f"no rows in {a.file}")
    if any(r["item"] for r in rows) and not shutil.which("scira"):
        log("scira is not on PATH: the item column is ignored, so rows get no item DOI check")
    outdir = os.path.abspath(os.path.expanduser(a.outdir))
    os.makedirs(outdir, exist_ok=True)
    report = os.path.join(outdir, "batch-report.json")
    prev = load_report(report)
    results, blocks, stopped = [], 0, None
    with sync_playwright() as pw:
        br = Browser(pw, a.headed)
        try:
            for i, row in enumerate(rows, 1):
                t0 = time.time()
                log(f"[{i}/{len(rows)}] {row['doi']}")
                try:
                    rep = run_row(br, row, outdir, prev, a)
                except FetchError as e:
                    rep = {"doi": row["doi"], "path": None, "ok": False, "checks": [],
                           "kind": e.kind, "error": str(e), "attached": None}
                rep.update(ident=row["doi"], line=row["line"], item=row["item"])
                results.append(rep)
                # Written after every row, so a killed job still leaves its record;
                # rows not reached yet keep their previous record.
                pending = [prev[r["doi"]] for r in rows[i:] if r["doi"] in prev]
                write_report(report, results + pending)
                br.save()
                tag = "resumed " if rep.get("resumed") else ""
                if rep["ok"]:
                    att = {True: ", attached", False: ", ATTACH FAILED"}.get(rep["attached"], "")
                    log(f"  {tag}ok{att} ({time.time() - t0:.0f} s)")
                else:
                    log(f"  {tag}FAIL [{rep['kind']}]: "
                        f"{rep.get('error') or (rep['checks'] or ['?'])[-1]}")
                if rep.get("kind") != "blocked" or rep.get("resumed"):
                    blocks = 0 if not rep.get("resumed") else blocks
                    continue
                blocks += 1
                if blocks >= MAX_BLOCKS:
                    stopped = (f"{blocks} DDoS-Guard blocks in a row; stopped at row "
                               f"{i}/{len(rows)}. Rerun later to resume.")
                    log("  " + stopped)
                    break
                log(f"  DDoS-Guard block {blocks}/{MAX_BLOCKS}; pausing {COOLDOWN:g} s")
                time.sleep(COOLDOWN)
        finally:
            br.close()

    if stopped:  # keep the previous records of the rows not reached
        done = {r["ident"] for r in results}
        results += [prev[r["doi"]] for r in rows if r["doi"] in prev and r["doi"] not in done]
    write_report(report, results)
    failed = {}
    for r in results:
        if not r["ok"]:
            failed.setdefault(r["kind"], []).append(r["doi"])
    summary = {"report": report, "stopped": stopped, "total": len(results),
               "ok": sum(1 for r in results if r["ok"]),
               "failed": failed,
               "retry": [d for k, ds in failed.items() if k in RETRY_KINDS for d in ds],
               "attach_failed": [r["doi"] for r in results if r.get("attached") is False]}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if failed or summary["attach_failed"] or stopped:
        raise SystemExit(1)


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--outdir", default=default_outdir(),
                        help="output directory (default %(default)s; or set SCIHUB_OUTDIR)")
    common.add_argument("--base", default=",".join(BASES),
                        help="mirror, or several comma-separated and tried in order "
                             "(default %(default)s)")
    common.add_argument("--headed", action="store_true",
                        help="show the browser (debugging a gate that will not clear)")

    ap = argparse.ArgumentParser(
        description="Fetch a paper PDF from Sci-Hub and optionally attach it to a scira item.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", parents=[common], help="fetch one paper")
    f.add_argument("ident", help="DOI, doi.org or publisher URL, PMID or PMCID")
    f.add_argument("--name", help="filename (default: the DOI, made filesystem-safe)")
    f.add_argument("--expect", metavar="TITLE",
                   help="expected title, used when page 1-2 prints no DOI")
    f.add_argument("--attach", metavar="ITEM",
                   help="scira item to attach to; its DOI must match and its title "
                        "becomes the expected title")
    f.add_argument("--no-verify", action="store_true",
                   help="keep and attach even when verification fails")

    b = sub.add_parser("batch", parents=[common],
                       help="fetch many papers from a TSV list, sequentially, resumable")
    b.add_argument("file", help="TSV: id [tab scira-item [tab expected title]]")
    b.add_argument("--attach", action="store_true",
                   help="attach every verified file to its item (slow: scira add)")
    b.add_argument("--redo", action="store_true",
                   help="ignore the previous batch-report.json and fetch every row again")

    a = ap.parse_args()
    for tool in ("pdfinfo", "pdftotext"):
        if not shutil.which(tool):
            die(f"{tool} is not on PATH; it is required to verify a download "
                f"(install poppler: brew install poppler, or apt install poppler-utils)")
    if a.attach:
        need_scira()
    bases = [b.strip().rstrip("/") for b in a.base.split(",") if b.strip()]
    if not bases:
        die("--base is empty")
    globals()["BASES"] = bases
    globals()["BASE"] = bases[0]
    try:
        cmd_fetch(a) if a.cmd == "fetch" else cmd_batch(a)
    except FetchError as e:
        die(str(e))


if __name__ == "__main__":
    main()
