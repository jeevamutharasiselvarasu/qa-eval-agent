# Architecture, safety model and status

This document covers how the application works internally and what is and isn't implemented.
For installation and running, see the [README](../README.md).

> **AI proposes; deterministic execution proves.** No AI output sets PASS/FAIL, becomes an approved rule
> without a human decision, or produces expected values. Expected targets are always the output of the
> approved transformation running in the shared engine.

## Architecture

```
React UI (Vite)  ──►  FastAPI (/api)  ──►  services (deterministic)          AI (separate)
                                           ├─ JiraConnector (mock | Cloud)   ├─ llm.MockLLM (offline)
                                           ├─ RequirementIntelligence        └─ llm.OpenAILLM (any OpenAI-compatible)
                                           ├─ Dataset upload/ParserRegistry/Profiler (DuckDB, PyArrow)
                                           ├─ MappingService
                                           ├─ TransformationStudio ─► engine.execute()  ◄─ ONE engine for both tracks
                                           │      SQL (DuckDB) · PYTHON (isolated worker) · VISUAL (→ SQL)
                                           ├─ TestCaseGenerator · logic tests
                                           ├─ ApprovalService (content-hash bound)
                                           ├─ ExecutionManager (idempotent, checkpointed, threaded)
                                           ├─ ValidationEngine (all PASS/FAIL)
                                           ├─ FailureAnalysis (after execution; advisory only)
                                           └─ ReportService (xlsx, html, json, Power BI CSV star schema)
SQLAlchemy metadata DB (SQLite default / PostgreSQL)   +   run-scoped file storage (originals read-only, Parquet)
```

Key files: `backend/app/services/transform/engine.py` (common contract), `validation.py`, `execution.py`,
`approvals.py`, `requirements.py`, `rule_model.py`, `testgen.py`, `logic_tests.py`. The API is split into one router per area in `backend/app/api/routers/`
(overview, runs, requirements, datasets, transformations, testing, executions, reports); `api/deps.py` holds the shared
dependencies (`DB`, role aliases), the error mapping and the row serialiser. Sources and targets can be read from Azure Blob / ADLS Gen2
paths (`services/blob.py`): the path is validated (Azure hosts only, https/abfss/wasbs, no SAS tokens, optional account
allow-list), read with `DefaultAzureCredential`, a folder of part files is combined into one Parquet file, and the
result goes through the same upload pipeline (fingerprint, parsing, profiling); `Dataset.source_uri` records the path so
the dataset can be re-read. The client report is rendered by
`services/report_render.py`: HTML from the Jinja template `app/templates/report.html.j2` (autoescaped, print-ready, with
"Print / save as PDF") and a formatted Excel workbook (summary sheet, one Excel Table per section, fit-to-width printing).

### Common transformation contract
`TransformationDefinition(transformation_id, qa_run_id, mode, inputs{alias→parquet}, code | visual_spec, version,
content_hash, …)` → `TransformationResult(execution_id, status, output_path, output_schema, row_count,
duration_ms, logs, warnings, errors[line, kind], code_version, input_fingerprints)`.
Previews and the expected target both call `engine.execute()`.

**Python contract:** `def transform(sources: dict[str, pandas.DataFrame]) -> pandas.DataFrame`. Each source alias is a key.
Allowed imports are `pandas, numpy, math, datetime, decimal, re, statistics, collections, itertools, functools`
(`operator` and `string` are excluded because they allow dynamic attribute access; `str.format` is limited to literal
templates without attribute or index fields). `print()` output appears in the logs.

### Safety model for user-written and AI-written code
* **SQL:** parsed with sqlglot. Exactly one read-only SELECT or set operation (CTEs allowed). DDL, DML, COPY, ATTACH,
  PRAGMA, SET, INSTALL, LOAD and SELECT INTO are rejected, as are table functions (`read_csv`, `glob`, …) and
  file, environment or system functions. Only the run's dataset aliases can be referenced. At runtime a fresh
  in-memory DuckDB loads the inputs, then sets `enable_external_access=false` and `lock_configuration=true`. Memory
  and thread limits apply, and a timeout calls `interrupt()`.
* **Python:** an AST policy blocks non-allowlisted imports, eval/exec/open/getattr/…, dunder and private attribute
  access, and pandas/numpy IO methods. Code runs in a separate `python -I -S` process with an empty environment,
  rlimits (memory, CPU, file size, open files), a wall-clock kill, restricted builtins and a guarded `__import__`.
  A **PEP 578 audit hook** blocks sockets, subprocesses, os.system/exec/fork, ctypes and file opens outside
  library paths while user code runs. A test confirms it catches `pd.io.common.get_handle('/etc/hostname')`, which
  gets past the AST policy.
* **Visual:** a JSON definition is compiled with an allowlist of functions, operators and cast types, quoted
  identifiers and escaped literals, then passed through the same SQL validator.
