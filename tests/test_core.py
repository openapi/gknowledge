"""End-to-end tests for the headless core (no GTK, no network)."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path
from threading import Barrier, Event, Lock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gknowledge.core import parsers
from gknowledge.core.ingestion import IngestionManager
from gknowledge.core.knowledge import KnowledgeWriter
from gknowledge.core.lint import ChangeDetector, stale_sources
from gknowledge.core.models import (
    JobState, Page, PageKind, ReviewAction, ReviewItem, Source, SourceStatus,
)
from gknowledge.core.project import Project, Settings
from gknowledge.core.query import QueryEngine
from gknowledge.providers import build_provider
from gknowledge.providers.base import LLMProvider, LLMResponse

SAMPLE = """# Solar Energy Basics

Photovoltaic cells convert sunlight into electricity. The efficiency of a
silicon solar panel depends on temperature and irradiance. Tesla and First
Solar manufacture large-scale installations. Grid integration remains a key
challenge for renewable energy adoption. Battery storage systems such as those
built by Tesla help balance intermittent generation across the electrical grid.
"""


def make_project(tmp: Path) -> Project:
    proj = Project.create(tmp / "proj", name="Test KB")
    proj.save_settings(Settings(provider="offline"))
    return proj


def test_review_items_separate_questions_from_review_tasks():
    question = ReviewItem(
        title="What caused the change?",
        action=ReviewAction.DEEP_RESEARCH,
        queries=["What caused the change?"],
    )
    review_task = ReviewItem(
        title="Check the proposed page",
        action=ReviewAction.CREATE_PAGE,
    )

    assert question.is_question
    assert not review_task.is_question


def _write_minimal_epub(path: Path, chapter: str) -> None:
    """Build the smallest epub a real reader would accept: no binary fixture."""
    container = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>Smoke Test</dc:title></metadata>'
        '<manifest><item id="c1" href="chapter1.xhtml" '
        'media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="c1"/></spine></package>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/chapter1.xhtml", chapter)


def _write_minimal_docx(path: Path, body: str) -> None:
    """Build the smallest docx Word would open: no binary fixture."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships '
        'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document '
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{body}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)


def test_project_layout(tmp_path):
    proj = make_project(tmp_path)
    assert Project.is_project(proj.root)
    assert (proj.root / "gknowledge.json").exists()
    assert (proj.knowledge_dir / "index.md").exists()
    assert (proj.knowledge_dir / "overview.md").exists()
    assert proj.name == "Test KB"
    # Reopen round-trips.
    proj.close()
    reopened = Project.open(proj.root)
    assert reopened.name == "Test KB"
    reopened.close()


def test_import_ingest_and_dedup(tmp_path):
    proj = make_project(tmp_path)
    src_file = tmp_path / "solar.md"
    src_file.write_text(SAMPLE, "utf-8")

    mgr = IngestionManager(proj, build_provider(proj.settings.as_dict()))
    source = mgr.import_file(src_file)
    assert source is not None
    # Duplicate content is skipped (cache-aware).
    assert mgr.import_file(src_file) is None

    done = mgr.process_pending()
    assert done == 1

    source = proj.store.get_source(source.id)
    assert source.status == SourceStatus.INGESTED

    pages = proj.store.list_pages()
    assert any(p.kind == PageKind.SOURCE for p in pages)
    assert any(p.kind == PageKind.ENTITY for p in pages)
    # Provenance: every generated page links back to a source id.
    assert all(p.sources for p in pages)

    # A source summary markdown file exists on disk with frontmatter.
    source_page = next(p for p in pages if p.kind == PageKind.SOURCE)
    md = (proj.knowledge_dir / source_page.rel_path).read_text("utf-8")
    assert md.startswith("---")
    assert "generated: true" in md
    proj.close()


class _SharedEntityProvider(LLMProvider):
    def __init__(self, overlapping_title_markers):
        self.markers = overlapping_title_markers
        self.barrier = Barrier(len(self.markers))
        self.second_finished = Event()
        self.completed = []
        self.lock = Lock()
        self.active = 0
        self.peak = 0

    def available(self):
        return True

    def complete(self, messages, **kwargs):
        text = messages[-1].content
        marker = next((marker for marker in self.markers if marker in text), None)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if marker is not None:
                self.barrier.wait(timeout=5)
                if marker == self.markers[0] and not self.second_finished.wait(timeout=5):
                    raise TimeoutError("The second provider call did not finish.")
            return LLMResponse(json.dumps({
                "summary": "A source about the local observatory.",
                "entities": [{"name": "Lunar Observatory",
                              "description": "The observatory studies the Moon."}],
            }))
        finally:
            with self.lock:
                self.active -= 1
                self.completed.append(marker)
            if marker is not None and marker == self.markers[1]:
                self.second_finished.set()


