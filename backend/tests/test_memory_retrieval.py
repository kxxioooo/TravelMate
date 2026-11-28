"""跨会话历史检索(任务书 §4.4 / §9.1 的 B 系列)。

覆盖:分词(否定/数字)、未授权不检索、只召回自己的旧会话、不跨用户、
无关问题不召回、assistant 不作证据、排除机制、查询构造。
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.models.conversation import Conversation
from app.models.message import Message
from app.models.user import User
from app.services.memory import repository, retrieval


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def db_session(override_test_db):
    session = next(override_test_db())
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def seeded(db_session):
    """user_a 两个会话(旧/当前)+ user_b 一个高度相关的会话。"""
    user_a = User(username="a", email="a@example.com", password_hash="h")
    user_b = User(username="b", email="b@example.com", password_hash="h")
    db_session.add_all([user_a, user_b])
    db_session.commit()

    old_conv = Conversation(user_id=user_a.id, title="成都旧会话")
    cur_conv = Conversation(user_id=user_a.id, title="当前会话")
    b_conv = Conversation(user_id=user_b.id, title="B 的会话")
    db_session.add_all([old_conv, cur_conv, b_conv])
    db_session.commit()

    old_time = _utcnow() - timedelta(days=20)
    db_session.add_all(
        [
            Message(
                conversation_id=old_conv.id,
                role="user",
                content="我上次去成都想安排博物馆,预算每天300元。",
                created_at=old_time,
            ),
            Message(
                conversation_id=old_conv.id,
                role="assistant",
                content="成都有很多博物馆。",
                created_at=old_time,
            ),
            Message(
                conversation_id=cur_conv.id,
                role="user",
                content="那这次去重庆吃什么?",
                created_at=_utcnow(),
            ),
            Message(
                conversation_id=b_conv.id,
                role="user",
                content="我上次去成都也安排了博物馆,预算每天300元,特别好。",
                created_at=_utcnow(),
            ),
        ]
    )
    db_session.commit()

    return {
        "user_a": user_a,
        "user_b": user_b,
        "old_conv": old_conv,
        "cur_conv": cur_conv,
        "b_conv": b_conv,
    }


def test_tokenize_keeps_negation_and_numbers():
    tokens = retrieval.tokenize("我不吃辣,预算每天300元,去成都看博物馆")
    assert "不吃" in tokens or "不" in tokens
    assert any("300" in token for token in tokens)
    assert any("博物馆" in token for token in tokens)


def test_tokenize_keeps_english_words():
    assert "hot" in retrieval.tokenize("hot pot in Chengdu")


def test_no_retrieval_without_consent(db_session, seeded):
    """B01:没授权时绝不检索其它会话。"""
    hits = retrieval.retrieve(
        db_session, seeded["user_a"].id, seeded["cur_conv"].id, "我之前在成都去过什么博物馆?"
    )
    assert hits == []


def test_retrieves_own_past_conversation_when_enabled(db_session, seeded):
    """B02:授权后召回自己的旧会话;证据是原文片段。"""
    row = repository.get_settings_row(db_session, seeded["user_a"].id)
    row.history_enabled = True
    row.revision += 1
    db_session.commit()

    hits = retrieval.retrieve(
        db_session, seeded["user_a"].id, seeded["cur_conv"].id, "我之前在成都去过什么博物馆?"
    )
    assert hits, "应该召回旧会话"
    assert all(hit.conversation_id == seeded["old_conv"].id for hit in hits)
    assert hits[0].excerpt.startswith("我上次去成都")
    assert "300" in hits[0].excerpt


def test_never_crosses_users(db_session, seeded):
    """B03:B 用户的高度相关内容不能出现在 A 的结果里。"""
    row = repository.get_settings_row(db_session, seeded["user_a"].id)
    row.history_enabled = True
    db_session.commit()

    hits = retrieval.retrieve(
        db_session, seeded["user_a"].id, seeded["cur_conv"].id, "我之前在成都去过什么博物馆?"
    )
    assert all("特别好" not in hit.excerpt for hit in hits)


def test_unrelated_question_returns_nothing(db_session, seeded):
    """B04:「今天成都天气」不能因为共享城市名就召回旧旅行偏好。"""
    row = repository.get_settings_row(db_session, seeded["user_a"].id)
    row.history_enabled = True
    db_session.commit()

    hits = retrieval.retrieve(
        db_session, seeded["user_a"].id, seeded["cur_conv"].id, "今天成都天气怎么样?"
    )
    assert hits == []


def test_assistant_messages_are_not_evidence(db_session, seeded):
    row = repository.get_settings_row(db_session, seeded["user_a"].id)
    row.history_enabled = True
    db_session.commit()

    hits = retrieval.retrieve(
        db_session, seeded["user_a"].id, seeded["cur_conv"].id, "我之前在成都去过什么博物馆?"
    )
    assert all("成都有很多博物馆" not in hit.excerpt for hit in hits)


def test_exclusion_removes_source(db_session, seeded):
    row = repository.get_settings_row(db_session, seeded["user_a"].id)
    row.history_enabled = True
    db_session.commit()

    target = (
        db_session.query(Message)
        .filter(Message.conversation_id == seeded["old_conv"].id, Message.role == "user")
        .first()
    )
    repository.add_exclusion(db_session, seeded["user_a"].id, target.id)
    db_session.commit()

    hits = retrieval.retrieve(
        db_session, seeded["user_a"].id, seeded["cur_conv"].id, "我之前在成都去过什么博物馆?"
    )
    assert all(hit.message_id != target.id for hit in hits)


def test_build_search_query_uses_recent_turns_for_pronouns():
    query = retrieval.build_search_query(
        "这里有什么博物馆?", [{"role": "user", "content": "我在成都"}], [{"city_name": "成都"}]
    )
    assert "我在成都" in query
    assert "成都" in query


def test_rank_requires_real_token_overlap():
    """只共享一个城市名不足以进入排序结果。"""
    candidates = [
        repository.HistoryCandidate(
            message_id=1,
            conversation_id=1,
            created_at=_utcnow(),
            content="我上次去成都看博物馆",
        )
    ]
    ranked = retrieval.rank_candidates("今天成都天气", candidates)
    assert ranked == []
