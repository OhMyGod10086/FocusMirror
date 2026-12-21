# FocusMirror 专注镜

> 带状态感知的番茄钟 —— Python 综合课程设计

## 这是什么

你坐下、点开始，番茄钟倒计时；中途**低头 / 离座 / 盯屏太久没眨眼**，系统温柔提醒；结束后出一份报告，告诉你这段时间发生了什么。

**它不是测谎仪，也不是监控你的判官。** 摄像头看不到你是在看书还是看手机，所以"专注度分数"只是基于可见姿态的参考，不是客观真理。我们把低头扣分的权重调低了，还加了**阅读模式**——看纸书时点一下，系统就不再判低头。判断权在你手里。

真正有用的三件事：
1. **番茄钟闭环** —— 开始、结束、出报告，比手机计时器多了仪式感和数据
2. **离座记录** —— 人离开摄像头就是离开了，这是物理事实，不靠算法猜
3. **眨眼提醒** —— 盯屏幕久了眨眼变少是真实疲劳信号，提醒休息有生理依据

分数最大的用处不是打分，是让你"意识到"自己刚才走神了（霍桑效应：被观察本身会改变行为）。

## 评分口径（为什么有时一直是 100）

页面上的「此刻专注度」只看**最近 10 秒的滑动窗口**（`config.SCORE_WINDOW_SEC`），是当下状态的快照，**不是整段专注的累计分**：

| 情况 | 扣分 |
|---|---|
| 离座 | 每次 −15 |
| 低头 | 每次 −3（阅读模式下不扣） |
| 10 秒内眨眼超过 8 次 | 一次 −2 |
| 正常坐着、窗口内没有事件 | 不扣分，保持 100 |

所以一直显示 100 说明最近 10 秒没有触发扣分事件，不代表整段专注都没问题。10 秒前的事件会自动移出窗口，分数随之回升。全程表现看结束后的报告（`avg_score` 与事件列表）。

分数是**基于可见姿态的参考**，不是对真实心理状态的测量。摄像头看不到你是在看书还是看手机——看纸书时请打开阅读模式。

## 技术栈

| 层 | 技术 |
|---|---|
| 后端 | Python 3.9–3.14（推荐 3.11 或 3.14）+ Flask |
| 视觉 | MediaPipe **1.5.0** Tasks API（FaceLandmarker / PoseLandmarker） |
| 图像 | OpenCV |
| 数据库 | SQLite（标准库，无需单独安装） |
| 前端 | 原生 HTML / CSS / JavaScript，EventSource 接收 SSE |

## 环境安装

### 1. 安装 Python

用你自己电脑上的 Python 即可，**3.9 到 3.14 都支持**，推荐 3.11 或 3.14。不用额外装旧版本、不用建虚拟环境。

