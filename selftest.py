#!/usr/bin/env python3
"""Network-free checks for scihub.py. Run: python3 selftest.py"""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scihub as s  # noqa: E402


def make_pdf(path, lines, pad=16 * 1024):
    """A one-page PDF whose page prints `lines`, padded past the 15 KB floor."""
    def esc(t):
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    text = "BT /F1 11 Tf 72 720 Td " + " ".join(
        f"({esc(l)}) Tj 0 -14 Td" for l in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {pad} >>\nstream\n{'x' * pad}\nendstream",
    ]
    out, offs = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    out += "".join(f"{o:010d} 00000 n \n" for o in offs)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    open(path, "w", encoding="latin-1").write(out)


def check_identifiers():
    cases = {
        "10.1038/nature05850": "10.1038/nature05850",
        "https://doi.org/10.1038/s41586-022-05141-x": "10.1038/s41586-022-05141-x",
        "https://doi.org/10.1126/science.aaa4812?utm=x": "10.1126/science.aaa4812",
        "https://www.nature.com/articles/s41586-022-04934-4": "10.1038/s41586-022-04934-4",
        "https://www.nature.com/articles/s41586-022-04934-4.pdf": "10.1038/s41586-022-04934-4",
        "10.1016/S0140-6736(20)30001-1": "10.1016/S0140-6736(20)30001-1",
        "(see https://doi.org/10.1038/nature05850).": "10.1038/nature05850",
        "https://doi.org/10.1002%2F%28SICI%291097-0258%2819980430%2917%3A8%3C857%3A%3AAID-SIM777%3E3.0.CO%3B2-E":
            "10.1002/(SICI)1097-0258(19980430)17:8<857::AID-SIM777>3.0.CO;2-E",
        # What a publisher URL appends is not part of the DOI.
        "https://www.frontiersin.org/articles/10.3389/fimmu.2020.00001/full": "10.3389/fimmu.2020.00001",
        "https://onlinelibrary.wiley.com/doi/10.1002/adma.202000001/full": "10.1002/adma.202000001",
        "https://link.springer.com/content/pdf/10.1007/s00262-020-02500-1.pdf": "10.1007/s00262-020-02500-1",
        "https://www.science.org/doi/pdf/10.1126/science.aaa4812": "10.1126/science.aaa4812",
        "https://www.biorxiv.org/content/10.1101/2020.01.01.123456v1.full.pdf": "10.1101/2020.01.01.123456",
        "https://www.biorxiv.org/content/10.1101/2020.01.01.123456v2": "10.1101/2020.01.01.123456",
        # A bare DOI or a doi.org URL is taken as it is.
        "10.9999/journal/full": "10.9999/journal/full",
        "https://doi.org/10.9999/journal/full": "10.9999/journal/full",
    }
    for given, want in cases.items():
        got = s.normalize_ident(given, resolve=False)
        assert got == want, f"{given!r} -> {got!r}, want {want!r}"
    for bad in ("PMID:37837262", "37837262", "PMC8526411", "not an identifier"):
        try:
            s.normalize_ident(bad, resolve=False)
        except s.FetchError as e:
            assert e.kind == "bad-id", (bad, e.kind)
            continue
        raise AssertionError(f"{bad!r} should be rejected offline")
    assert s.safe_name("10.1016/S0140-6736(20)30001-1") == "10.1016_S0140-6736_20_30001-1.pdf"


def check_page_title():
    assert s.clean_page_title(
        "Sci-Hub. Symbolic arithmetic knowledge without instruction / Nature, 2007"
    ) == "Symbolic arithmetic knowledge without instruction"
    assert s.clean_page_title(
        "Sci-Hub. Group 3 innate lymphoid cells mediate intestinal selection of commensal"
    ) == "Group 3 innate lymphoid cells mediate intestinal selection of commensal"
    assert s.clean_page_title("") == ""
    assert s.clean_page_title("Sci-Hub") == ""


class FakePage:
    """Enough of a Playwright page to exercise page_state."""

    def __init__(self, html):
        self.html = html

    def content(self):
        return self.html


