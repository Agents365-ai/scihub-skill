#!/usr/bin/env python3
"""Network-free checks for scihub.py. Run: python3 selftest.py"""
import hashlib
import json
import os
import sys
import tempfile
import time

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
        assert ok and "DOI printed" in notes[-1], notes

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
        assert not ok and "does not look like" in notes[-1], notes
        # Without a reference title, identity is unproven: reject.
        ok, notes = s.verify(p, doi, None)
        assert not ok and "--expect" in notes[-1], notes


def check_read_batch():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "list.tsv")
        open(path, "w").write(
            "# a comment\n"
            "10.1038/a\tITEM1\tSome title\n"
            "10.1038/b\n"
            "\n"
            "10.1038/c\tITEM3\n")
        rows = s.read_batch(path)
    assert [r["doi"] for r in rows] == ["10.1038/a", "10.1038/b", "10.1038/c"], rows
    assert rows[0]["item"] == "ITEM1" and rows[0]["expect"] == "Some title"
    assert rows[1]["item"] is None and rows[1]["expect"] is None
    assert rows[2]["item"] == "ITEM3"


def check_resume():
    with tempfile.TemporaryDirectory() as d:
        pdf = os.path.join(d, "a.pdf")
        open(pdf, "wb").write(b"%PDF-")
        report = os.path.join(d, "batch-report.json")
        # One record in the pre-2026-12-16 schema (no "ident"), one in the new one.
        json.dump([
            {"doi": "10.1038/a", "path": pdf, "ok": True, "attached": None},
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
    """No path depends on one user's setup, and scira is optional."""
    home = os.path.expanduser("~")
    assert s.default_state_dir({}) == os.path.join(home, ".local/state/scihub")
    assert s.default_state_dir({"XDG_STATE_HOME": "/x"}) == "/x/scihub"
    assert s.default_state_dir({"XDG_STATE_HOME": "/x", "SCIHUB_STATE_DIR": "/y"}) == "/y"
    assert s.default_outdir({"SCIHUB_OUTDIR": "/pdfs"}) == "/pdfs"
    with tempfile.TemporaryDirectory() as d:
        assert s.default_outdir({}, d).startswith(os.path.join(d, "tmp", "scihub-"))
        assert s.default_outdir({}, os.path.join(d, "absent")).startswith("~/Downloads/scihub-")
        path = os.environ["PATH"]
        os.environ["PATH"] = d  # no scira here
        try:
            s.need_scira()
        except SystemExit:
            pass
        else:
            raise AssertionError("--attach without scira must stop before any download")
        finally:
            os.environ["PATH"] = path


if __name__ == "__main__":
    for fn in (check_defaults, check_identifiers, check_page_title, check_page_state, check_deadline,
               check_verify, check_read_batch, check_resume, check_site_turn,
               check_solver, check_base_switch):
        fn()
        print(f"ok  {fn.__name__}")
    print("all checks passed")
