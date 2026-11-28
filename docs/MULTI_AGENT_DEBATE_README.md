# TravelMate 多智能体博弈模块（Multi-Agent Debate）

适用仓库：`https://github.com/kxxioooo/TravelMate`。本实现以仓库现有 FastAPI + SQLAlchemy + MySQL + DeepSeek Agent 为基础，依据《TravelMate AI | Methodology》4.10（上传文档 PDF 第 7–8 页、图 4-8）编写。

## 1. 设计边界

多智能体模块是现有 AI Travel Agent 的增强环节，不是另一套聊天系统。

- 现有 DeepSeek Agent 仍然负责调用高德天气、景点、餐厅、用户偏好和 RAG 工具。
- 工具执行结束后才进入多模型讨论。豆包和 Qwen 不单独重复请求高德或 RAG。
- DeepSeek 现有 Agent 回答作为初步回答；豆包、Qwen 对同一问题独立回答。
- 三个模型交换初步回答，执行有限轮次的交叉审查。
- 最后由 DeepSeek 综合初步回答、互评意见和工具结果，生成最终回答。
- 只保存最终 assistant 消息到现有 `messages` 表。中间回答和互评意见不写入聊天历史。
- 不要求模型输出隐藏思维链，不执行模型生成的 Python 代码。
- 任一新增模型服务失败时尽量降级；辩论失败不得破坏原有 Agent 的回答。

## 2. 文件结构

不移动或重命名原有文件，新增：

```text
TravelMate/
├── backend/
│   ├── app/
│   │   ├── services/
│   │   │   └── multi_agent_debate_service.py   # 新增：多模型编排
│   │   └── core/
│   │       └── config.py                       # 现有：增加配置字段
│   └── tests/
│       └── test_multi_agent_debate_service.py  # 新增：测试
└── docs/
    └── MULTI_AGENT_DEBATE_README.md
```

调用入口仍然是现有接口：

`POST /api/v1/conversations/{conversation_id}/messages`

不新增数据库表，不改动 Conversation 数据结构，不要求前端传模型 Key。

## 3. API 服务商配置

三家模型使用 OpenAI 兼容 Chat Completions API。

| 模型 | Base URL | model 配置 |
|---|---|---|
| DeepSeek | `https://api.deepseek.com` | 复用现有 `DEEPSEEK_MODEL`，通常 `deepseek-chat` |
| 豆包（火山方舟） | `https://ark.cn-beijing.volces.com/api/v3` | 填火山方舟控制台创建的 Endpoint ID |
| 通义千问（百炼） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 例如 `qwen-plus`，以账号权限为准 |

豆包的 `model` 必须使用火山方舟控制台中对应模型部署的 Endpoint ID。不能随意把模型展示名称替代 Endpoint ID。不同账号、地域、模型版本的可用性以服务商控制台为准。

### 3.0 本仓库的实测状态（重要，2026-11-22 更新）

Key 已写入 `.env`（`.env` 被 `.gitignore` 忽略，不会进仓库）。

| 服务 | Key 鉴权 | 账号侧状态 | 实际调用 | 结论 |
|---|---|---|---|---|
| **Qwen（百炼）** | 通过 | **已实名认证 + 已开通** | `qwen-plus` / `qwen-flash` → **HTTP 200 可用**；`qwen-turbo` 仍 `429 limit_requests` | ✅ **可用**，`.env` 已设 `QWEN_MODEL=qwen-plus` |
| **豆包（方舟）** | 通过 | **未开通任何模型** | 全部 `404 ModelNotOpen`：`Your account ... has not activated the model ... Please activate the model service in the Ark Console` | ❌ 需在方舟控制台「开通管理」开通模型并创建推理接入点 |

> 判断"是否真的开通成功"最直接的方法：开通前 `qwen-plus` 返回 `403 AccessDenied.Unpurchased`，
> 完成实名认证/开通后同一请求变成 **`200`**。

**真实辩论已跑通**（2026-11-22，三家账号均已开通）：

| 模式 | 参与者 | 请求数 | 实测耗时 | 答案长度 |
|---|---|---:|---:|---:|
| 模式 A：只用千问 | DeepSeek + Qwen | 6 | **108.7s** | 2543 字 |
| 模式 B：三家全上 | DeepSeek + Doubao + Qwen | 9 | **161.5~180s** | 1618~1805 字 |

