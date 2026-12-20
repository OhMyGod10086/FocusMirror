# FocusMirror C 线前端交接

## 当前状态

前端初版已实现，可独立演示。页面设计已由负责 C 线的同学查看并认可。真实算法、后端和摄像头链路尚未联调，暂不应将整个项目标记为验收完成。

前端使用原生 HTML、CSS、JavaScript，无 npm 依赖，无构建步骤，无外部字体、图片或 CDN。没有修改 A、B 的代码，也没有修改仓库根目录 README 或 requirements.txt。

## 文件与运行

| 文件 | 内容 |
| --- | --- |
| `static/index.html` | 工作台、历史、指南、校准与报告窗口 |
| `static/style.css` | 桌面与小屏样式、打印样式 |
| `static/app.js` | 页面交互、模拟数据、REST/SSE 接入、Canvas 图表和导出 |
| `static/FRONTEND.md` | 本交接说明 |
| `tests/frontend_logic.test.cjs` | C 线专用逻辑检查，不替代 D 线的系统测试 |

### 独立演示

用 Chrome 或 Edge 双击 `static/index.html`。默认进入演示模式，不启用摄像头，不请求后端。

建议按下列流程体验。

1. 点击“开始校准”，完成模拟睁眼与闭眼采样。
2. 选择 25、45、60 分钟，或填写 1–180 的整数。
3. 点击“开始专注”，观察计时与模拟评分。
4. 使用下方演示控制台触发眨眼、低头和离座。
5. 离座时观察计时暂停，再点击“回到座位”。
6. 开启阅读模式，模拟低头应保持静默。
7. 点击“结束并查看报告”或“快进至结束”，查看图表和事件统计。
8. 尝试保存报告图片，或通过打印窗口保存 PDF。
9. 切换到历史页面，查看示例和本次模拟记录。

首次打开包含 7 次明确标注的示例历史，演示会话保存在本浏览器的 `focusmirror.demo.v1` 下。浏览器限制本地文件存储时会提示，刷新后能否保留记录以浏览器实际行为为准。

### 连接 Flask

B 线提供应用后，在同源地址打开 `http://localhost:5000/?mode=live`。也可打开 `http://localhost:5000/static/index.html?mode=live`。

默认模式始终是 demo。演示与真实模式的切换需要用户主动点击，真实接口失败不会偷偷切回模拟数据。

B 线可使用 Flask 默认的 static 目录，并在 `/` 返回此页面，例如下列代码。

```python
from flask import Flask

app = Flask(__name__)

@app.get("/")
def index():
    return app.send_static_file("index.html")
```

示例只说明首页映射，其他 API 仍由 B 线实现。无需为 `/style.css`、`/app.js` 单独增加路由，页面已处理 Flask 首页与本地文件的资源路径。

如需临时 HTTP 预览，在仓库根目录运行 `python -m http.server 8765 --bind 127.0.0.1`，随后打开 `http://127.0.0.1:8765/static/index.html`。该静态服务只用于演示，不提供真实接口。

## 已实现的 C 线内容

- 工作台、历史趋势、使用指南和响应式样式。
- 摄像头区域、MJPEG 图片接入、加载失败提示和重试。
- 两阶段校准界面，调用后端采样接口。
- 预设时长、自定义整数校验、开始和结束、剩余时间显示。
- 专注评分、事件统计、视觉与声音提醒、声音开关。
- 阅读模式切换和低头提醒静默。
- SSE 接入、断线重连提示、异常字段拦截。
- 历史表格、平均分趋势和单次会话报告。
- Canvas 生成 PNG 报告、浏览器打印与保存 PDF 的入口。
- 独立演示数据、状态触发控制台与模拟记录存储。
- 真实会话刷新恢复、已结束会话核对和本地恢复状态清除入口。

## 与 B 线对齐的接口

| 接口 | 请求 | 前端使用的返回字段 |
| --- | --- | --- |
| `/api/stream` | GET | MJPEG 视频流 |
| `/api/events` | EventSource | 每条 JSON 含 `focus_score`、`event`、`remaining_sec`、`mode`、`ts` |
| `/api/session/start` | POST，`{"duration_min":25}` | 正整数 `session_id`、有效 ISO 时间 `started_at` |
| `/api/session/stop` | POST，无请求体 | 有效 ISO 时间 `ended_at`。报告从 report 接口再读取 |
| `/api/report/<id>` | GET | `avg_score`、`score_series`、`events` |
| `/api/calibrate` | POST，`{"phase":"open"}` 或 `{"phase":"close"}` | 闭眼阶段必须返回正数 `threshold_ear`，睁眼阶段不强制存在最终阈值 |
| `/api/history` | GET | 会话摘要数组 |
| `/api/mode` | POST，`{"mode":"reading"}` 或 `{"mode":"normal"}` | `{"mode":"reading","ok":true}` 或 normal |

