# scihub-skill：从 Sci-Hub 下载并核验论文 PDF

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/Agents365-ai/scihub-skill?style=flat&logo=github)](https://github.com/Agents365-ai/scihub-skill/stargazers)
[![GitHub forks](https://img.shields.io/github/forks/Agents365-ai/scihub-skill?style=flat&logo=github)](https://github.com/Agents365-ai/scihub-skill/network/members)
[![Last Commit](https://img.shields.io/github/last-commit/Agents365-ai/scihub-skill?logo=github)](https://github.com/Agents365-ai/scihub-skill/commits/main)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skills-compatible-2ea44f)](https://agentskills.io)

[English](README.md) · **中文**

没有开放获取版本时，从 Sci-Hub 下载论文 PDF，并确认文件就是你要的那篇。
可以下载单篇，也可以用 TSV 列表批量下载，中断后能续跑。结果是一个文件夹，里面有核验过的 PDF 和
一份 JSON 报告。

Sci-Hub 提供付费论文的副本，并未得到出版商许可。能不能用，取决于你所在地的法律和所在机构的
规定。请自行决定，并对自己的使用负责。本项目与 Sci-Hub 无关，也不存放任何论文。

![流程：标识符转 DOI，打开文章页，下载，核验](assets/workflow-cn.png)

本 README 写给人看。Agent 读取的是 `SKILL.md`，其中有完整说明：获取顺序、失败类型、核验规则、
网站行为和操作规则。两者不一致时，以 `SKILL.md` 为准。

## 文件

| 文件 | 用途 |
|---|---|
| `SKILL.md` | 技能定义和完整说明，由 Claude Code、Codex 和 pi 加载 |
| `scihub.py` | 命令行工具，两个子命令：`fetch`（单篇）和 `batch`（TSV 列表） |
| `selftest.py` | 离线自检，不需要联网 |
| `AGENTS.md` | 给不读取 `SKILL.md` 的 agent 的简短说明 |
| `README.md`、`README_CN.md` | 英文和中文说明 |

## 安装

克隆到 agent 的技能目录：

```bash
# Claude Code
git clone https://github.com/Agents365-ai/scihub-skill.git ~/.claude/skills/scihub
# OpenClaw
git clone https://github.com/Agents365-ai/scihub-skill.git ~/.openclaw/skills/scihub
```

其他能读取 `AGENTS.md` 或 [Agent Skills](https://agentskills.io) 格式的 agent 也可以用，
克隆到对应的技能目录即可。下文用 `<skill-dir>` 表示克隆后的路径。脚本也可以脱离 agent 单独运行。
更新时在该目录运行 `git pull`。

你自己的约定（任务运行方式、日志和输出路径）写在 `~/.config/scihub/local.md`。
这是一份格式自由的笔记，文件存在时 agent 会读取。它不在本目录里，所以分享技能时不会带出去。

## 依赖

- macOS 或 Linux。Windows 请用 WSL。
- Python 3.9+、`playwright` 及其 Chromium，因为网站的 Altcha 验证只有在真实浏览器里才能通过：
  `python3 -m pip install playwright && python3 -m playwright install chromium`
- poppler（`pdfinfo`、`pdftotext`、`pdftoppm`），用来检查 PDF：
  `brew install poppler` 或 `apt install poppler-utils`
- 可选：`tesseract`，识别没有文字层的扫描版 PDF。

## 获取 PDF 的顺序

从成本最低的途径开始：

1. 出版商的开放获取 PDF。
2. Unpaywall 收录的机构库副本。
3. Europe PMC 或 PMC（论文属于开放获取子集时）。
4. **本技能。**
5. 要花钱或积分的途径，例如馆际互借或付费文献传递。

## 快速开始

单篇：

```bash
python3 <skill-dir>/scihub.py fetch 10.1038/s41586-022-05141-x --outdir ~/papers
```

输入可以是 DOI、doi.org 或出版商网址、PMID 或 PMCID，脚本会先转成 DOI 再访问网站。每篇需要
20 到 90 秒，结束时输出一份 JSON 报告。

多篇：写一个 TSV，每行一篇，格式为 `标识符 [TAB 预期标题]`，然后在后台运行：

```bash
mkdir -p ~/papers
nohup python3 <skill-dir>/scihub.py batch list.tsv --outdir ~/papers \
  > ~/papers/scihub-batch.log 2>&1 &
```

续跑时再执行一次同样的命令，已完成的行会跳过。`--redo` 从头开始。

## 选项

| 选项 | 子命令 | 作用 |
|---|---|---|
| `--outdir DIR` | 两者 | 输出目录，默认取 `SCIHUB_OUTDIR`（见下文） |
| `--expect TITLE` | fetch | 核验用的参考标题，默认取 Sci-Hub 页面标题 |
| `--name NAME` | fetch | 输出文件名，默认由 DOI 转换而来 |
| `--headed` | 两者 | 显示浏览器窗口，用于验证一直不通过的情况 |
| `--base URL` | 两者 | 镜像，多个用逗号分隔，按顺序尝试 |
| `--redo` | batch | 忽略之前的 `batch-report.json` |

## 环境变量

| 变量 | 默认值 | 含义 |
|---|---|---|
| `SCIHUB_BASE` | `https://sci-hub.jp,https://sci-hub.kr` | 镜像，按顺序尝试，本次运行沿用可用的那个 |
| `SCIHUB_OUTDIR` | `~/Downloads/scihub-<日期>` | 默认输出目录 |
| `SCIHUB_STATE_DIR` | `$XDG_STATE_HOME/scihub`，否则为 `~/.local/state/scihub` | 浏览器会话和请求限速记录 |
| `SCIHUB_MIN_GAP` | `10` | 两次网站请求的最短间隔（秒），用锁保证跨进程有效 |
| `SCIHUB_ITEM_TIMEOUT` | `240` | 单篇论文浏览器阶段的时限（秒） |
| `SCIHUB_STALL` | `90` | 下载多少秒收不到数据就放弃 |
| `SCIHUB_COOLDOWN` | `600` | 被 DDoS-Guard 拦截后批量任务暂停的秒数，连续三次拦截则停止 |

## 输出和状态

| 路径 | 内容 |
|---|---|
| `<outdir>/` | 下载的 PDF。批量任务还会在这里写 `batch-report.json`，每处理一行更新一次 |
| `<state-dir>/scihub-browser-state.json` | 已通过验证的浏览器会话，可以少做一次验证，请保留 |
| `<state-dir>/scihub-last-request{,.lock}` | 请求限速的时间戳和锁 |

核验失败的文件会留在磁盘上供检查，报告中为 `ok: false`。

## 自检

每次修改 `scihub.py` 后运行：

```bash
python3 <skill-dir>/selftest.py
```

## 失败类型

每次失败都有一个 `kind`。`missing` 和 `bad-id` 是最终结果。`gate`、`timeout`、
`network`、`unexpected` 和 `not-pdf` 是临时问题，晚些时候重跑一次即可。遇到 `blocked`
（DDoS-Guard 拦截）要等几个小时再重跑，不要尝试绕过。每种类型的下一步见 `SKILL.md` 中的表格。

## 2.0.0 的变化

- 本技能只负责下载和核验。移除 `--attach`、TSV 的条目列和 `mismatch` 类型。仍带条目列的 TSV 会
  直接报错。
- 移除 `--no-verify`。核验失败的文件本来就会保留。
- 身份核验更严：即使印有 DOI，标题也必须作为标题出现。
- 出版商网址会去掉 `/full`、`v1.full.pdf` 这类后缀。
- 意外错误只影响批量任务中的一行，不会中断其余各行。

## 👤 作者

**Agents365-ai**

- GitHub: <https://github.com/Agents365-ai>
- Bilibili: <https://space.bilibili.com/441831884>

## 📄 许可证

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE）：对所有人沿用 MIT 条款，唯独 Anthropic, PBC 及其关联公司和产品不获任何权利。独立用户可以用任何工具运行本 skill，包括 Claude Code（第 2(c) 条）。这是源码可用（source-available）许可，不属于 OSI 认定的开源许可。
