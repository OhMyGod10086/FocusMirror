# FocusMirror 接口契约 v1

> 前后端唯一对齐依据。定稿后冻结，改动必须在群里说明并同步修改本文档。

## 架构约定

- 摄像头由**后端** OpenCV 读取，推 MJPEG 视频流；前端只显示，不碰摄像头权限。
- MediaPipe 全部在 Python 侧（算法线）。
- 状态通过 SSE 每 1 秒推给前端，前端用 `EventSource` 接收。
- 数据存 SQLite，两张表：`sessions`（会话）、`events`（事件）。

## 接口清单

| 接口 | 方法 | 请求参数 | 返回 |
|---|---|---|---|
| `/` | GET | 无 | 前端页面 index.html |
| `/api/stream` | GET | 无 | MJPEG 视频流，`Content-Type: multipart/x-mixed-replace` |
| `/api/events` | GET | 无 | SSE 事件流，`Content-Type: text/event-stream` |
| `/api/session/start` | POST | `{"duration_min": 25}` | `{"session_id": 整数, "started_at": 时间戳}` |
| `/api/session/stop` | POST | 无 | `{"ended_at": 时间戳, "avg_score": 数值, "summary": 对象}` |
| `/api/report/<id>` | GET | 路径参数 session_id | `{"score_series": 数组, "events": 数组, "avg_score": 数值}` |
| `/api/calibrate` | POST | `{"phase": "open" 或 "close"}` | `{"threshold_ear": 数值}` |
| `/api/history` | GET | 无 | 最近 N 次会话的摘要数组 |
| `/api/mode` | POST | `{"mode": "reading" 或 "normal"}` | `{"mode": 当前模式, "ok": true}` |

## SSE 推送格式

每 1 秒推一条：

```json
{"focus_score": 85, "event": "blink", "remaining_sec": 1200, "mode": "normal", "ts": "2026-12-19T09:20:00"}
```

字段说明：

| 字段 | 类型 | 说明 |
|---|---|---|
| `focus_score` | 整数 | 0–100 专注度，滑动窗口算出 |
| `event` | 字符串 | 严格只有四种取值，见下表 |
| `remaining_sec` | 整数 | 剩余秒数，按 `duration_min` 算，前端只显示 |
| `mode` | 字符串 | `normal` 或 `reading` |
| `ts` | 字符串 | ISO 8601 时间戳 |

### event 取值（严格限定，多一种前端就报错）

| 值 | 含义 | 前端处理 |
|---|---|---|
| `blink` | 眨眼 | 记录一次，可轻提示 |
| `head_down` | 低头 | 视觉提示"抬头啦"；**阅读模式下静默** |
| `away` | 离座 | 主要扣分项，提示 |
| `null` | 正常 | 不处理 |

## 前端约定

- 时长选择：25 / 45 / 60 分钟预设 + 自定义（1–180 分钟），随 `duration_min` 传给 `/api/session/start`。
- **剩余时间必须按新时长算**，不要写死 25 分钟；`remaining_sec` 由后端算，前端只显示。
- 阅读模式开关调用 `/api/mode`；开启后收到 `head_down` 也静默。
- 所有数据请求集中在一处封装（如 `fetchStatus()`），便于接口微调时只改一处。

## 数据库表

`sessions`：id、started_at、ended_at、duration_min、avg_score

`events`：id、session_id、type、ts、value

## 变更规则

1. 定稿后如需改动，先在群里说明原因，不能私自改自己那半边。
2. 由提出方修改本文档并更新版本号，全员 Pull 后按新版对齐。
3. 接口字段宁可少不要多——多一个字段前端就要多写一个分支。

## 待实测项

以下为经验参考值，联调后要把实际取值回填实验报告：

- EAR 阈值（默认约 0.25）
- 头部姿态角阈值
- 评分权重（离座 −15、低头 −3、眨眼异常 −2，阅读模式下低头不扣分）