* **Binding check (SQL and Visual):** after the safety checks pass, Validate binds the query against empty tables
  with the uploaded files' columns (`sql_exec.bind_sql`, `DESCRIBE`, external access locked), so misspelled columns,
  type errors and duplicate output names are reported with their line before anything runs. The response also lists
  the output columns and warns about target columns the output lacks or columns the target does not have.
* Code that fails validation cannot be previewed, approved or executed.
* **Live recheck:** the studio revalidates the current version against the current files (`current_check`), and
  approval revalidates too, so a version that no longer binds after a file is replaced cannot be approved.

### Not covered data and synthetic test data (both modes)
`coverage.data_coverage` runs every data-validation test's edge-case query on the uploaded sources (`src_<alias>`
views): at least one record means covered by the current data; whole-target validation tests are covered when the
target has records; verification tests count as covered. `GET /api/runs/{id}/data-coverage` returns the two lists.
Not-covered test cases are dropped from every execution (`execution.start`), so they have no result, and they are
left out of every percentage; the UI lists them on the **Not covered data** tab. `services/synthetic.py` builds
sources from column profiles (types, ranges, decimals, short code lists; nothing copied), the rule model and the SQL's
literals (Jira) or the saved configuration (standalone), plants boundary values, negative values, error conditions and
edge cases, reads the files back through the upload parser, builds the target (current SQL through the engine, or the
source renamed to the target for standalone runs) and runs the not-covered tests' queries on the synthetic sources to
report which ones it recreates. `POST /api/runs/{id}/synthetic-data` returns the summary; `GET …/download` a zip with
only `sources/` and `target/` CSV files.

### Verification and the target data contract
Verification tests (group VER in Jira runs; FILE, SCH, REC, TYPE, NULL, DQ and CON in standalone runs) check the
structure of the target file: file facts recorded at upload (`FILE_CHECK`, including the written date format sniffed
from CSVs), `ROW_COUNT`, schema against the expected target (`SCHEMA_EXPECTED`: count, missing, extra, names, order,
types), the values' data type per column (`COLUMN_TYPE`), null / blank counts per column (`NULL_COUNT`), keys and
duplicate rows. `services/contract.py` reads an optional target data contract (CSV / Excel schema sheet, or
`CREATE TABLE` through sqlglot, trying several dialects) into `QARun.target_contract`; when present, `test_specs`
replaces the inferred schema and type checks with `CONTRACT_SCHEMA` and `VALUE_PROPERTY` checks (`CASTABLE`,
`MAX_LENGTH`, `MAX_DECIMALS`, `MAX_DIGITS`, `NOT_NULL`, `ALLOWED_VALUES`, `DATE_FORMAT`) flagged `contract: true`,
which `coverage.vv_class` always counts as verification. The contract is part of both pack bases (only when set, so
existing packs stay current), and `contract.semantics` stops the same check (key unique, never null, declared type)
from being generated twice: verification is generated last, so acceptance-criterion and logic tests win.

### Agent features: root cause, defects, re-test, schedules
* `services/root_cause.py` (deterministic): an `Investigator` per execution loads the sources (as the SQL's table
  names), the expected and the uploaded target into a locked-down DuckDB, and for each failed `COLUMN_MATCH` or
  record-level check runs named variations of the reference SQL (sqlglot node edits: unwrap a function, change ROUND,
  drop / flip an arithmetic operand, COUNT(*), drop or move a WHERE / sub-query / ON condition, LEFT ↔ INNER) or, in
  standalone runs, of the source column. A variation is an explanation when it reproduces >= 80% of the wrong
  values / records and agrees with >= 90% of the right ones (HIGH confidence when all). Pairs of left-out functions
  are tried when no single one fits; a variation that fits only the bad records marks the defect record-specific.
  Time budget 30 s per execution. Results go into `FailureAnalysis.payload.root_cause`; the AI analysis is separate.
* `services/defects.py`: `Defect` rows, one per group key (column + verified cause, or `RECORDS|cause`; property and
  row-count failures join their column's / the records' group). Drafted after every execution, refreshed unless a
  person edited them, verified FIXED / REOPENED by later executions. Posting goes through `JiraCloudConnector.create_issue`
  (REST v3, ADF description, "Relates" link) and needs `confirm=true` plus the title that was shown.
* `services/retest.py`: `compare` (head vs previous finished execution: fixed / still failing / new failures / not
  run again, changed inputs) and `retest` (failed tests plus those on the same column, AC or defect; rebuilds a
  stale pack first).
* `services/scheduler.py`: `Schedule` rows (HOURLY / DAILY / WEEKLY, local time); a 30-second background loop in the
  app process (`tick`) reloads storage-backed files, rebuilds the pack when needed, runs the selection, waits for the
  execution and records the result and the comparison. Drafts only; never posts.
* `services/test_ids.py`: IDs come from a per-run map {group + hash of the check: ID} so a rebuilt pack keeps them.
* `services/synthetic.py: new_run / finish_new_run`: a run on the synthetic sources with the original's
  requirements and gaps (Jira) or configuration (standalone), contract and SQL, completed when its target arrives.
