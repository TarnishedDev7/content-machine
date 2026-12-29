# Content Machine

Local Python tools for running a content workflow: search a Markdown knowledge base, import post analytics, check drafts and collect research.

This repo has the **code and tests only**. The knowledge base, analytics, drafts, research and working instructions it was built around are private and not included. The settings in `config.yaml` use placeholder account names.

## What it does

| Command | What it does |
|---|---|
| `python main.py init` | Creates the working folders |
| `python main.py doctor` | Checks the setup and counts content |
| `python main.py search "query"` | Full-text search over your notes, using SQLite FTS5 |
| `python main.py extract <file>` | Turns a PDF, Word file or transcript into text with an outline |
| `python main.py lint` | Finds missing sources, broken links and duplicates |
| `python main.py check` | Checks drafts for length, banned phrases and long sentences |
| `python main.py performance import` | Imports X analytics exports |
| `python main.py stats` | Shows medians, tiers and rates per 1,000 views |

There are also `x` and `leads` commands that collect data through Apify. They need your own Apify token and may cost money. Check the terms of any site you collect from.

## Setup

Tested with Python 3.11 on Windows.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py init
python main.py doctor
```

For the Apify commands, put `APIFY_TOKEN=...` in a `.env` file. Git ignores that file.

## Tests

```powershell
python -m pytest
```

## Layout

```text
src/analytics/    importing and summarizing post numbers
src/core/         config, schemas and workspace
src/evaluation/   draft checks
src/ingestion/    reading PDFs, Word files and transcripts
src/knowledge/    knowledge base catalog and lint
src/retrieval/    chunking and search index
src/scraping/     Apify imports
tests/            pytest suite
```
