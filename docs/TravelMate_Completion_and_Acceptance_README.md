# TravelMate v0.3.5 补齐、集成与验收 README

> **交付目标**：严格补完此前已确定的高德导航、AI Agent Word/PPTX 生成，不改变原方案；核实并必要时修复 10 篇本地知识卡片的 Milvus Lite 索引；把已有的跨会话共享、长期画像学习、联网搜索和多智能体辩论开关集中放入 **AI 对话框**，并加悬浮说明。该文件写给 Codex，**任务不是只创建空文件或输出设计说明，而是必须实现、测试并提交可运行代码**。
>
> **仓库**：https://github.com/kxxioooo/TravelMate ；审计基线：`master@f42d7d8acea8864a3ec39463e7895e75a4e0ff2a`（2026-11-29）。开始之前先 `git fetch`，以最新代码为准增量合并；若已有相同功能，先检验，不要覆盖。这里所述“缺失”指基线仓库，不代表后续提交必然仍缺失。

## 0. 先明确六条硬要求（必须全部达到）

1. **导航完整闭环**：景点卡片/详情点击导航，或 AI 对话中发起导航 → 真实高德 POI/地址解析、路线规划 → 网站内地图、路线分段和官方高德地图跳转；不能让服务导入不存在的 Python 模块，不能让 Vue import 不存在的组件。
2. **文档生成完整闭环**：用户在原聊天框输入“把刚才的成都三日游生成 Word/PPT” → DeepSeek Tool Calling 调用受控工具 → 当前会话/授权历史/用户画像/RAG/高德信息组合成经 Pydantic 校验的行程 → `python-docx`/`python-pptx` 生成真实文件 → 私有保存及 MySQL 元数据 → 原聊天界面出现可下载附件；切会话再返回也可下载。**不能只输出 Markdown 链接或文本方案**。
3. **10 篇资料可验证入库**：逐条比对 manifest 文件、MySQL 已发布文档、`ready` chunk、Milvus Lite 对应 `vector_id`、正确索引版本，并重开进程实测召回；脚本失败需非零退出，不能“打印成功”但实际向量缺失；已存在时幂等跳过，只有修复模式才补缺。
4. **记忆授权**：跨会话历史共享与画像学习是两个独立开关，**新用户默认关闭**，后端仅按已认证用户授权检索/学习，已存在的 `/memory/settings` 复用，AI 聊天框内直接可切换，两个开关各自有鼠标悬浮说明。
5. **联网搜索**：RAG 内网/本地检索由后端服务能力开关负责；用户可从聊天框控制**自己**是否允许本轮及后续查询进行联网搜索，默认关闭，有悬浮说明；不能让普通用户修改全局 `.env` 或给其他用户开启，未配置搜索服务时显示“不可用”而不是伪开启。
6. **多智能体辩论**：**默认开启，并允许用户在聊天框关掉/再次打开**。本 README 将用户两处表述统一为“默认打开 + 用户可关闭”。用户选择写入 MySQL；服务商不可用时自动降级到原 DeepSeek Agent 回答；此状态不可伪装成实际完成三模型辩论。辩论不是跨会话共享的同意许可。

### 0.1 保留现有代码，不另造项目

已有：`backend/app/services/agent_service.py`（DeepSeek Agent/Tool Loop）、`agent_tools.py`、`services/memory/*`、`services/rag/*`、`backend/app/services/documents/{contracts,word_renderer,ppt_renderer,storage,template_registry}.py`、文档两张 Model 和 `0005_document_generation`、`frontend/src/components/ai/{ChatPanel,ChatMessage,ChatInput}.vue`、`frontend/src/stores/{chat,memory}.js`。**不要迁移到 LangGraph，不新建另一套聊天表、记忆表或 RAG 服务。**

基线缺失的主要文件：导航的 `api/routes/navigation.py`、`services/navigation_service.py`、`schemas/navigation.py`、`frontend/src/views/NavigationView.vue`、`components/navigation/AMapCanvas.vue`/`NavigationChatLink.vue`、`api/navigation.js`；文档生成的编排服务、Tool 注册、下载路由与前端附件卡片。注意：`backend/app/api/router.py` 已导入 `navigation`，`agent_tools.py` 已导入 `navigation_service`，`frontend/src/router/index.js` 已导入 `NavigationView`，`ChatMessage.vue` 已导入 `NavigationChatLink`，但基线树找不到被引用文件。**这是首要的构建阻断错误**。

## 1. 目录目标与修改清单

下述 **NEW** 必须实际创建；**EDIT** 必须修改并回归原有行为；**KEEP** 原文件只能做兼容补丁：

```text
TravelMate/
├── backend/
│   ├── app/
│   │   ├── api/routes/
│   │   │   ├── navigation.py                  NEW: POI/逆编码/路径 API
│   │   │   ├── documents.py                   NEW: 文档查询、下载和删除 API
│   │   │   ├── assistant_settings.py          NEW: 用户搜索/辩论设置 API
│   │   │   ├── chat.py                         EDIT: 提取当前用户设置快照
│   │   │   └── memory.py                       KEEP: 原授权 API
│   │   ├── schemas/
│   │   │   ├── navigation.py                   NEW: 地点与路线合同
│   │   │   ├── assistant_settings.py           NEW: 开关状态合同
│   │   │   ├── documents.py                    KEEP: 既有 ItineraryDraft/DocumentArtifact
│   │   │   └── chat.py                         EDIT: 可选 artifacts 字段
│   │   ├── models/
│   │   │   ├── assistant_settings.py            NEW: 每用户两个功能开关
│   │   │   ├── document_generation_job.py      KEEP
│   │   │   └── generated_document.py           KEEP
│   │   ├── services/
│   │   │   ├── navigation_service.py           NEW
│   │   │   ├── assistant_settings_service.py   NEW
│   │   │   ├── agent_tools.py                  EDIT: 增加 Word/PPT 工具（导航已登记勿重复）
│   │   │   ├── agent_service.py                EDIT: 文档工具、权限、证据与附件回传；开关快照
│   │   │   ├── multi_agent_debate_service.py   KEEP: 不重写讨论逻辑
│   │   │   ├── rag/                           KEEP: 根据用户联网许可决定 web 检索
│   │   │   └── documents/
│   │   │       ├── itinerary_builder.py        NEW: 收集约束、草稿生成与校验
│   │   │       ├── generation_service.py       NEW: 完整状态编排、锁与提交
│   │   │       ├── repository.py               NEW: 文档记录 CRUD 与权限
│   │   │       ├── word_renderer.py            KEEP
│   │   │       ├── ppt_renderer.py             KEEP
│   │   │       ├── storage.py                  KEEP
│   │   │       └── template_registry.py        KEEP
│   │   └── data/knowledge_sources/             KEEP: 10 篇 md + manifest.json
│   ├── migrations/versions/
│   │   ├── 0005_document_generation.py         KEEP: 不重复建两张文档表
│   │   └── 0006_assistant_settings.py          NEW: 两个用户级开关及索引
│   ├── scripts/
│   │   ├── rag_ingest.py                       KEEP
│   │   ├── rag_smoke_test.py                   KEEP
│   │   ├── verify_knowledge_10.py              NEW: 全量验证与缺失向量修复
│   │   └── documents_smoke_test.py             NEW: 真文件渲染、打开校验
│   └── tests/
│       ├── test_navigation_service.py          NEW
│       ├── test_navigation_api.py              NEW
│       ├── test_document_generation.py         NEW
│       ├── test_documents_api.py               NEW
│       ├── test_assistant_settings.py          NEW
│       └── test_knowledge_10.py                NEW
└── frontend/src/
    ├── api/
    │   ├── navigation.js                       NEW
    │   ├── documents.js                        NEW
    │   └── assistantSettings.js                NEW
    ├── stores/
    │   ├── assistantSettings.js                NEW
    │   ├── chat.js                             EDIT
    │   └── memory.js                           KEEP
    ├── views/NavigationView.vue                NEW
    ├── components/
    │   ├── navigation/
    │   │   ├── AMapCanvas.vue                   NEW
    │   │   └── NavigationChatLink.vue          NEW
    │   ├── ai/
    │   │   ├── ChatFeatureControls.vue         NEW: 4 个开关与 tooltip
    │   │   ├── GeneratedDocumentCard.vue       NEW
    │   │   ├── ChatPanel.vue                   EDIT: 插入控制条并加载状态
    │   │   ├── ChatMessage.vue                 EDIT: 附件卡片和导航链接
    │   │   └── MessageList.vue                 EDIT: 传附件 props
    │   └── attractions/
    │       ├── AttractionCard.vue              EDIT: 按钮触发已有 navigate emit
    │       ├── AttractionDetailDialog.vue      EDIT: 详情页导航按钮
    │       └── AttractionTab.vue               EDIT: 向上转发事件
    ├── components/city/CityWorkspace.vue        EDIT: 事件转发/路由跳转
    ├── router/index.js                          KEEP: `/navigation` 已声明
    └── i18n/{zh-CN,en-US}.js                    EDIT: 4 个 tooltip 及错误文本
```