* Composite keys: `validation.key_expr` builds one text key from several columns; `apply_scope` restricts views by
  it; `testgen._Scopes` uses it when every key column maps directly to a base-source column.

### Database sources and targets
`services/dbconn.py`: named connections are `AppSetting` rows `db:<name>` (password in `secret_enc`, encrypted with
`core/secrets.py`, never returned by the API or written to the audit log; driver messages are scrubbed of it). Each
database is reached through its own DB-API driver: pymssql, or pyodbc with an installed "ODBC Driver 17/18 for SQL
Server" (needed for Entra ID / Windows sign-in, `ApplicationIntent=ReadOnly`); snowflake-connector-python (password or
`externalbrowser`); psycopg (`default_transaction_read_only=on`); PyMySQL. `build_sql` turns a table name into
`SELECT * FROM` (plain names unquoted so the database's case rules apply; quoted / bracketed names keep their case) or
checks a query with sqlglot: exactly one SELECT, no INSERT / UPDATE / DELETE / MERGE / DDL / SELECT INTO.
`fetch_to_parquet` streams the rows (refusing more than the row limit) into a Parquet snapshot with Arrow types
inferred per column, which then goes through `runs.upload_dataset` like an uploaded Parquet file;
`Dataset.file_format = "sql"`, `source_uri = sql://<connection>/<table|query>` and `parse_info.sql` keep what to read
again (`scheduler.reload_from_storage`). The PostgreSQL integration test runs when `QA_TEST_PG=host:port` points at a
server with the sample in database `qa_sample`, schema `sales`.

### Dev code check (golden pack, the developer's code, triage)
* `services/golden.py`: `GoldenPack` per version. `build` reuses the synthetic-data `Builder` (records for every
  situation, tagged with what they create), writes the source CSVs, reads them back through the upload parser and runs
  the requirements side on them (`execute` of the current reference SQL, or `standalone.expected_sql`) into
  `expected.parquet`; `expected_csv.parquet` is the same read back from CSV (a CSV output is compared with it, so a
  blank and a null read the same on both sides). Coverage: each validation test's scope query runs on the pack
  (`coverage.scope_counts`). `basis` = test-pack inputs + the tests: a changed SQL / requirement / data / test makes the
  pack stale and blocks new rounds. `upload_edited` accepts the downloaded zip with rows changed (same columns only).
* `services/devcheck.py`: a `DevCheck` round evaluates every active test with `execution._evaluate` on (pack sources,
  expected, developer output aligned to the expected column names), and the same tests on the expected output itself:
  a test the expected output fails too is `REFERENCE_FAILS` (the requirements leave the case open), not the
  developer's. File checks are skipped for table outputs. `row_diff` compares on the business key (duplicates paired
  in value order), with examples tagged by the planted record (`GoldenPack.records`). `DevTriage` (per test case):
  `DEV_DEFECT | REFERENCE_ERROR | REQUIREMENT_UNCLEAR` (the last opens `RequirementGap GAP-DEV-<test>`). `draft_defects`
  creates `Defect(source="DEV_CHECK")` only for developer defects, grouped by column and code line; `verify_defects`
  marks them FIXED / REOPENED on later rounds (execution drafting ignores them). `summary` feeds the report section.
* `services/devcode.py`: code from uploads / paste / `repos.py`. Preprocessing only blanks text (GO, SET NOCOUNT,
  transactions, PRINT, CATCH blocks, the procedure wrapper; dbt tags rendered with their newlines kept), so sqlglot's
  token positions are the developer's own line numbers. `parse` classifies statements (allowed: SELECT, CREATE
  TABLE|VIEW, SELECT INTO, INSERT, UPDATE, DELETE, MERGE, DROP, TRUNCATE, ALTER; variables / EXEC / dynamic SQL are
  explained errors), and lists created, written and outside tables. `run`: fresh in-memory DuckDB, pack tables loaded,
  an output table that the code only writes is created empty with the expected columns, then external access off and
  configuration locked; each statement is renamed (outside tables -> mapped pack tables, others flattened) and
  transpiled to DuckDB; COPY / PRAGMA / file and system functions are refused; a 120 s interrupt. dbt models run as views
  in dependency order. `locate` finds the expression that builds a column (INSERT column position, projection alias,
  UPDATE / MERGE SET) and follows pass-through columns into temp tables / models (up to 3 hops); for record-level
  tests the WHERE / JOIN / GROUP BY / QUALIFY lines of the output and the tables it reads.
* Pack strength (`golden.strength`): `root_cause.Investigator.sql_variants` plants each typical bug in the reference
  (per output column, plus record-level ones: join type, dropped / moved filters); a bug is caught when the output on
  the pack changes (rounds compare the whole output, so any change fails). `strengthen` builds candidate packs with
  other seeds (even seeds: two more decimals; every third: duplicated rows in the other sources), keeps the record
  groups whose output key differs between reference and bug, renumbers their generated codes consistently across the
  linked tables, and saves them as a new pack version (`origin = STRENGTHENED`). Known-equivalent variations
  (COALESCE around COUNT) are not counted.
