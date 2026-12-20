# FocusMirror 接口契约 v1

> 本文件是《FocusMirror 专注镜 实现方案与分工》第 3 章的**开发速查版**。
> 内容以 Word 文档为准；两者如有出入，以 Word 文档第 3 章为准。

## 架构约定

- 摄像头由**后端** OpenCV 读取，推 MJPEG 视频流；前端只显示，不碰摄像头权限。
- MediaPipe 全部在 Python 侧（算法线）。
- 状态通过 SSE 每 1 秒推给前端，前端用 `EventSource` 接收。
- 数据存 SQLite，两张表：`sessions`（会话）、`events`（事件）。

## 接口清单

| 接口 | 方法 | 请求参数 | 返回 |
|---|---|---|---|
| `/` | GET | 无 | 前端页面 index.html |
| `/api/stream` | GET | 无 | MJPEG 视频流，Content-Type: multipart/x-mixed-replace |
| `/api/events` | GET | 无 | SSE 事件流，Content-Type: text/event-stream |
| `/api/session/start` | POST | `{"duration_min": 25}` | `{"session_id": 整数, "started_at": 时间戳}` |
| `/api/session/stop` | POST | 无 | `{"ended_at": 时间戳, "avg_score": 数值, "summary": 对象}` |
| `/api/report/<id>` | GET | 路径参数 session_id | `{"score_series": 数组, "events": 数组, "avg_score": 数值}` |
| `/api/calibrate` | POST | `{"phase": "open" 或 "close"}` | `{"threshold_ear": 数值}` |
| `/api/history` | GET | 无 | 最近 N 次会话的摘要数组 |
| `/api/mode` | POST | `{"mode": "reading" 或 "normal"}` | `{"mode": 当前模式, "ok": true}` |

## SSE 推送格式

每 1 秒推一条，前端用 EventSource 接收：

```json
{"focus_score": 85, "event": "blink", "remaining_sec": 1200, "mode": "normal", "ts": "2026-12-19T09:20:00"}
```

`event` 字段取值严格限定四种，多一种前端就报错；`mode` 字段表示当前模式（normal 或 reading）。

### event 取值表

| 取值 | 含义 | 前端动作 |
|---|---|---|
| `blink` | 检测到眨眼 | 眨眼计数 +1，疲劳时提醒 |
| `head_down` | 检测到低头 | 视觉提示"抬头啦"，必要时发声；阅读模式下静默不提示 |
| `away` | 检测到离座 | 暂停计时，状态显示"已离开" |
| `null` | 正常，无事件 | 只更新分数和剩余时间 |

## 报告数据示例

`/api/report/<id>` 返回：

```json
{
  "session_id": 1,
  "avg_score": 82.5,
  "score_series": [{"t": 0, "score": 90}, {"t": 10, "score": 78}],
  "events": [
    {"type": "blink", "ts": "2026-12-19T09:20:05", "value": 0.18},
    {"type": "head_down", "ts": "2026-12-19T09:21:10", "value": 24.5}
  ]
}
```

## 前端约定

- 时长选择：25 / 45 / 60 分钟三个预设按钮 + 自定义输入框（1–180 分钟），选好后把 `duration_min` 随 `/api/session/start` 提交。
- 暂停/继续时剩余时间必须按新时长算，不要写死 25 分钟；`remaining_sec` 由后端按 `duration_min` 计算，前端只管显示。
- 声音提醒用 Web Audio API，默认开启，提供开关。
- 阅读模式开关调用 `/api/mode`，开启后收到 `head_down` 也静默。
- 历史趋势页调 `/api/history` 取最近 N 次会话，报告页调 `/api/report/id`，支持导出图片或打印 PDF。
- 所有取数据的地方集中在一处封装（如 `fetchStatus()`），便于接口微调时只改一处。

## 数据库表

`sessions` 会话表：

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PRIMARY KEY | 会话 ID，自增 |
| started_at | TEXT | 开始时间，ISO 格式 |
| ended_at | TEXT | 结束时间，未结束为空 |
| duration_min | INTEGER | 设定时长，默认 25 |
| avg_score | REAL | 平均专注分 |

`events` 事件表：

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PRIMARY KEY | 事件 ID，自增 |
| session_id | INTEGER | 外键，关联会话 |
| type | TEXT | blink / head_down / away |
| ts | TEXT | 发生时间 |
| value | REAL | 触发时的 EAR 或角度数值 |

历史趋势页直接查 `sessions` 表取最近 N 条即可，不需要额外采集。

## 变更规则

1. 定稿后如需改动，先在群里说明原因，不能私自改自己那半边。
2. 由提出方修改 Word 文档第 3 章和本文件，保持两份一致，全员 Pull 后按新版对齐。
3. 接口字段宁可少不要多——多一个字段前端就要多写一个分支。

## 待实测项

EAR 阈值、姿态角阈值、评分权重均为经验参考值，联调后要把实际取值回填实验报告。