def _import_numbered_sources(mgr, tmp_path, count):
    sources = []
    for number in range(1, count + 1):
        src_file = tmp_path / f"night-{number}.md"
        src_file.write_text(
            f"# Research Night {number}\n\nA unique observing report for night {number}.\n",
            "utf-8",
        )
        source = mgr.import_file(src_file)
        assert source is not None
        sources.append(source)
    return sources


def test_ingestion_overlaps_analysis_and_rebuilds_once_in_queue_order(tmp_path):
    proj = make_project(tmp_path)
    try:
        provider = _SharedEntityProvider(("Research Night 1", "Research Night 2"))
        mgr = IngestionManager(proj, provider)
        sources = _import_numbered_sources(mgr, tmp_path, 3)
        completed = []

        def progress(event, job, _message):
            if event == "done":
                completed.append(job.source_id)

        with (
            patch.object(KnowledgeWriter, "rebuild_index", autospec=True,
                         side_effect=KnowledgeWriter.rebuild_index) as rebuild_index,
            patch.object(KnowledgeWriter, "rebuild_overview", autospec=True,
                         side_effect=KnowledgeWriter.rebuild_overview) as rebuild_overview,
        ):
            done = mgr.process_pending(progress)

        assert provider.peak == 2
        assert provider.completed.index("Research Night 2") < provider.completed.index("Research Night 1")
        assert done == 3
        assert completed == [source.id for source in sources]
        assert rebuild_index.call_count == rebuild_overview.call_count == 1
        entities = proj.store.list_pages(PageKind.ENTITY)
        assert [page.slug for page in entities] == ["lunar-observatory"]
        assert entities[0].sources == completed
        assert {link.from_slug for link in proj.store.all_links()
                if link.to_slug == entities[0].slug} == {
                    "research-night-1", "research-night-2", "research-night-3",
                }
        index = (proj.knowledge_dir / "index.md").read_text("utf-8")
        assert all(f"[[research-night-{number}]]" in index for number in range(1, 4))
    finally:
        proj.close()


def test_ingestion_uses_configured_worker_count(tmp_path):
    proj = make_project(tmp_path)
    try:
        proj.save_settings(Settings(provider="offline", ingestion_workers=3))
        proj.close()
        proj = Project.open(proj.root)
        provider = _SharedEntityProvider(tuple(f"Research Night {n}" for n in range(1, 4)))
        mgr = IngestionManager(proj, provider)
        _import_numbered_sources(mgr, tmp_path, 4)
        assert mgr.process_pending() == 4
        assert provider.peak == 3
    finally:
        proj.close()


def test_ingestion_max_jobs_counts_successes_through_failed_source(tmp_path):
    proj = make_project(tmp_path)
    try:
        mgr = IngestionManager(proj)
        missing, good, later = _import_numbered_sources(mgr, tmp_path, 3)
        (proj.sources_dir / missing.rel_path).unlink()

        assert mgr.process_pending(max_jobs=1) == 1
        jobs = {job.source_id: job for job in proj.store.list_jobs()}
        assert jobs[missing.id].state == JobState.FAILED
        assert jobs[missing.id].attempts == 3
        assert jobs[missing.id].error
        assert jobs[good.id].state == JobState.DONE
        assert jobs[good.id].attempts == 1
        assert jobs[later.id].state == JobState.QUEUED
        assert jobs[later.id].attempts == 0
        # A persisted job from an interrupted run is eligible again on reopen.
        jobs[later.id].state = JobState.RUNNING
        jobs[later.id].attempts = 1
        proj.store.upsert_job(jobs[later.id])
        proj.close()
        proj = Project.open(proj.root)
        assert IngestionManager(proj).process_pending() == 1
        recovered = {job.source_id: job for job in proj.store.list_jobs()}
        assert recovered[later.id].state == JobState.DONE
        assert recovered[later.id].attempts == 2
        assert recovered[good.id].attempts == 1
    finally:
        proj.close()


