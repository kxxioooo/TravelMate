"""用户级开关的执行点回归测试(任务书 v0.3.5 §6.7 / §7 A16 / A17)。

核心目的:证明"按钮关了之后,后端真的不再调用外部能力" ——
把外部调用替换成桩并记录参数,短路失效时测试必然失败。
"""

from __future__ import annotations

import asyncio

from app.services import agent_service, agent_tools


class _Snapshot:
    """最小的开关快照(与 assistant_settings_service.FeatureSnapshot 同形)。"""

    def __init__(self, *, debate_effective: bool, web_effective: bool = False) -> None:
        self.debate_effective = debate_effective
        self.web_effective = web_effective
        self.web_search_enabled = web_effective
        self.multi_agent_debate_enabled = debate_effective


class _FakeBundle:
    items: list = []
    status = "empty"
    searched = True
    warnings: list = []
    has_realtime_facts = False


class _FakeOutcome:
    bundle = _FakeBundle()
    analysis = None
    tool_hints = ()


def _debate_settings(*, enabled: bool = True):
    return type(
        "S",
        (),
        {
            "multi_agent_debate_enabled": enabled,
            "multi_agent_providers": ["doubao", "qwen"],
            "multi_agent_timeout_seconds": 1.0,
            "multi_agent_debate_rounds": 1,
        },
    )()


# --------------------------------------------------------------------------- #
# A17:关闭辩论 → 不调用任何外部模型
# --------------------------------------------------------------------------- #
def test_debate_short_circuits_when_user_disabled(monkeypatch):
    called = {"n": 0}

    async def boom(**kwargs):
        called["n"] += 1
        raise AssertionError("用户关闭辩论时不应该调用外部模型")

    monkeypatch.setattr(
        "app.services.multi_agent_debate_service.run_multi_agent_debate", boom, raising=False
    )

    result = asyncio.run(
        agent_service._debate_answer(
            settings=_debate_settings(),
            question="成都三天怎么玩",
            baseline="原回答",
            context={"feature_snapshot": _Snapshot(debate_effective=False)},
            evidence_text="",
            locale="zh-CN",
        )
    )
    assert result == "原回答"
    assert called["n"] == 0


def test_debate_short_circuits_when_server_disabled(monkeypatch):
    called = {"n": 0}

    async def boom(**kwargs):
        called["n"] += 1
        return None

    monkeypatch.setattr(
        "app.services.multi_agent_debate_service.run_multi_agent_debate", boom, raising=False
    )

    result = asyncio.run(
        agent_service._debate_answer(
            settings=_debate_settings(enabled=False),
            question="q",
            baseline="base",
            context={"feature_snapshot": _Snapshot(debate_effective=True)},
            evidence_text="",
            locale="zh-CN",
        )
    )
    assert result == "base"
    assert called["n"] == 0


# --------------------------------------------------------------------------- #
# A16:关闭联网 → allow_web=False(即使模型传 need_latest=true)
# --------------------------------------------------------------------------- #
def _run_knowledge_tool(monkeypatch, *, web_effective: bool) -> dict:
    captured: dict = {}

    async def fake_retrieve_all(question, db, **kwargs):
        captured["allow_web"] = kwargs.get("allow_web")
        return _FakeOutcome()

    monkeypatch.setattr(
        "app.services.rag.retrieval_service.retrieve_all", fake_retrieve_all, raising=False
    )

    context = {
        "user_id": 1,
        # db 只做透传:工具在 db 为 None 时会提前返回,这里给个占位对象
        "db": object(),
        "conversation_id": 1,
        "cities": [],
        "locale": "zh-CN",
        "feature_snapshot": _Snapshot(debate_effective=True, web_effective=web_effective),
    }
    asyncio.run(
        agent_tools.search_travel_knowledge_tool(
            context, query="成都武侯祠历史", need_latest=True
        )
    )
    return captured


def test_web_disabled_passes_allow_web_false(monkeypatch):
    captured = _run_knowledge_tool(monkeypatch, web_effective=False)
    assert captured.get("allow_web") is False


def test_web_enabled_passes_allow_web_true(monkeypatch):
    captured = _run_knowledge_tool(monkeypatch, web_effective=True)
    assert captured.get("allow_web") is True
