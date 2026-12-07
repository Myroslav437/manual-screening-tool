# Manual screening tool

A small local web app for the **title and abstract screening** stage of a systematic or state-of-the-art review. You give it a list of papers (JSON, CSV or Excel). It shows the papers one at a time, and you answer the screening questions from the keyboard. Every decision is saved straight away and exported to `screening_results.csv` / `.xlsx`.

![Screenshot of the app with a fictional example paper](docs/screenshot.png)

- **Runs on your machine.** A Python server on `127.0.0.1` serves a page in your browser. Nothing is uploaded anywhere.
- **Fast to use from the keyboard.** `Y` `N` `C` answer the questions, and `Enter` saves and moves to the next undecided paper.
- **Neutral highlighting.** Terms from your search query are shown in bold. This only helps reading and is not a suggestion.
- **Blind screening.** Only the fields listed below are shown. Any other column in your file (for example a co-reviewer's decision or an AI suggestion) is never sent to the page.
- **Safe saving.** Decisions go to `decisions.json` and to an append-only log. If the JSON file is damaged, it is rebuilt from the log.

## Quick start

You need Python 3.9 or later. `openpyxl` is only needed to read `.xlsx` input and to write the `.xlsx` results. Without it the app still works, with CSV and JSON only.

```bash
git clone https://github.com/Myroslav437/manual-screening-tool.git
cd manual-screening-tool
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt        # Windows
# .venv/bin/pip install -r requirements.txt          # macOS / Linux

# try it on the fictional example papers
.venv\Scripts\python app\server.py examples\papers.xlsx --reviewer YourName
```

On Windows you can also drag your papers file onto `START_REVIEW.bat`.

The browser opens at `http://127.0.0.1:8765/`. Keep the console window open while you screen, and close it (or press `Ctrl+C`) to stop. When you start the app again with the same file, it continues where you stopped.

```
python app/server.py PAPERS_FILE [--reviewer NAME] [--out DIR] [--port N] [--no-browser]
```

| Option | Meaning |
|---|---|
| `PAPERS_FILE` | your list of papers: `.json`, `.csv`, `.tsv` or `.xlsx` |
| `--reviewer NAME` | your name. It is written into the results and added to the review folder name |
| `--out DIR` | where decisions and results go (default: see [Output](#output)) |
| `--port N` | first port to try (default 8765; the next free one is used if it is taken) |
| `--no-browser` | do not open the browser |

## Input: the papers file

There is one row (or one JSON object) per paper. Only `title` is required.

| Field | Required | Notes |
|---|---|---|
| `id` | recommended | Unique. Letters, digits, `_`, `-` and `.` only, up to 64 characters. Decisions are stored by id. Without an id column the papers are numbered `P0001`, `P0002`, … in file order, so you must then keep the order of the file fixed. |
| `title` | **yes** | |
| `abstract` | | If it is empty, the app tells you to open the paper and look at Figure 1. |
| `authors` | | A list or one string (`"A. Smith; B. Jones"`). |
| `year` | | `2023`, `2023.0` or a date. The year is taken from it. |
| `venue` | | Journal or conference. |
| `type` | | e.g. `journal-article`, `proceedings-article`, `preprint`. |
| `doi` | | `10.xxxx/...`, `doi:10.xxxx/...` or `https://doi.org/...`. The `O` key opens it. |
| `url` | | Landing page. `O` opens it when there is no DOI. |
| `pdf_url` | | `P` opens it. |
| `keywords` | | A list or one string. They are shown and highlighted. |
| `group` | | Optional label such as `pilot`, `calibration` or `batch 2`. It is shown in the header with progress per group. |
| `figure` | | Path to a local image (png, jpg, gif, webp), relative to the papers file. `F` shows it. |
| `figure_caption` | | Shown under the figure. |

**Column names are flexible.** Matching ignores case, spaces, dashes and dots, so the columns of common exports work without changes. Some examples:

| Field | Also accepted |
|---|---|
| `id` | `record_id`, `paper_id`, `key` (Zotero), `EID` (Scopus), `UT` (Web of Science) |
| `title` | `Article Title`, `TI` |
| `abstract` | `Abstract Note` (Zotero), `AB` |
| `authors` | `Author`, `Author full names`, `AU` |
| `year` | `Publication Year`, `Date`, `PY` |
| `venue` | `Source title` (Scopus), `Publication Title` (Zotero), `Journal`, `Book title`, `SO` |
| `url` | `Link` |
| `keywords` | `Author Keywords`, `Manual Tags`, `DE` |

The full list is `ALIASES` in [app/papers.py](app/papers.py). Columns that are not recognised are ignored.

**Formats**

- **Excel** (`.xlsx`): the first sheet is read, or the sheet named `papers` if there is one. The first non-empty row holds the column names.
- **CSV / TSV**: UTF-8 (a BOM is fine), separated by `,`, `;` or tab. The first row holds the column names.
- **JSON**: a list of objects, or `{"papers": [ ... ]}`:

```json
{
  "papers": [
    {
      "id": "P001",
      "title": "TempoLens: Interactive Visual Analytics for Explaining Recurrent Forecasting Models",
      "abstract": "Recurrent neural networks are widely used for forecasting ...",
      "authors": ["Ada Example", "Ben Placeholder"],
      "year": 2024,
      "venue": "Journal of Fictional Visualization",
      "doi": "10.5555/example.0001",
      "keywords": ["visual analytics", "explainability", "time series"]
    }
  ]
}
```

[examples/](examples/) holds the same five fictional papers as JSON, as Excel (unified column names) and as CSV (Scopus-style column names).

If the file has a problem, such as a duplicate id or a row without a title, the app does not start. It prints which rows are wrong.

## Screening

Read the title and abstract, then answer the questions in order. A **No** ends the questions.

| Key | Question |
|---|---|
| **S1** | Is an ML model being explained? (what it learned, why it predicts something, which inputs matter) |
| **S2** | Is there an interactive system? (interactive views, a tool, a dashboard, a user study or expert case study) |
| **S3** | Does the data have a time dimension? (time series, sequences, sensors, EHR, event logs, forecasting) |

The panel turns your answers into a decision:

| Answers | Result |
|---|---|
| S1 No | exclude, **E2** no model explained |
| S1 Yes, S2 No | exclude, **E4** explanation method without VA system |
| S1 Can't tell, S2 No | exclude. You pick **E1** (not a VA system) or **E4** |
| S1 and S2 not No, S3 No | exclude, **E3** no time dimension |
| all Yes | include |
| all answered, at least one Can't tell | unsure (goes to full-text screening) |

You can always make a **direct decision** instead (`I` include, `U` unsure, `X` exclude, `1`–`4` exclusion code). Your answers are kept and the paper is marked as a direct decision. Press `?` for the full rule card with the instructions and examples.

| Keys | Action |
|---|---|
| `Y` `N` `C` | Yes / No / Can't tell for the next question |
| `Backspace` | clear the last answer |
| `I` `U` `X`, `1`–`4` | direct decision, exclusion code |
| `/` or `Tab` | type a note (`Enter` saves, `Esc` returns to the keys) |
| `Enter` | save and go to the next undecided paper |
| `←` `→` | previous / next paper (tick *undecided only* to skip decided ones) |
| `O` `P` `F` | open the paper (DOI or URL), open the PDF, show the figure |
| `H` | highlighting on/off |
| `?` | rule card |
| `Esc` | close an overlay |

The **jump** box in the header takes an id. A plain number works too: `12` finds `P0012`.

## Output

By default, the app creates a review folder next to the papers file, named `<papers file name>_screening_<reviewer>`. Without `--reviewer` it is `<papers file name>_screening`. The folder holds:

| File | Content |
|---|---|
| `decisions.json` | the current decision for every screened paper (the source of truth) |
| `decisions_log.jsonl` | every save, with the old and the new value (append-only) |
| `screening_results.csv` | one row per paper in file order, rewritten after every save |
| `screening_results.xlsx` | the same table, plus a `summary` sheet with counts per decision and code |

The results columns are `id, title, authors, year, venue, doi, group, decision, exclusion_code, exclusion_reason, S1_model_explained, S2_interactive_system, S3_time_dimension, direct_decision, notes, reviewer, saved_at`. Undecided papers have an empty `decision`.

If `screening_results.xlsx` is open in Excel, it cannot be replaced. The app says so, and the file is updated on the next save after you close it. Your decisions are safe in `decisions.json` in the meantime. To rebuild the results at any time:

```bash
python app/export.py examples/papers.xlsx --reviewer YourName
```

**Two reviewers.** Each reviewer runs the app on the same papers file with their own `--reviewer`, which gives separate review folders. Then join the two `screening_results.csv` files on `id` to compare decisions or compute Cohen's kappa.

## Customising

- **Highlighted terms**: edit [app/lexicon.json](app/lexicon.json). Put each block of your search query in its own group. A trailing `*` matches any word ending (`explainab*`).
- **Note shortcuts** (the small buttons under the notes field) and the **rule card** text: edit the `#chips` and `#ruletext` parts of [app/index.html](app/index.html).
- **Questions and exclusion codes**: S1–S3 and E1–E4 are defined in four places that must agree. These are `derive` and the code labels in [app/logic.js](app/logic.js), `derive` and `CODES` in [app/server.py](app/server.py), `CODE_LABELS` and the column names in [app/export.py](app/export.py), and the question rows, code buttons and rule card in [app/index.html](app/index.html). The tests below check the rules.

## Tests

```bash
python -m unittest discover -s tests -v   # loader, export, server API
node tests/logic.test.js                  # screening rules and keys
node tests/highlight.test.js              # highlighting
```

## Project layout

```
app/server.py      local HTTP server: loads papers, validates and saves decisions, runs the export
app/papers.py      reads JSON / CSV / Excel into the unified paper format
app/export.py      writes screening_results.csv / .xlsx
app/index.html     the page (layout, keys, rule card)
app/logic.js       screening rules and key map (pure functions, shared with the tests)
app/highlight.js   term highlighting
app/lexicon.json   terms to highlight
examples/          fictional example papers in three formats
tests/             unit tests
```