```
模式 B: 真实 HTTP {doubao: 3, qwen: 3, deepseek: 3} 总计 9 次,用时 161.5s
        completed=True providers=[deepseek, doubao, qwen] rounds=1 warning=None
模式 A: 真实 HTTP {qwen: 3, deepseek: 3}          总计 6 次,用时 108.7s
        completed=True providers=[deepseek, qwen] rounds=1 warning=None
```

> **必须配套的两个超时**（都已改好）：
> - 后端 `_DEBATE_MAX_BUDGET_SECONDS` 从 150 → **300**。原来 150 < 实测 162，
>   会导致"跑完的辩论被丢弃、白花 160 秒"；
> - 前端聊天 axios 超时 120s → **300s**。原来 120 < 162，浏览器会判超时，
>   而后端其实已经存好了回答。
> 这个"慢"来自豆包 lite 是推理型模型；开通一个非推理型豆包模型（如 `doubao-seed-2-1-pro`）可以显著提速。

失败/未开通时模块**不会谎报成功**：直接返回原 Agent 回答，并让该 provider 进入 **10 分钟冷却**，
冷却期内**不再发出任何请求**（实测第 1 次 2 个请求、第 2 次 0 个请求）。

**豆包开通后无需改一行代码**，只要把 `.env` 里的 `DOUBAO_MODEL` 换成 Endpoint ID（`ep-...`），
重启后端即可，三家会一起参与辩论。



### 3.1 创建 API Key

1. DeepSeek：登录 DeepSeek 开放平台，创建 API Key。TravelMate 已经使用该 Key，无需重复创建。
2. 豆包：登录火山引擎控制台，进入火山方舟（Model Ark），开通模型服务并创建推理接入点，复制 Endpoint ID；在 API Key 管理中创建 Key。
3. 通义千问：登录阿里云百炼控制台，开通模型调用权限，在 API Key 管理中创建 Key，选择账号可用的 Qwen 模型。

Key 只在后端使用，禁止放到 Vue `.env`、浏览器请求体或 Git 提交中。

### 3.2 项目根目录 `.env`

保留已有 DeepSeek 配置，再增加：

```dotenv
MULTI_AGENT_DEBATE_ENABLED=true

DOUBAO_API_KEY=填入火山方舟API_KEY
DOUBAO_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
DOUBAO_MODEL=填入火山方舟Endpoint_ID

QWEN_API_KEY=填入阿里云百炼API_KEY
QWEN_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
QWEN_MODEL=qwen-plus

MULTI_AGENT_DEBATE_ROUNDS=1
MULTI_AGENT_TIMEOUT_SECONDS=45
```

先保持 `MULTI_AGENT_DEBATE_ENABLED=false`，确认两个供应商 Key 和模型 Endpoint 都可调用后，再改为 `true`。

### 3.3 在 `backend/app/core/config.py` 的 `Settings` 类增加

放在现有 `agent_max_tool_rounds` 等 Agent 配置附近：

```python
    # Multi-Agent Debate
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

项目的 `SettingsConfigDict` 已经从项目根目录 `.env` 读取环境变量，因此不需要另建配置加载器。

## 4. 新增服务代码

将本包中的 `backend/app/services/multi_agent_debate_service.py` 复制到原仓库同路径。

### 4.1 函数说明

| 函数 / 类 | 作用 |
|---|---|
| `DebateResult` | 保存最终回答、是否启用、是否完整完成、参与模型、互评轮数和降级提示 |
| `DebateProviderError` | 统一服务商异常类型，异常消息不含 Key 和原始响应 |
| `_trim()` | 限制模型输入/输出长度，避免上下文无限增长 |
| `_valid_key()` | 拦截空 Key 和模板占位符 |
| `_messages()` | 生成标准 `system` + `user` 消息结构 |
| `_compatible_chat()` | 请求豆包或 Qwen 的 `/chat/completions`，并解析响应 |
| `_call_deepseek()` | 复用现有 `deepseek_client.chat_completion()` 完成最终汇总 |
| `_provider_configs()` | 从后端 Settings 读取豆包、Qwen 的 URL、Key 和模型名 |
| `_format_tool_facts()` | 收集并截断现有 Agent 工具结果，作为事实参考传递给其他模型 |
| `_independent_prompt()` | 构造独立回答阶段的提示词，要求区分事实、推断和建议 |
| `_review_prompt()` | 构造互评提示词，要求识别错误、遗漏、矛盾及不确定内容 |
| `_synthesis_prompt()` | 构造最终汇总提示词，要求优先尊重工具事实 |
| `_isolated_call()` | 调用单个豆包/Qwen 模型并隔离异常 |
| `run_multi_agent_debate()` | 总协调函数：独立回答、互评、最终汇总、异常降级 |

### 4.2 `run_multi_agent_debate()` 执行逻辑

1. 读取 `MULTI_AGENT_DEBATE_ENABLED`。关闭时原样返回现有 Agent 答案。
2. 从配置读取豆包和 Qwen 的 API Key、Base URL 和 model。
3. 把 DeepSeek 原始 Agent 回答作为第一个初步答案。
4. 使用 `asyncio.gather()` 并行请求豆包和 Qwen，对同一问题独立回答。
5. 至少有两个有效初步回答时，进入互评。
6. 每轮互评将所有初步回答发给可用模型，要求它们指出问题并提出修正意见。
7. 互评轮数限制在 1–3 轮。
8. 把初步回答、互评意见和工具结果交给 DeepSeek。
9. DeepSeek 返回最终回答；任何关键步骤失败时回退到原始 Agent 答案。

## 5. 接入现有 `agent_service.py`

### 5.1 收集本轮工具结果

打开 `backend/app/services/agent_service.py`，在 `run_tool_loop()` 中找到：

```python
result = await agent_tools.execute_tool(tool_call["name"], arguments, context)
```

在其后立即增加：

```python
            # 只保留当前请求的工具结果，供本轮多模型交叉验证使用。
            # 不写入 messages 表，不跨 Conversation 共享。
            if isinstance(context, dict):
                context.setdefault("_debate_tool_results", []).append({
                    "tool": tool_call["name"],
                    "result": result,
                })