**严格遵守**：不得把 `user_id` 当作来自前端的可信字段；`user_id` 和 `conversation_id` 归属由现有 `get_current_user` 和 `get_owned_conversation` 校验。升级数据库请执行 `alembic upgrade head`；**不得在已有线上数据库擅自 `stamp`，不得重复执行 baseline DDL**。

## 2. 任务执行顺序（Codex 必须逐项完成，不接受跳项）

1. `git status` 确认干净；新建 `feature/complete-agent-navigation` 分支；保存当前提交 ID 和依赖版本；检查上述文件是否已新增。
2. **先修导航 import**：补齐后端 3 个关键文件，立即 `python -c "from app.main import app; print('OK')"`；补齐前端 4 个关键文件，立即 `pnpm build`。不得在 import 错误未修复时推进其他模块。
3. 接通景点卡片、详情、AI 对话两种导航入口；Mock 高德、浏览器授权及空结果测试。
4. 基于现有 Word/PPT 渲染器补全文档编排、数据库落库、文件下载、Chat 工具和文件卡片；分别实际生成并打开一个 DOCX 与 PPTX（离线 mock 大模型也要验证）。
5. 新建 10 篇知识文件核验脚本；执行 `--check`，如果缺失用 `--ingest`/`--repair-vectors`，再 `--check`，随后另起进程做 RAG 命中检查。
6. 增加用户级联网与辩论设置表和 API；复用已有记忆两个授权字段；将四个开关统一放到 AI 聊天区，带 `ElTooltip`；首次加载必须显示服务器实际值。
7. 调整后端有效开关运算：服务端配置能力 + 用户持久化选择；保证用户关闭联网不会触发 web search；关闭辩论不调用外部模型；开启但 provider 不可用则透明降级。
8. 执行测试矩阵、全量 pytest、前端 build、API 鉴权及手动端到端场景；最后在 README 附实际输出、版本、截图或日志文件路径、失败记录。

### 2.1 不可接受的“假完成”

- 有 `navigation.py` 但它只返回固定演示路线。
- 写 `render_word`/`render_pptx` 函数却没有由 DeepSeek Tool Calling 调用。
- 在聊天框输出 `sandbox:` 或服务器绝对磁盘路径代替有鉴权下载。
- 只看到 10 个 `.md` 或 `approved: true` 就宣称向量入库成功。
- 前端 `el-switch` 只改本地状态而不写 MySQL。
- 用用户发来的 `user_id`、`debate_enabled`/`web_enabled` 覆盖其他用户或服务端状态。
- 多智能体没有实际执行却显示“已完成辩论”。

---

## 3. 高德导航：具体接口、模块和函数

### 3.1 API Key 和前提

- 后端继续使用 `AMAP_API_KEY`（Web 服务 Key），从现有 `get_settings().amap_api_key` 取，绝不回传前端。`AMAP_NAVIGATION_ENABLED=true` 只是部署能力开关。
- 前端另用 `VITE_AMAP_JS_KEY`（Web JSAPI Key）。JS API 2.0 的安全配置应通过服务器代理（生产环境优先）处理，**不能把服务端 Web 服务 Key 当作 JS Key**。参考 https://lbs.amap.com/api/javascript-api-v2/guide/abc/load 与 https://lbs.amap.com/api/javascript-api-v2/guide/abc/jscode 。
- 后端使用高德 Web 服务 V5 路线规划：`GET https://restapi.amap.com/v5/direction/walking`、`/v5/direction/driving`、`/v5/direction/transit/integrated`；详情/候选检索、逆地理编码使用官方 Web 服务接口。以 https://lbs.amap.com/api/webservice/guide/api/newroute 中的当前必填参数和返回结构为准，新增集成测试锁定参数。
- 公交必须用起终点 `citycode`，**不能把 6 位 `adcode` 原样传成 `citycode`**。统一将高德响应中的实际 `citycode` 传给公交规划，缺失则补查/报受控错误。
- 用户位置由浏览器 `navigator.geolocation` 在 HTTPS（或 localhost）且用户授权后获取；坐标如为 WGS84，需按照高德坐标规范转换到 GCJ-02，**不可把 WGS84 直接误当 GCJ-02**；拒绝定位时允许手输起点。

### 3.2 后端 Schema：`backend/app/schemas/navigation.py`

推荐字段（命名与之前导航交付保持一致，不要自由改动前端合同）：

```python
class PlaceCandidate(BaseModel):
    poi_id: str | None = None
    name: str
    address: str = ""
    city_name: str = ""
    adcode: str | None = None
    citycode: str | None = None
    lng: float
    lat: float

class RouteLocation(BaseModel):
    poi_id: str | None = None
    name: str = ""
    lng: float | None = None
    lat: float | None = None
    citycode: str | None = None

class RouteRequest(BaseModel):
    origin: RouteLocation
    destination: RouteLocation
    mode: Literal["walking", "driving", "transit"]

class RouteStep(BaseModel):
    instruction: str
    distance_m: int | None = None
    duration_s: int | None = None
    polyline: list[tuple[float, float]] = []

class RouteResponse(BaseModel):
    mode: str
    origin: PlaceCandidate
    destination: PlaceCandidate
    distance_m: int | None
    duration_s: int | None
    steps: list[RouteStep]
    polyline: list[tuple[float, float]]
    amap_uri: str
```

Pydantic 中列表用 `Field(default_factory=list)` 替换上面的概念性 `=[]`；坐标严格 `-180≤lng≤180`、`-90≤lat≤90`，所有输出经 Pydantic 验证。公交分段可用 `TransitSegment` 补充车次、换乘次数和步行距离，不用创造不在高德响应中的字段。

### 3.3 核心服务 `backend/app/services/navigation_service.py`：必须实现的函数

