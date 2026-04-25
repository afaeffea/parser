# Technical Audit: Parser Project

## Summary

This audit covers four subsystems:

- Flask orchestration in `app.py`
- Rule-based PDF parsing and CSV generation in `fim_parser/parser.py` and `fim_parser/csv_export.py`
- LLM adaptation flow in `fim_parser/llm_analysis.py` and `fim_parser/learned_patterns.py`
- Vision and persistence paths in `fim_parser/vision_extraction.py` and `fim_parser/storage.py`

Primary focus was parsing accuracy first, then maintainability and runtime safety.

The repository currently has no dedicated automated regression suite for the parser, export layer, LLM contracts, or job orchestration. That is a material risk because several bugs below are contract drift issues that are easy to reintroduce.

## Architecture Map

- Uploads land in `app.py` via `/parse` or `/vision-parse`, are stored under `generated/<job_id>/`, and receive metadata in `job_meta.json`.
- Rule-based extraction runs through `Fim2010Parser.parse_bytes()` in `fim_parser/parser.py`, producing `WorkItem` and `StepNode` graphs from PDF text extracted by `pdfplumber`.
- CSV export happens in `fim_parser/csv_export.py`, which flattens `WorkItem` into `exman_rrj95.*.csv` and `op_rrj95.*.csv`.
- Optional LLM analysis and low-confidence fallback run through `ParserAdaptationAnalyzer` in `fim_parser/llm_analysis.py`.
- Learned aliases and CID mappings are persisted in `fim_parser/learned_patterns.json` through `fim_parser/learned_patterns.py`.
- Persisted history, templates, rules, and settings live behind `fim_parser/storage.py`, with SQLite by default and PostgreSQL behind `DATABASE_URL`.

## Prioritized Findings

### 1. High: LLM self-adaptation is stored by family, but the parser reloads only default aliases and CID mappings

Evidence:

- `fim_parser/learned_patterns.py:84`
- `fim_parser/learned_patterns.py:101`
- `fim_parser/learned_patterns.py:116`
- `app.py:807`
- `app.py:828`
- `fim_parser/parser.py:122`
- `fim_parser/parser.py:132`
- `fim_parser/parser.py:145`

Why this matters:

- `update_from_blueprint()` stores learned section aliases and CID mappings under a family-specific namespace.
- `process_job()` calls that function with `family=aircraft_type`.
- The parser then reloads patterns with `_lp.get_section_aliases()` and `_lp.get_cid_map()` without passing the family, which means it only loads the default namespace.
- Result: the system reports `profile_updated = True`, but the rule-based parser does not reliably consume the learned family-specific adaptation on later runs.

Impact:

- The core "self-adapting parser" promise is partially broken.
- Users can see adaptation-related UI feedback without getting the expected parser behavior on the next similar document.

### 2. High: OP CSV round-trip is broken after the OP schema was expanded with SEI/local/observed columns

Evidence:

- `fim_parser/csv_export.py:22`
- `app.py:1458`
- `app.py:1505`

Why this matters:

- `OP_HEADER` now contains 12 columns.
- `parse_rules_from_op_csv()` still reads the old positional layout and treats `OP_HEADER[4]` as `system_name`, `OP_HEADER[5]` as `documentation_text`, and so on.
- `write_rules_snapshot_csv()` writes only 9 values while still using the 12-column header, so rebuilt OP CSV rows are shifted under the wrong headers.

Impact:

- Any rule imported from OP CSV into the knowledge/rules tables is misinterpreted.
- Any OP CSV rebuilt from persisted rules is structurally corrupted.
- Knowledge editing and OP export are no longer lossless round-trips.

### 3. High: Tabular BSTO parsing is brittle and does not robustly split repeated source/index/description rows

Evidence:

- `fim_parser/parser.py:1020`
- `fim_parser/parser.py:1125`
- `fim_parser/parser.py:1207`
- `fim_parser/csv_export.py:51`
- `fim_parser/csv_export.py:93`

Why this matters:

- The parser-side regexes for symptom rows do not agree with the exporter-side regexes for structured BSTO decomposition.
- `normalize_symptom_row()` assumes a narrow source pattern and an uppercase-only fault token, which can truncate descriptions or fail to preserve repeated entries from tabular layouts.
- `extract_structured_symptoms()` in the exporter treats text between matches as `alarm`, so multi-entry rows like `AFA COM1 11 A429 invalid from IRS1 and/or ...` are split incorrectly even when matches are found.

