"""RAG 检索链路测试(任务书《RAG》§7.1 – §7.4)。

覆盖:
- 查询分析:明确城市 / 软城市 / 时效 / 闲聊 / 行程意图;
- 分词与 BM25:能命中相关资料,不相关查询不误命中;
- RRF:融合公式与并列打破规则;
- 城市软加权:明确城市权重更高,但其它城市仍保留;
- 去重与来源多样性截断;
- 混合检索:状态、降级(无向量库时只用 BM25)、空知识库不编造。
"""

from __future__ import annotations

import pytest

from app.services.rag import lexical_index, local_retriever, query_analyzer, ranking_service
from app.services.rag.contracts import RetrievalRequest
from tests.rag_support import get_provider_and_store, make_settings, reset_rag_caches, seed_documents


@pytest.fixture
def rag_env(tmp_path):
    reset_rag_caches()
    settings = make_settings(tmp_path, collection="travelmate_knowledge_retrieval_pytest")
    yield settings
    reset_rag_caches()


@pytest.fixture
def rag_db(override_test_db):
    generator = override_test_db()
    session = next(generator)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def seeded(rag_db, rag_env):
    results = seed_documents(rag_db, rag_env)
    assert all(item.ok for item in results), [item.reason for item in results]
    return rag_db


# --------------------------------------------------------------------------- #
# 查询分析
# --------------------------------------------------------------------------- #
def test_analyze_query_extracts_explicit_city():
    analysis = query_analyzer.analyze_query(
        "成都武侯祠的历史背景",
        [{"city_name": "杭州", "adcode": "330100"}],
    )

    assert "510100" in analysis.explicit_adcodes
    assert "成都" in analysis.explicit_city_names
    # 会话绑定的杭州进软城市,而不是被丢弃
    assert "330100" in analysis.soft_adcodes
    assert analysis.needs_knowledge is True
    assert 1 <= len(analysis.candidate_queries) <= 3


def test_analyze_query_marks_freshness():
    analysis = query_analyzer.analyze_query("武侯祠今天票价多少?")
    assert analysis.needs_freshness is True
    assert analysis.intent == "realtime"


def test_analyze_query_detects_smalltalk():
    analysis = query_analyzer.analyze_query("你好")
    assert analysis.is_smalltalk is True
    assert analysis.needs_knowledge is False


def test_analyze_query_detects_itinerary_intent():
    analysis = query_analyzer.analyze_query("帮我安排成都三日行程")
    assert analysis.intent == "itinerary"
    assert analysis.needs_knowledge is True


def test_build_search_queries_is_bounded():
    analysis = query_analyzer.analyze_query("成都有什么好玩的")
    queries = query_analyzer.build_search_queries(analysis, profile_summary="喜欢博物馆")
    assert 1 <= len(queries) <= 3


# --------------------------------------------------------------------------- #
# 分词与 BM25
# --------------------------------------------------------------------------- #
def test_tokenize_removes_stopwords_and_keeps_entities():
    tokens = lexical_index.tokenize_zh_en("请问武侯祠的介绍是什么")
    assert "武侯祠" in tokens
    assert "请问" not in tokens
    assert "的" not in tokens


def test_tokenize_handles_english():
    tokens = lexical_index.tokenize_zh_en("West Lake and museum")
    assert "west" in tokens
    assert "museum" in tokens
    assert "and" not in tokens


def test_lexical_search_finds_relevant_chunk(seeded):
    hits = lexical_index.search_lexical(seeded, "武侯祠 诸葛亮", top_k=10)
    assert hits
    assert hits[0].rank == 1

    corpus = {row["chunk_id"]: row["content"] for row in _corpus(seeded)}
    assert "武侯祠" in corpus.get(hits[0].chunk_id, "") or "诸葛亮" in corpus.get(
        hits[0].chunk_id, ""
    )


def test_lexical_search_returns_nothing_for_unrelated_query(seeded):
    hits = lexical_index.search_lexical(seeded, "汽车发动机维修", top_k=10)
    assert hits == []


def test_invalidate_index_forces_rebuild(seeded):
    first = lexical_index.search_lexical(seeded, "西湖", top_k=5)
    lexical_index.invalidate_index()
    second = lexical_index.search_lexical(seeded, "西湖", top_k=5)
    assert [hit.chunk_id for hit in first] == [hit.chunk_id for hit in second]


def _corpus(session):
    from app.services.rag import knowledge_repository

    return knowledge_repository.load_published_corpus(session)


# --------------------------------------------------------------------------- #
# RRF 与排序
# --------------------------------------------------------------------------- #
def test_rrf_merge_puts_both_sided_first():
    merged = ranking_service.rrf_merge(
        [{"chunk_id": 10, "rank": 1}, {"chunk_id": 11, "rank": 2}],
        [{"chunk_id": 11, "rank": 1}, {"chunk_id": 12, "rank": 2}],
    )

    assert [item.chunk_id for item in merged] == [11, 10, 12]
    # k=60,chunk 11 在 dense rank2 + sparse rank1
    expected = 1 / (60 + 2) + 1 / (60 + 1)
    assert merged[0].rrf_score == pytest.approx(expected)