| 函数 | 输入 | 目的和具体实现 | 输出/失败 |
|---|---|---|---|
| `navigation_enabled()` | 无 | `amap_navigation_enabled && 有效 Web Key`；过滤 `change_me` 等占位 Key | `bool` |
| `amap_get(path, params)` | 相对接口路径、参数 | `httpx.AsyncClient` 发真实 GET，附后端 Key，统一超时、异常、`status/infocode` 检查，日志不得含 Key | 高德 JSON 或 `AMAP_UNAVAILABLE` |
| `parse_coordinate(value)` | `"lng,lat"`、字典 | 解析数字/范围、拒绝 NaN/Inf、验证 GCJ-02 来源 | `(lng,lat)` 或 `INVALID_COORDINATE` |
| `search_places(query, city, limit)` | 文本/城市/数量 | `/v3/place/text`，筛选真实结果，提取 `id,name,address,location,citycode,adcode`；不自动采用第一候选 | `list[PlaceCandidate]` |
| `get_place_detail(poi_id)` | POI ID | `/v3/place/detail`（确认当前官方详情 endpoint），校验有效 POI 和真实坐标 | `PlaceCandidate` / `PLACE_NOT_FOUND` |
| `reverse_geocode(lng, lat)` | GCJ-02 坐标 | `/v3/geocode/regeo`，提取区域、详细地址与 `citycode` | 地点结构 |
| `resolve_place(location, city)` | POI、坐标或名称 | 先 POI ID，再经合法坐标；只有名称则查候选，0 个报找不到，多个报歧义并返回候选，禁止悄悄选第一个 | 确定的地点 |
| `get_citycode(place)` | 已解析地点 | 使用查询返回的真实 citycode；必要时逆编码补全，禁止用 adcode 冒充 | `citycode` |
| `build_walking_request(origin,destination)` | 两地点 | 构造 `origin=lng,lat` 与 `destination=lng,lat` 等官方要求参数 | dict |
| `build_driving_request(...)` | 两地点 | 构造驾驶路线参数（原方案指定 strategy=32 时核对当前 API 语义） | dict |
| `build_transit_request(...)` | 两地点 | 强制取得起终点真实 `citycode`，按 V5 文档设置 `city1/city2` 等字段 | dict |
| `parse_route_result(raw,mode)` | 高德 JSON | 不混用 walking/driving/transit 返回结构；提取时间、米数、折线与分段，公交保留换乘明细 | `RouteResponse` |
| `build_amap_uri(origin,destination,mode)` | 地点/方式 | 生成 `https://uri.amap.com/navigation?...`，用 `urllib.parse.urlencode` 编码，方式映射 `car/walk/bus`，禁止非 HTTPS 跳转 | URL |
| `plan_route(origin,destination,mode)` | RouteRequest | 解析、调用方式对应 API、校验、返回标准化结构 | RouteResponse |
| `plan_agent_route(context, **kwargs)` | 原 Agent context、起终点、mode、city | 只用服务端上下文中的当前会话城市作优先解析标签，不设城市白名单；返回 `{ok,data/error_code}`，含验证过的 `/navigation?...` 站内链接 | ToolResult |

**兼容硬约束**：当前 `agent_tools.py` 已经读取 `navigation_service.ERROR_NAVIGATION_DISABLED`、`ERROR_PLACE_REQUIRED`、`ERROR_PLACE_NOT_FOUND`、`ERROR_PLACE_AMBIGUOUS`、`ERROR_CITY_REQUIRED`、`ERROR_AMAP_UNAVAILABLE`、`MESSAGES`，并调用 `navigation_enabled()`、`plan_agent_route()`。必须按这个既有引用提供常量和方法；不能改掉原 `agent_tools` 已定义的 `TOOL_PLAN_NAVIGATION`，也不得重复注册第二个同名 Tool。

### 3.4 导航路由 `backend/app/api/routes/navigation.py`

`router = APIRouter(prefix="/navigation",tags=["navigation"])`，由现有 `backend/app/api/router.py` 注册，**不要再重复 include**。全部使用 `Depends(get_current_user)`：

| 方法与路径（在 `/api/v1` 下） | 函数 | 具体工作 |
|---|---|---|
| `GET /navigation/places?query=...&city=...&limit=...` | `list_place_candidates()` | 校验长度 2–100/limit 1–20，返回 POI 候选，允许同名地点供用户选择 |
| `GET /navigation/places/{poi_id}` | `get_place()` | 获取指定真实 POI；未找到 404 |
| `GET /navigation/reverse?lng=...&lat=...` | `reverse_location()` | GCJ-02 坐标逆编码，得到当前地点及真实 citycode |
| `POST /navigation/route` | `create_route()` | 从确定的地点构造 RouteRequest，调用 plan_route，返回路线/折线/URI，失败时不要编造路线 |

`400/422` 用于非法参数，`404` 地点不存在，`409` 歧义需要确认候选，`503` 服务不可用，`502` 高德异常；统一错误码，不将 Key 或完整原始响应透给用户。为无鉴权、别人的账号越权、无效 POI、同名 POI、没有 citycode 的公交、跨城路线、API 超时分别编写测试。

### 3.5 Vue 前端逐文件与函数

`frontend/src/api/navigation.js` 导出：

- `searchNavigationPlaces(query,city,limit)` → GET `/navigation/places`；
- `getNavigationPlace(poiId)` → GET `/navigation/places/{poi_id}`；
- `reverseNavigationLocation(lng,lat)` → GET `/navigation/reverse`；
- `planNavigationRoute(payload)` → POST `/navigation/route`；
- 所有请求使用现有 `http`（HttpOnly Cookie），不自行构造 axios baseURL。

`frontend/src/views/NavigationView.vue`：

- `readRouteQuery()`：解析 URL 参数，只读取白名单（POI ID、mode、地点名称等），坐标须校验，拒绝任意 URL 跳转；
- `initializeNavigation()`：有合法 POI 时先调用详情接口，无有效终点则保持空状态，支持手选；
- `searchOrigin()`/`searchDestination()`：分别查候选列表，**用户选定候选后**才保存 `poi_id/坐标`；
- `getBrowserPosition()`：请求定位权限，失败显示说明并允许手动输入，成功时按 GCJ-02 约定处理；
- `handleModeChange(mode)`：切换 walking/driving/transit，保留地点但重新规划；
- `submitRoute()`：两端明确、非空、无歧义时调用 `planNavigationRoute`；
- `openAmap()`：打开后端验证过的高德 URI；
- `clearNavigation()`：清理路线状态和旧折线，避免下一次显示上一次路线。

页面展示 `AMapCanvas` + 起终点候选 + 出行方式 + 总距离/时长/路线步骤 + 高德官方跳转，采用原 Vue3/Element Plus/i18n 样式。不要新增独立登录系统。`router/index.js` 已定义 `/navigation`，只需提供其 import 的真实组件。

`frontend/src/components/navigation/AMapCanvas.vue`：

- `loadAmap()`：通过 JS API 2.0 Loader 加载指定版本，先配置安全代理；
- `initMap(container)`：组件挂载后初始化 `AMap.Map`，unmount 时 `destroy()`；
- `renderMarkers(origin,destination)`：地图点位必须来自真实地点；
- `renderPolyline(points)`：高德返回折线拼接后绘制；
- `fitView()`：自动适配起终点和折线；
- `clearOverlays()`：每次请求完成前清除旧覆盖物；
- `onUnmounted` 释放监听器；不得向其他用户发送定位结果。

`frontend/src/components/navigation/NavigationChatLink.vue`：

- `extractTrustedNavigationPath(content)`：仅识别现有 `agent_service._append_navigation_link()` 追加的 `[TravelMateMap](/navigation?...)`，进行 `^/navigation\?` 和白名单校验；
- `openNavigation()`：`router.push()` 至站内路径；显示“在 TravelMate 地图中查看”，不能打开用户输入的任意第三方 URL。

景点卡片：已有 `AttractionCard.vue` 的 `navigate()`/`emit('navigate', attraction)`，但需要真正按钮触发：

- 在卡片、详情弹窗添加导航按钮，按钮事件绑定现有 `navigate()` 或 `emit('navigate',detail)`；
- `AttractionTab.vue` 监听 `navigate` 后上抛；`CityWorkspace.vue` 监听并调用 `router.push({name:'navigation',query:{poi_id:attraction.poi_id}})`；
- POI ID 缺失时不以景点名称假装唯一 POI，转为导航页候选确认；
- `AttractionDetailDialog.vue` 新增 `navigate` emit，由 `CityWorkspace.vue` 处理。保留详情查看和图片逻辑。

### 3.6 导航验收

**N01** 后端 `python -c "from app.main import app"` 成功；**N02** `pnpm build` 成功；**N03** 景点卡片进地图且实际终点 POI 正确；**N04** 景点详情进入同一页面；**N05** AI 请求触发 `plan_navigation`、消息生成站内链接；**N06** 名称歧义返回候选不自动选；**N07** 步行/驾车/公交 HTTP 参数/解析正确；**N08** 公交 citycode 正确；**N09** 无定位授权仍可手动输入；**N10** 无 Key、HTTP 失败明确报错，绝不绘制虚构路线；**N11** 中英文 UI；**N12** 任何用户不可窃取高德后端 Key。