Observed behavior:

- The provided screenshots are consistent with this class of failure: repeated BSTO entries are being concatenated into one field instead of being split into stable source/index/short-description values.

Impact:

- OP and EXMAN exports can place wrong data into the BSTO-related columns.
- The bug is especially visible on modern tabular symptom sections with repeated `AFA ... / IN / description` rows.

### 4. High: Request-time filesystem sync rewrites persistence state on page render and can overwrite the knowledge model

Evidence:

- `app.py:1145`
- `app.py:1455`
- `app.py:1569`

Why this matters:

- `build_dashboard_state()` calls `sync_storage_from_generated()` on every page render.
- That function walks all generated jobs, recreates document records, recalculates page counts, and reimports rules from OP CSV whenever an OP file exists.
- This makes dashboard reads stateful and turns filesystem snapshots into the real source of truth, even after the user edits persisted rules.

Impact:

- Read operations are unexpectedly expensive.
- Persisted rule edits can be silently overwritten by the current CSV snapshot.
- The broken OP round-trip bug above becomes more damaging because it is repeatedly reimported into storage.

### 5. Medium: LLM compatibility contract is inconsistent across prompt, JSON schema, and UI

Evidence:

- `fim_parser/llm_analysis.py:120`
- `fim_parser/llm_analysis.py:252`
- `fim_parser/llm_analysis.py:826`
- `fim_parser/llm_analysis.py:877`
- `templates/result.html:113`
- `templates/result.html:121`

Why this matters:

- The JSON schema allows `compatible`, `partial`, `needs_rewrite`, `unknown`.
- The prompts ask the model for `full`, `partial`, `minimal`, `unknown`.
- The result page renders banners for `full`, `partial`, and `minimal`.

Impact:

- Either the model is forced into schema values that the UI does not understand, or the prompt instructs values that the schema rejects.
- Compatibility banners and operator guidance can silently fall back to the generic branch even when the LLM returned a valid structured answer.

### 6. Medium: Vision jobs bypass the serialized worker model and can contend on SQLite writes

Evidence:

- `app.py:298`
- `app.py:369`
- `app.py:918`
- `fim_parser/storage.py:146`
- `fim_parser/storage.py:150`

Why this matters:

- Standard parse jobs are serialized through `_job_queue` and a single worker thread.
- Vision jobs spawn their own background thread directly.
- The default storage backend is plain SQLite with a fresh connection per call, no configured `busy_timeout`, and no explicit WAL mode.

Impact:

- Under concurrent usage, regular and vision jobs can write metadata/history/settings at the same time and hit `database is locked`.
- This is a runtime risk rather than a theoretical concern because the code explicitly uses different concurrency models for the two job types.

### 7. Medium: Success semantics diverge between in-memory metadata and persisted document records after LLM fallback

Evidence:

- `app.py:874`
- `app.py:901`

Why this matters:

- Final job metadata marks `parse_success` as true when either rule-based parsing or LLM extraction produced data.
- `update_document_record()` persists `parse_success=int(bool(work_items))`, which ignores `llm_items`.

Impact:

- A job can finish successfully with LLM-generated CSVs while the persisted document record still says parse failed.
- Any dashboard or downstream logic reading the database sees a different truth than `job_meta.json`.

### 8. Medium: Transition generation synthesizes outcomes that may not be explicit in the source document

Evidence:

- `fim_parser/parser.py:533`
- `fim_parser/parser.py:612`
- `fim_parser/parser.py:684`
- `fim_parser/parser.py:704`

Why this matters:

- `build_transitions()` and its helpers infer terminal results such as `Fault cleared`, `Fault not cleared`, or `Completed` based on heuristics and node shape, not only on explicit branch labels.
- `infer_confirmation_result()` and `infer_resolution_result()` manufacture result text from string inspection of step text.

Impact:

- OP transitions can look authoritative while encoding inferred state rather than literal document state.
- This is acceptable only if the project explicitly wants heuristic transitions; right now that contract is undocumented and untested.

### 9. Medium: Confidence scoring is too coarse for the decisions it drives

Evidence:

- `fim_parser/llm_analysis.py:1043`

Why this matters:

