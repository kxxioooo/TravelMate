# Integration patch notes

本次 GitHub 连接对 `kxxioooo/TravelMate` 的仓库写操作返回 403（Resource not accessible by integration），因此不能替你直接推送代码。请把服务文件复制到本地仓库后按此说明集成。

1. 把 `backend/app/services/multi_agent_debate_service.py` 复制到原仓库相同路径。
2. 在 `backend/app/core/config.py` 的 `Settings` 中增加：

```python
    multi_agent_debate_enabled: bool = False
    doubao_api_key: str = ""
    doubao_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    doubao_model: str = ""
    qwen_api_key: str = ""
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_model: str = "qwen-plus"
    multi_agent_debate_rounds: int = 1
    multi_agent_timeout_seconds: float = 45.0
```

3. 在 `backend/app/services/agent_service.py` 的 `run_tool_loop()` 中找到工具执行：

```python
result = await agent_tools.execute_tool(tool_call["name"], arguments, context)
```

紧接着增加：

```python
            if isinstance(context, dict):
                context.setdefault("_debate_tool_results", []).append({
                    "tool": tool_call["name"],
                    "result": result,
                })
```

4. 在 `handle_user_message()` 找到：

```python
final_text, activities = await run_tool_loop(messages, context)
```

在它之后、原有 assistant 消息保存之前插入：

```python
        if bool(getattr(settings, "multi_agent_debate_enabled", False)):
            try:
                from app.services.multi_agent_debate_service import run_multi_agent_debate
                debate_result = await run_multi_agent_debate(
                    question=content,
                    baseline_answer=final_text,
                    tool_results=context.get("_debate_tool_results", []),
                    locale=locale,
                )
                if debate_result.completed and debate_result.answer.strip():
                    final_text = debate_result.answer.strip()
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning(
                    "multi-agent debate skipped: %s", type(exc).__name__
                )
```

5. 在项目根目录 `.env` 配置：

```dotenv
MULTI_AGENT_DEBATE_ENABLED=true
DOUBAO_API_KEY=
DOUBAO_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
DOUBAO_MODEL=
QWEN_API_KEY=
QWEN_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
QWEN_MODEL=qwen-plus
MULTI_AGENT_DEBATE_ROUNDS=1
MULTI_AGENT_TIMEOUT_SECONDS=45
```

原有 `DEEPSEEK_API_KEY` 不要重复配置。

6. 先用 `MULTI_AGENT_DEBATE_ENABLED=false` 验证旧聊天，再打开开关。无需迁移数据库。

7. 建分支、测试并推送：

```bash
git switch -c feature/multi-agent-debate
git add backend/app/services/multi_agent_debate_service.py backend/app/core/config.py backend/app/services/agent_service.py docs/MULTI_AGENT_DEBATE_README.md docs/INTEGRATION_PATCH.md
git commit -m "feat: add multi-agent debate for travel assistant"
git push -u origin feature/multi-agent-debate
```