* `services/packsql.py`: CREATE TABLE + INSERT (batches of 500) per dialect from the pack Parquet (types mapped per
  database; N'...' strings in SQL Server; plain identifiers unquoted in PostgreSQL / Snowflake so the developer's
  unquoted names match); in every pack download as `load/*.sql`, and used by the sandbox run.
* Dialect behaviour (`devcode.emulate`, `dialect_notes`): whole-number division through the `__qa_div` macro (SQL
  Server, PostgreSQL: `Div.typed`), LEN -> LENGTH(RTRIM()), text `+` -> `||` (SQL Server), LIKE -> ILIKE and
  `default_collation = nocase` for case-insensitive databases (default for SQL Server and MySQL). Differences it cannot
  copy are listed per line as "check".
* `services/devsandbox.py`: on a connection with `dev_sandbox` (admin setting; `dbconn.connect(writable=True)` refuses
  otherwise): every statement is renamed into a new schema `qa_pack_<random>` and checked (no unparsed statements,
  EXEC, dynamic SQL, file / server functions such as OPENROWSET, xp_, dblink, pg_read_file) before anything runs; the
  pack is loaded with `packsql`, the code runs in its own dialect (temporary tables become schema tables, SQL Server
  keeps SELECT INTO), the output is read with `dbconn.cursor_to_parquet`, and the schema is dropped in a `finally`.
  Tested end to end on PostgreSQL (`QA_TEST_PG`, login `qa_sandbox` with CREATE on the database).
* Whole-output differences no test reports become `OUT-<column>` / `OUT-RECORDS` results (FAIL, can be triaged and
  drafted as defects like any other).
* `services/repos.py`: GitHub (incl. Enterprise base URL), Bitbucket Cloud, Azure DevOps over their REST APIs with GET
  requests only; token in `AppSetting repo:<name>` (encrypted, never returned, scrubbed from errors); `resolve` ref ->
  commit, `list_files` (.sql / .yml), `read`. Limits: 300 files, 2 MB each, 20 MB in total.
* API: `GET /api/runs/{id}/dev-check`, `POST …/dev-check/pack`, `GET …/pack/download[?expected=true]`,
  `POST …/pack/upload`, `GET …/pack/preview`, `POST …/output` (file) and `…/output/sql`, `POST …/code/upload|paste|repo`,
  `POST …/code/{cid}/analyze|run`, `GET …/code/{cid}/file`, `GET …/rounds/{rid}`, `PUT …/triage/{test}` (approver),
  `POST …/defects`; `GET|PUT|DELETE /api/settings/repos[/{name}]`, `POST …/{name}/test`, `GET …/{name}/files`.

### Jira attachments
`services/attachments.py`: both Jira connectors download every supported attachment (size limit, images / .xls / .doc
skipped with a reason) and store what was read in the issue payload (`parsed`: sheets as cell grids, text segments
with paragraph / page / line refs, SQL text). `detect` finds the header row (first 15 rows) and the role of each
column from synonym lists; `mapping_rows` handles merged target-table cells; `classify_rule` returns DIRECT, SQL
(parses with sqlglot and has a function / operator / CASE), WORDS (`rule_from_words`: only when every word is
understood) or UNREAD (an UNPARSED_RULE question for that column). `requirements.attachment_requirements` turns the
rows into MAPPING_SPEC requirements (ATTACHMENT_DERIVED, ref `attachment:<file>#<sheet>!row<n>`) and the text segments
into rules through `extract_rules`; `_drop_repeated` keeps a rule an attachment repeats once. A person's choice per
sheet (`run.settings.attachment_mapping["<attachment id>::<sheet>"]`: use, header row, roles, target table) is applied
by `runs.reanalyze_requirements`, which reads the stored ticket again without calling Jira. `attachment_text` adds the
text (not SQL) to the AI review, each line prefixed with its file and place. API: `GET /api/runs/{id}/attachments`,
`PUT …/attachments/{att}/mapping`, `GET …/attachments/{att}/sql`.

### Test-case wording
`testcase_text.phrase` turns each generated title into one sentence, "Verify that ..." for verification and "Validate
that ..." for validation (`coverage.vv_class`), using ordered rewrite rules (`clause`); `scenario` names the records a
test looks at, `expected_text` makes the expected result a sentence (the measurable acceptance criterion when the
generator gave a bare figure) and `tidy_steps` writes the steps as sentences. Both generators apply them, so the IDs
(a hash of the check, not of its words) are unaffected.

### Verdict caveats
`reports.verdict_caveats` adds `provisional` (Jira run whose TRANSFORMATION approval is not current), `caveats` and
`not_covered` to the report summary. The HTML banner, the Excel summary, the QA report page and the Results step
show them; a provisional pass renders amber with the title "Passed (provisional)".

