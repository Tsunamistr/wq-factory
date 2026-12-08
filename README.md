# WQ Alpha Factory

面向 WorldQuant BRAIN 的**监督自治 Alpha 研究工厂**。

![WQ Alpha Factory dashboard](assets/dashboard.png)

目标不是“让 LLM 随便生成公式”，而是建立一套可以长期运行、持续复盘、不断积累研究资产的生产系统：

- 你设定目标、预算和边界；
- 系统自己规划研究方向、跑回测、做检查、提交 Alpha；
- 你不在的时候也能持续工作，只在异常时通知你；
- 每天/每个研究方向自动生成报告，记录表现、踩坑、亮点和未来方向；
- 固定重复工作交给代码，需要判断和推理的工作交给 LLM。

---

## 当前状态

- 阶段：**M3/M4 完成；M5 基础能力已接入，默认关闭**
- 代码目录：`src/wq_factory/`
- 配置目录：`config/`
- 报告输出：`reports/`（运行时生成，不提交）
- 数据目录：`data/`（SQLite、缓存、日志，运行时生成）

已验证：

- 真实登录；
- 单条、3 条、8 条批量回测；
- 表达式 + 设置 hash 去重；
- 原始结果落库；
- SQLite 任务队列与等待/恢复状态；
- 真实进程重启恢复；
- 平台检查解析、Tier A/B/C 判定；
- self/prod 相关性落库；
- dry-run 提交与 Tier C 拦截；
- 方向状态机、每日调度、预算、暂停/恢复；
- 日报、方向报告、周报、月报；
- 知识库（lessons / highlights / ideas）；
- OpenCode headless Agent（默认关闭）。

尚未验证：6 并发、真实提交、3 天方向切换、Agent 全自动日常计划。

## 快速开始

```bash
cd /home/ubuntu/workspace/worldquant/wq-factory
.venv/bin/wq init
.venv/bin/wq auth check
.venv/bin/wq status

# 提交一条回测
.venv/bin/wq simulate \
  --expression "ts_zscore((assets - debt_lt) / assets, 31)" \
  --region USA --universe TOP3000 --delay 1 --neutralization NONE

# 启动 worker（另开终端或后台）
.venv/bin/wq worker sim --concurrency 6

# 查看任务
.venv/bin/wq job list
.venv/bin/wq job status <job_id>

# 检查一个已完成回测的 Alpha
.venv/bin/wq check <local_alpha_id_or_platform_alpha_id>
.venv/bin/wq worker check --once
.venv/bin/wq evaluation show <local_alpha_id>

# 提交（默认 dry-run；--confirm 才会真正提交）
.venv/bin/wq submit <local_alpha_id>
.venv/bin/wq worker submit --once

# 自治调度（默认会启动 sim/check/submit worker 线程）
.venv/bin/wq run --once --dry-run --no-workers   # 只看计划，不入队
.venv/bin/wq run                                  # 常驻运行
.venv/bin/wq pause
.venv/bin/wq resume
.venv/bin/wq scheduler status
.venv/bin/wq budget

# 方向
.venv/bin/wq direction list
.venv/bin/wq direction create --region USA --delay 1 --universe TOP3000 \
  --dataset-family fundamental --target-pyramid USA/D1/FUNDAMENTAL --activate
.venv/bin/wq direction switch --reason manual

# 报告
.venv/bin/wq report daily
.venv/bin/wq report cycle
.venv/bin/wq report direction <direction_id>
.venv/bin/wq report weekly
.venv/bin/wq report monthly
.venv/bin/wq report search "相关性"
.venv/bin/wq report curate

# 知识
.venv/bin/wq note lesson --title "..." --description "..." --category platform
.venv/bin/wq note highlight --title "..." --description "..."
.venv/bin/wq note idea --title "..." --description "..." --priority 10
.venv/bin/wq knowledge list --type lesson

# Agent（需要显式模型；默认 agents.enabled=false）
.venv/bin/wq agent list
.venv/bin/wq agent run wq-engineer --payload-file /tmp/context.json

# 健康巡检（每 30 分钟由 systemd timer 自动运行）
.venv/bin/wq health check
.venv/bin/wq health check --agent --fix
systemctl list-timers wq-health.timer

# 回测额度（从最近一次模拟响应头读取）
.venv/bin/wq quota
.venv/bin/wq quota --history

# Osmosis 点数（scope = region x delay，每 scope 恰好 100k / ≥10 个 Alpha）
.venv/bin/wq osmosis status
.venv/bin/wq osmosis plan
.venv/bin/wq osmosis maintain --dry-run
.venv/bin/wq osmosis maintain

# 平台文档与论文
.venv/bin/wq research docs "neutralization" --limit 5
.venv/bin/wq research doc understanding-simulation-limits
.venv/bin/wq research arxiv "cross-sectional momentum" --max-results 5
.venv/bin/wq research arxiv "factor investing" --max-results 5 --save
```

### 只读系统面板