---

## 4. Word/PPTX：补齐原 Agent 文档生成链路

### 4.1 已存在，不允许再实现一份

- `backend/app/schemas/documents.py`：`ItineraryDraft`, `TravelDay`, `TravelActivity`, `SourceNote`, `DocumentArtifact`, `DocumentGenerationOutcome`。
- `backend/app/services/documents/contracts.py`：`GenerationRequest`, `DocumentError`, `build_safe_tool_result`, 安全文件名与状态常量。
- `word_renderer.py`：`render_word()` 与 `verify_docx()`；`ppt_renderer.py`：`render_pptx()` 与 `verify_pptx()`。
- `storage.py`：私有目录、临时文件、原子落盘、SHA256、路径校验、过期文件清理。
- `template_registry.py`：默认模板配置、白名单和版本。
- `models/document_generation_job.py`、`models/generated_document.py` 及 `0005_document_generation.py` 已存在。**不得创建重复的表/迁移**。

### 4.2 `documents/itinerary_builder.py` — 每个函数

| 函数 | 输入/输出 | 行为 |
|---|---|---|
| `parse_document_intent(text)` | 用户文本→`docx/pptx/None` | 仅辅助规则；最终工具选择由 DeepSeek Tool Calling 做；普通“帮我写份旅游攻略”若未明确要文件，可以问格式 |
| `collect_itinerary_context(db,user_id,conversation_id,question,locale)` | 认证身份、会话 → 限长上下文 | 以本会话历史为基础；只有 `history_enabled=true` 才取相关跨会话片段；画像使用已有 memory adapter，不越权；RAG 证据带 citation ID；天气/票价仅用已有实时工具确证 |
| `extract_required_fields(text,context)` | 文本与上下文 → 城市/天数/格式/主题等 | 只提取能支持的字段，缺天数或目的地且无法从上下文推断时返回 `needs_clarification`；不得编造具体出发日期 |
| `build_draft_prompt(fields,context,locale)` | 需求与证据→模型 messages | 要求 JSON 结构与 `ItineraryDraft` 对齐；不能随意填价格/开放时间；来源编号仅使用提供的真实 source ID |
| `generate_draft_json(messages)` | 提示词→JSON | 复用 `deepseek_client.chat_completion`；固定超时；去除合法 code fence；限定输出大小；解析失败允许**最多一次**结构修复调用，避免无限重试 |
| `validate_itinerary(payload,settings,evidence)` | 原始 JSON→`ItineraryDraft` | `ItineraryDraft.model_validate()`；额外检查 `days` 数与 `travel_days`、`doc_max_days`、城市数上限、日期一致性、来源是否在已检索证据中；禁止虚构引用 |
| `build_itinerary_draft(...)` | GenerationRequest/上下文→已验证 draft 或待澄清 | 统一 orchestrate 上述方法；失败返回受控错误码，不写“已生成”消息 |

**结构化草稿最低要求**：城市、每日行程、景点、餐饮建议、交通提示、来源/不确定项；沿用现有 Schema。对于没有出发日期的“三日游”，应生成 `Day 1/2/3` 而不是擅自填某天日期；如果目的地不明，优先向用户澄清。

### 4.3 `documents/repository.py` — 数据库函数

- `create_or_get_generation_job(db,request)`：基于 `(user_id,idempotency_key)` 先查后建，发生并发 UniqueConstraint 冲突时回读；避免重复生成收费；验证 `conversation_id` 属于用户。
- `mark_job_running(db,job_id)`：只有 `pending` 可转 `running`，记录 `started_at/attempts`；避免并发双执行。
- `mark_job_failed(db,job_id,error_code)`：失败受控落库、记录 `finished_at`，不存 traceback。
- `mark_job_ready(db,job_id)`：必须已成功渲染验证，并存在 `GeneratedDocument` 的 ready 记录。
- `create_generated_document(db,job,meta)`：填 `job_id,user_id,conversation_id,filename,format,mime_type,storage_key,size_bytes,sha256,expires_at,template_version,status`；用 ORM 的正确 `doc_format` 字段（DB 列名为 `format`）。
- `list_owned_documents(db,user_id,conversation_id=None)`：严格 owner 过滤，只返回未删除且未过期文件。
- `get_owned_document(db,user_id,document_id)`：非本人一律 404，不泄漏是否存在。
- `attach_document_to_assistant_message(db,document_id,message_id,user_id)`：校验 message 为同用户、同会话 assistant 消息。
- `delete_owned_document(db,user_id,document_id)`：标记删除后删除存储文件；幂等。
- `list_expired_documents(db,now)` / `expire_document(db,...)`：过期清理，不影响其他用户。

### 4.4 `documents/generation_service.py` — 核心编排与文件落盘

| 函数 | 说明 |
|---|---|
| `generate_document(db, request: GenerationRequest)` | 唯一生成入口。先验证服务开关、身份、会话归属、单轮/每日配额和幂等键；创建任务 → 构建草稿 → 选择模板 → 分派渲染 → verify → 校验大小及 SHA → 原子落盘 → 事务提交 Document 及 Job ready → 仅返回安全 artifact 元数据。失败必须标失败并清临时文件 |
| `select_renderer(doc_format)` | `docx→render_word+verify_docx`、`pptx→render_pptx+verify_pptx`，只接受两个枚举值，禁止模型指定 Python 函数名或路径 |
| `create_temp_artifact(job,doc_format)` | 调用既有 `storage.allocate_temp_path(...)`，私有路径，不在 static/public 下 |
| `render_and_verify(draft,format,path,template)` | 调用既有 renderer、verify；用 `storage.validate_generated_file` 检查 ZIP 格式和大小；确认 `.docx/.pptx` 真能由 `python-docx`/`python-pptx` 打开 |
| `finalize_artifact(job,temp_path,...)` | 调用既有 `storage.build_storage_key` 和 `finalize_file`，保存 SHA、大小与生命周期，不可通过 URL 直接访问物理文件 |
| `to_document_artifact(doc)` | 映射到现有 Pydantic `DocumentArtifact`，只暴露 ID、格式、文件名、大小、到期时间和 `/api/v1/documents/{id}/download` |
| `cleanup_expired_documents(db,now)` | 定时/管理 CLI 执行，校验真实存储路径归属后删除，失败留重试记录 |

**数据库与文件一致性**：不能在文件尚未生成时把 `status` 设为 ready；生成成功但 DB 提交失败须清理该临时/最终文件；若已有 ready 文档且幂等 Key 一致返回之前 artifact；多任务并发使用 DB 唯一约束与状态机避免重复，不能依赖进程内布尔锁。可接受服务端同步生成，但必须限制 150 秒且下载链接在完成后出现；真实大模型调用耗时较长时建议使用已经设计的 Job 状态并在客户端查询，不要另造业务思想。

### 4.5 Agent 工具：只增加两个工具，不改聊天入口

当前 `agent_tools.py` 注册 `get_user_preferences/get_weather/search_attractions/search_food/search_travel_knowledge/plan_navigation`；在 `AGENT_TOOL_NAMES` 和 `_TOOL_PARAMETERS` 中增加：

```text
create_travel_docx(request_description, template_id?)
create_travel_pptx(request_description, template_id?)
```

**不得由模型传 `user_id/conversation_id/storage_path`**；工具实现从服务端 `context` 读取已认证 user/当前会话/db 等，调用 `generation_service.generate_document`，返回既有 `build_safe_tool_result`。这两个工具只在 `document_export_enabled=True` 时注册，注册前检查依赖。与 `agent_tools.execute_tool()` 的现有 dispatcher 兼容；不允许让 DeepSeek 生成 Python 源码再 `exec` 执行。

精确新增函数：

- `create_travel_docx_tool(context,request_description,template_id=None)`：形成 `GenerationRequest(doc_format='docx',...)`，统一走生成服务。
- `create_travel_pptx_tool(...)`：相同逻辑，格式 `pptx`。
- `build_document_tool_definition(format)`：复用既有 JSON Schema 规范，工具只能接收文档任务描述/模板 ID；目标长度/时间/城市由后端解析。
- `extract_document_artifacts(tool_results)`：只取实际生成成功且 DB-ready 的 artifact，不采纳模型自报 URL；去重并限制每轮 2 份。

