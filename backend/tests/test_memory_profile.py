"""长期记忆抽取与画像合并(任务书 §5.2 / §5.3 / §9.1 的 C 系列)。

覆盖:临时需求不学习、长期表达抽 pending、疑问/转述/敏感信息不抽取、
确认后进画像、显式偏好优先且与推断金额分开、关闭学习后剔除推断。
"""

from datetime import datetime, timezone

import pytest

from app.models.conversation import Conversation
from app.models.message import Message
from app.models.preference import UserPreference
from app.models.user import User
from app.services.memory import extraction, profile, repository


@pytest.fixture
def db_session(override_test_db):
    session = next(override_test_db())
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def seeded(db_session):
    user = User(username="c", email="c@example.com", password_hash="h")
    db_session.add(user)
    db_session.commit()
    conv = Conversation(user_id=user.id, title="会话")
    db_session.add(conv)
    db_session.commit()
    return {"user": user, "conv": conv}


def test_temporary_budget_is_not_learned():
    """C02:「这次预算 500」是一次旅行,不是长期偏好。"""
    assert extraction.extract_candidates("这次预算500元") == []


def test_long_term_budget_is_extracted():
    candidates = extraction.extract_candidates("我通常每天300元预算")
    assert candidates and candidates[0].key == extraction.KEY_BUDGET_DAILY
    assert candidates[0].value == {"amount": 300, "currency": "CNY", "period": "day"}


def test_food_avoidance_is_extracted():
    candidates = extraction.extract_candidates("我不吃香菜")
    assert any(item.key == extraction.KEY_FOOD_AVOIDS for item in candidates)


@pytest.mark.parametrize(
    "content",
    [
        "我喜欢什么景点?",  # 疑问句
        "他说我喜欢博物馆",  # 转述
        "我一直喜欢用手机号13800138000登录",  # 敏感信息
        "我今天想吃火锅",  # 临时
    ],
)
def test_guarded_messages_are_not_extracted(content):
    assert extraction.extract_candidates(content) == []


def test_pending_until_confirmed(db_session, seeded):
    """C02 + C03:写入是 pending,确认后才进画像。"""
    message = Message(conversation_id=seeded["conv"].id, role="user", content="我通常每天300元预算")
    db_session.add(message)
    db_session.commit()

    row = repository.get_settings_row(db_session, seeded["user"].id)
    row.profile_learning_enabled = True
    db_session.commit()

    affected = extraction.process_user_message(db_session, seeded["user"].id, message.id)
    item = repository.get_item_by_key(db_session, seeded["user"].id, extraction.KEY_BUDGET_DAILY)
    assert item is not None and affected == [item.id]
    assert item.status == "pending"

    built = profile.rebuild_profile(db_session, seeded["user"].id)
    assert "amount" not in (built.profile_json or "")

    item.status = "active"
    item.confirmed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db_session.commit()

    built = profile.rebuild_profile(db_session, seeded["user"].id)
    assert "amount" in (built.profile_json or "")
    assert "CNY/day" in (built.summary or "")


def test_assistant_message_is_never_a_source(db_session, seeded):
    row = repository.get_settings_row(db_session, seeded["user"].id)
    row.profile_learning_enabled = True
    db_session.commit()

    assistant = Message(
        conversation_id=seeded["conv"].id, role="assistant", content="我通常每天300元预算"
    )
    db_session.add(assistant)
    db_session.commit()

    assert extraction.process_user_message(db_session, seeded["user"].id, assistant.id) == []


def test_explicit_preferences_outrank_and_stay_separate(db_session, seeded):
    """C04:显式偏好优先;预算档位(标签)与推断的每日金额分开保存。"""
    db_session.add(
        UserPreference(
            user_id=seeded["user"].id,
            attraction_preferences=["自然风景"],
            food_preferences=["火锅"],
            budget="普通",
            travel_pace="悠闲",
        )
    )
    db_session.commit()

    message = Message(conversation_id=seeded["conv"].id, role="user", content="我通常每天300元预算")
    db_session.add(message)
    db_session.commit()

    row = repository.get_settings_row(db_session, seeded["user"].id)
    row.profile_learning_enabled = True
    db_session.commit()
    extraction.process_user_message(db_session, seeded["user"].id, message.id)

    item = repository.get_item_by_key(db_session, seeded["user"].id, extraction.KEY_BUDGET_DAILY)
    item.status = "active"
    db_session.commit()

    built = profile.rebuild_profile(db_session, seeded["user"].id)
    text = built.profile_json or ""
    assert "自然风景" in text
    assert "budget_level" in text  # 显式档位
    assert "amount" in text  # 推断金额
    assert "悠闲" in (built.summary or "")


def test_turning_off_learning_drops_inferred_only(db_session, seeded):
    """C07:关闭学习后推断内容立即消失,显式偏好仍在。"""
    db_session.add(
        UserPreference(
            user_id=seeded["user"].id,
            attraction_preferences=["自然风景"],
            food_preferences=[],
            budget=None,
            travel_pace=None,
        )
    )
    message = Message(conversation_id=seeded["conv"].id, role="user", content="我通常每天300元预算")
    db_session.add(message)
    db_session.commit()

    row = repository.get_settings_row(db_session, seeded["user"].id)
    row.profile_learning_enabled = True
    db_session.commit()
    extraction.process_user_message(db_session, seeded["user"].id, message.id)
    item = repository.get_item_by_key(db_session, seeded["user"].id, extraction.KEY_BUDGET_DAILY)
    item.status = "active"
    db_session.commit()

    row.profile_learning_enabled = False
    row.revision += 1
    db_session.commit()

    built = profile.rebuild_profile(db_session, seeded["user"].id)
    assert "amount" not in (built.profile_json or "")
    assert "自然风景" in (built.profile_json or "")