```

这段代码要放在 `build_activity(...)` 之前或之后都可以，只要在工具执行成功返回之后即可。

### 5.2 在工具循环结束后调用多智能体模块

仍然在 `handle_user_message()` 中，找到：

```python
final_text, activities = await run_tool_loop(messages, context)
```

在该行之后、原有保存 assistant 消息之前插入：

```python
        if bool(getattr(settings, "multi_agent_debate_enabled", False)):
            try:
                from app.services.multi_agent_debate_service import (
                    run_multi_agent_debate,
                )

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

**插入位置必须正确：**在 `run_tool_loop()` 返回之后、`conversation_service.append_message(... assistant ...)` 之前。不能放进 Tool Loop 的 `for` 循环内部，否则模型每次调用工具都可能触发一轮辩论。

原有 `except`、`commit`、消息持久化和响应构造全部保留。`chat.py` 不需要修改。

## 6. API 请求细节

### 6.1 豆包

请求地址：

```text
POST https://ark.cn-beijing.volces.com/api/v3/chat/completions
```

请求头：

```http
Authorization: Bearer <DOUBAO_API_KEY>
Content-Type: application/json
```

请求体：

```json
{
  "model": "ep-xxxxxxxx",
  "messages": [
    {"role": "system", "content": "你是独立旅行顾问……"},
    {"role": "user", "content": "成都和重庆哪个城市更值得旅游？"}
  ],
  "temperature": 0.3,
  "stream": false
}
```

其中 `ep-xxxxxxxx` 只是格式示意，必须换成自己控制台的 Endpoint ID。

### 6.2 通义千问

请求地址：

```text
POST https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions
```

请求头：

```http
Authorization: Bearer <QWEN_API_KEY>
Content-Type: application/json
```

请求体：

```json
{
  "model": "qwen-plus",
  "messages": [
    {"role": "system", "content": "你是独立旅行顾问……"},
    {"role": "user", "content": "成都和重庆哪个城市更值得旅游？"}
  ],
  "temperature": 0.3,
  "stream": false
}
```

### 6.3 DeepSeek

复用现有 `backend/app/services/deepseek_client.py`：

```python
response = await deepseek_client.chat_completion(
    messages,
    tools=None,
    temperature=0.3,
)
answer = response["choices"][0]["message"]["content"]
```

不再单独创建 DeepSeek API Key 配置，也不再复制 DeepSeek HTTP 请求逻辑。

### 6.4 响应格式

豆包和 Qwen 使用 OpenAI 兼容结构，代码从以下字段提取文本：

```python
response.json()["choices"][0]["message"]["content"]
```

如果服务商返回非 2xx、非 JSON、缺少 `choices` 或空内容，则视为该模型本轮失败。异常日志只记录异常类型，不记录 Authorization Header、Key 或完整响应体。

## 7. 请求次数与运行成本

默认 1 轮互评时，原 Agent 请求之外最多增加：