def test_rrf_merge_is_stable_on_ties():
    merged = ranking_service.rrf_merge([{"chunk_id": 5, "rank": 1}], [{"chunk_id": 3, "rank": 1}])
    # 同分按 chunk_id 升序打破并列
    assert [item.chunk_id for item in merged] == [3, 5]


def test_city_soft_boost_prefers_explicit_but_keeps_others():
    boosted = ranking_service.apply_city_soft_boost(
        [
            ranking_service.Candidate(chunk_id=1, rrf_score=0.1, meta={"city_adcodes": ["510100"]}),
            ranking_service.Candidate(chunk_id=2, rrf_score=0.1, meta={"city_adcodes": ["330100"]}),
        ],
        explicit_codes=["510100"],
        bound_codes=["330100"],
    )

    assert boosted[0].chunk_id == 1
    assert boosted[0].rrf_score > boosted[1].rrf_score
    # 非明确城市的候选仍然保留,不被过滤掉
    assert len(boosted) == 2


def test_multi_city_comparison_keeps_both_cities():
    boosted = ranking_service.apply_city_soft_boost(
        [
            ranking_service.Candidate(chunk_id=1, rrf_score=0.1, meta={"city_adcodes": ["510100"]}),
            ranking_service.Candidate(chunk_id=2, rrf_score=0.1, meta={"city_adcodes": ["500100"]}),
        ],
        explicit_codes=["510100", "500100"],
    )
    assert {item.chunk_id for item in boosted} == {1, 2}
    assert boosted[0].rrf_score == boosted[1].rrf_score


def test_deduplicate_evidence_by_hash_and_prefix():
    duplicate = "同一段内容" * 20
    result = ranking_service.deduplicate_evidence(
        [
            ranking_service.Candidate(chunk_id=1, rrf_score=0.3, meta={"content": duplicate, "content_hash": "h1"}),
            ranking_service.Candidate(chunk_id=2, rrf_score=0.2, meta={"content": duplicate, "content_hash": "h1"}),
            ranking_service.Candidate(chunk_id=3, rrf_score=0.1, meta={"content": "完全不同的内容", "content_hash": "h2"}),
        ]
    )
    assert [item.chunk_id for item in result] == [1, 3]


def test_select_context_limits_items_and_per_document():
    candidates = [
        ranking_service.Candidate(
            chunk_id=index,
            rrf_score=1 - index * 0.01,
            meta={"content": "x" * 100, "document_id": 1},
        )
        for index in range(10)
    ]
    selected = ranking_service.select_context(candidates, max_items=6, max_chars=6000)
    # 单篇文档最多贡献 3 条
    assert len(selected) == 3


def test_attach_metadata_drops_unpublished():
    merged = [
        ranking_service.Candidate(chunk_id=1, rrf_score=0.5),
        ranking_service.Candidate(chunk_id=2, rrf_score=0.4),
    ]
    attached = ranking_service.attach_metadata(merged, {1: {"content": "保留"}})
    assert [item.chunk_id for item in attached] == [1]


# --------------------------------------------------------------------------- #
# 混合检索
# --------------------------------------------------------------------------- #
def test_retrieve_local_returns_citations_ready_hits(seeded, rag_env):
    provider, store = get_provider_and_store(rag_env)
    try:
        result = local_retriever.retrieve_local(
            seeded,
            RetrievalRequest(question="武侯祠的历史背景", locale="zh-CN"),
            embedding=provider,
            vectors=store,
            index_version=provider.version,
            final_top_k=6,
        )
    finally:
        store.close()

    assert result.hits
    assert result.status in {"ok", "partial"}
    assert result.dense_ok or result.sparse_ok
    assert all(hit.source_type == "local" for hit in result.hits)
    assert all(hit.content.strip() for hit in result.hits)
    assert any("武侯祠" in hit.title for hit in result.hits)


def test_retrieve_local_falls_back_to_bm25_without_vectors(seeded, rag_env):
    provider, _store = get_provider_and_store(rag_env)

    result = local_retriever.retrieve_local(
        seeded,
        RetrievalRequest(question="武侯祠的历史背景", locale="zh-CN"),
        embedding=provider,
        vectors=None,
        index_version=provider.version,
    )

    assert result.hits
    assert result.status == "partial"
    assert result.dense_ok is False
    assert result.sparse_ok is True


def test_retrieve_local_on_empty_knowledge_base(override_test_db, rag_env):
    generator = override_test_db()
    empty_db = next(generator)
    try:
        provider, store = get_provider_and_store(rag_env)
        try:
            result = local_retriever.retrieve_local(
                empty_db,
                RetrievalRequest(question="武侯祠的历史背景", locale="zh-CN"),
                embedding=provider,
                vectors=store,
                index_version=provider.version,
            )
        finally:
            store.close()
    finally:
        empty_db.close()

    # 空知识库必须返回空证据,而不是编造
    assert result.hits == ()
    assert result.status in {"empty", "unavailable"}
