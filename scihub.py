#!/usr/bin/env python3
"""Fetch a paper PDF from Sci-Hub and verify it.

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
    separately and checked before they are kept. A 13.6 MB PDF took
    longer than 240 s on 2026-12-11, so the download has a stall timeout
    (no byte for SCIHUB_STALL s), not a total cap.

Every request to the site takes an exclusive lock and one throttle stamp on
disk, so "one request in flight, 10 s apart" holds across processes and jobs.
Override the gap only for a deliberate one-off: SCIHUB_MIN_GAP=<seconds>.

Nothing here is tied to one user: paths come from SCIHUB_STATE_DIR and
SCIHUB_OUTDIR or the defaults below. The job ends with
a verified PDF and a JSON report.
"""
import argparse
import contextlib
import html
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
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


def default_outdir(env=os.environ):
    """SCIHUB_OUTDIR, else a dated directory under ~/Downloads."""
    return env.get("SCIHUB_OUTDIR") or os.path.join(
        "~/Downloads", time.strftime("scihub-%Y%m%d"))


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
DOI_ORG_RE = re.compile(r"\bdoi\.org/", re.I)
URL_TAIL_RE = re.compile(
    r"(?:/(?:full|fulltext|full-text|abstract|pdf|epdf|pdfdirect|html|meta|summary)/?"
    r"|\.(?:full|full-text|abstract|pdf|html?)|/)$", re.I)
PREPRINT_VERSION_RE = re.compile(r"^(10\.(?:1101|64898)/[\d.]*\d)v\d+$", re.I)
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
FINAL_KINDS = {"bad-id", "missing"}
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


def _strip_url_tail(doi):
    """Drop what a publisher URL appends to the DOI: /full, .full.pdf, .pdf."""
    while True:
        cut = URL_TAIL_RE.sub("", doi)
        if cut == doi:
            return doi
        doi = cut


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
        doi = _clean_doi(m.group(0))
        # A doi.org URL ends with the DOI itself; any other URL may add a view.
        if re.search(r"https?://|www\.", text, re.I) and not DOI_ORG_RE.search(text):
            doi = _strip_url_tail(doi)
        # bioRxiv and medRxiv register one DOI for all versions.
        return PREPRINT_VERSION_RE.sub(r"\1", doi)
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
    t = t.strip()
    return "" if t.lower() == "sci-hub" else t


# ---------------------------------------------------------------- the site

def page_state(pg):
    """One of article, missing, blocked, gate, ad, nav, unknown.

    A page with a /download/ link is the article even when it also carries the
    Altcha widget in its hidden reporting dialog.
    """
    try:
        page = pg.content()
    except FetchError:
        raise  # the deadline fired: never swallow it
    except Exception:
        return "nav"
    if DOWNLOAD_RE.search(page):
        return "article"
    if any(m in page for m in NOT_FOUND) or SCINET_RE.search(page):
        return "missing"
    # The site's DDoS-Guard front answers 403 with its own page (seen 2026-12-16).
    # Back off; never try to get past it.
    if "ddos-guard" in page.lower():
        return "blocked"
    if "captcha/solution/" in page or any(m in page for m in GATE_MARKS):
        return "gate"
    # This host is not serving the site any more; the caller tries the next base.
    if AD_RE.search(page):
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
        page = pg.content()
    finally:
        try:
            pg.close()
        except Exception:
            pass
    links = DOWNLOAD_RE.findall(page)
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


def plain(text):
    """Lower case, no markup, no ligatures or accents, words joined over line breaks."""
    text = re.sub(r"</?[a-z][^<>]*>", "", html.unescape(html.unescape(text or "")), flags=re.I)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[-\u00ad\u2010\u2011]\s*\n\s*", "", text)


def tokens(text):
    return re.findall(r"[^\W_]+", plain(text))


def doi_printed(doi, raw):
    """True when the whole DOI is printed, not only the start of a longer one.

    A DOI broken across lines ("s41586-\\n022-05141-x") comes out of pdftotext
    with the hyphen dropped, so whitespace and hyphens are optional anywhere.
    """
    chars = re.sub(r"[\s-]", "", doi.lower())
    rx = r"(?<!\d)" + r"[\s-]*".join(map(re.escape, chars)) + r"(?![a-z0-9])"
    return re.search(rx, raw.lower()) is not None


def title_match(title, raw):
    """How the title appears in the text: ('phrase' | 'words' | None, note).

    'phrase' is the title as printed, ignoring spaces and punctuation. 'words' is
    at least 80% of its long words, and at least 4, inside one title-sized window:
    words scattered over two pages only show that two papers share a field.
    """
    want, have = tokens(title), tokens(raw)
    squeezed = "".join(want)
    if squeezed and squeezed in "".join(have):
        return "phrase", "title printed on page 1-2"
    words = list(dict.fromkeys(w for w in want if len(w) > 4))
    span, best = 2 * len(want) + 10, 0
    for i in range(0, max(1, len(have) - span + 1)):
        window = "".join(have[i:i + span])
        best = max(best, sum(w in window for w in words))
    need = max(4, math.ceil(0.8 * len(words)))
    return ("words" if best >= need else None,
            f"title words found together: {best}/{len(words)}, need {need}")


