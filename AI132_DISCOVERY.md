# AI-132 — syllabus discovery prototype

The remote backend already includes adaptive Google Drive discovery (`list_folder_tree` in
`app/services/drive_catalog.py`) and AI structure extraction (`app/ai/structure.py`).
This prototype adds a reproducible, read-only local demonstration combining document discovery
with structure recognition. It does not change the production catalogue or approval workflow.

From the backend root, with project dependencies installed:

```sh
python -m app.ai.discovery /path/to/downloaded/syllabi > discovery.json
python -m scripts.demo_discovery /tmp/ai132-demo > demo-discovery.json
```

The demo creates synthetic Word documents in flat, semester/course/language and
school/program/year/teacher layouts, plus meeting minutes with a misleading syllabus filename.
Choose a destination that does not already exist. Real PDF and DOCX extraction, corrupt documents,
symlinks, lock files and misleading names are also covered by `tests/test_discovery.py`.

For AI extraction, explicitly opt in with the backend's configured model:

```sh
STRUCTURE_EXTRACTION=true python -m app.ai.discovery /path/to/syllabi --ai > discovery-ai.json
```

Use a non-fake `LLM_PROVIDER` and configure its endpoint/model as described in README.md.
AI mode uses the existing structure model and may send document contents to that endpoint.
No model call occurs in the default offline mode. The extractor field records whether AI
extraction succeeded or the backend fell back to its line parser; `mode=ai` alone is not proof
that every file used a model.

Every supported document is examined regardless of its filename or ancestor folder names.
The JSON includes relative path, extraction method, language, sections, outcomes, weeks,
assessments, and classification evidence. Two independent structural signals produce a
`syllabus` candidate; otherwise it is `needs_review`. This is a transparent prototype heuristic,
not institutional approval or a measured classifier accuracy score. Unreadable or scanned files
without available OCR are reported individually rather than stopping the scan. Missing sections
and incomplete syllabi may need manual review. Legacy .doc and other formats are not scanned.
Symlink files/directories and Word lock files are excluded.

The offline demo and automated checks use synthetic documents; they do not establish accuracy
on the university archive. Acceptance on actual school folders and a configured model remains
a separate validation step before marking the Jira task complete.