| 阶段 | 模型 | 请求次数 |
|---|---|---:|
| 独立回答 | 豆包、Qwen | 2 |
| 交叉互评 | DeepSeek、豆包、Qwen 中实际可用者 | 最多 3 |
| 依互评修订各自答案 | DeepSeek、豆包、Qwen 中实际可用者 | 最多 3 |
| 最终汇总 | DeepSeek | 1 |
| 合计 | 三家模型 | **最多 9 次新增请求** |

> **更正**:本文件早期版本漏写了"修订"阶段,写成"最多 6 次"。实际代码在互评之后
> 还会让每个模型**按互评意见修订自己的答案**(`_revision_prompt`),所以 1 轮的完整链路是
> 独立 2 + 互评 3 + 修订 3 + 汇总 1 = **9 次**。实测(三家全部指向本地 mock)收到
> **9 次**调用:`{independent: 2, review: 3, revision: 3, synthesis: 1}`。

DeepSeek 的初步回答已经由现有 Agent 生成，不重复请求。互评轮数设为 2 或 3 时，每增加一轮最多再增加 6 次请求（三模型互评 + 三模型修订），即 3 轮时最多 9 + 6×2 = 21 次。建议先用 1 轮完成演示，再考虑增加轮数。

## 8. 测试方案

新增模块测试建议覆盖：

| 编号 | 场景 | 预期 |
|---|---|---|
| T01 | 功能开关关闭 | 返回原始 Agent 回答 |
| T02 | 三家模型全部正常 | 完成独立回答、互评和汇总 |
| T03 | 豆包 Key 缺失 | 跳过豆包，不发无效请求 |
| T04 | Qwen Key 缺失 | 跳过 Qwen，不发无效请求 |
| T05 | 两家外部模型均失败 | 返回原始 Agent 回答 |
| T06 | 互评失败 | 返回原始 Agent 回答 |
| T07 | DeepSeek 汇总失败 | 返回原始 Agent 回答 |
| T08 | 单个模型超时 | 其他模型继续 |
| T09 | 互评轮数大于 3 | 最多 3 轮 |
| T10 | 工具结果为空 | 明确告知模型无工具结果，不伪造事实 |
| T11 | 英文问题 | 提示词与最终回答使用英文 |
| T12 | 数据库检查 | 只保存 user 和最终 assistant 消息 |

所有测试都应 Mock 模型请求，不消耗真实 API 额度。现有完整测试集也必须重新运行，确认原有 Agent Tool Calling、记忆、RAG 和聊天功能没有回归。

## 9. 本地复现步骤

1. 拉取原仓库最新代码并切换到新分支。
2. 复制 `multi_agent_debate_service.py` 到 `backend/app/services/`。
3. 按第 3.3 节修改 `backend/app/core/config.py`。
4. 按第 5 节修改 `backend/app/services/agent_service.py`。
5. 在根目录 `.env` 配置三家模型。
6. 安装现有 requirements：

```powershell
cd backend
python -m pip install -r requirements.txt
```

7. 先将功能开关设为 `false`，启动后端，确认旧聊天正常。
8. 将功能开关改为 `true`，重启后端。
9. 在 AI 对话框发送：

```text
成都和重庆哪个城市更值得旅游？请比较景点特色、饮食文化、旅行成本、交通便利性和适合的旅行人群，并给出建议。
```

10. 检查后端模型调用、最终回答、数据库消息和失败降级。

项目原有启动方式：

```powershell
# 项目根目录，终端 1
.\start-backend.cmd

# 项目根目录，终端 2
.\start-frontend.cmd
```

无需新增 MySQL 表，无需 Alembic 迁移，无需改前端页面。

## 10. Git 分支与提交

在本地仓库根目录：

```bash
git status
git switch -c feature/multi-agent-debate

git add backend/app/services/multi_agent_debate_service.py
git add backend/app/core/config.py
git add backend/app/services/agent_service.py
git add docs/MULTI_AGENT_DEBATE_README.md

git commit -m "feat: add multi-agent debate for travel assistant"
git push -u origin feature/multi-agent-debate
```

建议先在功能分支测试通过，再发起 Pull Request 合并到 `master`。不要直接覆盖线上正在运行的代码。

## 11. 目前实现范围与后续优化

本版本使用同步等待的非流式 API：前端仍通过原有聊天接口接收最终 `ChatSendResponse`。因此用户会在多模型讨论完成后一次性收到最终回答。这与当前项目的非流式聊天机制兼容。

本版本不增加前端“辩论过程”面板，也不展示模型内部推理过程。若后续希望展示“独立回答完成 / 交叉互评 / 最终汇总”等状态，可在不暴露模型内部思维链的前提下增加安全的阶段状态事件。
