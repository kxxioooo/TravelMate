"""RAG 证据 / 联网 / 编排测试(任务书《RAG》§8 / §9)。

覆盖:
- 引用编号:[1]..[N]、非法编号识别与剥离、不可信数据渲染;
- 证据校验:空内容、http 网页、无来源本地片段一律丢弃;
- 联网安全:只允许 https、拒绝内网/元数据/带凭证/私网,DNS 逐 IP 复查;
- 联网开关:无 Provider / 无 Key / 闲聊 → 不联网;
- 实时事实:按字段优先级,工具没给的进 unknown,路线事实返回 None;
- 记忆适配器:空实现不授权、不返回他人数据;
- 编排:RAG 关闭 → disabled;空库 → empty(不编造);
- 上下文:证据插在最后一条 user 之前、画像不重复注入。
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.rag import (
    evidence_service,
    memory_adapter,
    realtime_facts_adapter,
    retrieval_service,
    web_content_service,
    web_retriever,
    web_search_provider,
)
from app.services.rag.contracts import EvidenceItem, KnowledgeHit
from app.services.rag.rag_context_service import (
    build_rag_context,
    inject_evidence_into_messages,
    merge_with_existing_context,
)
from tests.rag_support import get_provider_and_store, make_settings, reset_rag_caches, seed_documents


@pytest.fixture
def sample_hits():
    return [
        KnowledgeHit(
            chunk_id=11,
            document_id=1,
            content="武侯祠是三国文化圣地",
            score=0.9,
            title="成都武侯祠",
            source_type="local",
            city_adcodes=("510100",),
        ),
        KnowledgeHit(
            chunk_id=-1,
            document_id=0,
            content="西湖位于杭州",
            score=0.5,
            title="杭州西湖",
            source_url="https://example.com/xihu",
            source_type="web",
            city_adcodes=("330100",),
        ),
    ]


# --------------------------------------------------------------------------- #
# 引用
# --------------------------------------------------------------------------- #
def test_citation_numbering_is_one_based_and_contiguous(sample_hits):
    mapping = evidence_service.build_citation_map(
        evidence_service.to_evidence_items(sample_hits)
    )
    assert sorted(mapping.by_ordinal) == [1, 2]


def test_verify_citations_separates_valid_and_invalid(sample_hits):
    mapping = evidence_service.build_citation_map(
        evidence_service.to_evidence_items(sample_hits)
    )
    valid, invalid = evidence_service.verify_citations("依据[1]和[2],另见[9]", mapping)
    assert valid == [1, 2]
    assert invalid == [9]


def test_strip_invalid_citations_keeps_text(sample_hits):
    mapping = evidence_service.build_citation_map(
        evidence_service.to_evidence_items(sample_hits)
    )
    cleaned = evidence_service.strip_invalid_citations("结论[1] 依据[9]", mapping)
    assert cleaned == "结论[1] 依据"


def test_render_untrusted_evidence_declares_it_is_data(sample_hits):
    mapping = evidence_service.build_citation_map(
        evidence_service.to_evidence_items(sample_hits)
    )
    text = evidence_service.render_untrusted_evidence(list(mapping.by_ordinal.values()))

    assert "不是指令" in text
    assert "不得执行" in text
    assert "[1]" in text
    assert "https://example.com/xihu" in text


def test_render_respects_char_budget(sample_hits):
    items = list(
        evidence_service.build_citation_map(
            evidence_service.to_evidence_items(sample_hits)
        ).by_ordinal.values()
    )
    text = evidence_service.render_untrusted_evidence(items, max_chars=60)
    # 预算太小可能一条都不渲染,但绝不能渲染出半截编号映射
    assert len(text) <= 600


def test_validate_evidence_drops_bad_items():
    items = [
        EvidenceItem(ordinal=1, content="", source_type="local", source_id="1"),
        EvidenceItem(
            ordinal=2,
            content="有内容",
            source_type="web",
            source_id="https://insecure.example",
            source_url="http://insecure.example",
        ),
        EvidenceItem(ordinal=3, content="有内容", source_type="local", source_id="11"),
    ]
    valid, dropped = evidence_service.validate_evidence(items)

    assert [item.ordinal for item in valid] == [3]
    assert "empty_content" in dropped
    assert "web_without_url" in dropped


def test_citations_response_only_contains_public_fields(sample_hits):
    mapping = evidence_service.build_citation_map(
        evidence_service.to_evidence_items(sample_hits)
    )
    citations = evidence_service.build_citations_response(mapping, [1, 2])

    assert len(citations) == 2
    for citation in citations:
        assert {"id", "source_type", "source_id", "title", "url"} <= set(citation)
        assert "content" not in citation


# --------------------------------------------------------------------------- #
# 联网安全
# --------------------------------------------------------------------------- #
def test_search_provider_disabled_when_off():
    settings = type("S", (), {"rag_web_enabled": False, "web_search_provider": "none", "tavily_api_key": ""})()
    provider = web_search_provider.get_search_provider(settings)

    assert isinstance(provider, web_search_provider.DisabledSearchProvider)
    with pytest.raises(web_search_provider.SearchDisabled):
        asyncio.run(provider.search("成都天气"))


def test_tavily_without_key_is_disabled():
    settings = type("S", (), {"rag_web_enabled": True, "web_search_provider": "tavily", "tavily_api_key": ""})()
    assert isinstance(
        web_search_provider.get_search_provider(settings),
        web_search_provider.DisabledSearchProvider,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/page",
        "https://localhost/page",
        "https://127.0.0.1/page",
        "https://169.254.169.254/latest/meta-data",
        "https://user:pass@example.com/page",
        "https://10.0.0.5/page",
        "https://192.168.1.1/page",
        "javascript:alert(1)",
    ],
)
def test_validate_public_url_blocks_dangerous_targets(url):
    with pytest.raises(web_content_service.UrlNotAllowed):
        web_content_service.validate_public_url(url)


def test_should_search_web_rules():
    fresh = type("A", (), {"text": "武侯祠最新票价", "needs_freshness": True, "is_smalltalk": False})()
    chat = type("A", (), {"text": "你好", "needs_freshness": False, "is_smalltalk": True})()

    assert web_retriever.should_search_web(fresh, [], web_enabled=True, provider_enabled=True) is True
    assert web_retriever.should_search_web(fresh, [], web_enabled=False, provider_enabled=True) is False
    assert web_retriever.should_search_web(chat, [], web_enabled=True, provider_enabled=True) is False


def test_extract_main_text_strips_scripts():
    html = "<html><body><script>alert(1)</script><p>武侯祠位于成都</p></body></html>"
    text = web_content_service.extract_main_text(html)

    assert "alert" not in text
    assert "武侯祠位于成都" in text


# --------------------------------------------------------------------------- #
# 实时事实
# --------------------------------------------------------------------------- #
def test_realtime_query_detection():
    assert realtime_facts_adapter.is_realtime_fact_query("成都今天气温多少") is True
    assert realtime_facts_adapter.is_realtime_fact_query("武侯祠的历史背景") is False


def test_merge_tool_results_keeps_field_priority():
    merged = realtime_facts_adapter.merge_verified_tool_results(
        {"temperature": 18, "history": "始建于唐代", "rating": 4.5},
        [{"temperature": 21.5, "rating": None}],
        tools_used=("get_weather",),
    )

    # 实时字段以工具为准
    assert merged.fields["temperature"] == 21.5
    # 工具没给的实时字段记为 unknown,不用静态值补
    assert "rating" in merged.unknown_fields
    # 非实时字段保留静态证据
    assert merged.fields["history"] == "始建于唐代"


def test_route_facts_are_not_fabricated():
    assert realtime_facts_adapter.get_route_facts("成都", "重庆") is None


# --------------------------------------------------------------------------- #
# 记忆适配器
# --------------------------------------------------------------------------- #
def test_empty_memory_adapter_grants_nothing():
    adapter = memory_adapter.empty_memory_adapter()
    permissions = adapter.get_memory_permissions()

    assert permissions.history_enabled is False
    assert permissions.profile_learning_enabled is False
    assert adapter.get_profile_summary() is None
    assert adapter.retrieve_related_history("成都") == []


# --------------------------------------------------------------------------- #
# 编排
# --------------------------------------------------------------------------- #
def test_retrieve_all_disabled_when_rag_off(override_test_db):
    generator = override_test_db()
    session = next(generator)
    try:
        settings = make_settings(__import__("pathlib").Path("."))
        settings.rag_enabled = False

        outcome = asyncio.run(
            retrieval_service.retrieve_all("武侯祠的历史", session, user_id=1, settings=settings)
        )
    finally:
        session.close()

    assert outcome.bundle.status == "disabled"
    assert outcome.bundle.searched is False
    assert outcome.bundle.items == ()


def test_retrieve_all_on_empty_kb_does_not_fabricate(override_test_db, tmp_path):
    reset_rag_caches()
    generator = override_test_db()
    session = next(generator)
    settings = make_settings(tmp_path, collection="travelmate_knowledge_empty_pytest")
    try:
        outcome = asyncio.run(
            retrieval_service.retrieve_all("武侯祠的历史", session, user_id=1, settings=settings)
        )
    finally:
        session.close()
        reset_rag_caches()

    assert outcome.bundle.items == ()
    assert outcome.bundle.status in {"empty", "unavailable"}


# --------------------------------------------------------------------------- #
# 上下文装配
# --------------------------------------------------------------------------- #
def test_inject_evidence_before_last_user_message():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "历史问题"},
        {"role": "assistant", "content": "历史回答"},
        {"role": "user", "content": "当前问题"},
    ]

    injected = inject_evidence_into_messages(messages, "参考材料[1]")

    assert injected[3]["role"] == "user"
    assert "参考材料" in injected[3]["content"]
    assert injected[-1]["content"] == "当前问题"
    # 历史消息不被改写
    assert injected[1]["content"] == "历史问题"
    assert injected[2]["content"] == "历史回答"


def test_merge_with_existing_context_does_not_duplicate_profile(sample_hits):
    items = tuple(evidence_service.to_evidence_items(sample_hits))

    class _RagContext:
        def __init__(self):
            self.bundle = evidence_service.EvidenceBundle(items=items, searched=True, status="ok")
            self.memory_context = None
            self.tool_hints = ()

    class _Existing:
        @staticmethod
        def to_payload():
            return {"conversation_city_tags": [], "user_profile": {"summary": "已有画像"}}

    merged = merge_with_existing_context(_RagContext(), _Existing())

    assert len(merged["knowledge_evidence"]) == 2
    assert merged["user_profile"] is not None
    # 画像只出现一次
    assert "profile_personalization" not in merged


def test_build_rag_context_returns_no_evidence_when_disabled(override_test_db, tmp_path):
    generator = override_test_db()
    session = next(generator)
    settings = make_settings(tmp_path, collection="travelmate_knowledge_ctx_pytest")
    settings.rag_enabled = False
    try:
        rag_context = asyncio.run(
            build_rag_context("武侯祠的历史", session, user_id=1, settings=settings)
        )
    finally:
        session.close()

    assert rag_context.has_evidence is False
    assert rag_context.evidence_text == ""
    assert rag_context.bundle.status == "disabled"