### Approvals and invalidation
Each artifact (REQUIREMENTS, DATASETS, MAPPINGS, TRANSFORMATION, TEST_CASES, EXECUTION_SETTINGS) is
hashed. An approval is valid only while the current hash equals the approved hash. Any edit, such as a code
change, mapping edit, gap clarification or tolerance tweak, turns the approval **STALE** until someone re-approves.
Approvals are an optional sign-off: running needs a SQL version that validates and an up-to-date test pack, not an
approval. The report records the approval state. Every decision is stored with reviewer, timestamp, version and reason.

In the UI these are grouped into **two decisions**:
* **Approval 1** is the TRANSFORMATION.
* **Approval 2**, the *test pack*, approves the other six artifacts in one step. It is accepted only when the
  transformation is approved and the pack is current: the pack's basis hash covers requirements, datasets, mappings
  and the transformation version.

AI-suggested requirements and proposed mappings no longer block approval. Anything nobody accepted is simply left
out of the pack, and the review screen lists it.

### Requirements per target column, and the SQL gate
`services/target_spec.py` presents the requirements as a target specification:
* **Per target column:** the source columns, the rule (the default for unmatched records is shown separately), its
  origin (Jira, edited or suggested) and its status: CLEAR, MISSING, SUGGESTED, QUESTION or INVALID.
* **Table rules:** key, joins, filters and defaults.

**Open items** are anything that is not CLEAR, a missing key, several sources with no join, or an unanswered question.

**SQL gate.** `sync_sql` generates the SQL only when there are no open items. It runs after every edit, Jira
re-retrieval, profiling or dataset change, and the test pack is built after it.
* `/transformations/generate` and the test-pack build refuse to run while items are open (an instruction-based edit
  of existing code is still allowed).
* Generated versions store `requirements_basis`. A requirements-generated version is regenerated when the rules
  change.
* A hand-written or hand-edited version is never overwritten; it is flagged `MANUAL_OUTDATED` and can be regenerated
  on request.

**In-app edits.**
* Every edit is stored as a USER_CONFIRMED requirement. `apply_overrides` marks the Jira rule for the same column or
  table rule as SUPERSEDED, and re-applies this after re-analysis.
* Questions that an edit answers structurally (no key, no join, precision, conflict) are closed automatically.
* An edit keeps the AC id of the rule it replaces, so tests stay grouped by acceptance criterion.

**ACCEPTED_LIMITATION** unblocks SQL generation, but dependent tests stay BLOCKED. Only CLARIFIED makes
them run against the rule.

**UI changes.** The Mappings tab was merged into Requirements, and the Data tab now lists only the files (column
profiling still runs in the background for the null checks).

