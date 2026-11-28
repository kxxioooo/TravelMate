"""RAG 入库链路测试(任务书《RAG》§6.2 / §6.3 / §6.4 / §6.7 / §6.8)。

覆盖:
- 格式判定拒绝未知/伪装/空文件,路径不许越出种子目录;
- md 加载后标题**不进正文**(避免"只有标题的 chunk");
- 清洗链、SHA256、去样板;
- 分块:编号连续、带章节路径、没有只有标题的块;
- 入库:发布、片段 ready、向量数量一致;
- 去重、下线(先 archive 再删向量)、未就绪不许发布。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_document import KnowledgeDocument
from app.services.rag import document_cleaner, document_loader
from app.services.rag import knowledge_repository as repo
from app.services.rag.chunking_service import build_chunks
from app.services.rag.indexing_service import ingest_file, remove_document
from tests.rag_support import (
    SEED_DIR,
    TEST_CHUNK_OVERLAP,
    TEST_CHUNK_SIZE,
    get_provider_and_store,
    make_settings,
    reset_rag_caches,
    seed_documents,
)


@pytest.fixture
def rag_env(tmp_path):
    reset_rag_caches()
    settings = make_settings(tmp_path)
    yield settings
    reset_rag_caches()


@pytest.fixture
def rag_db(override_test_db):
    """与 API 测试共用同一个内存库 engine 的新 session。"""
    generator = override_test_db()
    session = next(generator)
    try:
        yield session
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 加载
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name", ["note.exe", "note", "note.docx.zip", "note.csv"])
def test_detect_rejects_unsupported_extension(name):
    with pytest.raises(document_loader.DocumentLoadError):
        document_loader.detect_document_format(SEED_DIR / name)


def test_detect_rejects_masqueraded_pdf(tmp_path):
    fake = tmp_path / "fake.pdf"
    fake.write_text("这不是 PDF", encoding="utf-8")
    with pytest.raises(document_loader.DocumentLoadError):
        document_loader.detect_document_format(fake)


def test_path_must_stay_inside_seed_root():
    with pytest.raises(document_loader.DocumentLoadError):
        document_loader.resolve_under_seed_root("../../../../etc/passwd")
    with pytest.raises(document_loader.DocumentLoadError):
        document_loader.resolve_under_seed_root("C:/Windows/win.ini")


def test_load_markdown_keeps_heading_out_of_body():
    meta = document_loader.validate_source_metadata({"title": "成都武侯祠"})
    loaded = document_loader.load_document("wuhouci.md", meta)

    assert loaded.doc_format == "md"
    assert len(loaded.sections) >= 5

    # 标题只出现在 heading 里,正文不应该以 "#" 开头
    for section in loaded.sections:
        assert section.heading
        assert not section.text.lstrip().startswith("#")


def test_validate_source_metadata_rejects_bad_values():
    with pytest.raises(document_loader.DocumentLoadError):
        document_loader.validate_source_metadata({"title": ""})

    with pytest.raises(document_loader.DocumentLoadError):
        document_loader.validate_source_metadata(
            {"title": "x", "source_url": "ftp://example.com/doc"}
        )

    meta = document_loader.validate_source_metadata(
        {"title": "x", "city_adcodes": ["510100", "not-a-code"]}
    )
    # 非数字 adcode 被过滤掉,不静默改成别的值
    assert meta.city_adcodes == ("510100",)


# --------------------------------------------------------------------------- #
# 清洗
# --------------------------------------------------------------------------- #
def test_cleaner_strips_repeated_boilerplate():
    text = "页眉\n正文第一段\n页眉\n正文第二段\n页眉\n正文第三段"
    cleaned = document_cleaner.strip_boilerplate(text)
    assert "页眉" not in cleaned
    assert "正文第一段" in cleaned and "正文第三段" in cleaned


def test_cleaner_removes_scripts_but_keeps_content():
    raw = "<script>alert(1)</script><p>武侯祠位于成都</p>"
    cleaned = document_cleaner.sanitize_untrusted_text(raw)
    assert "alert" not in cleaned
    assert "武侯祠位于成都" in cleaned


def test_sha256_is_stable_and_sensitive():
    one = document_cleaner.calculate_sha256("武侯祠")
    two = document_cleaner.calculate_sha256("武侯祠")
    other = document_cleaner.calculate_sha256("武侯祠 ")
    assert one == two
    assert one != other
    assert len(one) == 64


# --------------------------------------------------------------------------- #
# 分块
# --------------------------------------------------------------------------- #
def test_chunks_are_continuous_and_never_heading_only():
    meta = document_loader.validate_source_metadata({"title": "成都武侯祠", "category": "history"})
    loaded = document_loader.load_document("wuhouci.md", meta)
    chunks = build_chunks(loaded, chunk_size=TEST_CHUNK_SIZE, chunk_overlap=TEST_CHUNK_OVERLAP)

    assert chunks
    assert [chunk.chunk_index for chunk in chunks] == list(range(len(chunks)))
    for chunk in chunks:
        assert chunk.content.strip()
        assert not chunk.content.lstrip().startswith("#"), chunk.content[:30]
        assert chunk.heading_path
        assert len(chunk.content_hash) == 64


def test_build_splitter_rejects_invalid_overlap():
    from app.services.rag.chunking_service import ChunkingError, build_splitter

    with pytest.raises(ChunkingError):
        build_splitter(chunk_size=100, chunk_overlap=100)
    with pytest.raises(ChunkingError):
        build_splitter(chunk_size=0, chunk_overlap=0)


# --------------------------------------------------------------------------- #
# 入库
# --------------------------------------------------------------------------- #
def test_seed_ingestion_publishes_documents(rag_db, rag_env):
    results = seed_documents(rag_db, rag_env)

    assert len(results) == 2
    assert all(item.ok and not item.skipped for item in results), [item.reason for item in results]
    assert all(item.chunk_count > 0 for item in results)

    documents = list(rag_db.scalars(select(KnowledgeDocument)))
    assert len(documents) == 2
    assert all(document.status == "published" for document in documents)
    assert all(document.index_version for document in documents)

    chunks = list(rag_db.scalars(select(KnowledgeChunk)))
    assert chunks
    assert all(chunk.index_status == "ready" for chunk in chunks)
    assert all(chunk.vector_id for chunk in chunks)

    _provider, store = get_provider_and_store(rag_env)
    try:
        assert store.count() == len(chunks)
    finally:
        store.close()


def test_duplicate_ingestion_is_skipped(rag_db, rag_env):
    seed_documents(rag_db, rag_env)
    before = len(list(rag_db.scalars(select(KnowledgeDocument))))

    again = seed_documents(rag_db, rag_env)
    assert all(item.skipped for item in again), [item.reason for item in again]
    assert len(list(rag_db.scalars(select(KnowledgeDocument)))) == before


def test_remove_document_archives_before_deleting_vectors(rag_db, rag_env):
    seed_documents(rag_db, rag_env)
    document = rag_db.scalar(select(KnowledgeDocument))
    assert document is not None

    _provider, store = get_provider_and_store(rag_env)
    try:
        before = store.count()
        assert remove_document(rag_db, document.id, vectors=store) is True

        rag_db.expire_all()
        archived = rag_db.get(KnowledgeDocument, document.id)
        assert archived.status == "archived"
        assert store.count() < before
    finally:
        store.close()

    # 归档后其片段不再能作为证据被回查
    chunk_ids = [chunk.id for chunk in rag_db.scalars(
        select(KnowledgeChunk).where(KnowledgeChunk.document_id == document.id)
    )]
    assert repo.get_published_chunks_by_ids(rag_db, chunk_ids) == []


def test_publish_requires_all_chunks_ready(rag_db, rag_env):
    """片段还在 pending 时绝不允许发布(不允许"半成品上线")。"""
    from app.services.rag.chunking_service import ChunkDraft

    _provider, store = get_provider_and_store(rag_env)
    try:
        document = repo.create_document(
            rag_db,
            document_loader.validate_source_metadata({"title": "临时文档"}),
            "正文",
            document_cleaner.calculate_sha256("正文"),
        )
        rag_db.commit()

        draft = ChunkDraft(
            chunk_index=0,
            content="这是一段还没有生成向量的正文",
            content_hash=document_cleaner.calculate_sha256("这是一段还没有生成向量的正文"),
        )
        repo.replace_document_chunks(rag_db, document.id, [draft], "v-test")
        rag_db.commit()

        with pytest.raises(ValueError):
            repo.publish_document(rag_db, document.id)
    finally:
        store.close()


def test_ingest_file_reports_failure_without_publishing(rag_db, rag_env):
    """文件不存在时必须失败,且绝不留下 published 文档。"""
    _provider, store = get_provider_and_store(rag_env)
    try:
        result = ingest_file(
            rag_db,
            "missing-file.md",
            {"title": "不存在", "approved": True},
            embedding=_provider,
            vectors=store,
        )
        assert result.ok is False
        assert result.reason
        # 不允许把失败文档标记成 published
        assert (
            rag_db.scalar(
                select(KnowledgeDocument).where(KnowledgeDocument.status == "published")
            )
            is None
        )
    finally:
        store.close()


def test_unapproved_document_is_skipped_not_published(rag_db, rag_env):
    """导入指南:未审核(approved != true)的资料不得自动发布。"""
    _provider, store = get_provider_and_store(rag_env)
    try:
        result = ingest_file(
            rag_db,
            "wuhouci.md",
            {"title": "成都武侯祠(未审核)"},  # 没有 approved
            embedding=_provider,
            vectors=store,
        )
        assert result.ok is True
        assert result.skipped is True
        assert result.reason == "not_approved"
        # 一行都没写进去
        assert rag_db.scalar(select(KnowledgeDocument)) is None
        assert store.count() == 0
    finally:
        store.close()


@pytest.mark.parametrize("value", [False, None, "", "false", "no", 0])
def test_approval_requires_explicit_true(rag_db, rag_env, value):
    """只有明确 true(或 "true"/"yes"/"1")才算通过审核。"""
    _provider, store = get_provider_and_store(rag_env)
    try:
        result = ingest_file(
            rag_db,
            "wuhouci.md",
            {"title": "未通过审核的文档", "approved": value},
            embedding=_provider,
            vectors=store,
        )
        assert result.skipped is True and result.reason == "not_approved"
    finally:
        store.close()


def test_province_level_adcode_is_normalized(rag_db, rag_env):
    """省级 adcode 归一成城市级(北京 110000 -> 110100)。"""
    from app.services.rag.document_loader import validate_source_metadata

    meta = validate_source_metadata(
        {"title": "故宫", "city_adcodes": ["110000"], "approved": True}
    )
    assert meta.city_adcodes == ("110100",)