将工具结果加入当前 `agent_service.run_tool_loop()` 的活动记录；`handle_user_message()` 保存最终 assistant 后，绑定 `assistant_message_id`。**注意当前 `context` 是否可直接存 SQLAlchemy Session：若 session 不在 context，使用服务端注入的 request-scoped 文档执行器，不让模型影响 DB；测试多轮 Tool Call 事务行为**。完成后返回 `ChatSendResponse.artifacts`，刷新历史时通过 `/documents?conversation_id=...` 映射 assistant_message_id 展示持久附件。

### 4.6 文件 API：`backend/app/api/routes/documents.py`

由 `api/router.py` include（当前不存在，不要只建文件不注册）。

| 路径 | 函数 | 必做检查 |
|---|---|---|
| `GET /api/v1/documents?conversation_id=...` | `list_documents_endpoint` | 当前用户归属、会话归属；只返回合法安全元数据及 assistant_message_id |
| `GET /api/v1/documents/{document_id}` | `get_document_endpoint` | user_id owner、不公开磁盘路径；过期 410/404 |
| `GET /api/v1/documents/{document_id}/download` | `download_document_endpoint` | owner、ready、未过期、文件存在、SHA/大小有效；`FileResponse` 文件名 UTF-8、正确 MIME、`Content-Disposition: attachment`、`Cache-Control: private, no-store` |
| `DELETE /api/v1/documents/{document_id}` | `delete_document_endpoint` | 仅本人、文件元数据及物理文件按既有生命周期删除 |
| `GET /api/v1/documents/jobs/{job_id}` | `get_job_endpoint` | 若前端采取状态轮询，只暴露安全状态与 error_code，必须 owner |

不能使用任意请求参数拼物理路径；下载必须走数据库中已批准的 `storage_key` 和 `storage.get_storage_path`。

### 4.7 前端真实文件卡片

`frontend/src/api/documents.js`：`getDocuments(conversationId)`、`getDocument(id)`、`getJob(id)`、`deleteDocument(id)`，下载 `downloadDocument(id)` 用已有 Cookie 认证的 `http.get(...,{responseType:'blob'})`，检查 MIME/状态，用 `URL.createObjectURL` + `<a download>` 触发并 revoke；不要浏览器直接跳未鉴权的 `/static` 文件。

`frontend/src/components/ai/GeneratedDocumentCard.vue`：props `artifact`，显示 `filename/format/size/expires_at`，下载按钮触发 `downloadDocument`；loading 和失败显示可重试，过期不可下载；引用真实元数据，不根据回复文本猜测文件 ID。`ChatMessage.vue` 仅对 assistant 展示附件卡片，`MessageList.vue` 把 store 中 `artifactsByMessageId[message.id]` 传下去。

`frontend/src/stores/chat.js`：

- `normalizeArtifact(value)`：检查 `id, filename, format, status, download_url` 等白名单字段；
- `artifactsByMessageId: {}`：响应 `data.artifacts` 映射到对应 assistant message；
- `loadConversationDocuments(conversationId)`：历史消息加载时访问 `GET /documents` 并按 assistant_message_id 分组，防止刷新丢卡片；
- 发送与切会话时，沿用 `requestSeq` 和 `activeConversationId` 防止旧响应串到新会话；
- `resetChat()` 清空文件缓存，避免账号切换泄漏。

`backend/app/schemas/chat.py` 中 `ChatSendResponse` 加 `artifacts: list[DocumentArtifact] = Field(default_factory=list)`，老客户端仍可正常忽略新字段；历史消息 Schema 不强制加物理路径。`frontend/src/i18n/{zh-CN,en-US}.js` 增加下载中/过期/格式等文案。

### 4.8 文档验收（必须真文件）

**D01** 仅输入“成都三日游生成 Word”触发 `create_travel_docx`；**D02** “生成 PPT”触发 `create_travel_pptx`；**D03** 生成 `.docx` 可用 `docx.Document` 打开并含 3 天内容；**D04** `.pptx` 可用 `Presentation` 打开且包含标题/每日行程；**D05** 缺关键城市/天数须澄清；**D06** 模型输入不能控制路径/函数；**D07** 文件位于私有目录，数据库只存相对 storage_key；**D08** 403/404 非 owner 下载失败；**D09** 原对话刷新附件仍显示；**D10** 超时/失败时不显示成功附件；**D11** 并发同幂等 Key 只有一个 Job；**D12** 过期清理安全；**D13** 中英文文件；**D14** RAG/记忆关闭时仍能生成基本行程，无法验证的动态信息标注未知；**D15** 旧聊天/天气工具回归通过。

---

## 5. 10 篇知识资料：确保 MySQL + Milvus Lite 真正同步

### 5.1 为什么不能只运行一次 ingest 就宣布成功

当前 `backend/app/data/knowledge_sources/manifest.json` 中 10 个 `approved=true`，文件也在同目录。现有 `scripts/rag_ingest.py` 已支持 `--manifest`、`--dry-run`；`indexing_service.ingest_file` 做清洗→分块→embedding→upsert→发布。然而重复来源可能被去重跳过：**如果数据库里已经有 published 文档，但 Milvus Lite 文件因路径改变/重建而缺少向量，仅重跑 ingest 不一定自动恢复全部缺失向量。** 必须增加独立逐项核验/补向量脚本。

推荐使用 Linux/WSL2 部署 Milvus Lite，避免 Windows 原生环境 FAISS 索引持久化限制。**开发环境与正式运行必须使用同一个配置的 `RAG_MILVUS_URI`、`RAG_COLLECTION`、`RAG_EMBEDDING_PROVIDER`、`RAG_EMBEDDING_MODEL` 和索引版本**；不能用测试用 hash embedding 向量冒充真实 BGE-M3 结果。

### 5.2 实际运行命令（在 `backend/`）

```bash
python -m pip install -r requirements.txt
python -m pip install -r requirements-rag.txt
alembic upgrade head

# 只解析文件，不入库
python scripts/rag_ingest.py --manifest app/data/knowledge_sources/manifest.json --dry-run

# 正式入库：此处必须在 .env 中使用 RAG_EMBEDDING_PROVIDER=bge-m3，1024维
python scripts/rag_ingest.py --manifest app/data/knowledge_sources/manifest.json

# 全量逐篇/逐 chunk/逐向量检查；失败退出非零
python scripts/verify_knowledge_10.py --manifest app/data/knowledge_sources/manifest.json --check

# 仅当缺失向量时，修复 MySQL 已 published、ready 的同版本 chunk
python scripts/verify_knowledge_10.py --manifest app/data/knowledge_sources/manifest.json --repair-vectors
python scripts/verify_knowledge_10.py --manifest app/data/knowledge_sources/manifest.json --check

# 用另一进程重新打开 Milvus Lite，做真实问答检索
python scripts/rag_smoke_test.py --query "成都武侯祠历史"
```

**处理失败规则**：本地文件丢失、许可审核未通过、MySQL 文档缺失、chunk 0 条、状态不是 published/ready、向量缺失、索引版本不一致、返回的向量维度不对，均视为未通过。修复模式仅允许补写**同版本已发布**的缺失向量；版本不一致不得偷偷覆盖，必须显式执行全量重建/版本迁移并再验证。

### 5.3 完整验证脚本的设计（实现文件 `backend/scripts/verify_knowledge_10.py`）

必须使用现有 `app.db.session.SessionLocal`、`app.models.knowledge_document.KnowledgeDocument`、`app.models.knowledge_chunk.KnowledgeChunk`、`rag.embedding_provider.get_embedding_provider`、`rag.vector_store.get_vector_store`，**不要创建第二套 embedding 或 vector 数据库**。