### Test pack (positive / negative / edge)
`services/testpack.py` builds the pack: SQL from the requirements (if none) → `testgen.generate_test_pack`.
There is no synthetic data. Every test checks the **uploaded target** (the developer's output) against the expected
target the approved reference SQL builds from the uploaded sources.
* Tests are grouped by acceptance criterion (`TC-AC<n>-NN`), transformation logic (`TC-TL-NN`) and general
  checks (`TC-GEN-NN`). Each is typed POSITIVE, NEGATIVE, EDGE or GENERAL.
* POSITIVE cases check the whole target.
* NEGATIVE and EDGE cases carry a **scope**: a query over the `src_<alias>` views that returns the keys of the uploaded
  records hitting an edge case. Scopes cover no join match, several matches, rows failing or all failing the filter,
  null, zero or negative inputs, inputs with more decimals than the result, unusual text, and duplicate or null source
  keys (`rule_model.py` describes base, join and filter).
* `ValidationContext.apply_scope` redefines the listed views to those keys before the check runs. An empty scope
  gives SKIPPED ("not in this data"); SKIPPED results do not lower an acceptance criterion's coverage.
* Scopes need one business key shared by the base source and the target. With a composite key, only the
  whole-target cases are generated.
* A test whose expectation depends on an unanswered question is BLOCKED with the gap ID.
* An acceptance criterion that cannot be parsed into tests gets a BLOCKED manual test.
* `POST /runs/{id}/run-validation` runs the selected tests and generates the report.

### Transformation-logic tests and test selection
`services/logic_tests.py` parses the current transformation SQL with sqlglot. Visual mode is parsed from its compiled
SQL; Python mode gets no logic tests, and the test-pack status says why. It generates group TL tests
(basis TRANSFORMATION_LOGIC), each with a rationale quoting the SQL fragment:
* **VALUE_PROPERTY checks**, from the guarantees of the outermost functions of each output column: UPPER, LOWER,
  TRIM, ROUND(n), COALESCE with a literal fallback, COUNT, ABS, LEFT/SUBSTRING length, and CASE allowed values.
* **COLUMN_MATCH** for output columns that no acceptance criterion covers.
* **Joins:** KEY_COVERAGE for a LEFT JOIN; KEY_SUBSET for an INNER JOIN or a base-table filter.
* **GROUP BY:** KEY_UNIQUE (one row per group).

**Selection.** `TestCase.selected` is not part of the TEST_CASES approval hash, so choosing tests needs no
re-approval.
* Selection is preserved across pack rebuilds, because test IDs are stable.
* `PUT /runs/{id}/test-cases/selection` takes `only`, `select` and `deselect`.
* Each execution snapshots `selected_test_ids` and runs only those; the idempotency key includes the selection.
* `run-validation` starts only the tracks that have selected tests, and the report covers exactly those results
  (`summary.selection`).

### Jira connection settings
The `AppSetting` table stores the Jira mode, URL and e-mail address. The API token is Fernet-encrypted (`core/secrets.py`).
* The key comes from `QA_SECRET_KEY`, otherwise from `<storage>/.secret.key` (mode 0600).
* The API never returns the token, only `token_set`.
* The URL must be https with no path. Loopback, link-local, multicast and unspecified hosts are refused.
* `POST /settings/jira/test` calls `/rest/api/3/myself`. Saved settings take priority over the environment variables.
* Tested against simulated Jira responses only, not a live site.

### Execution, recovery and audit
* An idempotency key is built from the code hash, dataset fingerprints, approval hashes and settings. An identical
  completed execution is reused unless *force* is set. A second concurrent execution on the same track is refused.
* Results are committed one at a time as checkpoints. On restart, RUNNING executions become **INTERRUPTED**.
  *Retry* re-runs only the ERROR and NOT_EXECUTED results, and only if the inputs are unchanged.
* Technical problems are recorded as **ERROR**, never as FAIL. Unknown behaviour is **BLOCKED**. Runtime guards
  block a test only when an open gap actually affects the data (for example, nulls are present).
* The audit log records state changes, uploads (with fingerprints), versions, approvals, executions and AI calls
  (including whether data samples were sent).

### Workflow states
`RUN_CREATED → JIRA_RETRIEVAL_IN_PROGRESS → JIRA_RETRIEVED → REQUIREMENTS_ANALYZED → DATASETS_UPLOADED →
DATASETS_PROFILED → MAPPING_GENERATED → TRANSFORMATION_DESIGNED → TEST_CASES_GENERATED →
AWAITING_APPROVAL → APPROVED → ACTUAL_TRANSFORMATION_IN_PROGRESS →
VALIDATION_IN_PROGRESS → VALIDATION_COMPLETED → FAILURE_ANALYSIS_COMPLETED → REPORT_GENERATED`.
Exception states (`JIRA_RETRIEVAL_FAILED`, `REQUIREMENT_GAP`, `DATASET_PARSE_FAILED`, `PROFILE_FAILED`,
`MAPPING_REVIEW_REQUIRED`, `APPROVAL_REJECTED`, `TRANSFORMATION_FAILED`, `EXECUTION_FAILED`, `PARTIAL_SUCCESS`,
`CANCELLED`) are tracked separately so they don't overwrite progress.

### Validation modes (Jira-driven and standalone)
Every run and every execution stores `mode` = `JIRA` or `STANDALONE` (`qa_runs.mode`, `qa_executions.mode`; existing
rows are upgraded to `JIRA` automatically). `jira_key` is empty for standalone runs.

```
Jira mode:        Jira → requirements → column rules → SQL (approved) → test pack (approved) ┐
Standalone mode:  source + target files → schema analysis → saved configuration → test pack   ┤
Both:             test cases → execution manager → validation engine → results → AI analysis → report
```
* **Enforcement is in the backend.** `deps.jira_run` / `standalone_run` and `runs.require_mode` return 409 for Jira
  retrieval, requirements, target-column rules, mappings, the SQL studio, test-pack approval and approvals on a
  standalone run, and for the standalone configuration on a Jira run. Standalone code never imports the Jira
  connector; an integration test fails if it is called.
* **Standalone configuration** (`qa_runs.comparison`, `services/standalone.py`): exactly **one source file and one
  target file** (a new source upload replaces the current one; `normalize()` refuses more than one source). Key pairs
  (composite allowed), column pairs (target column ↔ one source column) with compare mode (auto/number/text/date),
  tolerance, trim and case options, ignored columns, expected data types, not-null columns, optional checks and simple
  user rules (pattern, range, allowed values, maximum length, date format, not blank, unique). Column rules (SQL,
  Python, visual), source filters, row conditions and combining sources are refused with a message pointing to
  Jira-driven runs. `suggest()` proposes pairs by name and by data values (and a key that is unique in the source);
  it is only a proposal until saved.
* **Schema checks are target-centred**: every target column must be present and have a source column (or be
  ignored); unmapped source columns are allowed and are not listed in the schema analysis.
* **Expected data without logic.** At execution, `standalone.build_expected` selects the paired source columns and
  renames them to their target names (`SELECT "SRC" AS "TGT", … FROM src`: no filter, join or calculation). It is
  stored as the execution's expected dataset, so the same engine, comparison and report code apply.
* **New engine checks** (shared): `FILE_CHECK` (readable, not empty, header, delimiter; from `qa_datasets.parse_info`
  recorded at upload), `SCHEMA_CHECK` (count, missing, additional, names, order, data types through column pairs),
  `AGGREGATE_MATCH` (counts, distinct values, sum, min, max), and
  `VALUE_PROPERTY` gains `CASTABLE`, `REGEX`, `RANGE`, `DATE_FORMAT`, `NOT_BLANK`. `COLUMN_MATCH` accepts a compare mode.
* **Test cases** in both modes carry preconditions, steps, expected result and a measurable acceptance criterion
  (`qa_test_cases.acceptance`, written by `services/testcase_text.py` from the check itself, so it never adds a rule).
  Standalone runs need no approval; execution requires a saved configuration and an up-to-date pack instead.
* **Report** (`report_render.py`, both modes): A execution summary (mode, Jira ticket when any, date and duration,
  files, totals, pass percentage), B file validation, C schema comparison, D test case results with acceptance
  criteria, E data comparison (matched, missing, additional, duplicate, column- and record-level mismatches),
  F failure analysis separating deterministic facts from AI observations and recommendations (a root cause is only
  "confirmed" when evidence establishes it), G final conclusion decided by the deterministic results. Jira runs add
  the AC traceability, SQL and approvals; standalone runs add their configuration.
* Database errors in a request return 503 with a clear message instead of a stack trace.

### API (selection)
`POST /api/runs`, `POST /api/runs/{id}/jira/retrieve`, `GET /api/runs/{id}/requirements`,
`POST /api/runs/{id}/requirements/clarifications`, `POST /api/runs/{id}/datasets/sources|target`, `POST /api/runs/{id}/profile`,
`POST /api/runs/{id}/mappings/generate`, `PATCH /api/runs/{id}/mappings/{mid}`, `POST /api/runs/{id}/transformations[/generate|/validate|/explain|/fix|/restore]`,
`POST /api/runs/{id}/transformations/{vid}/preview|approve`, `POST /api/runs/{id}/test-pack[/approve]`, `GET /api/runs/{id}/test-pack`, `POST /api/runs/{id}/run-validation`,
`GET|PUT /api/settings/jira`, `POST /api/settings/jira/test`, `POST /api/jira/preview`, `POST /api/runs/{id}/approvals`, `POST /api/runs/{id}/execute/actual`,
`GET /api/executions/{eid}`, `POST /api/executions/{eid}/retry|cancel`, `GET /api/compare?a=&b=`,
`POST /api/runs/{id}/reports`, `GET /api/reports/{rid}/download/{json|html|xlsx|powerbi}`, `GET /api/runs/{id}/traceability|audit`.
Standalone: `POST /api/runs` with `{"mode": "STANDALONE", "name": …}`, `GET|PUT /api/runs/{id}/standalone/config`,
`GET /api/runs/{id}/standalone/suggestion`, `POST /api/runs/{id}/standalone/schema`; uploads accept `header`
(`auto|yes|no`) and `column_names`. Interactive docs are at `/docs`.

---

## Status and gaps

Legend: ✅ implemented and covered by automated tests · 🟡 implemented, partially tested or simplified · ❌ not implemented

| Area | Status | Notes |
|---|---|---|
| Jira Cloud retrieval (issue, ADF description, comments, text attachments, links, custom AC fields) | 🟡 | Tested against mocked HTTP (success, 401/403/404/429/500, timeout). **Not tested against a live Jira instance.** Binary attachments (PDF, DOCX, images) are skipped with a reason. |
| Mock Jira fixtures | ✅ | `DATA-1234` (full scenario) and `DATA-9999` (permission error), clearly labelled MOCK in the UI and data. |
| Requirement extraction with provenance and evidence | ✅ | Pattern-based extraction of typed rules (single and composite keys, unique, not-null, derived, direct, filter, join, defaults, rounding) plus attachment mapping sheets. An acceptance criterion that yields no typed rule now raises an `UNPARSED_RULE` gap, so it can't be dropped silently, and dependent column checks are blocked until it's resolved. |
| Gap detection (questions, missing key, precision, conflicts, join type, profile nulls) | ✅ | |
| Prompt-injection defence | 🟡 | Pattern detector plus "data, not instructions" prompting plus schema-validated LLM output. Heuristic, not exhaustive. |
| Upload of multiple sources and one target, fingerprints, read-only originals | ✅ | |
| Parsers: CSV, TXT/TSV, XLSX (sheet selection), JSON/NDJSON, Parquet | ✅ | Ragged CSVs (inconsistent field counts) are rejected with line numbers instead of being read as a single column. |
| Profiling (nulls, blanks, distinct, duplicates, keys, min/max, numeric stats, format issues, masking) | ✅ | |
| Large-file handling | 🟡 | DuckDB/Parquet streaming, with no pandas full-load in the API path. **No large-file performance tests.** Python mode loads inputs into pandas by design. |
| Mapping proposals and editing (accept, edit, reject, regenerate, add) | ✅ | |
| SQL editor (highlighting, schema autocomplete, line-numbered errors, preview limits, versions, restore, diff) | ✅ | DuckDB is the only dialect. Formatting is not implemented. |
| Python editor and isolated worker | ✅ / 🟡 | Process isolation, rlimits and an audit hook. **No container or network-namespace isolation per execution.** For production, run the worker in a network-less sandbox (for example gVisor or Firecracker). |
| Visual builder (joins, pre/post filters, string, arithmetic, aggregate, CASE, cast, round, defaults, dedupe, raw JSON) | ✅ | Lookups are modelled as joins. Date-format helpers exist only in the JSON or advanced mode. |
| SQL / Python / Visual equivalence | ✅ | Tested on the sample scenario. |
| AI generate, explain, fix, modify | 🟡 | The mock provider is a deterministic compiler from accepted mappings, plus sqlglot-based explanations and fuzzy column fixes. Instruction-based edits need `LLM_MODE=openai`, which is **not tested against a live model**. |
| Test case generation and AC coverage report | ✅ | |
| Edge-case checks on uploaded records (scoped, SKIPPED when absent) | ✅ | Single business key required for scoping. |
| Human approval with hash-based invalidation | ✅ | |
| Deterministic validation (schema, count, keys, nulls, dupes, missing/extra, column recon with tolerance, null-safe, case/trim, temporal, composite keys, coverage, defaults, snapshot, predicates) | ✅ | |
| Execution manager (threads, idempotency, checkpoints, retry, restart recovery, cancel) | ✅ | Runs in-process threads. Use a real job queue for multi-instance deployments. |
| AI failure analysis (facts, likely explanations, hypotheses kept separate; cannot change status) | ✅ (mock) | |
| Reports: Excel, HTML, JSON, Power BI CSV star schema, traceability, run compare | ✅ | |
| RBAC and project boundaries | 🟡 | Static bearer-token map with roles. **No SSO/OIDC, user management or token rotation.** In dev with no tokens set, every request runs as an admin. |
| PostgreSQL | ✅ / 🟡 | Optional via `DATABASE_URL`. The full suite passed against PostgreSQL 16 on 2026-11-04; run it yourself with `QA_TEST_DATABASE_URL`. Tables are created with `create_all`. **No Alembic migrations yet.** |
| Encryption at rest, malware scanning, retention jobs | ❌ | `retention_days` is modelled but not enforced. Use encrypted volumes and the platform's scanner. |
| Deployment packaging | ❌ | Runs locally only (Python + Node). No container images or cloud deployment configuration are included. |
| Frontend automated tests | 🟡 | One scripted Playwright walkthrough of the full flow was run manually. It is not part of the suite. |
| Flow 2 (storage discovery, pipeline triggering) | ❌ | Out of scope by design. The services are adapter-based so they can be reused later. |

### Testing round 2 (second scenario, sandbox attacks, robustness)
A second, independent scenario (`SALES-77`: JSON and XLSX sources, INNER lookup join, base-side filter, composite key,
Python transformation approved and executed) plus 27 sandbox attack probes and about 30 API and robustness probes turned up
these defects, which are now fixed and covered by `tests/test_round2_regressions.py`:

* Composite business keys ("A and B together form the business key") weren't recognised, so every record-level test was blocked.
* A filter on a multi-word dataset ("Only order lines with …") wasn't extracted, so the AC was dropped silently. Unparsed ACs now raise a gap.
* Grouping keys named in a rule ("… per SALE_DATE, PRODUCT_CODE") weren't mapped, so the AI draft aggregated at the wrong grain.
* Python sandbox: `operator.attrgetter`, `string.Formatter` and `str.format` field traversal allowed dynamic dunder
  access past the AST policy. The audit hook still blocked any file, network or process access, so no data leaked.
* Ragged CSV files were accepted as a single garbage column; very long filenames lost their extension; unknown `/api/*`
  paths returned the UI page instead of a JSON 404.


### Honest limitations to know
* Dev code check: the sandbox run on SQL Server, Snowflake and MySQL is built but tested only on PostgreSQL. Code runs
  here only when it is SQL / dbt that sqlglot can translate to DuckDB; dialect-specific
  functions without a DuckDB equivalent, variables, EXEC, dynamic SQL, cursors and macros other than the common dbt ones
  need the "upload the output" path. Repository reading is tested against mocked GitHub / Bitbucket / Azure DevOps APIs,
  not against the live services. The golden pack is small and generated: it proves the logic case by case, not
  performance or behaviour on real volumes.
* Standalone mode compares values as they are (after the configured compare mode, trim and case options); it does not
  derive values, so a calculated target column cannot be paired, and it reads one source file. Use Jira mode for
  derived columns or several sources.
* The suggestion pairs columns by name and by shared values; it is a starting point and must be reviewed.
* Edge cases are only tested when the uploaded data contains them; otherwise they are SKIPPED (the dev code check's
  golden pack has a record for each of them). The expected values
  come from the approved reference SQL, so they are only as correct as the requirements it was generated from.
* A filter on the right side of a LEFT JOIN is placed **before** the join in AI drafts, and this is recorded as an
  explicit assumption in the code comment and version note for review.