def test_ingestion_cancellation_finishes_started_jobs_without_starting_more(tmp_path):
    class CancellingProvider(_SharedEntityProvider):
        def complete(self, messages, **kwargs):
            if "Research Night 2" in messages[-1].content:
                mgr.cancel()
            return super().complete(messages, **kwargs)

    proj = make_project(tmp_path)
    try:
        provider = CancellingProvider(("Research Night 1", "Research Night 2"))
        mgr = IngestionManager(proj, provider)
        first, second, later = _import_numbered_sources(mgr, tmp_path, 3)

        assert mgr.process_pending() == 2
        jobs = {job.source_id: job for job in proj.store.list_jobs()}
        assert jobs[first.id].state == jobs[second.id].state == JobState.DONE
        assert jobs[later.id].state == JobState.QUEUED
        assert jobs[later.id].attempts == 0
        assert IngestionManager(proj, provider).process_pending() == 1
    finally:
        proj.close()


def test_ingestion_retries_catalog_after_reopen_without_replaying_jobs(tmp_path):
    proj = make_project(tmp_path)
    try:
        mgr = IngestionManager(proj)
        source, = _import_numbered_sources(mgr, tmp_path, 1)
        with patch.object(KnowledgeWriter, "rebuild_overview",
                          side_effect=OSError("catalog unavailable")):
            try:
                mgr.process_pending()
            except OSError:
                pass
            else:
                raise AssertionError("The catalog write failed without reporting an error.")
        job, = proj.store.list_jobs()
        assert job.state == JobState.DONE

        proj.close()
        proj = Project.open(proj.root)
        provider = _SharedEntityProvider(("Uncalled first", "Uncalled second"))
        mgr = IngestionManager(proj, provider)
        with (
            patch.object(KnowledgeWriter, "rebuild_index", autospec=True,
                         side_effect=KnowledgeWriter.rebuild_index) as rebuild_index,
            patch.object(KnowledgeWriter, "rebuild_overview", autospec=True,
                         side_effect=KnowledgeWriter.rebuild_overview) as rebuild_overview,
        ):
            assert mgr.process_pending() == 0
            assert mgr.process_pending() == 0
            assert not provider.completed
            assert rebuild_index.call_count == rebuild_overview.call_count == 1
        assert proj.store.get_source(source.id).status == SourceStatus.INGESTED
        assert proj.store.list_jobs()[0].attempts == 1
        assert "[[research-night-1]]" in (proj.knowledge_dir / "index.md").read_text("utf-8")
        assert "**1 sources**" in (proj.knowledge_dir / "overview.md").read_text("utf-8")
    finally:
        proj.close()


def test_ingestion_retries_early_source_before_publishing_later_source(tmp_path):
    class TransientFailureProvider(LLMProvider):
        def __init__(self):
            self.alpha_attempts = 0

        def available(self):
            return True

        def complete(self, messages, **kwargs):
            title = "Alpha" if "Alpha Report" in messages[-1].content else "Beta"
            if title == "Alpha":
                self.alpha_attempts += 1
                if self.alpha_attempts == 1:
                    raise RuntimeError("transient analysis failure")
            return LLMResponse(json.dumps({
                "entities": [{"name": "Lunar Observatory",
                              "description": f"{title} documented the Lunar Observatory."}],
            }))

    proj = make_project(tmp_path)
    try:
        provider = TransientFailureProvider()
        mgr = IngestionManager(proj, provider)
        sources = []
        for title in ("Alpha Report", "Beta Report"):
            path = tmp_path / f"{title}.md"
            path.write_text(f"# {title}\n\nObservations from the local site.\n", "utf-8")
            source = mgr.import_file(path)
            assert source is not None
            sources.append(source)

        assert mgr.process_pending() == 2
        assert provider.alpha_attempts == 2
        shared = proj.store.get_page("lunar-observatory")
        assert shared is not None
        assert shared.sources == [source.id for source in sources]
        assert shared.summary == "Alpha documented the Lunar Observatory."
    finally:
        proj.close()