| 函数 | 实现要求 |
|---|---|
| `load_manifest(path)` | JSON 解析，必须恰好 10 个不同 `source_url` + 不同文档路径；`approved is True`；文件必须位于已批准的 `knowledge_sources` 根目录下且存在，拒绝 `../` 与软链接逃逸 |
| `find_published_document(db,meta)` | 以规范 `source_url` + title 比对 MySQL；若曾存在重复记录必须报告而不默默选一条；必须 `status='published'` |
| `load_ready_chunks(db,doc)` | `KnowledgeChunk.document_id` 查询，至少 1 条；所有非 deleted chunk 必须 `index_status='ready'`、`vector_id` 非空、`content` 非空、`index_version` 与当前 Embedding Provider 一致 |
| `get_milvus_ids(vectors, ids)` | 使用 MilvusClient 的 `query` API 分批按 `vector_id in [...]` 检索，返回真实存在的主键；**不能仅依赖 `row_count`**，因为其他文件也在同 collection；处理 collection 不存在时返回缺失；查出维度不匹配按失败处理 |
| `check_one_entry(db,meta,vectors,embedding)` | 找文档与 ready chunks，分别核对数量、向量 ID 集合、版本、维度；输出 `title/doc_id/expected/actual/missing/status` |
| `repair_missing_vectors(db,doc,chunks,missing_ids,vectors,embedding)` | 仅针对已发布、ready、同版本缺失向量；按现有 `embedding.embed_documents([chunk.content,...])` 重新产生真实向量，调用现有 `vectors.upsert(rows)`；row 字段严格与现有 `vector_store.SCALAR_FIELDS` 一致：`vector_id,embedding,chunk_id,document_id,status='published',category,primary_adcode,index_version`；执行后重新 query 同批 ID 验证，再 `commit` 相关记录（如果有事务变更），否则非零退出 |
| `write_report(rows,path)` | 输出 `json` 机器可读报告，包含版本、每篇计数、缺失 ID、结果和失败原因；不可写入 Key |
| `main(argv)` | `--check` 纯验证；`--repair-vectors` 显式修复；`--manifest`；`--report`；`--check` 不下载模型时也能验证当前 `provider.version`，但修复必须真实加载 BGE-M3；任一失败退出码 1，参数错退出码 2，全部通过退出码 0 |

**本交付包已经附有 `backend/scripts/verify_knowledge_10.py` 的可执行初版，Codex 必须将它复制进仓库、核对当前依赖版本和 Milvus 客户端契约，并真实运行、修正与验收；脚本存在本身仍不能作为完成证明。** 如现有 `MilvusLiteVectorStore` 没有 `get_existing_vector_ids(ids)`，请在 `vector_store.py` 添加公开封装：加载 collection → 批量 `query(filter=...,output_fields=['vector_id'])` → 返回 `set[str]`，不要在脚本长期依赖 `_ensure_client()` 私有方法。需要确保 JSON 转义表达式只由数据库保存的合法 hash ID 构造；不允许用户直传过滤字符串。

核验逻辑形式：

```python
for entry in manifest_entries:
    doc = find_published_document(db, entry)
    chunks = load_ready_chunks(db, doc)
    expected = {c.vector_id for c in chunks}
    actual = vectors.get_existing_vector_ids(sorted(expected))
    missing = expected - actual
    if missing and repair:
        repair_missing_vectors(db, doc, chunks, missing, vectors, embedding)
        actual = vectors.get_existing_vector_ids(sorted(expected))
    assert actual == expected, f"{entry['title']}: missing={expected - actual}"
assert len(manifest_entries) == 10
```

这段是核心算法示意。实现时必须处理错误列表而不是让第一篇异常遮蔽其他 9 篇；返回详细报告并在结束时非零退出。

`--check` 还需逐篇执行**真实向量检索**：对其中一段 `chunk.content` 使用同一 embedding 模型 `embed_query` 检索 Top-K，至少有可验证 ID 命中，再通过既有 `knowledge_repository.get_published_chunks_by_ids()` 回查 MySQL；仅查“有向量”不足以证明问答可召回。不要使用“10 文档=10 个向量”的错误假设，一篇可能有多个 chunk。

### 5.4 RAG 服务开启策略

`RAG_ENABLED` 是**后台部署能力开关**，不是用户偏好。建议**先完成上述验证，再在服务器 `.env` 设置 `RAG_ENABLED=true`、`RAG_LOCAL_ENABLED=true`**，让本地知识库成为真正可用的能力。随后重启后端，并用 `/api/v1/rag/status` 验证 `enabled` 与真实索引状态。`RAG_WEB_ENABLED=true` 只代表后端允许使用搜索服务，实际是否联网由 **每个用户的 `web_search_enabled`** 进一步控制（见 §6）。缺少 Tavily Key/其他受支持服务商时，用户开关应显示 disabled/不可用并说明原因。

**特别警告**：必须避免在用户未授权联网时让 `search_travel_knowledge` Tool 或 RAG 预取独自触发外部搜索；不能只在前端隐藏“联网”按钮但后端仍启用。

---

## 6. AI 聊天框四个开关及悬浮说明

### 6.1 UI 位置和文案

在 `frontend/src/components/ai/ChatPanel.vue` 中，建议**直接在 `ChatInput` 上方**加入 `ChatFeatureControls.vue`；不要藏在主页通用“设置”中。窄屏可两行，但所有开关都在可见聊天区域。Element Plus `el-tooltip` 的 `content`/`placement=top` 用于**鼠标悬停才显示解释**；不要把说明文本永远放在控件旁边。`el-switch` 要有明确的文本标签和 `aria-label`，移动端可点击 `?` 查看同样内容（tooltip focus/click 触发），兼顾可访问性。

| 开关 | 新用户默认 | 精确说明中文（i18n） | 英文含义（需逐项翻译） |
|---|---|---|---|
| 跨会话历史共享 | **关** | “开启后，AI 可在你的授权范围内检索其他对话中与当前问题相关的历史内容；不会合并或公开原始聊天记录。可随时关闭。” | Use relevant history from your other chats; original records remain separate; can disable anytime. |
| 长期画像学习 | **关** | “开启后，系统可从你的对话中提取稳定旅行偏好、预算及习惯，用于改进个性化建议；可以查看、编辑和删除记忆。” | Learn stable preferences and travel habits; manage/delete memory. |
| 联网搜索 | **关** | “开启后，AI 在需要最新资料或本地知识不足时可以查询公开网页，并在回答中展示真实来源；关闭后不使用网页搜索。” | Allow on-demand public web search and source references. |
| 多智能体讨论 | **开** | “开启后，DeepSeek 可与豆包、通义千问对复杂旅行问题进行交叉分析，再整合回答；可能增加等待时间。关闭后仍使用普通 AI 对话。” | Optional multi-model review; extra latency; normal AI chat if disabled. |

不允许把 Tooltip 文本拼进模型 Prompt。开关状态只由认证后端控制，不让模型自己调用管理开关。

### 6.2 复用已有记忆接口（不要建第二套授权表）

当前 `backend/app/api/routes/memory.py` 已有：

```http
GET   /api/v1/memory/settings
PATCH /api/v1/memory/settings
Content-Type: application/json

{"history_enabled":true}
{"profile_learning_enabled":false}
```

服务端按 `get_current_user` 限权；存到现有 `memory_settings`，默认两者 false；用户切换时调用原有 `frontend/src/stores/memory.js` 的 `setConsent({history_enabled:value})` / `setConsent({profile_learning_enabled:value})`。`ChatFeatureControls` 用 `useMemoryStore()` 的后端确认状态作 `model-value`，禁用 `isSaving` 时重复请求，失败恢复旧值。**关闭历史授权必须立刻停止下次跨会话检索；关闭画像学习必须停止之后的自动提取，但对于已确认/手动偏好是否仍提供给模型，保持现有记忆规则，不要偷偷删除用户数据。**

当前授权原本在 `frontend/src/components/memory/MemorySettingsPanel.vue`，**保留完整管理页**（记忆编辑、来源排除等），聊天栏增加快捷开关并联动同一 Pinia store，严禁维护两个相互矛盾的本地状态。

### 6.3 新增用户功能设置表与数据库迁移

