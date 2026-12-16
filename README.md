# S2T QA Agent — Source-to-Target QA Validation (Jira-driven or standalone)

This web app validates data pipelines in one of two modes, chosen when you start a run:

* **Jira-driven validation** reads requirements from a Jira ticket, builds the expected target from approved
  transformation logic (SQL, Python or a visual builder) and tests the uploaded target against it.
* **Standalone validation** needs no Jira ticket, requirements or transformation logic: it compares the uploaded
  target file directly with the uploaded source files through a key and column pairs you confirm, plus any rules you add.

Both modes use the same deterministic validation engine (edge cases are checked on the uploaded records; nothing is
invented) and produce the same report in Excel, HTML (printable to PDF), JSON and Power BI formats.

> This is a working **prototype**, not production software. For how it works internally and what is and isn't
> implemented, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

Everything runs locally with **Python** and **Node.js**, and no Docker is needed. By default it uses a local SQLite
database plus built-in sample Jira tickets, and it runs **without AI** (Python models on this machine), so **no accounts or credentials are needed** to try it.
An AI model can be switched on later on the Settings page (section 4e).

---

## 1. Install the prerequisites (once)

| Tool | Version | Download | Check it works |
|---|---|---|---|
| Python | **3.11, 3.12 or 3.13** (3.13 recommended) | python.org/downloads | `python --version` (Windows: `py --version`) |
| Node.js | **22.12 or newer** (LTS; 24 also works) | nodejs.org | `node --version` |
| VS Code (optional) | any recent | code.visualstudio.com | — |

**Windows:** in the Python installer, tick **"Add python.exe to PATH"**. Python 3.14 may not have ready-made
packages for every library yet, so stick to 3.11–3.13.

---

## 2. Run it — choose one option