- `compute_parse_confidence()` only considers presence and shallow counts of CAS, causes, top-level search steps, and preparatory steps.
- It does not verify whether BSTO fields were structured correctly, whether nested search trees were preserved, or whether secondary symptom columns were extracted.

Impact:

- A parse can score above threshold while still producing materially wrong CSV structure.
- This weakens the gate that decides whether to trigger LLM fallback.

### 10. Medium: No automated regression suite exists for the parser or export contracts

Evidence:

- Repository search found no dedicated `tests/` tree and no parser-focused test files.

Why this matters:

- The defects above are contract drift bugs across modules.
- Without fixture-based regression tests, fixing one layer can silently break another layer later.

Impact:

- Every change to symptom parsing, OP headers, transition logic, or LLM schema remains high-risk.

## Parsing-Specific Failure Modes

- Multi-row tabular BSTO sections collapse into one unstructured field or lose per-entry descriptions.
- Knowledge/rules rehydration from OP CSV misreads shifted columns after the schema expansion.
- Transition graphs can contain inferred terminal outcomes that were not explicit in the source PDF.
- Confidence can remain high even when BSTO decomposition or secondary symptom columns are wrong.
- Family-specific LLM blueprint learning is persisted but not correctly consumed by the parser.

## Runtime and Maintainability Risks

- Dashboard rendering performs write-heavy sync work and PDF rescans.
- Vision and non-vision jobs use different concurrency strategies against the same SQLite backend.
- Filesystem state, metadata JSON, and database state can drift because they are all treated as partial sources of truth.
- The LLM status vocabulary is duplicated across prompt text, schema, and template conditionals.
- CSV schema knowledge is duplicated across export, reimport, and knowledge rebuild code paths.

## Recommended Remediation Backlog

### Phase 1: Stop data corruption and contract drift

- Fix OP CSV round-trip logic so import and export both use the current 12-column schema.
- Add fixture-based regression tests for OP and EXMAN exports, including the screenshot-style BSTO table.
- Normalize the LLM compatibility enum across prompt, schema, and UI.

### Phase 2: Fix parser accuracy on modern tabular symptoms

- Replace the current ad hoc BSTO splitting with an explicit parser that models repeated `(source, index, description)` entries.
- Keep raw symptom text and structured symptom entries separately instead of reconstructing structure later from a flat string.
- Add tests for modern symptom tables with secondary columns and mixed OCR noise.

### Phase 3: Make self-adaptation real

- Thread the detected family through learned-pattern loading so saved aliases and CID mappings are actually applied on the next parse.
- Define whether learned patterns should be global, family-scoped, or template-scoped, then enforce that contract end to end.

### Phase 4: Stabilize runtime behavior

- Remove `sync_storage_from_generated()` from request-time rendering and replace it with an explicit migration/import path or a startup/background reconciliation step.
- Unify vision jobs under the same serialized worker or harden SQLite with WAL and busy-timeout settings.
- Define one source of truth for job state and keep the database and filesystem snapshots aligned.

### Phase 5: Build a real safety net

- Add a `tests/` suite with PDF fixtures or normalized text fixtures for baseline 2010, low-confidence fallback, tabular symptoms, OCR-noisy input, and nested search trees.
- Add golden-file assertions for `op_rrj95.*.csv`, `exman_rrj95.*.csv`, and persisted rules reconstructed from OP CSV.

## Suggested Validation Scenarios

- A baseline RRJ-95 / FIM 2010 PDF should parse without LLM fallback.
- A low-confidence document should trigger `analyze_and_extract()` and still produce stable OP and EXMAN CSVs.
- A modern tabular symptom page with repeated BSTO entries should preserve source, index, and short description per entry.
- A document with OCR noise and shifted section headings should prove learned aliases and CID mappings are actually reused.
- A nested search tree should produce transitions without inventing unsupported result states.
- Concurrent regular and vision jobs should complete without storage lock errors.

## Final Assessment

The project already has a useful structure and a clear product direction, but its highest-risk bugs are contract bugs between subsystems rather than isolated syntax or endpoint defects.

The most urgent problems are:

- OP CSV round-trip corruption
- brittle BSTO/tabular symptom parsing
- request-time storage sync side effects
- self-adaptation not being applied back into the parser

Once those are fixed and protected with regression tests, the codebase becomes much safer to extend.