查看版本：
```bash
python --version
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

或手动安装：
```bash
pip install mediapipe==1.5.0 opencv-python flask flask-cors
```

### 3. 模型文件

本仓库的 `models/` 目录已经包含两个模型文件，**克隆下来就有，不用单独下载**：

- `face_landmarker.task`（约 3.6MB）—— 人脸关键点
- `pose_landmarker.task`（约 5.6MB）—— 姿态关键点

> MediaPipe 新版（Tasks API）需要这两个模型文件，老版本是打包在库里的。它们随仓库提交，队友 clone 后即可用。

## 运行

```bash
python app.py
```

然后浏览器打开 <http://localhost:5000>。

> **注意**：根路径默认是**演示模式**（模拟数据，不调用摄像头）。要验证真实检测，请打开 <http://localhost:5000/?mode=live> 并允许浏览器使用摄像头。

- 点"开始专注"前可选时长：25 / 45 / 60 分钟预设，或自定义 1–180 分钟
- 看纸书时打开"阅读模式"，系统不再判低头
- 点"结束"生成专注报告

演示时保持终端里的后端进程运行（关掉画面就断）；结束按 `Ctrl+C` 停止。本地演示即可，不需要上线。

## 项目结构

```
FocusMirror/
├── app.py                 # Flask 入口，只做路由注册
├── config.py              # 阈值、时长等配置集中管理
├── requirements.txt       # 依赖清单
├── models/                # 新版必需：两个 .task 模型文件
│   ├── face_landmarker.task
│   └── pose_landmarker.task
├── algorithm/             # A 线：算法
│   ├── detector.py        # MediaPipe 关键点提取
│   ├── focus_score.py     # 专注度评分
│   └── calibrate.py       # 阈值校准
├── service/               # B 线：服务
│   ├── video_stream.py    # MJPEG 推流
│   ├── event_bus.py       # SSE 事件总线
│   └── db.py              # SQLite 读写
├── routes/                # B 线：接口
│   └── api.py             # REST 接口
├── static/                # C 线：前端
│   ├── index.html
│   ├── style.css
│   └── app.js
├── tests/                 # D 线：测试
│   └── test_api.py
└── README.md              # D 线：文档
```

## 后端接口

摄像头由后端 OpenCV 读取并推 MJPEG 流，前端只负责显示和发指令——MediaPipe 全部在 Python 侧。

| 接口 | 方法 | 请求参数 | 返回 |
|---|---|---|---|
| `/` | GET | 无 | 前端页面 index.html |
| `/api/stream` | GET | 无 | MJPEG 视频流 |
| `/api/events` | GET | 无 | SSE 事件流 |
| `/api/session/start` | POST | `{"duration_min": 25}` | `{"session_id", "started_at"}` |
| `/api/session/stop` | POST | 无 | `{"ended_at", "avg_score", "summary"}` |
| `/api/report/<id>` | GET | 路径参数 session_id | `{"score_series", "events", "avg_score"}` |
| `/api/calibrate` | POST | `{"phase": "open" 或 "close"}` | `{"threshold_ear"}` |
| `/api/history` | GET | 无 | 最近 N 次会话摘要数组 |
| `/api/mode` | POST | `{"mode": "reading" 或 "normal"}` | `{"mode", "ok"}` |

SSE 每 1 秒推一条，格式：
```json
{"focus_score": 85, "event": "blink", "remaining_sec": 1200, "mode": "normal", "ts": "2026-12-19T09:20:00"}
```

`event` 取值严格限定四种：`blink`（眨眼）、`head_down`（低头）、`away`（离座）、`null`（正常）。阅读模式下前端收到 `head_down` 也静默。

## 成员分工

| 线 | 成员 | 负责 | 内容 |
|---|---|---|---|
| A | 陈知雨 | 算法 + PRD | MediaPipe 关键点提取、EAR 眨眼、姿态角、评分、阈值校准、阅读模式 |
| B | 许梓歆 | 后端 | Flask 分层架构、SSE 事件流、MJPEG 推流、SQLite 读写、REST 接口、日志 |
| C | 姚诚浩 | 前端 | 页面、实时画面叠加、看板、双提醒、时长选择、历史趋势、报告导出、美化 |
| D | 布献东 | 测试与文档 | 测试用例、实验报告、演示录屏、Git 规范、提交文档 |

## Git 协作

**核心规则：不要任何人直接改 `main` 分支。** 每人在自己的分支上写，写完发 Pull Request（PR），审查通过后合并。这样既不会互相覆盖，每一笔改动也有据可查。

用 GitHub Desktop（图形界面，不用记命令）：

**一、开工前**
1. 每人克隆仓库到本地（**不要放在 OneDrive 同步目录里**，会和 Git 打架）
2. 开工先点 **Fetch / Pull** 拉最新代码
3. 点顶部 **Current Branch** 下拉 → **New Branch** → 起名（如 `c-frontend`）→ **Create Branch**
4. 建完后确认顶部显示的是**自己的分支名**，不是 `main`

**二、写完代码**
5. 左侧写一句说明（如"小王：完成眨眼 EAR 检测"），点 **Commit**
6. 确认按钮写的是 **Commit to 自己的分支名**，不是 `main`
7. 点 **Push origin**，把分支推到网上

**三、申请合并**
8. 打开 GitHub 网页 → 仓库 → **Pull requests** → **New pull request**
9. `base` 选 `main`，`compare` 选自己的分支，点 **Create pull request**
10. 审查通过后合并；合并完删掉自己的分支，再 **Pull** 一下拿最新代码

**分支命名约定**：`姓名缩写-功能`，如 `a-algorithm`、`b-backend`、`c-frontend`、`d-doc`。分支只写自己负责的部分，别改别人的文件夹。

**审查人（主审）**：仓库管理员 @OhMyGod10086（Abyss）负责审查所有 PR。收到通知后尽快处理，别让 PR 挂着；主审自己发的 PR 由其他成员帮忙看一眼。

**main 分支保护**（管理员做一次）：GitHub 网页 → Settings → Branches → Add branch protection rule → 分支名填 `main` → 勾选 **Require a pull request before merging**。设好后谁都无法直接推 main，系统强制走 PR。

Commit 说明写清楚"谁做了什么"，这是个人贡献的客观证据。卡住在群里说，别两个人改同一个文件。

## 注意事项

- **EAR 阈值、姿态角阈值、评分权重**是经验参考值，联调后实测回填实验报告
- 专注度分数是基于可见姿态的概率估计，不是读心术——报告里如实写局限，比包装成客观真理更得分
- 禁止整仓库克隆 GitHub 项目当作自己的作业
- 最终只交一份文档，命名「项目名称_组名」，含演示、分工、实验报告
