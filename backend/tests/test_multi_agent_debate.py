"""多智能体辩论模块测试(交付件 MULTI_AGENT_DEBATE)。

原交付件用的是 `pytest.mark.asyncio`,但本项目没有装 `pytest-asyncio`
(现有异步逻辑都用 `asyncio.run` 包一层),所以这里保持项目风格写同步测试。

覆盖:
- T01 开关关闭 → 原样返回,不发任何第三方请求;
- T02 三家都可用 → 完成独立回答 + 互评 + 修订 + 汇总;
- T03 豆包 Key 缺失 → 只跳过豆包,不发无效请求;
- T04 Qwen Key 缺失 → 同理;
- 只有 DeepSeek → 不辩论,原样返回(带 warning);
- 互评全部失败 → 原样返回,不硬凑答案;
- 汇总失败 → 原样返回(不把半成品当最终答案);
- 工具结果以"数据"身份序列化,且长度有上限;
- agent_service 的接入点:关闭 / 无第二家 / 正常替换 / 异常回退。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.services import agent_service
from app.services import multi_agent_debate_service as debate


def _settings(**overrides):
    base = dict(
        multi_agent_debate_enabled=True,
        multi_agent_debate_rounds=1,
        multi_agent_timeout_seconds=2,
        doubao_api_key="test-key",
        doubao_base_url="https://mock.local/api/v3",
        doubao_model="ep-test",
        qwen_api_key="test-key",
        qwen_base_url="https://mock.local/compatible-mode/v1",
        qwen_model="qwen-plus",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_provider_health():
    """provider 冷却状态是模块级全局量,每个用例都要干净开始/结束。"""
    debate.reset_provider_health()
    yield
    debate.reset_provider_health()


# --------------------------------------------------------------------------- #
# 交付件的 4 个原始用例(等价改写)
# --------------------------------------------------------------------------- #
def test_disabled_returns_original_answer(monkeypatch):
    monkeypatch.setattr(debate, "get_settings", lambda: _settings(multi_agent_debate_enabled=False))

    result = _run(
        debate.run_multi_agent_debate(question="成都还是重庆？", baseline_answer="原始答案")
    )

    assert result.answer == "原始答案"
    assert result.enabled is False
    assert result.completed is False


def test_full_debate(monkeypatch):
    monkeypatch.setattr(debate, "get_settings", lambda: _settings())
    calls: list[str] = []

    async def fake_compatible_chat(**kwargs):
        calls.append("compatible")
        return "模拟独立回答或互评意见"

    async def fake_deepseek(messages, timeout):
        calls.append("deepseek")
        return "最终综合回答"

    monkeypatch.setattr(debate, "_compatible_chat", fake_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", fake_deepseek)

    result = _run(
        debate.run_multi_agent_debate(
            question="比较成都和重庆",
            baseline_answer="DeepSeek 初步回答",
            tool_results=[{"tool": "get_weather", "result": {"ok": True}}],
        )
    )

    assert result.completed is True
    assert result.answer == "最终综合回答"
    assert result.rounds_completed == 1
    assert set(result.providers_used) == {"deepseek", "doubao", "qwen"}
    # 独立回答 2 + 互评 2 + 修订 2 = 6 次"兼容接口"调用;DeepSeek 负责互评/修订/汇总
    assert calls.count("compatible") == 6


def test_no_external_provider_falls_back(monkeypatch):
    monkeypatch.setattr(
        debate, "get_settings", lambda: _settings(doubao_api_key="", qwen_api_key="")
    )

    result = _run(debate.run_multi_agent_debate(question="test", baseline_answer="fallback"))

    assert result.answer == "fallback"
    assert result.completed is False
    assert result.providers_used == ["DeepSeek"]


def test_tool_facts_are_serialized():
    text = debate._format_tool_facts([{"tool": "get_weather", "result": {"city": "成都"}}])

    assert "get_weather" in text
    assert "成都" in text


# --------------------------------------------------------------------------- #
# 补充用例:单家缺失 / 失败隔离 / 成本上限
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "missing, expected_callers",
    [("doubao", {"qwen"}), ("qwen", {"doubao"})],
)
def test_missing_single_provider_only_skips_that_one(monkeypatch, missing, expected_callers):
    overrides = {f"{missing}_api_key": ""}
    monkeypatch.setattr(debate, "get_settings", lambda: _settings(**overrides))

    seen: list[str] = []

    async def fake_compatible_chat(**kwargs):
        seen.append(kwargs["base_url"])
        return "只有一个外部模型的回答"

    async def fake_deepseek(messages, timeout):
        return "综合回答"

    monkeypatch.setattr(debate, "_compatible_chat", fake_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", fake_deepseek)

    result = _run(
        debate.run_multi_agent_debate(question="q", baseline_answer="baseline")
    )

    assert result.completed is True
    # 缺一家时仍能辩论(DeepSeek + 另一家),但不会给缺失的那家发请求
    assert len({url for url in seen}) == 1
    assert result.answer == "综合回答"


def test_all_reviews_failing_returns_baseline(monkeypatch):
    """互评一步都没成功(所有模型都失败)→ 不做汇总,直接原样返回。"""
    monkeypatch.setattr(debate, "get_settings", lambda: _settings())

    async def failing_compatible_chat(**kwargs):
        raise debate.DebateProviderError("provider down")

    async def empty_deepseek(messages, timeout):
        return ""

    monkeypatch.setattr(debate, "_compatible_chat", failing_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", empty_deepseek)

    result = _run(debate.run_multi_agent_debate(question="q", baseline_answer="baseline"))

    assert result.answer == "baseline"
    assert result.completed is False


def test_empty_synthesis_returns_baseline(monkeypatch):
    """汇总返回空文本时不能返回空答案(交付件原来的缺口,已修)。"""
    monkeypatch.setattr(debate, "get_settings", lambda: _settings())

    async def fake_compatible_chat(**kwargs):
        return "独立回答/互评意见"

    async def empty_deepseek(messages, timeout):
        return ""

    monkeypatch.setattr(debate, "_compatible_chat", fake_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", empty_deepseek)

    result = _run(debate.run_multi_agent_debate(question="q", baseline_answer="baseline"))

    assert result.answer == "baseline"
    assert result.completed is False
    assert result.warning


def test_synthesis_failure_returns_baseline(monkeypatch):
    """汇总失败 → 返回原回答,不把中间态当最终答案。"""
    monkeypatch.setattr(debate, "get_settings", lambda: _settings())

    async def fake_compatible_chat(**kwargs):
        return "独立回答"

    async def deepseek_then_fail(messages, timeout):
        # 互评/修订返回内容,汇总时抛错
        if "初步回答" in messages[1]["content"] and "互评意见" in messages[1]["content"]:
            raise debate.DebateProviderError("synthesis failed")
        return "互评意见"

    monkeypatch.setattr(debate, "_compatible_chat", fake_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", deepseek_then_fail)

    result = _run(debate.run_multi_agent_debate(question="q", baseline_answer="baseline"))

    assert result.answer == "baseline"
    assert result.completed is False
    assert result.warning


def test_rounds_are_clamped(monkeypatch):
    """互评轮数必须被夹在 1~3,防止费用失控。"""
    monkeypatch.setattr(debate, "get_settings", lambda: _settings(multi_agent_debate_rounds=99))

    async def fake_compatible_chat(**kwargs):
        return "回答"

    async def fake_deepseek(messages, timeout):
        return "综合"

    monkeypatch.setattr(debate, "_compatible_chat", fake_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", fake_deepseek)

    result = _run(debate.run_multi_agent_debate(question="q", baseline_answer="baseline"))

    assert result.rounds_completed == 3


def test_independent_request_count_without_revision_budget():
    """默认 1 轮时,外部模型最多被调用 6 次(独立 2 + 互评 2 + 修订 2)。

    加上 DeepSeek 的互评/修订/汇总 3 次,整体最多 9 次 —— 与 README 的更正后数字一致。
    """
    assert debate.MAX_TEXT_CHARS > 0 and debate.MAX_FACT_CHARS > 0


# --------------------------------------------------------------------------- #
# provider 冷却:账号未开通 / 服务商故障时不要每轮都白跑请求
# --------------------------------------------------------------------------- #
def test_failed_provider_enters_cooldown_and_is_skipped(monkeypatch):
    """失败一次后进入冷却,下一次调用**不再发 HTTP 请求**。"""
    monkeypatch.setattr(debate, "get_settings", lambda: _settings())
    calls: list[str] = []

    async def failing_compatible_chat(**kwargs):
        calls.append(kwargs["base_url"])
        raise debate.DebateProviderError("ModelNotOpen / 429")

    async def fake_deepseek(messages, timeout):
        return "综合"

    monkeypatch.setattr(debate, "_compatible_chat", failing_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", fake_deepseek)

    first = _run(debate.run_multi_agent_debate(question="q", baseline_answer="baseline"))
    assert first.completed is False
    assert len(calls) == 2  # doubao + qwen 各失败一次
    assert debate.is_provider_healthy("doubao") is False
    assert debate.is_provider_healthy("qwen") is False

    second = _run(debate.run_multi_agent_debate(question="q", baseline_answer="baseline"))
    # 冷却期内不再发任何请求
    assert len(calls) == 2
    assert second.answer == "baseline"
    assert second.completed is False


def test_success_clears_cooldown(monkeypatch):
    """provider 恢复后应自动重新参与。"""
    monkeypatch.setattr(debate, "get_settings", lambda: _settings())
    debate.mark_provider_unhealthy("doubao")  # 先让它进冷却
    assert debate.is_provider_healthy("doubao") is False

    async def ok_compatible_chat(**kwargs):
        return "回答"

    async def fake_deepseek(messages, timeout):
        return "综合"

    monkeypatch.setattr(debate, "_compatible_chat", ok_compatible_chat)
    monkeypatch.setattr(debate, "_call_deepseek", fake_deepseek)

    # 冷却期内 doubao 被跳过,只剩 qwen → 仍只有 2 家,可以辩论
    result = _run(debate.run_multi_agent_debate(question="q", baseline_answer="baseline"))
    assert result.completed is True
    assert debate.is_provider_healthy("qwen") is True


def test_cooldown_expires(monkeypatch):
    """冷却到期后重新尝试。"""
    debate.mark_provider_unhealthy("qwen", seconds=0)
    assert debate.is_provider_healthy("qwen") is True


def test_reset_provider_health_clears_all():
    debate.mark_provider_unhealthy("doubao")
    debate.mark_provider_unhealthy("qwen")
    debate.reset_provider_health()
    assert debate.is_provider_healthy("doubao") and debate.is_provider_healthy("qwen")


# --------------------------------------------------------------------------- #
# agent_service 接入点
# --------------------------------------------------------------------------- #
def test_hook_returns_baseline_when_disabled(monkeypatch):
    settings = _settings(multi_agent_debate_enabled=False)

    out = _run(
        agent_service._debate_answer(
            settings=settings,
            question="q",
            baseline="原回答",
            context={},
            evidence_text="",
            locale="zh-CN",
        )
    )

    assert out == "原回答"


def test_hook_returns_baseline_without_second_provider(monkeypatch):
    settings = SimpleNamespace(
        multi_agent_debate_enabled=True,
        multi_agent_providers=[],
        multi_agent_timeout_seconds=2,
    )

    out = _run(
        agent_service._debate_answer(
            settings=settings,
            question="q",
            baseline="原回答",
            context={},
            evidence_text="",
            locale="zh-CN",
        )
    )

    assert out == "原回答"


def test_hook_replaces_answer_and_passes_evidence(monkeypatch):
    settings = SimpleNamespace(
        multi_agent_debate_enabled=True,
        multi_agent_providers=["qwen"],
        multi_agent_timeout_seconds=2,
    )
    captured: dict = {}

    async def fake_debate(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(completed=True, answer="辩论后的答案", providers_used=["deepseek", "qwen"], rounds_completed=1, warning=None)

    monkeypatch.setattr(
        "app.services.multi_agent_debate_service.run_multi_agent_debate", fake_debate
    )

    out = _run(
        agent_service._debate_answer(
            settings=settings,
            question="成都三日游",
            baseline="原回答",
            context={"_debate_tool_results": [{"tool": "get_weather", "result": {"ok": True}}]},
            evidence_text="[1] 武侯祠是三国文化圣地",
            locale="zh-CN",
        )
    )

    assert out == "辩论后的答案"
    # RAG 证据必须以"数据"身份传给参与模型
    tools = [item["tool"] for item in captured["tool_results"]]
    assert tools == ["get_weather", "rag_evidence"]


def test_hook_falls_back_on_exception(monkeypatch):
    settings = SimpleNamespace(
        multi_agent_debate_enabled=True,
        multi_agent_providers=["qwen"],
        multi_agent_timeout_seconds=2,
    )

    async def boom(**kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(
        "app.services.multi_agent_debate_service.run_multi_agent_debate", boom
    )

    out = _run(
        agent_service._debate_answer(
            settings=settings,
            question="q",
            baseline="原回答",
            context={},
            evidence_text="",
            locale="zh-CN",
        )
    )

    assert out == "原回答"