def test_parallel_offline_ingestion_matches_serial_knowledge(tmp_path):
    documents = (
        "# Dawn Report\n\nThe team at Lunar Observatory recorded the sunrise.\n",
        "# Dusk Report\n\nThe staff at Lunar Observatory observed the falling light.\n",
    )
    snapshots = []
    for workers in (1, 2):
        proj = Project.create(tmp_path / f"workers-{workers}", name="Test KB")
        try:
            proj.save_settings(Settings(ingestion_workers=workers))
            note = proj.root / "notes" / "observations.md"
            note.write_text("---\nsource: human\n---\n\nMy observations.\n", "utf-8")
            original_note = note.read_bytes()
            mgr = IngestionManager(proj)
            titles = {}
            for number, text in enumerate(documents):
                path = tmp_path / f"report-{number}.md"
                path.write_text(text, "utf-8")
                source = mgr.import_file(path)
                assert source is not None
                titles[source.id] = source.title
            assert mgr.process_pending() == len(documents)
            assert note.read_bytes() == original_note

            writer = KnowledgeWriter(proj)
            entity = proj.store.get_page("lunar-observatory")
            assert entity is not None
            assert [titles[source_id] for source_id in entity.sources] == [
                "Dawn Report", "Dusk Report",
            ]
            snapshots.append({
                page.slug: (writer.read_body(page), [titles[sid] for sid in page.sources])
                for page in proj.store.list_pages()
            })
        finally:
            proj.close()
    assert snapshots[0] == snapshots[1]


def test_reingest_clears_stale_pages_and_rebuilds_source(tmp_path):
    proj = make_project(tmp_path)
    src_file = tmp_path / "solar.md"
    src_file.write_text(SAMPLE, "utf-8")
    mgr = IngestionManager(proj, build_provider(proj.settings.as_dict()))
    source = mgr.import_file(src_file)
    assert source is not None
    assert mgr.process_pending() == 1

    source = proj.store.get_source(source.id)
    source_page = next(
        p for p in proj.store.pages_for_source(source.id)
        if p.kind == PageKind.SOURCE
    )
    other = Source(title="Second source", rel_path="second.md",
                   status=SourceStatus.INGESTED)
    proj.store.upsert_source(other)
    writer = KnowledgeWriter(proj)
    stale = writer.write_page(Page(
        kind=PageKind.CONCEPT,
        title="Stale only source",
        slug="stale-only-source",
        summary="Only supported by the selected source.",
        body="# Stale only source\n\nOnly supported by the selected source.",
        sources=[source.id],
    ))
    shared = writer.write_page(Page(
        kind=PageKind.CONCEPT,
        title="Shared lifecycle concept",
        slug="shared-lifecycle-concept",
        summary="Supported by two sources.",
        body=(f"# Shared lifecycle concept\n\n## Sources\n\n"
              f"- [[{source_page.slug}]]\n- [[second-source]]"),
        sources=[source.id, other.id],
    ))

    queued = mgr.reingest_source(source.id)
    assert queued is not None
    assert queued.status == SourceStatus.PENDING
    assert proj.store.get_page(source_page.slug) is None
    assert proj.store.get_page(stale.slug) is None
    detached = proj.store.get_page(shared.slug)
    assert detached is not None
    assert detached.sources == [other.id]
    shared_md = (proj.knowledge_dir / detached.rel_path).read_text("utf-8")
    assert f"[[{source_page.slug}]]" not in shared_md
    assert "[[second-source]]" in shared_md

    assert mgr.process_pending() == 1
    refreshed = proj.store.get_source(source.id)
    assert refreshed is not None
    assert refreshed.status == SourceStatus.INGESTED
    assert any(
        p.kind == PageKind.SOURCE and source.id in p.sources
        for p in proj.store.list_pages()
    )
    assert proj.store.get_page(stale.slug) is None
    proj.close()