def check_page_state():
    cases = [
        ('<a href="/download/2024/x/gilmore2007.pdf">x</a>', "article"),
        # The article page also carries the widget in a hidden dialog.
        ('<a href="/download/a/b.pdf">x</a><altcha-widget challengeurl="/captcha/challenge/1">', "article"),
        ('<altcha-widget challengeurl="/captcha/challenge/1">ロボット', "gate"),
        ("<title>Sci-Hub: リクエストに該当する論文が見つかりません</title>", "missing"),
        ("<title>Sci-Hub: この論文はSci-Hubでは利用できません。どうすればよいですか？</title>", "missing"),
        # Sci-Net also carries the Altcha widget; it must not read as a gate.
        ('<title>Sci-Net: IL-23 blockade with guselkumab</title><altcha-widget>ロボット', "missing"),
        # sci-hub.kr, 2026-12-21
        ('<title translate="ko:title">로봇 확인</title><altcha-widget challengeurl="/captcha/challenge/1">', "gate"),
        ("<title>논문을 찾을 수 없습니다</title>", "missing"),
        ("<title>페이지를 찾을 수 없습니다</title>", "missing"),
        ('<title>Sci-Net: x</title><altcha-widget>로봇', "missing"),
        ("<html><title>DDOS-GUARD</title><body>ddos-guard.net</body></html>", "blocked"),
        ("<html><title>Sci-Hub</title></html>", "unknown"),
        # The dead host's stub, 2026-12-23. "Science Hub" has no hyphen; the
        # site's own "Sci-Hub" title above must stay "unknown".
        ("<html><title>Science Hub</title></html>", "ad"),
        ('<html><title translate="ja:title"> Science Hub </title></html>', "ad"),
    ]
    for html, want in cases:
        got = s.page_state(FakePage(html))
        assert got == want, f"{html[:40]!r} -> {got}, want {want}"

    class Broken:
        def content(self):
            raise RuntimeError("navigating")

    assert s.page_state(Broken()) == "nav"

    class Stalled:
        def content(self):
            raise s.FetchError("deadline", "timeout")

    try:
        s.page_state(Stalled())
    except s.FetchError as e:
        assert e.kind == "timeout"
    else:
        raise AssertionError("page_state swallowed the deadline")


def check_deadline():
    t0 = time.time()
    try:
        with s.Deadline(0.3):
            time.sleep(5)
    except s.FetchError as e:
        assert e.kind == "timeout" and time.time() - t0 < 2
    else:
        raise AssertionError("Deadline did not fire")


def check_verify():
    doi = "10.1038/s41586-022-05141-x"
    title = "ILC3s select microbiota-specific regulatory T cells to establish tolerance in the gut"
    with tempfile.TemporaryDirectory() as d:
        stub = os.path.join(d, "stub.pdf")
        open(stub, "wb").write(b"<html>challenge</html>")
        ok, notes = s.verify(stub, doi)
        assert not ok and "not a PDF" in notes[0], notes

        small = os.path.join(d, "small.pdf")
        open(small, "wb").write(b"%PDF-1.4\n%%EOF\n")
        ok, notes = s.verify(small, doi)
        assert not ok and "below" in notes[0], notes

        # DOI broken across two lines is still found.
        p = os.path.join(d, "doi.pdf")
        make_pdf(p, ["Article", "https://doi.org/10.1038/s41586-", "022-05141-x"])
        ok, notes = s.verify(p, doi)
        assert ok and "DOI printed on page 1-2" in notes, notes

        # Little text and no OCR tool: the text that is there still counts.
        real = s.ocr_text
        s.ocr_text = lambda *a, **k: ""
        try:
            make_pdf(p, ["doi 10.1038/s41586-022-05141-x"])
            ok, notes = s.verify(p, doi)
        finally:
            s.ocr_text = real
        assert ok, notes

        # No DOI: the reference title decides.
        p = os.path.join(d, "title.pdf")
        make_pdf(p, ["ILC3s select microbiota-specific regulatory",
                     "T cells to establish tolerance in the gut"])
        ok, notes = s.verify(p, doi, title)
        assert ok, notes
        ok, notes = s.verify(p, doi, "Symbolic arithmetic knowledge without instruction")
        assert not ok and "does not show" in notes[-1], notes
        # Without a reference title, identity is unproven: reject.
        ok, notes = s.verify(p, doi, None)
        assert not ok and "--expect" in notes[-1], notes

        # Two papers of one field share words; that is not the title.
        make_pdf(p, ["Exhausted CD8 T cells in melanoma",
                     "The immune response of tumour cells to checkpoint blockade in patients"])
        ok, notes = s.verify(p, doi, "Regulatory T cells and immune tolerance")
        assert not ok, notes
        # A short phrase without the DOI proves nothing.
        ok, notes = s.verify(p, doi, "Immune response")
        assert not ok and "too short" in notes[-1], notes
        # A commentary prints the DOI of the paper it is about.
        make_pdf(p, ["News and Views: a comment on another paper in this issue",
                     "Refers to https://doi.org/" + doi])
        ok, notes = s.verify(p, doi, title)
        assert not ok and "DOI printed on page 1-2" in notes, notes
        # The requested DOI is only the start of the printed one.
        make_pdf(p, ["Some article with enough text on the page to skip the OCR step",
                     "doi 10.1038/nature05850"])
        assert not s.verify(p, "10.1038/nature0585")[0]
        assert s.verify(p, "10.1038/nature05850")[0]
        # Markup and entities in the site's title do not matter.
        make_pdf(p, ["Commensal bacteria-specific CD4+ T cells are selected in the gut"])
        ok, notes = s.verify(p, doi, "Commensal bacteria\u2013specific CD4 &lt;sup&gt;+&lt;/sup&gt; "
                                     "T cells are selected in the gut")
        assert ok, notes