The examples use **port 18080** for the backend. If a port is already in use, see [Change ports](#change-ports).

### Quickest — one click

* **Windows:** double-click **`start.bat`** in the `s2t-qa-agent` folder.
* **macOS / Linux:** run `./start.sh` in the `s2t-qa-agent` folder.

The first time it creates `backend\.venv`, installs the Python and Node packages and builds the UI, which takes a few
minutes. After that it only reinstalls what changed. It then starts the app and opens **http://localhost:18080**.
Keep the window open while you use the app, and press `Ctrl+C` to stop. Set `PORT` first to use another port
(`set PORT=18090` on Windows). Always start it from the folder you want to run: each copy keeps its own runs.

### Option A — VS Code (for development)

1. Open VS Code and use **File → Open Folder…** to open the `s2t-qa-agent` folder.
   Install the recommended **Python** extension if VS Code asks.
2. Use **Terminal → Run Task… → Setup: install everything**. This is needed only once and takes a few minutes.
   It creates `backend\.venv` and installs the Python and Node packages.
   If VS Code asks for a Python interpreter, choose the one in `backend\.venv`.
3. Open **Run and Debug** (`Ctrl+Shift+D`), choose **Full stack (backend + UI)** and press **F5**.
4. Open **http://localhost:5173** in your browser.

Stop with the red ⏹ button. Breakpoints in the Python code work while running this way.

### Option B — Command line, two terminals (for development)

**Windows (Command Prompt or PowerShell)**

Terminal 1, the backend:
```bat
cd path\to\s2t-qa-agent\backend
py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m uvicorn app.main:app --port 18080
```

Terminal 2, the frontend (use the line for your shell):
```bat
cd path\to\s2t-qa-agent\frontend
npm install
```
```bat
:: Command Prompt
set "API_PORT=18080"
npm run dev
```
```powershell
# PowerShell
$env:API_PORT="18080"; npm run dev
```

**macOS / Linux**
```bash
# Terminal 1 – backend
cd s2t-qa-agent/backend
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --port 18080

# Terminal 2 – frontend
cd s2t-qa-agent/frontend
npm install
API_PORT=18080 npm run dev
```

Open **http://localhost:5173**. Stop each terminal with `Ctrl+C`.
You only need `venv`, `pip install` and `npm install` the first time.

### Option C — One process, no dev server (for just using the app)

Build the UI once and the backend serves it:
```bat
cd frontend
npm install
npm run build
cd ..\backend
.\.venv\Scripts\python -m uvicorn app.main:app --port 18080
```
(On macOS/Linux, use `cd ../backend` and `.venv/bin/python`.) Open **http://localhost:18080**.
Run `npm run build` again after you change any frontend code.

---

## 3. Try the demo (about 3 minutes)

1. Click **New QA run**. Enter Jira key **`DATA-1234`** (a built-in sample ticket) and click **Check**.
   Upload `sample_data/customers.csv` and `sample_data/transactions.csv` as sources and
   `sample_data/customer_master_target.csv` as the target, then click **Create run**. The run opens on step 1.

Every run has a **Run hub**: one card per step (with its state, and the next step highlighted with its button) and
one card per tool (Dev code check, Defects, Not covered data, Data files, Audit) with its counts. Inside a page, the
slim bar at the top shows **← Run hub**, where you are (*Step 2 of 4 · SQL*), **Back** and **Next** (Next turns on
once the step is done) and a **Go to** menu to jump to any other step or tool.

**Step 1 · Requirements.** This tab lists every **target column**: which source column(s) it comes from
   and the rule that builds it. It also shows the **table rules** (business key, join, row filter, value when a record
   has no match) and any **questions** found in the ticket.
   * If everything is clear, the SQL query and the test pack are generated straight away.
   * If something is missing or unclear, a banner lists what needs your input and no SQL is generated yet. In
     DATA-1234, Jira doesn't say what happens when DISCOUNT is null or when NET_AMOUNT would be negative.
   * To fix an item, click **Edit** on the column (or on the table rules) and write the rule as a SQL expression,
     for example `ROUND(SUM(transactions.AMOUNT - COALESCE(transactions.DISCOUNT, 0)), 2)`. Then mark each question as
     handled by your rule or accept it as a limitation.
   * **Accept as limitation** lets the SQL be generated, but tests that depend on that question stay BLOCKED.
   * Once nothing is open, the SQL is generated from the requirements and the test pack is built.
   * Your edits are kept if you re-retrieve the ticket from Jira.
   Click **Next: SQL**.

**Step 2 · SQL.** Review the generated query; you can still edit it by hand. Click **Approve SQL** (approval 1), then **Next: Test cases**.
   The **Visual builder** tab starts from the same definition the SQL was built from. Change something there and
   switch to **SQL** or **Python**: that draft is replaced with the conversion of your visual changes (a note says
   so; saved versions are not touched). **Validate** checks safety and syntax and also binds the query to the uploaded
   files' columns, so a misspelled column is reported with its line before anything runs.

**Step 3 · Test cases.** This step shows the test pack in three groups:
   * **Acceptance criteria:** one group per criterion, with positive, negative and edge cases.
   * **Transformation logic:** checks derived from the SQL itself. UPPER/TRIM mean the target must be upper-case
     with no surrounding spaces, ROUND(x, 2) means at most 2 decimals, COALESCE means never null, and CASE means only
     the values the CASE can return. A LEFT JOIN must keep every base record, an INNER JOIN must keep only matched
     records, and GROUP BY means one row per group.
   * **General:** reconciliation and data-quality checks.

   Every test checks the uploaded target (the developer's output) against the expected target that the approved SQL
   builds from the uploaded sources. The **Records checked** column shows what each test looks at. Positive cases use
   the whole target. Negative and edge cases use only the records in the uploaded data that hit that situation, such
   as no matching transaction, several matches, rows the filter excludes, null, zero or negative inputs, values with
   more decimals than the result, or unusual text. If the data has no such records, the test is **not covered by
   the current data**: it is not run, not listed with the results and not counted in any percentage. It is listed
   on the **Not covered data** tab instead.

   Choose which tests to run with the checkboxes, per test or per group, or with **Select all** and **Select none**.
   Then click **Run selected and create report**. No approval is needed to run: the SQL must validate and the pack
   must be up to date. Approving the SQL and the test pack (**Approve test pack**, approvers only) is an optional
   sign-off, and the report states whether it was given. A rebuilt pack keeps your choice.

**Step 4 · Results.** Only the selected tests run. The results table lists the tests that need a look (failed,
errors, blocked) first; switch to **All tests** to see every test. Re-test, coverage and the scheduled run are below.

**Step 5 · Report.** The report covers exactly the tests that ran, stating "N of M test cases run". Download it as Excel, HTML, JSON or Power BI. The HTML report opens with a verdict, key
figures and a contents list; use its **Print / save as PDF** button for a PDF. The Excel workbook has a summary sheet
and one formatted table per section. The approval history is on the **Audit** tab.

The sample target contains four deliberate errors, and the run should find all of them: C102 net amount −100,
C105 name not trimmed or upper-cased, C108 missing, and C999 extra.

**Not covered data and synthetic test data (both modes).** The **Not covered data** tab lists the
data-validation test cases whose situation has no record in the uploaded data (for example no negative amount or no
null e-mail in the files). They are not run and not counted in any percentage; no run is needed to see them.
**Generate synthetic data** builds source and target files that recreate them, with **boundary values** (lowest and
highest uploaded values and the values just outside them, zero, smallest positive and negative, very large and long
values, date limits), **negative values** and **error conditions** (nulls, blanks, malformed and unlisted values,
duplicate and null keys, unmatched records), and marks each test case as recreated or not. **Download source and
target** gives a zip with only `sources/<file>.csv` and `target/<file>.csv`. No uploaded record is copied. Upload the
files into a new run to run those tests.

### Try standalone validation (about 2 minutes)

1. Click **New QA run** and choose **Standalone validation**. Give the run a name.
2. Upload `sample_data/standalone/customers_source.csv` as the (single) source and `sample_data/standalone/customer_dim_target.csv`
   as the target. The **⚙** button next to a file (and *File options* under the target) sets the delimiter, whether
   the first row is a header, and column names; by default they are detected. Click **Create standalone run**.
3. **Step 1 · Configure.** The app suggests a configuration from column names and data values (here it pairs
   `CUST_ID ↔ CUSTOMER_ID` and `JOINED_ON ↔ JOIN_DATE`, whose names differ). The schema analysis lists **every
   target column** with the source column it is compared with. Each target column needs a source column (or is
   ticked *Ignore*); source columns you do not map are simply not used. Review the key, the column pairs (compare as
   number, text or date; tolerance; trim; ignore case), expected data types, not-null columns, the optional checks
   and your own simple rules (pattern, range, allowed values, maximum length, date format, not blank, unique). Tick
   *Ignore* for `LOAD_TS`, which has no source column. Nothing is used until you click **Save configuration**, which
   also builds the test pack. No approval is needed.
   **Suggested pairs.** Each suggested pair is marked *sure* (same name, or the values agree record by record through
   the key), *likely* (similar name, or most values match) or *check* (found by position, or another source column fits
   equally well, which is shown as "also fits"). Pairs to check are listed at the top; pick the right column or click
   **The pair is right**. When an earlier run in the same project has a saved configuration for files with the same
   columns, Configure offers it (**Use that configuration**), so a recurring load needs no setup.
   **Data files tab.** Each file shows how it was read (format, delimiter, header row). The **⚙ Read options**
   button reads the stored file again with another delimiter, header setting, column names or Excel sheet, without
   uploading it again. **A file without a header row** is detected (its first row looks like a record: numbers, dates,
   emails, codes like C101): the first row is kept as data and the columns are named COL_1, COL_2 and so on. The
   target columns are then paired with them by their data (matching values, ignoring case, spaces and number format;
   by position when nothing else fits), and the tab suggests a name for each column from the target column holding
   the same values (**Use these names**). A target without a header row fails the header file check. **Replace source / Replace target**
   take the same read options, for an upload or an Azure storage path. The saved configuration is kept when its
   columns still fit, and the test pack is rebuilt. If the file cannot be read with the options (for example fewer
   column names than columns), the current version is kept.
4. **Step 2 · Test cases.** File, schema, record, column, data-quality, rule and statistics test cases, each
   positive or negative, with preconditions, steps, expected result and a measurable acceptance criterion (click a
   test to see them). Click **Run selected and create report**.
5. **Step 3 · Results** (and **Step 4 · Report**). The sample target has deliberate errors and all are found: C009 missing, C011
   added twice (an additional record and a duplicate key), C003 credit limit 0 instead of empty, C006 credit limit
   4000 instead of 40000, C005 first name with a trailing space and C008 an invalid e-mail.

**Standalone validation is for files that are not transformed:** one source file and one target file, and every
target column is compared with one source column as it is. There are no column rules (SQL, Python or visual),
calculations, source filters, row conditions or combinations of several source files; uploading another source
file replaces the current one. For transformed data, use a Jira-driven run, where the SQL step builds the expected
target.

Standalone runs never call Jira, never generate transformation logic and never treat a pattern observed in the
data as a rule: uniqueness, not-null and value rules are checked only where you configured them. The backend
refuses Jira-only operations on standalone runs (and standalone configuration on Jira runs), so this does not
depend on the UI.

**Why edge cases are checked on the uploaded records.** Testing the app's own SQL on generated data would only show
that the SQL agrees with the requirements it was built from. Edge-case checks on the uploaded records test the
developer's real output exactly where bugs usually hide. If the developer's pipeline forgets a TRIM, ignores the
discount or filters after the LEFT JOIN, the matching edge-case tests fail. To cover a situation your sample data
doesn't contain, add such records to the source extract and the developer's target.

**Verification, validation and coverage.** Every test case is either **Verification** (is the target file built
right? file checks, row count, schema: column count, missing / unexpected columns, exact column names, order and
data types; the data type of every column's values; null values per column compared with the expected data; key
uniqueness, null keys and duplicate rows) or **Validation** (is the data right? values,
missing and extra records, business rules, edge cases, statistics, your rules); edge-case tests are always
validation. The Test cases and Results steps group the tests this way by default (switch to acceptance-criteria
groups or categories with *Group by*) and can filter one class. A **Test coverage** panel shows:
acceptance criteria tested (Jira runs: with a test case, and with a pass/fail result after a run), execution
coverage (test cases that passed or failed out of the covered test cases), plus the pass rate per class. The report (HTML, Excel *Coverage* sheet, JSON, Power BI)
contains the same split and percentages. `GET /api/runs/{id}/coverage` returns them.
Test cases **not covered by the current data** (their situation has no record in the uploaded files) are left out
of the result percentages: execution coverage, executed % and pass rate per class, and the weighted score count only
the covered test cases. The not-covered ones are shown as a separate count and on the Not covered data tab.
Validation carries more weight: the **weighted quality score** is 70% × validation pass rate + 30% × verification
pass rate by default. Change the weight with **Weights** on the coverage panel (validation 50–100%, verification
gets the rest; `PUT /api/runs/{id}/vv-weights`). It only affects the score, never the test cases, results or
approvals. Validation is listed first everywhere.

**Target data contract (optional, both modes).** On the **Data files** tab, upload the agreed structure of the target
table: a schema sheet (CSV or Excel with the columns `column`, `data_type`, and optionally `nullable`, `primary_key`,
`allowed_values` (separated by `|`), `format`, `length`, `precision`, `scale`; **Template** downloads an example) or a
`CREATE TABLE` script (SQL Server, Snowflake, Oracle, PostgreSQL, MySQL, BigQuery or Databricks spelling). Verification
then checks the target file against it: column count, missing and unexpected columns, exact names and order, declared
data types (`INTEGER`, `DECIMAL(12,2)`, `VARCHAR(50)`, `DATE`, `TIMESTAMP`, `BOOLEAN`), text length, decimal places and
precision, NOT NULL, primary key uniqueness, allowed values and the written date format. These checks replace the
schema and type checks inferred from the expected target, so a wrong SQL no longer decides the structure. The test pack
is rebuilt when the contract is uploaded, replaced or removed. Examples: `sample_data/contracts/`.

**How test cases are written.** Each test case is one sentence: verification tests start with **"Verify that…"**
(the target is built right) and validation tests with **"Validate that…"** (the data is right), for example
*"Validate that NET_AMOUNT is calculated correctly when AMOUNT is null in the source."* Open a test case for its
scenario (the records it looks at), preconditions, numbered steps, expected result and measurable acceptance criterion.

**Root cause of failures (verified, not AI).** For every failed test the agent runs variations of the reference
logic on the uploaded sources and compares them with the target: a function left out (TRIM, UPPER, ROUND, COALESCE,
CAST), another rounding, one side of a calculation left out or added instead of subtracted, COUNT(*) for COUNT(col),
a filter not applied or applied after the LEFT JOIN, LEFT ↔ INNER join, and (standalone) the source column trimmed,
re-cased, rounded, filled or taken from another column. A variation that reproduces the wrong values or records and
agrees with the correct ones is reported as the likely cause with its numbers ("TRIM is not applied: reproduces 3 of 3
wrong values and agrees with 5 of 5 others"). When only the bad records fit a variation, the defect is called
record-specific (for example a manual edit). The differing records are traced to their source rows (sensitive
columns masked). Open a failed result to see it; the report's *Confirmed root cause* uses it.

**Defects.** After every run the **Defects** tab holds one draft per distinct cause, listing all the tests that fail
for it, the verified cause, the traced records and steps to reproduce. Edit, discard or export them (CSV). **Post to
Jira** (approvers) shows exactly what will be created in which project and posts only after you confirm; the issue
is linked to the run's ticket. With the sample tickets (no Jira connected) posting is refused and you can export instead.
Later runs verify each defect: **fixed** when all its tests pass, **reopened** when they fail again.

**Re-test after a fix.** Upload the developer's new target and click **Re-test failed and related tests** on the
Results step: the failed tests run again with the tests on the same columns, acceptance criteria and defects (the
pack is rebuilt first when the files changed; test IDs stay the same). The result is compared with the previous run:
fixed, still failing, new failures, still passing.

**Scheduled regression.** On the Results step, schedule the selected tests to run every few hours, daily or weekly
(the server's local time). Files read from Azure Blob / ADLS are read again each time; uploaded files are tested as
they are. Each scheduled run creates a report, is compared with the previous run and drafts defects; it never posts
anything. The scheduler runs inside the app, so the app must be running (`QA_SCHEDULER=off` switches it off).

**Synthetic data, start to finish.** On the **Not covered data** tab, **Start a new run on the synthetic sources**
creates a run with the same requirements, SQL, configuration and data contract, holding the synthetic source files.
Run your pipeline on those files and upload its output there as the target: the setup is completed and the test
pack built. Never upload the synthetic target from the download as the target under test: it is what the reference
logic produces.

**Blank values.** By default the null checks count blank text ('' or only spaces) as null. On the **Data files** tab
you can switch that off or name the columns where a blank is a valid value; the tests are rebuilt.

**Composite keys and stable IDs.** Edge-case tests work with keys of several columns too (each column of the key must
come straight from the base source). Test IDs stay the same when the pack is rebuilt (new SQL, new files, a
contract), so selections, defects and run-to-run comparisons keep pointing at the same checks.

**Trusting the verdict.** The result states what limits it, next to the pass/fail figures on the Results step and at
the top of the report: **Provisional** when the reference SQL is not approved (every test compares the target with
what that SQL builds), and how many test cases were **not run** because the data does not cover them. A provisional
pass is shown in amber, never as a confirmed pass. The same check is never generated twice (for example the key's
uniqueness from an acceptance criterion and from the GROUP BY), so the counts and pass rates are not inflated.

**Deleting runs.** On **Run history**, delete one run with its bin icon, or tick several runs (or the header box)
and click **Delete selected**. A confirmation lists the runs first. Deleting removes the run with its uploaded files,
requirements, SQL versions, test cases, executions, results and reports, and cannot be undone; the audit log keeps
a `RUN_DELETED` entry. Only the person who created a run, or an admin, can delete it, and a run with an execution in
progress cannot be deleted until it finishes or is cancelled.

A second sample uses Jira key **`SALES-77`** with the files in `sample_data/sales/`. Upload `order_lines.json`
(alias `order_lines`) and `products.xlsx` (alias `products`) as sources and `daily_sales.csv` as the target.

---

## 4. Connect your Jira (Settings page)

Open **Settings** in the left menu (admin role; in `dev` mode everyone is admin).

1. Choose **Jira Cloud (API)** and enter your site URL (e.g. `https://yourcompany.atlassian.net`), your Atlassian
   e-mail address and an **API token**. Create the token at id.atlassian.com → Security → API tokens.
2. Click **Test connection**. The app calls `/rest/api/3/myself` and shows the account it connected as.
3. Click **Save**. From then on, new runs read the ticket directly from Jira, and **Check ticket** on *New QA run*
   previews it first.

The token is **encrypted** (Fernet) in the app database and never sent back to the browser. The encryption key comes
from `QA_SECRET_KEY`, or else is generated once in `<storage dir>/.secret.key`. Keep that file, because without it a
saved token can't be decrypted and must be re-entered. Only `https` site URLs are accepted. Switch back to
**Sample tickets** at any time. Settings saved here take priority over the `JIRA_*` values in `.env`.

---

## 4a. Rules in Jira attachments

The agent reads the ticket's attachments (up to `JIRA_MAX_ATTACHMENT_BYTES`, 5 MB by default) and lists them on the
Requirements step under **Attachments**, with what each one gave. With Jira Cloud, each file is downloaded from
Atlassian's media service (Jira redirects the download there); the Jira credentials are only sent to your Jira site.
A file that cannot be downloaded is listed with the reason, and the rest of the ticket is still read.

| Attachment | What is read |
|---|---|
| Excel (.xlsx, .xlsm), CSV / TSV, tables in Word | Mapping sheets: the header row and the columns are recognised from the usual names (Source Table / Field, Target Table / Field, Transformation Logic, Data Type ...). Each row becomes a column rule with its file, sheet and row. A rule that is SQL is used as it is; common words are translated ("Trim and convert to upper case" → `UPPER(TRIM(col))`, "Direct", "As is", "Default 0 if null", "Round to 2 decimal places", "Convert to date", "Hardcode 'IN'", "Current date", "Concatenate first and last name with a space", "Map A to ACTIVE, I to INACTIVE", "Y if CREDIT_LIMIT > 50000 else N", "Years between DOB and today", "First 3 characters", "Pad with leading zeros to 10", "Remove spaces", "Multiply by 100"); anything else becomes a question. When a sheet covers several target tables, the one the ticket names is used, otherwise you are asked. |
| Word (.docx), PDF, .txt, .md, .json | Rule sentences, like in the ticket description (keys, filters, joins, defaults, rounding), with the paragraph or page. A rule the ticket already states is kept once. |
| .sql | Shown on the SQL step as a hint only: the reference SQL is generated from the requirements, so the check stays independent of the developer's code (use the Dev code check for that). |
| Images, .xls, .doc, other files | Not read, with the reason (save .xls / .doc as .xlsx / .docx). |

**Check the columns** on a mapping sheet shows how it was read (header row, which column is which, the target
table) and lets you correct it: the requirements are read again at once. The AI review (when an AI model is set
up) also reads the attachment text, with each line marked by its file and place. Attachment text that tries to
give the agent instructions is ignored and reported. The sample ticket **DATA-4321** has an Excel mapping, a Word
and a PDF document, a SQL file and a screenshot.

---

**Constant values and the load date.** A column with a fixed value or the load date can be written in the ticket ("COUNTRY is always 'IN'", "Set SOURCE_SYS to 'CRM'", "Hardcode BATCH_ID to 0", "LOAD_DT is the current date"), in a mapping sheet ("Hardcode 'IN'", "Current date") or as the column's rule on the Requirements step (`'IN'`, `CURRENT_DATE`). A constant is compared record by record like any column. A load date or time (`CURRENT_DATE`, `CURRENT_TIMESTAMP`, `NOW()`) depends on when the load ran, so it is not compared with today: every value must be a valid date, never empty, not in the future, and one date for the whole load.

## 4b. Read data from Azure Blob Storage / ADLS Gen2

Sources and the target can also come straight from Azure storage instead of an upload. On **New QA run**, switch a
dataset to **Azure storage path**, paste the path, click **Check** (it lists what is there without reading the data),
then **Add source** / **Use as target**. On a run's **Data files** tab, **From Azure storage** adds a source or replaces
the target, and the cloud button on a row **reads it again from storage** (nothing changes if the data is the same;
if the new data can't be read, the previous version is kept).

Accepted paths:
```
https://<account>.blob.core.windows.net/<container>/<folder>/<file>.csv
https://<account>.dfs.core.windows.net/<filesystem>/<folder>/<file>.parquet
abfss://<container>@<account>.dfs.core.windows.net/<folder>/
```
A path can be **one file** (CSV, TXT/TSV, XLSX, JSON, Parquet) or a **folder of part files of one type**, such as
Spark/Databricks output: the parts are read as one table, and marker files like `_SUCCESS` are ignored.

**Sign-in: this machine's Azure identity.** The app never asks for keys or SAS tokens (a path with `?sig=…` is
refused). It uses whatever identity the backend runs with, in this order: `AZURE_CLIENT_ID` / `AZURE_TENANT_ID` /
`AZURE_CLIENT_SECRET` environment variables (service principal), workload or managed identity (on an Azure VM, App
Service or AKS), then the Azure CLI login. On a laptop, the simplest is:
```bat
az login
```
The identity needs the **Storage Blob Data Reader** role on the storage account or container. To restrict which
storage accounts can be read, set `QA_BLOB_ALLOWED_ACCOUNTS=account1,account2` in `.env`.

---

## 4c. Read sources and targets from database tables

Sources and the target can be read straight from SQL tables or views, as well as from files and Azure storage.
Supported: **SQL Server / Azure SQL / Azure Synapse**, **Snowflake**, **PostgreSQL** and **MySQL / MariaDB**.

1. An admin adds a connection on **Settings → Database connections**: the database type, server (Snowflake: the
   account identifier, plus warehouse and role), database, optional default schema, and how to sign in. **Test**
   checks it. Use an account that can only read. The password is stored encrypted on this server and is never
   shown again; leave it empty when editing to keep it.
   * SQL Server sign-in: user name and password, or Microsoft Entra ID (password, browser sign-in, this Windows
     account) and Windows sign-in. The Entra / Windows options need Microsoft's free **ODBC Driver 18 for SQL
     Server** on the machine that runs the app.
   * Snowflake sign-in: user name and password, or single sign-on in a browser window.
2. On **New QA run** (or **Data files → Add source / Replace target**) choose **Database table**, pick the
   connection, then type `schema.table` (or **Browse tables**) or write a read-only `SELECT`. **Preview** shows the
   first 20 rows. A table name in quotes or brackets keeps its exact case (`sales."Customer_Master"`).
3. The rows are read once into a snapshot with the database's own column types (a code like `00123` stays text).
   A result larger than the row limit (2,000,000 by default) is refused rather than cut off: filter it with a query.
   **Reload** on the Data files list reads the table again, and scheduled regression runs do so automatically.

Only one SELECT statement is accepted: anything that writes (INSERT, UPDATE, DELETE, CREATE, SELECT INTO ...) is
refused, PostgreSQL sessions are opened read-only and SQL Server connections ask for read-only intent.

---

## 4d. Check the developer's code (Dev code check tab)

Before (or instead of waiting for) a load into the target, the agent can check the developer's code against the
requirements. Open the run's **Dev code check** tab (the test pack must be built first).

1. **Golden test pack.** **Generate the golden pack**: small source tables with at least one record for every test
   case (boundary values, nulls, blanks, duplicates, unmatched records, records that fail the filter ...), and the
   expected output, built from the requirements side only (the reference SQL, or the saved configuration in
   standalone runs). The card shows how many test cases find their records in the pack. **For the developer**
   downloads the source files without the expected output; **With expected output** includes it. Both include load
   scripts (`load/sqlserver.sql`, `snowflake.sql`, `postgres.sql`, `mysql.sql`, `databricks.sql`): one run creates
   schema `qa_pack` with the pack tables, blanks, nulls, dates and accents exactly as the agent uses them. You can
   add or change rows in the source CSVs and upload the zip back (**Upload edited pack**).
   **Pack strength** plants typical bugs in the reference (a function left out, another rounding, a sum taken as a
   count, an INNER instead of a LEFT JOIN, a filter dropped ...) and counts how many change the output on the pack.
   **Add records for the missed bugs** looks for generated records that catch them (other random values, values with
   more decimals, duplicated rows) and adds them as a new pack version; a variation no record can catch probably makes
   no difference for such data.
2. **The developer's code or output**, either:
   * **Run SQL / dbt code here**: read the code from a linked repository (branch, tag or commit), upload `.sql`
     files or a `.zip` of the project, or paste SQL. Choose the dialect (SQL Server, Snowflake, PostgreSQL, MySQL,
     Spark SQL, BigQuery, DuckDB), map each table the code reads to a pack table (suggested by name), choose the
     output table, and run. The code runs in an in-memory database that holds only the pack: nothing touches a real
     database, and file and network access are switched off. Supported: SELECT / CTEs / CREATE TABLE|VIEW / SELECT INTO
     / temp tables / INSERT / UPDATE / DELETE / MERGE / TRUNCATE, procedure bodies without parameters, and dbt models
     (`ref`, `source`, `config`, `var` with a default, `is_incremental()`; other macros: upload the files from
     `dbt compile`). Variables, `EXEC` and dynamic SQL cannot run here: use the next option.
     The engine here behaves like the developer's database where it differs: whole-number division (SQL Server,
     PostgreSQL), `LEN` without trailing spaces and `+` joining text (SQL Server), text compared ignoring upper /
     lower case (SQL Server and MySQL default collation; a switch turns it off for case-sensitive databases). What it
     cannot copy (for example SQL Server ignoring trailing spaces in `=`) is listed with its line under *How ...
     behaviour is handled here*. For exact behaviour choose **On a development database**: on a connection an admin
     marked as a **Development sandbox** (Settings → Database connections), the agent creates a temporary schema,
     loads the pack, runs the code there in its own dialect with every table name moved into that schema, reads the
     output and drops the schema. Statements that could reach outside it (dynamic SQL, EXEC, file or server
     functions) are refused before anything runs. Use a development database and a login that may only create a
     schema there, never production.
   * **Upload the pipeline's output** (any technology: PySpark, SSIS, ADF, stored procedures): the developer runs the
     pipeline on the pack files and you upload its output file, or read it from a development database table.
3. **Results.** Every test case is evaluated, and the whole output is compared record by record. Each failure shows
   the expected value, the developer's value, the planted test record it comes from and, when the code ran here,
   the file and line that builds the value (following temp tables and dbt models) next to how the reference computes
   it. Tests that the expected output fails too are listed apart: the requirements leave those records open. A
   difference in the output that no test case looks at is still a failure ("no test case covers it").
4. **Triage (QA lead / approver).** **Review** a failure and decide: *Developer defect*, *Reference error* (correct
   the SQL on the SQL step and generate the pack again) or *Requirement unclear* (opens a question on the
   Requirements step). **Draft defects** creates drafts only for developer defects; they appear on the Defects tab
   and are posted to Jira only after confirmation.
5. **Re-test.** Run the fixed code (or upload the new output) again: the new round says what was fixed, what still
   fails and what newly fails, and marks the defects fixed or reopened. The QA report gets a *Dev code check*
   section.

**Linked repositories:** an admin adds them on **Settings → Code repositories** (GitHub incl. Enterprise, Bitbucket
Cloud, Azure DevOps) with a **read-only** token (GitHub: fine-grained, Contents: read; Bitbucket: Repositories: read;
Azure DevOps: Code: read). The token is stored encrypted and never shown again; **Test** warns when the token could
also write. Only `.sql` / `.yml` files are read, and each round records the commit it read. Client repositories need
IT approval first.

---

## 4e. With AI or without AI (Settings → AI)

The tool works fully in both modes. Choose on **Settings → AI** (admin only). The sidebar shows the current mode.

- **Without AI** (default): Python models on this machine. Nothing is sent outside and the same input always
  gives the same answer.
- **With AI**: an OpenAI-compatible model (OpenAI, Azure OpenAI or a model server on this machine such as
  `http://localhost:11434/v1`) helps with the parts below. The Python models stay as the fallback: if the AI
  call fails, the Python answer is used and the screen says which one answered.

| Feature | Without AI | With AI |
|---|---|---|
| Rules from the Jira ticket and attachments | Rule parser + a Python rule classifier (learns from the rules you confirm) | Rule parser + AI suggestions |
| First SQL version from the requirements | SQL compiler | SQL compiler (never AI) |
| Changing the SQL from a written instruction | Not available (use the Visual builder or edit the code) | AI |
| Explain the SQL | Python SQL explainer | AI |
| Fix the SQL after an error | Python fixer (misspelt names, grouping, brackets) | AI |
| Failure analysis | Python value patterns + verified root cause | AI + Python value patterns + verified root cause |
| Column suggestions, test cases, pass/fail, defects, dev code check | Python, rules and checks | Same (AI is not used) |

Suggestions are always marked: **Model** (Python) or **AI**, and nothing becomes a rule until you accept it.
Pass/fail is always decided by the checks, never by AI.

To switch AI on: choose **With AI**, enter the API address, model and key, press **Test connection**, then
**Save**. The key is encrypted and never sent back to the browser. `http://` is accepted only for a model server
on this machine. Record values are sent to the AI only when **Send sample record values** is ticked; leave it off
unless your IT team approved that provider for client data. Without a saved setting, the `.env` values
`LLM_MODE`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` and `LLM_ALLOW_DATA_SAMPLES` are used (section 5).

## 5. Configuration (optional)

Settings come from a **`.env` file in the project root** (the `s2t-qa-agent` folder), which the backend reads at start-up.
Without it, the defaults below apply.

Create it from the template:
```bat
:: Command Prompt
copy .env.example .env
```
```powershell
# PowerShell
Copy-Item .env.example .env
```
```bash
# macOS / Linux
cp .env.example .env
```

| Setting | Default | What it does |
|---|---|---|
| `JIRA_MODE` | `mock` | Fallback when nothing is saved on the Settings page. `cloud` reads from your Jira Cloud site. Also set `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN` (create a token at id.atlassian.com → Security → API tokens). |
| `LLM_MODE` | `mock` | Fallback when nothing is saved on Settings → AI. `mock` = without AI (Python models); `openai` = with AI through any OpenAI-compatible API. Also set `LLM_API_KEY`, and optionally `LLM_BASE_URL` and `LLM_MODEL`. |
| `LLM_ALLOW_DATA_SAMPLES` | `false` | Keep `false` so record samples are never sent to an external model. |
| `DATABASE_URL` | *(empty → SQLite)* | Optional PostgreSQL, e.g. `postgresql+psycopg://user:password@localhost:5432/qa_agent`. Create the database first; tables are created automatically. |
| `QA_SECRET_KEY` | *(auto-generated)* | Fernet key used to encrypt the Jira token saved on the Settings page. Set it to keep the same key across machines. |
| `QA_STORAGE_DIR` | `backend/var/storage` | Where uploads, generated datasets, evidence and reports are stored. |
| `QA_BLOB_ALLOWED_ACCOUNTS` | *(empty → any)* | Comma-separated Azure storage accounts that may be read. `QA_BLOB_MAX_FILES` (500) limits files per folder; `QA_MAX_UPLOAD_BYTES` also limits data read from storage. |
| `QA_ENV` / `QA_AUTH_TOKENS` | `dev` / empty | In `dev` there is no login and everyone is an admin. See `.env.example` for setting up tokens and roles. |

Restart the backend after you change `.env`. Never commit `.env`: it can contain credentials.

### Change ports

| What | Default | How to change |
|---|---|---|
| Backend | 18080 in these examples | Use a different `--port` in the uvicorn command. In VS Code, change `s2tqa.apiPort` in `.vscode/settings.json`. |
| Frontend dev server | 5173 | Set `UI_PORT` (same way as `API_PORT`). In VS Code, change `s2tqa.uiPort`. |
| Frontend → backend link | 8000 | `API_PORT` must match the backend port. VS Code sets it for you. |

To check whether a port is free on Windows, run `netstat -ano | findstr :18080`. No output means it's free.

---

## 6. Run the tests

**Backend (pytest).** Unit tests cover single functions (checks, SQL analysis, edge-case scoping, report rendering,
security helpers); integration tests drive the API end to end. Jira and the AI are mocked, so no credentials or
internet access are needed.
```bat
cd backend
.\.venv\Scripts\python -m pytest -q                      :: everything: 530 passed (532 with a PostgreSQL test server)
.\.venv\Scripts\python -m pytest tests\unit -q           :: unit tests only (about 20 s)
.\.venv\Scripts\python -m pytest tests\integration -q    :: API end-to-end tests
.\.venv\Scripts\python -m pytest --cov=app --cov-report=html   :: coverage (about 87%), opens in htmlcov\index.html
.\.venv\Scripts\ruff check . ^&^& .\.venv\Scripts\ruff format --check .   :: lint and formatting
```
(On macOS/Linux, use `.venv/bin/python -m pytest -q`.) In VS Code, you can also use the **Testing** panel (beaker
icon) or **Run Task… → Run tests**.

**Frontend (Vitest + Testing Library).** Component tests for the step bar, Requirements, Test cases and shared UI.
```bat
cd frontend
npm test              :: 113 passed
npm run coverage      :: coverage report in coverage\index.html
npm run lint          :: ESLint
```

To run the suite against PostgreSQL instead of SQLite, point it at an **empty test database**. Its tables are cleared
between tests.
```bat
set "QA_TEST_DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/qa_test"
.\.venv\Scripts\python -m pytest -q
```

---

## 7. Troubleshooting

| Problem | Fix |
|---|---|
| `npm install` warns about an unsupported engine, or `vite` fails to start | Install Node.js 22.12 or newer (`node --version`), then delete `frontend\node_modules` and run `npm install` again. |
| `'Copy-Item' is not recognized…` | You're in Command Prompt. Use `copy .env.example .env` (Copy-Item is PowerShell). |
| `'py' is not recognized` | Use `python` instead of `py`, or reinstall Python with "Add to PATH" ticked. |
| `'uvicorn' is not recognized` | Run it through the venv's Python: `.\.venv\Scripts\python -m uvicorn …`. |
| pip: *No matching distribution* for pandas, numpy or duckdb | Your Python is too old (needs 3.11+) or too new (3.14). Install 3.13 and recreate `.venv`. |
| pip: *SSL: CERTIFICATE_VERIFY_FAILED* | Usually a company proxy. Add `--cert path\to\company-ca.pem` to the pip command, or ask IT for the pip settings. |
| *Address already in use* / port error | Pick another port; see [Change ports](#change-ports). |
| The UI loads but every action fails or the dashboard is empty | The backend isn't running, or `API_PORT` doesn't match the backend port. |
| PowerShell: *running scripts is disabled* | Use the `.\.venv\Scripts\python …` commands as shown here, which need no activation script. |
| Want to start over with empty data | Stop the backend and delete `backend\var\storage`. |
| *ModuleNotFoundError: cryptography* after updating | Re-run `pip install -r requirements.txt` (new dependency). The database upgrades itself on start-up. |
| Storage: *Could not sign in to Azure with this machine's identity* | Run `az login` in the terminal the backend starts from (then restart it), or set the `AZURE_*` service-principal variables. |
| Storage: *no read access to container* | Give the identity the **Storage Blob Data Reader** role on the account or container. Role changes can take a few minutes. |
| Storage: *Could not reach storage account* | The server can't reach `<account>.blob.core.windows.net` (network, firewall or private endpoint). |
| Settings: *Jira rejected the credentials* | Check the e-mail address and token; the token must belong to that Atlassian account. |

---

## 8. What's in the folder

```
s2t-qa-agent/
├── backend/            Python API (FastAPI): Jira, requirements, profiling, mappings, transformation engine,
│   │                   test generation, validation, execution, reports
│   ├── app/            application code (api/routers per area, services, templates for the report)
│   ├── fixtures/jira/  sample Jira tickets used in mock mode (DATA-1234, SALES-77)
│   ├── tests/          unit/ and integration/ tests (pytest), incl. test_standalone_mode.py
│   └── requirements.txt
├── frontend/           React UI (Vite); component tests next to the pages (*.test.jsx)
├── sample_data/        demo source and target files (standalone/ for the standalone demo)
├── docs/               ARCHITECTURE.md (design, safety model, status and gaps) and screenshots
├── .vscode/            ready-made VS Code tasks and run configurations
└── .env.example        configuration template
```

**Windows note:** user-written Python transformations run in a restricted sandbox. On Windows, the code checks,
file and network blocking and the time limit all apply, but **memory and CPU limits are only enforced on Linux** (macOS applies them partially).