`backend/app/models/assistant_settings.py`：

```python
class AssistantSettings(Base):
    __tablename__ = "assistant_settings"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    web_search_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    multi_agent_debate_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
```

不要复制上面的示意而忽略当前 `users.id` 的 SQL 类型；精确匹配原 `User` 模型。新增 `0006_assistant_settings.py`，`down_revision='0005_document_generation'`（若当前 head 已变化，按实际 head 递增）。使用带默认值的非空字段；**新增/既有用户没有设置行时返回 `{web_search_enabled:false,multi_agent_debate_enabled:true,revision:0}`**，懒创建或用户注册时建立都可以，必须幂等。

这一设置作用域为**当前已认证用户**，跨其全部会话持久化；不会修改别的用户，也不是一个会话的临时参数。如果 UI 上允许暂时关闭“单轮联网”，也要以本表作为默认并且在服务器核验；本任务不要求额外单轮按钮。

### 6.4 配置：全局“允许能力” + 用户“选择使用”

`.env` 是部署管理员控制能力，不允许用户界面直接修改。统一有效规则：

```python
can_search_web = (
    settings.rag_enabled
    and settings.rag_web_enabled
    and search_provider.enabled
    and current_user_settings.web_search_enabled
)

can_run_debate = (
    settings.multi_agent_debate_enabled
    and current_user_settings.multi_agent_debate_enabled
    and available_model_count >= 2
)
```

配置建议：

```dotenv
# 先确认 RAG 索引已通过 §5 验证，才打开总能力
RAG_ENABLED=true
RAG_LOCAL_ENABLED=true
# 允许符合条件且用户主动打开联网的请求执行搜索
RAG_WEB_ENABLED=true
WEB_SEARCH_PROVIDER=tavily
TAVILY_API_KEY=<server-only-secret>

# 多智能体能力默认开启（新用户也默认开启；用户可以自行关闭）
MULTI_AGENT_DEBATE_ENABLED=true
MULTI_AGENT_DEBATE_ROUNDS=1
# DOUBAO_API_KEY / DOUBAO_MODEL / QWEN_API_KEY / QWEN_MODEL 继续使用现有 Settings
```

并把 `backend/app/core/config.py` 中 `multi_agent_debate_enabled: bool = True`（服务器默认）与持久化用户默认 true 对齐；提供商未配好则后端返回 `available=false`，前端显示“未配置/不可用”，不要反向把用户的偏好改成 false。**如果后台管理员显式设 `MULTI_AGENT_DEBATE_ENABLED=false`，后台策略优先，不允许用户越权开启。** 同理用户打开联网不应自动开启其已关闭的“跨会话共享”。

### 6.5 新增 `assistant_settings_service.py` 函数

- `get_or_default_settings(db,user_id)`：按 user_id 查；没行时返回 `web=false/debate=true/revision=0`，不把其他用户状态读过来；
- `update_user_settings(db,user_id,patch)`：仅允许改两个白名单字段，事务加锁或 revision 防并发旧值覆盖，返回成功保存后的最新值；
- `get_provider_capabilities(settings)`：检测 RAG 总开关、Tavily 搜索配置、三模型 Key/冷却与服务器能力，返回 `web_available, debate_available, reason_code`，不返回 Key；
- `resolve_effective_features(db,user_id,settings)`：将后台能力、用户偏好及 provider 可用性合成当前请求快照；**快照只用于本次 request**，防止请求过程中用户开关变化导致一半启用一半关闭；
- `reset_cache_for_user(user_id)`：若引入缓存，用户切换后必须失效；建议目前直接 DB 查询避免一致性问题。

### 6.6 新 API：`backend/app/api/routes/assistant_settings.py`

```http
GET /api/v1/assistant/settings
200 {"web_search_enabled":false,"multi_agent_debate_enabled":true,"revision":0,
     "web_available":false,"debate_available":true,"web_reason":"provider_unconfigured"}

PATCH /api/v1/assistant/settings
Content-Type: application/json
{"web_search_enabled":true}
# or
{"multi_agent_debate_enabled":false}
```

Pydantic `AssistantSettingsPatch` 两字段均 `Optional[bool]`，至少一个非 None；严禁 `user_id` 字段；`AssistantSettingsResponse` 返回用户保存值+服务端能力+有效状态+reason_code；权限通过 `get_current_user`。DB 更新失败返回受控错误，UI 不做假成功；用户打开“联网”但后台未配置 Tavily Key 时，允许保存偏好但必须明确 `web_effective=false` 和原因，**界面不得显示已联网成功**。

`backend/app/api/router.py` 追加一次 `router.include_router(assistant_settings.router)`，无需再建第三套认证。`backend/app/api/routes/chat.py` 从当前用户加载有效快照传 `agent_service.handle_user_message(...,feature_snapshot=...)`，或由后者按当前 authenticated user 同步读取；不能从聊天请求正文的 `web_search_enabled` 字段直接决定权限。

### 6.7 后端执行点：防止“按钮关了但 API 仍被调用”

1. `rag/retrieval_service.retrieve_all()` 已有 `allow_web` 参数；从 `feature_snapshot.web_effective` 传入，并与 `settings.rag_web_enabled` 联合判断。
2. `agent_service._prefetch_rag()` 使用相同快照；Tool `search_travel_knowledge` 也必须判断该快照，禁止 Tool 的 `need_latest=true` 绕过用户关闭状态；`rag/web_retriever.retrieve_web` / `web_search_provider` 不得在拒绝时发 HTTP。
3. 多智能体 `_debate_answer()` 在加载 `run_multi_agent_debate` 前先判断 `feature_snapshot.debate_effective`；为尽量复用现有 `run_multi_agent_debate()` 不改逻辑，只需从已有 `context` 传这一布尔开关或在外层短路。**模型内部是否调用辩论由后端决定，不能由模型请求自己开启。**
4. `RAG_ENABLED=false` 表示整个 RAG 都不可用。用户打开联网开关也不能越过总开关，UI 明示“服务端未启用知识检索”。
5. 记忆的 `history_enabled/profile_learning_enabled` 必须分别由现有 `memory_settings` 决定，任何网页搜索或辩论开关都不能触发隐式跨会话权限提升。

### 6.8 前端 `ChatFeatureControls.vue` 与精确函数

新增 `frontend/src/api/assistantSettings.js`：

```javascript
export const getAssistantSettings = () => http.get('/assistant/settings').then(r => r.data)
export const patchAssistantSettings = (patch) => http.patch('/assistant/settings', patch).then(r => r.data)
```

新增 `frontend/src/stores/assistantSettings.js`（Pinia）：

- `state()`：`web_search_enabled=false`、`multi_agent_debate_enabled=true`、`web_available=false`、`debate_available=false`、`isLoading=false`、`isSaving=false`、`revision=0`、`requestSeq=0`；
- `loadSettings()`：GET，确保只采纳最新请求；未登录不发；
- `setWebSearch(value)`：PATCH `{web_search_enabled:Boolean(value)}`；服务器确认后更新状态；不可用时提示原因；
- `setMultiAgentDebate(value)`：PATCH `{multi_agent_debate_enabled:Boolean(value)}`；不乐观更新；
- `reset()`：退出账号时清空并使旧响应失效；
- `effectiveWeb`/`effectiveDebate` getter：根据后端返回的 `*_effective`，不自行猜测能力。

新增 `frontend/src/components/ai/ChatFeatureControls.vue`，这是**单独一个小组件，放在现有 `ChatPanel.vue` 中 `ChatInput` 之前**：