def check_read_batch():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "list.tsv")

        def rows_of(text):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            return [(r["line"], r["doi"], r["expect"]) for r in s.read_batch(path)]

        assert rows_of("\ufeff# a comment\n10.1038/a\tSome title\n10.1038/b\n\n10.1038/c\t\n") == [
            (2, "10.1038/a", "Some title"), (3, "10.1038/b", None), (5, "10.1038/c", None)]
        # Version 1 rows carried a library item id: refuse them, never read it as a title.
        for old in ("10.1038/a\tW9MV6N9G\n", "10.1038/a\tW9MV6N9G\tSome title\n",
                    "10.1038/a\t\tSome title\n"):
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    rows_of(old)
                except SystemExit:
                    continue
            raise AssertionError(f"{old!r} should be refused")


class FakeBrowser:
    restarts, broken, ctx = 0, False, None

    def __init__(self, *a):
        pass

    def save(self):
        pass

    close = save

    def restart(self):
        FakeBrowser.restarts += 1
        if FakeBrowser.broken:
            raise RuntimeError("no browser")


def check_batch():
    """Any exception costs one row; a resumed run fetches only what is not done."""
    saved = s.load_playwright, s.Browser, s.fetch_one
    s.load_playwright = lambda: contextlib.nullcontext
    s.Browser = FakeBrowser
    tried = []

    def fake(ctx, doi, outdir, name, expect):
        tried.append(doi)
        if doi == "10.1111/crash":
            raise RuntimeError("Target closed\nmore")
        if doi == "10.1111/none":
            raise s.FetchError("no copy", "missing")
        path = os.path.join(outdir, s.safe_name(doi))
        open(path, "wb").close()
        return {"doi": doi, "path": path, "ok": True, "checks": [], "kind": None, "error": None}

    def run(d):
        tried.clear()
        out = io.StringIO()
        a = types.SimpleNamespace(file=os.path.join(d, "l.tsv"), outdir=d, headed=False, redo=False)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                s.cmd_batch(a)
            except SystemExit as e:
                assert e.code == 1, e.code
        return json.loads(out.getvalue())

    try:
        s.fetch_one = fake
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "l.tsv"), "w") as f:
                f.write("10.1111/crash\n10.1111/none\n10.1111/good\n")
            got = run(d)
            assert tried == ["10.1111/crash", "10.1111/none", "10.1111/good"], tried
            assert got["ok"] == 1 and got["retry"] == ["10.1111/crash"], got
            assert got["failed"] == {"unexpected": ["10.1111/crash"], "missing": ["10.1111/none"]}, got
            assert FakeBrowser.restarts == 1
            run(d)
            assert tried == ["10.1111/crash"], tried
            # A browser that cannot come back stops the run and keeps the records.
            FakeBrowser.broken = True
            got = run(d)
            assert got["stopped"] and got["total"] == 3, got
    finally:
        s.load_playwright, s.Browser, s.fetch_one = saved
        FakeBrowser.broken = False


def check_resume():
    with tempfile.TemporaryDirectory() as d:
        pdf = os.path.join(d, "a.pdf")
        open(pdf, "wb").write(b"%PDF-")
        report = os.path.join(d, "batch-report.json")
        # One record in the pre-2026-12-16 schema (no "ident"), one in the new one.
        json.dump([
            {"doi": "10.1038/a", "path": pdf, "ok": True},
            {"ident": "10.9/x", "doi": "10.9/x", "ok": False, "kind": "missing"},
            {"ident": "10.9/y", "doi": "10.9/y", "ok": False, "kind": "gate"},
            {"ident": "10.9/z", "doi": "10.9/z", "path": os.path.join(d, "gone.pdf"),
             "ok": True},
        ], open(report, "w"))
        prev = s.load_report(report)
        assert s.reusable(prev["10.1038/a"]) == "file"
        assert s.reusable(prev["10.9/x"]) == "final"
        assert s.reusable(prev["10.9/y"]) is None   # transient: fetch again
        assert s.reusable(prev["10.9/z"]) is None   # file deleted: fetch again
        assert s.reusable(None) is None
        assert s.load_report(os.path.join(d, "absent.json")) == {}