```bash
# 本地直接启动（默认 127.0.0.1:8787）
.venv/bin/python -m wq_factory.dashboard.app

# 用 systemd 常驻
sudo cp scripts/wq-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wq-dashboard
systemctl status wq-dashboard

# 远程访问走 SSH 隧道
ssh -L 8787:127.0.0.1:8787 ubuntu@<server>
```

面板只读：SQLite 使用 `mode=ro`，不写库、不触发模拟/检查/提交。页面为 TUI/像素终端风格，CST 展示时间，10 秒刷新顶部指标、30–60 秒刷新各分区。

WorldQuant 平台连接已经可用：

- OpenCode MCP 服务名：`worldquant`
- MCP 启动器：`~/.local/share/cnhkmcp/run_server.py`
- 平台凭证：`~/.config/opencode/cnhkmcp/credentials.json`（权限 600，不进入本项目）

---

## 最终确定的核心决策

| 项目 | 决策 |
|---|---|
| 自治程度 | **监督自治**：你定目标，系统默认持续运行；你随时可暂停/覆盖 |
| 首要目标 | **多样性好、相关性低、金字塔点亮多** |
| 研究方向 | 不固定，可贴近平台 theme/pyramid；只要最终能产出可提交因子 |
| 方向切换 | 至少点亮一个金字塔才切换；连续 3 天无“可提交因子”则强制切换 |
| 探索预算 | **80% 主方向 + 20% 邻域探索** |
| 自动提交 | 允许；每天至少 1 个，目标 1–3 个，质量优先 |
| 质量底线 | **平台提交检查全部通过**；内部质量偏好可以降低，平台硬检查不能降 |
| 回测并发 | 平台 8 个槽位；一个 multi-simulation 占 1 槽，最多 10 条子模拟；起步 6 组 × 10 条 |
| 每日额度 | 5000 次模拟；截止时间 = 额度重置前 5 分钟（当前约北京时间 13:00） |
| 慢操作 | 模拟、提交检查、提交全部异步化，Agent 不阻塞 |
| 混合架构 | 固定流程用代码，判断/推理用 LLM |
| 报告 | 日报 + 领域报告 + 周报/月报，全部落地到 `reports/` |
| 状态存储 | MVP 使用 SQLite；后续可迁移 Postgres |
| 平台接入 | 内核用 BRAIN HTTP API；MCP 用于交互式查询和 Agent 工具 |

---

## 目录结构

```
wq-factory/
├── README.md                 # 本文件：项目总览
├── src/wq_factory/           # 框架代码
│   ├── agents/               # LLM 智能体运行时
│   ├── dashboard/            # 只读监控面板
│   ├── db/                   # SQLite 连接、队列、实体读写
│   ├── evaluation/           # 检查、评分、相关性预筛
│   ├── expressions/          # 表达式解析、lint、arity 校验
│   ├── jobs/                 # Worker：模拟、检查、提交、研究
│   ├── platform/             # BRAIN API 客户端、认证、设置规范化
│   ├── policies/             # 池子规则、方向状态机、提交策略
│   ├── reporting/            # 报告生成与事实聚合
│   ├── research/             # 生成器、主题、论文/论坛检索
│   └── scheduler.py          # 主调度循环
├── tests/                    # 单元测试
├── config/                   # default.yaml、themes.yaml 等配置
├── scripts/                  # 运维脚本
├── assets/                   # README 用的截图
├── data/                     # 运行时数据：SQLite、缓存、日志（不提交）
└── .gitignore
```

设计文档、研究报告和 agent 提示词属于内部资料，不包含在本仓库中。
各模块的用途见 `src/wq_factory/` 下的模块 docstring。
```


---

## 阅读顺序

建议从源码入手，每个模块顶部都有 docstring 说明职责：

1. `src/wq_factory/scheduler.py` — 主调度循环，理解整体节奏
2. `src/wq_factory/platform/client.py` — 平台 API 客户端与限流
3. `src/wq_factory/jobs/` — 各类 Worker（模拟、检查、提交、研究）
4. `src/wq_factory/research/` — 候选生成与主题匹配
5. `src/wq_factory/policies/` — 池子规则、方向状态机、提交策略
6. `src/wq_factory/evaluation/` — 提交前的门槛检查
7. `config/default.yaml` — 所有可调参数与注释

---

## 运行产物

系统运行时会在本地生成以下内容（均不提交）：

- `data/` — SQLite 数据库、缓存、日志
- 报告 — 日报、方向追踪、周报/月报，由 reporting 模块输出

不需要打开数据库，报告是纯 Markdown，用编辑器直接看即可。

---

## 安全与边界

- 平台密码只保存在 `~/.config/opencode/cnhkmcp/credentials.json`，不写入本项目、数据库或报告。
- 自动提交必须经过硬性检查；任何 `FAIL` / `ERROR` 的 Alpha 不提交。
- 提交是串行任务，避免并发导致状态混乱。
- 系统支持暂停开关；你可以随时停止自动提交或整个研究循环。
- 自动提交应遵守平台规则；系统会做限流和去重，但最终使用责任在账户持有人。
