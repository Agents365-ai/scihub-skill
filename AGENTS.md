# scihub skill

Fetches paper PDFs from Sci-Hub, one or a resumable batch, and verifies that each file
is the requested paper.

- Read `SKILL.md` before use: it holds the routing order, failure kinds and site rules.
- One paper: `python3 scihub.py fetch <DOI|URL|PMID|PMCID> --outdir <dir>`
- Many papers: `python3 scihub.py batch <list.tsv> --outdir <dir>`, in the background.
- After any change to `scihub.py`, run `python3 selftest.py` (no network needed).
- Never run fetches in parallel, never lower the request gap by default, and never try
  to get past a DDoS-Guard block.
- Keep `README.md` and `README_CN.md` in step, and keep personal paths out of this repo.