SSE 每条分数应在 0–100 内，剩余秒数非负，`event` 仅为 `blink`、`head_down`、`away` 或 JSON null。`mode` 为 normal 或 reading，`ts` 为有效 ISO 时间。前端不接受数字字符串代替数值。

`score_series` 的每项使用 `{"t":0,"score":90}`，t 单位为会话内的秒。events 每项至少包含合法 type，原方案另规定 ts 和 value。平均分没有有效采样时可返回 null，前端显示横线。

历史摘要目前按数据库字段兼容读取。

```json
[
  {
    "id": 1,
    "started_at": "2026-12-20T10:00:00",
    "ended_at": "2026-12-20T10:25:00",
    "duration_min": 25,
    "avg_score": 85.2
  }
]
```

id 也接受 session_id。缺少计划时长或平均分时显示“未提供”或横线。历史页平均分为已返回各会话平均分的算术平均，时长汇总为计划时长之和，不表示实际有效专注时长。

## 当前采用的约定，需要联调确认

1. 原方案的 event 字段无法同时表达“持续离座”和其他事件。当前约定离座期间每秒持续发送 away，回座后发送 null 或其他正常事件。连续 away 在前端只计一次。若后端只在离座瞬间发送一次 away，需要双方补充持续状态契约。
2. blink 和 head_down 每条消息视作一个离散事件，重复发送会重复计数。B 线应在事件边沿生成消息，或双方后续增加事件 ID 去重。
3. 真实模式的计时完全服从 SSE remaining_sec，前端不自行扣减。离座暂停、回座继续和自然结束后的数据库写入由后端负责。到零时前端调用 stop，后端宜支持重复停止同一会话的安全处理。
4. 没有增加手动暂停/继续接口。原方案未定义此类接口，页面只提供离座自动暂停状态。
5. 当前眨眼提醒采用“连续 60 秒未收到眨眼事件”，声音有 8 秒冷却。这是前端体验默认值，未经医学验证，后续可以按小组需求修改。
6. 声音默认开启，但受浏览器自动播放策略影响，需用户点击开始或开启声音后解锁。无音频时保留视觉提示。
7. 图像由后端 OpenCV 读取，网页不调用 getUserMedia，也不主动请求摄像头权限。校准是否真实生效及持久化以后端实现为准。
8. 真实会话恢复只保存 ID、开始时间和计划时长。刷新前的前端计数不会从 SSE 重放，完整统计以最终 report 接口为准。若后端重启，可使用恢复清除按钮，仅清除本浏览器状态，不会替后端停止会话。
9. 页面按单用户本地应用设计。多个浏览器同时控制同一会话、多个 SSE 订阅者和摄像头资源的并发语义需后端统一处理。

## 验证情况与剩余验收

已通过 JavaScript 语法检查，以及 28 项不启动浏览器的自动逻辑检查。检查涉及时长、重复开始、阅读静默、事件计数、数据校验、模拟报告存储、两阶段校准、REST 请求、SSE 连接状态、会话恢复和资源路径。

```powershell
node --check static/app.js
node tests/frontend_logic.test.cjs
```

Node 仅用于开发检查，页面运行不需要 Node。自动检查使用轻量 DOM 替身，不能证明真实浏览器交互、视觉布局或下载功能正确。

尚需真实浏览器确认提示音、PNG 下载、打印 PDF、小屏布局。此前自动浏览器启动失败，出现 Edge 应用程序错误，之后已停止此类测试。没有再次自动启动浏览器。

实际摄像头、真实校准、真实评分、SQLite 历史、完整 REST/SSE 流程需 A、B 完成后联调。前端初版可交接，不代表端到端验收已通过。

## Git 交接状态

代码位于本地 `feature/c-frontend` 分支。尚未创建提交，也未上传 GitHub。新增文件可先供组员审阅，确认后按小组协作方式提交，保留个人贡献记录。