def verify(path, doi, ref_title=None):
    """Check the bytes are a real PDF of the requested paper. Returns (ok, notes).

    Identity comes from page 1 or 2 (page 1 may be a JSTOR or T&F cover). The
    reference title is --expect or the Sci-Hub page title, and it must agree even
    when the DOI is printed, because a commentary or an erratum prints the DOI of
    the paper it is about. The file's own metadata title is never the reference:
    a wrong PDF agrees with itself.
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
    printed = doi_printed(doi, raw)
    notes.append("DOI printed on page 1-2" if printed else "DOI not on page 1-2")
    want = tokens(ref_title)
    if not want:
        if printed:
            return True, notes + ["no reference title to compare"]
        return False, notes + ["no reference title to compare; pass --expect TITLE"]
    how, note = title_match(ref_title, raw)
    notes.append(note)
    # Without the DOI a short phrase ("Regulatory T cells") proves nothing.
    if how == "phrase" and not printed and (len(want) < 4 or len("".join(want)) < 25):
        return False, notes + ["title too short to identify the paper without its DOI"]
    if how:
        return True, notes
    start = re.sub(r"\s+", " ", raw).strip()[:120]
    return False, notes + [f"page 1-2 does not show the reference title: {start!r}"]


# ---------------------------------------------------------------- one paper

def fetch_one(ctx, doi, outdir, name=None, expect=None):
    """Download and verify one paper. Returns a report dict; raises FetchError."""
    with Deadline(ITEM_TIMEOUT):
        url, page_title = read_article(ctx, doi)
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, name or safe_name(doi))
    if not path.lower().endswith(".pdf"):
        path += ".pdf"
    status, size = download(url, f"{BASE}/{doi}", path)
    refs = [(expect, "expect"),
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
        with sync_playwright() as pw:
            br = Browser(pw, a.headed)
            try:
                rep = fetch_one(br.ctx, doi, outdir, a.name, a.expect)
            finally:
                br.close()
    except Exception as e:
        rep.update(failure(e))
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    if not rep["ok"]:
        raise SystemExit(1)


def failure(e):
    """kind and error of any exception, so a report is written for every failure."""
    if isinstance(e, FetchError):
        return {"kind": e.kind, "error": str(e)}
    first = (str(e).splitlines() or [""])[0]
    return {"kind": "unexpected", "error": f"{type(e).__name__}: {first}"}


def read_batch(path):
    """One row per line: id [tab expected title]. '#' is a comment."""
    rows = []
    with open(path, encoding="utf-8-sig") as f:
        lines = f.read().splitlines()
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("\t")]
        expect = parts[1] if len(parts) > 1 else ""
        # Version 1 had a library item id in column 2. Read as a title it would
        # fail every row, so stop before the first request instead.
        if len(parts) > 2 or re.fullmatch(r"[A-Za-z0-9_-]+", expect):
            die(f"{path} line {n}: want 'identifier [TAB expected title]', got {line!r}; "
                f"the item column of version 1 is gone")
        rows.append({"line": n, "doi": parts[0], "expect": expect or None})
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
    if reusable(old):
        return dict(old, resumed=True)
    return fetch_one(br.ctx, normalize_ident(ident), outdir, None, row["expect"])


def cmd_batch(a):
    sync_playwright = load_playwright()

    rows = read_batch(a.file)
    if not rows:
        die(f"no rows in {a.file}")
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
                except Exception as e:
                    # Not only FetchError: a dead browser or a pdftotext timeout
                    # must cost one row, not the rest of the batch.
                    rep = {"doi": row["doi"], "path": None, "ok": False, "checks": [],
                           **failure(e)}
                    if not isinstance(e, FetchError) or e.kind == "timeout":
                        log("  relaunching the browser")
                        try:
                            br.restart()
                        except Exception as e2:
                            stopped = f"the browser does not relaunch: {failure(e2)['error']}"
                rep.update(ident=row["doi"], line=row["line"])
                results.append(rep)
                # Written after every row, so a killed job still leaves its record;
                # rows not reached yet keep their previous record.
                pending = [prev[r["doi"]] for r in rows[i:] if r["doi"] in prev]
                write_report(report, results + pending)
                br.save()
                tag = "resumed " if rep.get("resumed") else ""
                if rep["ok"]:
                    log(f"  {tag}ok ({time.time() - t0:.0f} s)")
                else:
                    log(f"  {tag}FAIL [{rep['kind']}]: "
                        f"{rep.get('error') or (rep['checks'] or ['?'])[-1]}")
                if stopped:
                    log("  " + stopped)
                    break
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
               "retry": [d for k, ds in failed.items() if k in RETRY_KINDS for d in ds]}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if failed or stopped:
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
        description="Fetch a paper PDF from Sci-Hub and verify it.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", parents=[common], help="fetch one paper")
    f.add_argument("ident", help="DOI, doi.org or publisher URL, PMID or PMCID")
    f.add_argument("--name", help="filename (default: the DOI, made filesystem-safe)")
    f.add_argument("--expect", metavar="TITLE",
                   help="reference title for the identity check (default: the Sci-Hub page title)")

    b = sub.add_parser("batch", parents=[common],
                       help="fetch many papers from a TSV list, sequentially, resumable")
    b.add_argument("file", help="TSV: id [tab expected title]")
    b.add_argument("--redo", action="store_true",
                   help="ignore the previous batch-report.json and fetch every row again")

    a = ap.parse_args()
    for tool in ("pdfinfo", "pdftotext"):
        if not shutil.which(tool):
            die(f"{tool} is not on PATH; it is required to verify a download "
                f"(install poppler: brew install poppler, or apt install poppler-utils)")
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