def test_remove_source_detaches_shared_pages_and_deletes_orphans(tmp_path):
    proj = make_project(tmp_path)
    src_file = tmp_path / "solar.md"
    src_file.write_text(SAMPLE, "utf-8")
    mgr = IngestionManager(proj, build_provider(proj.settings.as_dict()))
    source = mgr.import_file(src_file)
    assert source is not None
    assert mgr.process_pending() == 1

    source_page = next(
        p for p in proj.store.pages_for_source(source.id)
        if p.kind == PageKind.SOURCE
    )
    source_file = proj.sources_dir / source.rel_path
    other = Source(title="Second source", rel_path="second.md",
                   status=SourceStatus.INGESTED)
    proj.store.upsert_source(other)
    writer = KnowledgeWriter(proj)
    orphan = writer.write_page(Page(
        kind=PageKind.ENTITY,
        title="Orphan entity",
        slug="orphan-entity",
        summary="Supported only by the selected source.",
        body="# Orphan entity\n\n## Sources\n\n"
             f"- [[{source_page.slug}]]",
        sources=[source.id],
    ))
    shared = writer.write_page(Page(
        kind=PageKind.CONCEPT,
        title="Shared lifecycle concept",
        slug="shared-lifecycle-concept",
        summary="Supported by two sources.",
        body=(f"# Shared lifecycle concept\n\n## Sources\n\n"
              f"- [[{source_page.slug}]]\n- [[second-source]]"),
        sources=[source.id, other.id],
    ))

    removed = mgr.remove_source(source.id)
    assert removed is not None
    assert not source_file.exists()
    assert proj.store.get_source(source.id) is None
    assert proj.store.get_page(source_page.slug) is None
    assert proj.store.get_page(orphan.slug) is None
    remaining = proj.store.get_page(shared.slug)
    assert remaining is not None
    assert remaining.sources == [other.id]
    shared_md = (proj.knowledge_dir / remaining.rel_path).read_text("utf-8")
    assert source_page.slug not in shared_md
    assert "[[second-source]]" in shared_md
    assert mgr.remove_source(source.id) is None
    proj.close()


def test_query_returns_citations(tmp_path):
    proj = make_project(tmp_path)
    src_file = tmp_path / "solar.md"
    src_file.write_text(SAMPLE, "utf-8")
    mgr = IngestionManager(proj)
    mgr.import_file(src_file)
    mgr.process_pending()

    engine = QueryEngine(proj, build_provider(proj.settings.as_dict()))
    result = engine.query("How does solar energy work?")
    assert result.pages
    assert result.citations
    assert "[1]" in result.answer

    saved = engine.save_answer("How does solar energy work?", result)
    assert saved.kind == PageKind.ANSWER
    assert (proj.knowledge_dir / saved.rel_path).exists()
    proj.close()


def test_import_and_ingest_epub(tmp_path):
    proj = make_project(tmp_path)
    epub = tmp_path / "smoke.epub"
    _write_minimal_epub(epub, """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter 1</title></head>
<body><h1>Chapter One</h1>
<p>EPUB smoke test content for the gknowledge test suite. The offline
extractor only needs a sentence or two of real text to summarize.</p>
</body></html>""")

    mgr = IngestionManager(proj, build_provider(proj.settings.as_dict()))
    source = mgr.import_file(epub)
    assert source is not None

    done = mgr.process_pending()
    assert done == 1

    source = proj.store.get_source(source.id)
    assert source.status == SourceStatus.INGESTED

    pages = proj.store.list_pages()
    source_page = next(p for p in pages if p.kind == PageKind.SOURCE)
    md = (proj.knowledge_dir / source_page.rel_path).read_text("utf-8")
    assert "EPUB smoke test content" in md
    proj.close()


def test_import_and_ingest_docx(tmp_path):
    proj = make_project(tmp_path)
    docx = tmp_path / "smoke.docx"
    _write_minimal_docx(
        docx,
        '<w:p><w:pPr><w:pStyle w:val="Title"/></w:pPr>'
        "<w:r><w:t>DOCX Smoke Test</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>DOCX smoke test content for the gknowledge test suite. "
        "The offline extractor only needs a sentence or two of real text to "
        "summarize.</w:t></w:r></w:p>"
        "<w:tbl><w:tr>"
        "<w:tc><w:p><w:r><w:t>Cell A</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Cell B</w:t></w:r></w:p></w:tc>"
        "</w:tr></w:tbl>",
    )

    parsed = parsers.parse(docx)
    # Word heading styles become Markdown headings, table cells join on a row.
    assert parsed.startswith("# DOCX Smoke Test")
    assert "DOCX smoke test content" in parsed
    assert "Cell A | Cell B" in parsed

    mgr = IngestionManager(proj, build_provider(proj.settings.as_dict()))
    source = mgr.import_file(docx)
    assert source is not None
    # The title came out of the document, not the file stem.
    assert source.title == "DOCX Smoke Test"

    done = mgr.process_pending()
    assert done == 1

    source = proj.store.get_source(source.id)
    assert source.status == SourceStatus.INGESTED

    pages = proj.store.list_pages()
    source_page = next(p for p in pages if p.kind == PageKind.SOURCE)
    md = (proj.knowledge_dir / source_page.rel_path).read_text("utf-8")
    assert "DOCX smoke test content" in md
    proj.close()