```vue
<template>
  <div class="tm-chat-feature-controls">
    <el-tooltip :content="t('chat.feature_history_help')" placement="top">
      <label><span>{{ t('chat.feature_history') }}</span>
        <el-switch :model-value="memory.settings.history_enabled"
          :loading="memory.isSaving"
          @update:model-value="v => memory.setConsent({ history_enabled: v })" />
      </label>
    </el-tooltip>
    <el-tooltip :content="t('chat.feature_profile_help')" placement="top">
      <label><span>{{ t('chat.feature_profile') }}</span>
        <el-switch :model-value="memory.settings.profile_learning_enabled"
          :loading="memory.isSaving"
          @update:model-value="v => memory.setConsent({ profile_learning_enabled: v })" />
      </label>
    </el-tooltip>
    <el-tooltip :content="t('chat.feature_web_help')" placement="top">
      <label><span>{{ t('chat.feature_web') }}</span>
        <el-switch :model-value="features.web_search_enabled"
          :loading="features.isSaving" :disabled="!features.web_available"
          @update:model-value="features.setWebSearch" />
      </label>
    </el-tooltip>
    <el-tooltip :content="t('chat.feature_debate_help')" placement="top">
      <label><span>{{ t('chat.feature_debate') }}</span>
        <el-switch :model-value="features.multi_agent_debate_enabled"
          :loading="features.isSaving" :disabled="!features.debate_available"
          @update:model-value="features.setMultiAgentDebate" />
      </label>
    </el-tooltip>
  </div>
</template>
```

上述是核心可复制结构，`<script setup>` 中必须 `import {useI18n} from 'vue-i18n'`, `useMemoryStore`, `useAssistantSettingsStore` 并初始化 `const {t}=useI18n()`、`const memory=...`、`const features=...`；在组件挂载时调用 `memory.loadMemory()`、`features.loadSettings()`，或在 `ChatPanel.initializeChat()` 统一调用并去重。注意前端开关禁用时 **仍应让 tooltip 展示“为何不可用”**，因此可以禁用 `el-switch`，但不要禁用外层 tooltip wrapper。

`ChatPanel.vue` 修改：

```vue
<AgentActivity ... />
<ChatFeatureControls />
<ChatInput ... />
```

`frontend/src/i18n/zh-CN.js` 和 `en-US.js` 添加 `chat.feature_history/profile/web/debate` 和四个 `*_help`，精准翻译 §6.1，悬浮说明无需每次在页面常驻。`SettingsPanel.vue` 中已有记忆页继续保留，所有组件共用同一 store。

### 6.9 开关测试

**F01** 新用户：history=false、profile=false、web=false、debate=true；**F02** 开 history 才召回其自己其它会话；**F03** 关闭 history 后下一条不召回；**F04** 关闭 profile 后不再自动学习；**F05** web=false 时 Tavily/网页请求调用次数严格为 0；**F06** web=true+global true+provider available 且问题需要新信息时允许联网；**F07** web=true 但后台关闭时 0 请求并明确 unavailable；**F08** debate=false 时外部豆包/Qwen/DeepSeek 辩论额外请求为 0（原聊天的 DeepSeek 调用正常）；**F09** debate=true 且至少两模型可用完成一次，异常时降级；**F10** 切账号后开关状态不能继承上个用户；**F11** 四个 tooltip 鼠标悬停可见，鼠标移出后消失；**F12** 记忆管理页与聊天开关同步；**F13** 页面刷新仍保留 user-level 选择；**F14** 同一用户两个会话选项一致；**F15** 修改别人的设置不可能（请求无 user_id）；**F16** API Key 不透给浏览器。

---

## 7. 集成验收表（Codex 最终必须逐条填写真实结果）

| 编号 | 运行或测试 | 必须满足的成功条件 |
|---|---|---|
| A01 | `python -c "from app.main import app; print('OK')"` | 无 navigation 导入异常 |
| A02 | `pnpm build` | 无找不到 NavigationView/NavigationChatLink 等错误 |
| A03 | `pytest tests/test_navigation*.py -q` | 导航路由、工具、POI 歧义、模式解析全部通过 |
| A04 | 浏览器景点卡片 → 地图 | 真实景点 POI，页面地图和路线可见 |
| A05 | AI 说“从杭州东站到西湖怎么走” | 调用 `plan_navigation`，可点站内地图链接 |
| A06 | `pytest tests/test_document*.py -q` | 文档生成、权限、幂等、过期测试通过 |
| A07 | `documents_smoke_test.py` | 实际输出可打开 docx 和 pptx |
| A08 | 聊天请求 Word / PPT | Tool 调用后真正生成，卡片可下载，刷新不消失 |
| A09 | 跨用户下载 | 403/404，不泄漏目标文件存在性 |
| A10 | `rag_ingest.py --dry-run` | 10 篇全部解析清洗分块通过 |
| A11 | `rag_ingest.py --manifest ...` | 导入 10 篇全部成功或已有可用版本且验证通过 |
| A12 | `verify_knowledge_10.py --check` | 恰好 10 篇 approved 文档逐一匹配、所有 ready chunks 的真实 Milvus 向量均存在 |
| A13 | 另起进程 `rag_smoke_test.py` | 用 BGE-M3 对武侯祠等真实查询检索并合法引用 |
| A14 | `pytest tests/test_assistant_settings.py -q` | 授权、保存、隔离、有效开关通过 |
| A15 | UI 控制条 | 4 个按钮在 AI 框内，有鼠标悬浮说明 |
| A16 | 关闭联网 | 无 Tavily/网页搜索 HTTP 出站请求 |
| A17 | 关闭辩论 | 原聊天正常，无额外辩论调用 |
| A18 | 开启辩论 | 有效时真实协商，失败正常降级且状态准确 |
| A19 | `pytest tests -q` | 所有既有功能无回归 |
| A20 | `alembic upgrade head` | 仅 0006 产生新增表，0005 原文档表未重复创建 |

**报告格式**：每一项记录 `[PASS/FAIL] 实际命令/页面、结果摘要、测试时间、环境、失败原因`；不能把未执行的项目填 PASS。在线 API 测试需要真实 Key，若没有 Key 应标 `NOT_RUN` 且不能宣称完整验收。

## 8. Codex 可直接执行的项目命令

```bash
# 先从 GitHub 取最新并创建工作分支
 git fetch origin
 git switch master
 git pull --ff-only origin master
 git switch -c feature/complete-agent-navigation

# 后端：在 backend/ 下
python -m pip install -r requirements.txt
python -m pip install -r requirements-rag.txt
alembic upgrade head
python -c "from app.main import app; print('BACKEND_IMPORT_OK')"
python -m pytest tests -q

# RAG：必须使用同一个后端环境与 .env
python scripts/rag_ingest.py --manifest app/data/knowledge_sources/manifest.json --dry-run
python scripts/rag_ingest.py --manifest app/data/knowledge_sources/manifest.json
python scripts/verify_knowledge_10.py --manifest app/data/knowledge_sources/manifest.json --check
python scripts/rag_smoke_test.py --query "成都武侯祠历史"

# 前端：在 frontend/ 下
corepack enable
pnpm install --frozen-lockfile
pnpm build
```

之后使用项目原有 `start-backend.cmd` 和 `start-frontend.cmd` 或等价命令启动，在浏览器实际测试导航、文档卡片和四个开关。启动失败不能跳过；修复后必须重新执行。

### 8.1 官方 API 参考

- 高德路径规划 2.0：https://lbs.amap.com/api/webservice/guide/api/newroute
- 高德 Web 服务 POI 搜索：https://lbs.amap.com/api/webservice/guide/api/search/
- 高德 JS API 2.0 加载：https://lbs.amap.com/api/javascript-api-v2/guide/abc/load
- 高德 JS API 安全密钥/代理：https://lbs.amap.com/api/javascript-api-v2/guide/abc/jscode
- 高德 URI 导航：https://lbs.amap.com/api/uri-api/guide/travel/route

### 8.2 最终交付标准

Codex 应交付**真正修改好的仓库文件**、包含 0006 的可迁移数据库、可运行 `verify_knowledge_10.py` 以及文档生成冒烟脚本、测试、运行日志和验收报告。**本 README 本身不是“功能已经完成”的证据。** 不额外发明新产品功能，不修改已有 UI 大框架，不把讨论中原本的 Agent/RAG/城市记忆方案改成别的架构。只要有一个 P0（构建/启动）或核心流程（导航、Word/PPT、向量验证、权限开关）未通过，就不能给出“全部实现”的完成声明。