def check_site_turn():
    """The gap holds between two turns, and the stamp is written after each."""
    with tempfile.TemporaryDirectory() as d:
        saved = s.STATE_DIR, s.LAST_REQ, s.LOCK, s.MIN_GAP
        s.STATE_DIR, s.LAST_REQ = d, os.path.join(d, "last")
        s.LOCK, s.MIN_GAP = s.LAST_REQ + ".lock", 0.5
        try:
            with s.site_turn():
                pass
            t0 = time.time()
            with s.site_turn():
                pass
            assert time.time() - t0 >= 0.45, time.time() - t0
            assert os.path.exists(s.LAST_REQ)
        finally:
            s.STATE_DIR, s.LAST_REQ, s.LOCK, s.MIN_GAP = saved


def check_solver():
    """The Altcha rule the site uses: smallest n with sha256(salt+n) starting 0000."""
    salt, best = "abc?expires=1&", None
    for n in range(200000):
        if hashlib.sha256((salt + str(n)).encode()).hexdigest().startswith("0000"):
            best = n
            break
    assert best is not None and hashlib.sha256(
        (salt + str(best)).encode()).hexdigest().startswith("0000")


def check_base_switch():
    """An ad page moves to the next base; the live one is kept for the rest of the run."""
    bases, base, real, tried = s.BASES, s.BASE, s.read_article_at, []

    def fake(ctx, doi, b):
        tried.append(b)
        if b != "https://live.example":
            raise s.FetchError(f"{b} serves the ad page, not the site", "ad")
        return b + "/download/x.pdf", "a title"

    try:
        s.BASES = ["https://dead.example", "https://live.example"]
        s.BASE = s.BASES[0]
        s.read_article_at = fake
        url, title = s.read_article(None, "10.1/x")
        assert url == "https://live.example/download/x.pdf", url
        assert tried == ["https://dead.example", "https://live.example"], tried
        # The dead host is not tried again.
        assert s.BASE == "https://live.example", s.BASE
        tried.clear()
        s.read_article(None, "10.1/y")
        assert tried == ["https://live.example"], tried

        # A failure that is not an ad page is never retried on another base.
        def broken(ctx, doi, b):
            tried.append(b)
            raise s.FetchError("no copy", "missing")

        s.read_article_at = broken
        tried.clear()
        try:
            s.read_article(None, "10.1/z")
        except s.FetchError as e:
            assert e.kind == "missing", e.kind
        else:
            raise AssertionError("a missing paper must not switch base")
        assert tried == ["https://live.example"], tried

        # Every base dead: one error that names them, retried later as unexpected.
        s.BASES = ["https://a.example", "https://b.example"]
        s.BASE = s.BASES[0]
        s.read_article_at = fake
        tried.clear()
        try:
            s.read_article(None, "10.1/w")
        except s.FetchError as e:
            assert e.kind == "unexpected", e.kind
            assert e.kind in s.RETRY_KINDS  # a later rerun gets the new host
            assert "a.example" in str(e) and "b.example" in str(e), str(e)
        else:
            raise AssertionError("all bases dead must raise")
        assert tried == ["https://a.example", "https://b.example"], tried
    finally:
        s.BASES, s.BASE, s.read_article_at = bases, base, real


def check_defaults():
    """No path depends on one user's setup."""
    home = os.path.expanduser("~")
    assert s.default_state_dir({}) == os.path.join(home, ".local/state/scihub")
    assert s.default_state_dir({"XDG_STATE_HOME": "/x"}) == "/x/scihub"
    assert s.default_state_dir({"XDG_STATE_HOME": "/x", "SCIHUB_STATE_DIR": "/y"}) == "/y"
    assert s.default_outdir({"SCIHUB_OUTDIR": "/pdfs"}) == "/pdfs"
    assert s.default_outdir({}).startswith("~/Downloads/scihub-")


if __name__ == "__main__":
    for fn in (check_defaults, check_identifiers, check_page_title, check_page_state, check_deadline,
               check_verify, check_read_batch, check_batch, check_resume, check_site_turn,
               check_solver, check_base_switch):
        fn()
        print(f"ok  {fn.__name__}")
    print("all checks passed")