def test_parse_docx_returns_empty_on_corrupt_file(tmp_path):
    """A broken or non-zip file yields "" instead of raising, like the PDF path."""
    bad = tmp_path / "broken.docx"
    bad.write_bytes(b"this is not a zip archive")
    assert parsers.parse(bad) == ""


def test_import_folder_accepts_docx(tmp_path):
    proj = make_project(tmp_path)
    folder = tmp_path / "drop"
    folder.mkdir()
    _write_minimal_docx(
        folder / "note.docx",
        "<w:p><w:r><w:t>Folder import content.</w:t></w:r></w:p>",
    )
    mgr = IngestionManager(proj, build_provider(proj.settings.as_dict()))
    outcome = mgr.import_folder(folder)
    assert [s.title for s in outcome.imported] == ["Folder import content."]
    proj.close()


def test_lint_flags_and_refreshes_sources_whose_original_changed(tmp_path):
    proj = make_project(tmp_path)
    src_file = tmp_path / "solar.md"
    src_file.write_text(SAMPLE, "utf-8")
    mgr = IngestionManager(proj, build_provider(proj.settings.as_dict()))
    source = mgr.import_file(src_file)
    assert source is not None
    assert stale_sources(proj) == []          # not ingested yet: nothing to drift
    assert mgr.process_pending() == 1
    assert stale_sources(proj) == []

    src_file.write_text(SAMPLE + "\nGeothermal plants run around the clock.\n", "utf-8")
    stale = stale_sources(proj)
    assert [s.source.id for s in stale] == [source.id]
    assert any(p.kind == PageKind.SOURCE for p in stale[0].pages)

    old_rel = proj.store.get_source(source.id).rel_path
    refreshed = mgr.refresh_source(source.id)
    assert refreshed is not None and refreshed.status == SourceStatus.PENDING
    assert refreshed.rel_path != old_rel
    assert not (proj.sources_dir / old_rel).exists()
    assert mgr.process_pending() == 1
    assert stale_sources(proj) == []
    current = proj.store.get_source(source.id)
    assert "Geothermal" in (proj.sources_dir / current.rel_path).read_text("utf-8")
    assert current.status == SourceStatus.INGESTED

    # A deleted original is not drift: the ingested copy is still the truth.
    detector = ChangeDetector(proj)
    src_file.unlink()
    assert detector.stale_sources() == []
    proj.close()


def test_store_converts_a_wal_database(tmp_path):
    """Older projects used WAL, which the Flatpak document portal cannot open."""
    import sqlite3
    proj = make_project(tmp_path)
    db = proj.store.path
    proj.close()
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    conn.close()

    proj = Project.open(tmp_path / "proj")
    mode = proj.store._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "delete"
    other = sqlite3.connect(db)  # the MCP server opens the same file
    assert other.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0
    other.close()
    proj.close()


if __name__ == "__main__":  # allow running without pytest
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    for name, fn in (("a", test_project_layout),
                     ("b", test_import_ingest_and_dedup),
                     ("c", test_query_returns_citations),
                     ("d", test_import_and_ingest_epub),
                     ("e", test_reingest_clears_stale_pages_and_rebuilds_source),
                     ("f", test_remove_source_detaches_shared_pages_and_deletes_orphans),
                     ("g", test_lint_flags_and_refreshes_sources_whose_original_changed),
                     ("h", test_store_converts_a_wal_database),
                     ("i", test_import_and_ingest_docx),
                     ("j", test_parse_docx_returns_empty_on_corrupt_file),
                     ("k", test_import_folder_accepts_docx),
                     ("l", test_ingestion_overlaps_analysis_and_rebuilds_once_in_queue_order),
                     ("m", test_ingestion_uses_configured_worker_count),
                     ("n", test_ingestion_max_jobs_counts_successes_through_failed_source),
                     ("o", test_parallel_offline_ingestion_matches_serial_knowledge),
                     ("p", test_ingestion_cancellation_finishes_started_jobs_without_starting_more),
                     ("q", test_ingestion_retries_catalog_after_reopen_without_replaying_jobs),
                     ("r", test_ingestion_retries_early_source_before_publishing_later_source)):
        d = tmp / name
        d.mkdir(parents=True, exist_ok=True)
        fn(d)
    print("All core tests passed.")
