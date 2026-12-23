# scihub-skill: fetch and verify paper PDFs from Sci-Hub

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/Agents365-ai/scihub-skill?style=flat&logo=github)](https://github.com/Agents365-ai/scihub-skill/stargazers)
[![GitHub forks](https://img.shields.io/github/forks/Agents365-ai/scihub-skill?style=flat&logo=github)](https://github.com/Agents365-ai/scihub-skill/network/members)
[![Last Commit](https://img.shields.io/github/last-commit/Agents365-ai/scihub-skill?logo=github)](https://github.com/Agents365-ai/scihub-skill/commits/main)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skills-compatible-2ea44f)](https://agentskills.io)

**English** · [中文](README_CN.md)

Fetches a paper's PDF from Sci-Hub when no open-access copy exists, checks that the
file is the requested paper, and can attach it to a scira library item. It handles
one paper or a resumable batch from a TSV. scira is optional: without it you get
verified PDFs in a folder.

Sci-Hub serves copies of paywalled papers without the publisher's permission. Whether
you may use it depends on your local law and your institution's rules. You decide, and
you are responsible for how you use it. This project is not affiliated with Sci-Hub and
hosts no papers.

![Workflow: identifier to DOI, article page, download, verification](assets/workflow.png)

This README is for people. Agents load `SKILL.md`, which is the full reference:
routing order, failure kinds, verification rules, site behaviour and operating rules.
If the two disagree, `SKILL.md` is the one to trust.

## Files

| File | Purpose |
|---|---|
| `SKILL.md` | Skill definition and full reference, loaded by Claude Code, Codex and pi |
| `scihub.py` | CLI with two subcommands, `fetch` (one paper) and `batch` (a TSV list) |
| `selftest.py` | Offline self-check, no network needed |
| `AGENTS.md` | Short instructions for agents that do not read `SKILL.md` |
| `README.md`, `README_CN.md` | This overview, in English and Chinese |

## Install

Clone it into your agent's skills directory:

```bash
# Claude Code
git clone https://github.com/Agents365-ai/scihub-skill.git ~/.claude/skills/scihub
# OpenClaw
git clone https://github.com/Agents365-ai/scihub-skill.git ~/.openclaw/skills/scihub
```

Any other agent that reads `AGENTS.md` or the [Agent Skills](https://agentskills.io)
format works too: clone it into that agent's skills directory. The commands below use
`<skill-dir>` for the clone's path. The script also runs on its own, without an agent.
To update, run `git pull` in that directory.

Your own conventions (job runner, log paths, which paid service to use next) go in
`~/.config/scihub/local.md`, a free-form note that agents read when it exists. It
lives outside this directory, so sharing the skill does not share it.

## Requirements

- macOS or Linux. On Windows, use WSL.
- Python 3.9+ with `playwright` and its Chromium build, because the site's Altcha gate
  only clears in a real browser:
  `python3 -m pip install playwright && python3 -m playwright install chromium`
- poppler (`pdfinfo`, `pdftotext`, `pdftoppm`) to check the PDF:
  `brew install poppler` or `apt install poppler-utils`.
- Optional: `tesseract`, to OCR scanned PDFs that have no text layer.
- Optional: `scira` on `PATH`, only for `--attach` and the item checks.

## Where it sits in the PDF route

Try the cheapest route first:

1. The publisher's open-access PDF.
2. An Unpaywall repository copy.
3. Europe PMC or PMC, when the record is in the OA subset.
4. **This skill.**
5. Routes that cost money or points, such as interlibrary loan or ablesci (科研通).

## Quick start

One paper (add `--attach <item>` to attach it to a scira item):

```bash
python3 <skill-dir>/scihub.py fetch 10.1038/s41586-022-05141-x --outdir ~/papers
```

The input can be a DOI, a doi.org or publisher URL, a PMID or a PMCID. The script
resolves it to a DOI before it contacts the site. Each paper takes 20 to 90 s, and
the script prints one JSON report.

Many papers: write a TSV with one row per paper, in the form
`identifier [TAB scira-item [TAB expected title]]`. Then run it in the
background:

```bash
mkdir -p ~/papers
nohup python3 <skill-dir>/scihub.py batch list.tsv --outdir ~/papers \
  > ~/papers/scihub-batch.log 2>&1 &
```

To resume, run the same command again. Rows that are already done are skipped.
`--redo` starts the batch from scratch.

## Options

| Option | Subcommand | Effect |
|---|---|---|
| `--outdir DIR` | both | Output directory, default `SCIHUB_OUTDIR` (see below) |
| `--attach ITEM` / `--attach` | fetch / batch | Needs scira. Attach each verified file with `scira add --to`. The item's DOI must match the row's DOI |
| `--expect TITLE` | fetch | Reference title for the identity check, used when page 1-2 prints no DOI |
| `--name NAME` | fetch | Output filename, default the DOI made filesystem-safe |
| `--headed` | both | Show the browser, for a gate that will not clear |
| `--base URL` | both | Mirror, or several comma-separated and tried in order |
| `--redo` | batch | Ignore the previous `batch-report.json` |
| `--no-verify` | fetch | Keep and attach a file that fails verification. Avoid it: open the file and use `--expect` instead |

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `SCIHUB_BASE` | `https://sci-hub.jp,https://sci-hub.kr` | Mirrors, tried in order; the live one is kept for the run |
| `SCIHUB_OUTDIR` | `~/.scira/tmp/scihub-<date>` if `~/.scira` exists, else `~/Downloads/scihub-<date>` | Default output directory |
| `SCIHUB_STATE_DIR` | `$XDG_STATE_HOME/scihub`, else `~/.local/state/scihub` | Browser session and request throttle |
| `SCIHUB_MIN_GAP` | `10` | Minimum seconds between site requests, enforced across processes by a lock |
| `SCIHUB_ITEM_TIMEOUT` | `240` | Deadline in seconds for the browser phase of one paper |
| `SCIHUB_STALL` | `90` | Seconds without a byte before a download is abandoned |
| `SCIHUB_COOLDOWN` | `600` | Batch pause in seconds after a DDoS-Guard block. Three blocks in a row stop the batch |

## Outputs and state

| Path | Contents |
|---|---|
| `<outdir>/` | Downloaded PDFs. A batch also writes `batch-report.json` here and rewrites it after every row |
| `<state-dir>/scihub-browser-state.json` | Cleared browser session, reused to skip a gate round. Keep it |
| `<state-dir>/scihub-last-request{,.lock}` | Request throttle stamp and its lock |

A file that fails verification stays on disk for inspection and is not attached, unless you pass `--no-verify`.
The script never writes `scira.db` directly. Its only write path is `scira add`.

## Self-check

Run this after any change to `scihub.py`:

```bash
python3 <skill-dir>/selftest.py
```

## Failures

Every failure has a `kind`. `missing`, `bad-id` and `mismatch` are final.
`gate`, `timeout`, `network`, `unexpected` and `not-pdf` are transient: rerun the
batch once, later. After `blocked` (DDoS-Guard), wait hours before rerunning, and
never try to get past the block. `SKILL.md` has the full table with the next step for
each kind.

## 💖 Support

If this project helps you, consider supporting the author:

<table>
  <tr>
    <td align="center">
      <img src="https://raw.githubusercontent.com/Agents365-ai/images_payment/main/qrcode/wechat-pay.png" width="180" alt="WeChat Pay">
      <br>
      <b>WeChat Pay</b>
    </td>
    <td align="center">
      <img src="https://raw.githubusercontent.com/Agents365-ai/images_payment/main/qrcode/alipay.png" width="180" alt="Alipay">
      <br>
      <b>Alipay</b>
    </td>
    <td align="center">
      <img src="https://raw.githubusercontent.com/Agents365-ai/images_payment/main/qrcode/buymeacoffee.png" width="180" alt="Buy Me a Coffee">
      <br>
      <b>Buy Me a Coffee</b>
    </td>
    <td align="center">
      <img src="https://raw.githubusercontent.com/Agents365-ai/images_payment/main/awarding/award.gif" width="180" alt="Tip Author">
      <br>
      <b>Tip Author</b>
    </td>
  </tr>
</table>

## 👤 Author

**Agents365-ai**

- GitHub: <https://github.com/Agents365-ai>
- Bilibili: <https://space.bilibili.com/441831884>

## 📄 License

[MITNC-1.0](LICENSE) (MIT + NO CLAUDE): MIT terms for everyone except Anthropic, PBC, its affiliates and its products, which get no rights. Independent users may run the skill with any tool, Claude Code included (section 2(c)). This is a source-available license, not OSI open source.
