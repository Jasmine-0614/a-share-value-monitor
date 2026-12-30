# A 股长期价值投资自动化监控

基于 **Cloudflare Workers Cron + GitHub Actions + SQLite（独立 `monitor-state` 分支持久化）** 的纯标准库 A 股价值投资监控程序（Python 3.12，零第三方依赖），支持多源自动交易日历、主备行情源自动容灾、三档独立监测频率、15% 安全边际与理想买入区间即时推送、`15:30` 收盘判据与尾盘条件补推、双路 Bark 脱敏推送以及月度自动保活。

---

## 一、全局运行主流程

```mermaid
flowchart TD
    CF["① Cloudflare Workers 提前 1 分钟错峰调度 · 单条 Cron 29,59 1-7 * * 1-5 UTC"]
    CF_MAP{"按 scheduledTime 映射 10 个北京时点？"}
    CF_SKIP["跳过未映射刻度（10:59 / 13:29 / 14:59 / 15:59）与周末 · 零 API 调用"]
    CF_API["POST GitHub workflow_dispatch API（dry_run=false, enforce_window=true · 5xx/429 最多重试 2 次）"]

    KA["旁路保活 keepalive.yml（每月 1 日 / 15 日 00:15 UTC）· 刷新工作流并在 ≥45 天无提交时补空提交"]

    GHA_LOCK["② GitHub Actions 串行队列（concurrency: cancel-in-progress=false）"]
    RESTORE["state-restore：从 monitor-state 分支仅恢复白名单 3 文件（stock_monitor.db / runner_state.json / trading_calendar_cache.json）"]

    WINDOW{"③ 准点时间窗校验（盘中 ≤20 分钟 · 午休 ≤25 分钟 · 15:30 收盘 ≤60 分钟 · 早到 ≤2 分钟自动对齐至 +2s）"}
    CAL{"多源自动交易日历判定（周末 → 14天缓存 → 深交所 API → holiday-cn → 实时上证指数 → 本地兜底）"}
    SKIP_GUARD["安全跳过（休市 / 迟到 / 过早）· 仅记录审计日志，不改数据库、不发 Bark"]

    DEDUP{"④ 按 (trade_date, slot) 双重去重（runner_state + SQLite quotes）"}
    DRY{"是否 dry_run=true？"}
    SKIP_DUP["跳过重复触发（skipped_duplicate）· 防重跑重复推送"]
    DRY_EXEC["dry-run 隔离执行：复制临时库、强关 Bark、不改真实状态、跳过 state-save"]

    DUE["⑤ due_stocks_for_slot：逐股按 SQLite 当前档位筛选到点标的（15:30 覆盖全 5 股）"]
    FETCH["三源退避容灾抓数：新浪财经（主）→ 腾讯行情（备1）→ 东方财富（备2）· 单源退避重试 1 次（1.5s）"]
    DUAL_OK{"至少一个数据源成功？"}
    DUAL_FAIL["全源均失败（退出码 1）：落盘故障计数与事件，不锁定 completed_slots 便于重试"]

    EVAL["⑥ 估值状态机评估（evaluate_price_update）并写入 quotes / stock_state / events"]
    SLOT_TYPE{"当前是否 15:30 收盘判据时点？"}

    PUSH_DAY["⑦A 盘中与日报推送（双路 Bark：BARK_KEY + BARK_URL_2，严格脱敏）"]
    PUSH_CLOSE["⑦B 15:30 收盘判据（2日收盘 +2% 降档/恢复）· 默认静默，仅满足三重条件才补推"]

    SAVE["⑧ 写入 completed_slots 锁定时点 · 非强制快进 push 至 monitor-state 分支 · 上传 14 天日志"]

    CF --> CF_MAP
    CF_MAP -->|否| CF_SKIP
    CF_MAP -->|是| CF_API
    CF_API --> GHA_LOCK
    GHA_LOCK --> RESTORE
    RESTORE --> WINDOW
    WINDOW -->|迟到或过早| SKIP_GUARD
    WINDOW -->|通过| CAL
    CAL -->|休市| SKIP_GUARD
    CAL -->|交易日| DEDUP
    DEDUP -->|已完成| SKIP_DUP
    DEDUP -->|未执行| DRY
    DRY -->|是| DRY_EXEC
    DRY -->|否| DUE
    DUE --> FETCH
    FETCH --> DUAL_OK
    DUAL_OK -->|否| DUAL_FAIL
    DUAL_OK -->|是| EVAL
    EVAL --> SLOT_TYPE
    SLOT_TYPE -->|否 09:30~14:30| PUSH_DAY
    SLOT_TYPE -->|是 15:30| PUSH_CLOSE
    PUSH_DAY --> SAVE
    PUSH_CLOSE --> SAVE
    DUAL_FAIL --> SAVE
    SKIP_GUARD -.->|仅迟到过早或日历缓存更新时| SAVE
    KA -.->|独立保活| GHA_LOCK
```

---

## 二、单股估值状态机与推送决策流程

```mermaid
flowchart TD
    Q["获取单股现价与涨跌幅 change_pct · 写入 SQLite quotes"]
    UP["1. 盘中/监测时刻立即升档（只升不降，支持跳空合并）"]
    UP_RULE["现价 ＜ fair_mid → 低于合理价格均值（档位3）｜ 现价 ≤ fair_high → 处于合理价值区间（档位2）｜ 其余保持 高于合理价值区间（档位1）"]
    IS1530{"当前是否 15:30 静默收盘判据时点？"}

    %% 盘中与日报分支
    BUY{"2A. 理想买入区间状态变化？"}
    BUY_IN["推送【处于理想买入区间】（buy_low ≤ 现价 ≤ buy_high · 状态去重）"]
    BUY_LOW["推送【跌破理想买入区间】（现价 ＜ buy_low · 状态去重）"]

    MOS{"2B. 现价 ≤ PE法/PB法 15%安全边际 且 L3 未激活？"}
    MOS_PUSH["推送【触及15%安全边际】（全标的生效 · 连续 2 日收盘 +2% 后恢复）"]

    T1{"2C. 当前为高于合理价值区间（档位1）？"}
    T1_MOVE["取消日报 · 仅 ｜涨跌幅｜ ≥ 1% 时推送【波动提醒】"]
    REP{"当前为 12:30 或 14:30 日报时点？"}
    REP_1230["12:30 午间日报：推送 12:30 前数据（仅档位 2/3，无标的则静默）"]
    REP_1430["14:30 尾盘日报：推送 12:30 ~ 14:30 余下数据（仅档位 2/3，无标的则静默）"]
    SRC["数据源重试成功 / 通道切换 / 连续失败 3 次 / 恢复 → 即时透明推送"]

    %% 15:30 收盘判据分支
    CLOSE_CHK["3A. 执行 15:30 收盘判据（同日幂等，重复触发不累加天数）"]
    CLOSE_RULE["连续 2 日收盘严格 ＞ 阈值 × 1.02 → 自动降档（档位3→2/1，档位2→1）并恢复 L1~L4 预警资格；未达标则连涨清零"]
    COND1{"3B. 15:30 抓数 处于/跌破理想买入区间 或 ≤ 15%安全边际？"}
    COND2{"3C. 当日 ＜15:30 的全部日报/盘中抓数均未落入上述区间？"}
    COND3{"3D. 当日未发送过理想买入区间或 15%安全边际即时推送？"}
    CLOSE_PUSH["发送【收盘触及提醒】（明确标明 处于/跌破理想买入区间 及/或 ≤ PE/PB法 15%安全边际 · 仍跳过波动/切源/日报）"]
    CLOSE_SILENT["保持完全静默（仅保存收盘价与最新状态，0 条 Bark 推送）"]

    Q --> UP --> UP_RULE --> IS1530

    IS1530 -->|否 09:30~14:30| BUY
    BUY -->|进入区间| BUY_IN --> MOS
    BUY -->|跌破下限| BUY_LOW --> MOS
    BUY -->|无变化| MOS
    MOS -->|是| MOS_PUSH --> T1
    MOS -->|否| T1
    T1 -->|是| T1_MOVE --> SRC
    T1 -->|否 档位2/3| REP
    REP -->|12:30| REP_1230 --> SRC
    REP -->|14:30| REP_1430 --> SRC
    REP -->|其他盘中时点| SRC

    IS1530 -->|是 15:30 全5股| CLOSE_CHK --> CLOSE_RULE --> COND1
    COND1 -->|否| CLOSE_SILENT
    COND1 -->|是| COND2
    COND2 -->|否| CLOSE_SILENT
    COND2 -->|是| COND3
    COND3 -->|否| CLOSE_SILENT
    COND3 -->|是| CLOSE_PUSH
```

---

## 三、10 个北京时点调度表

Cloudflare Workers 使用单条 Cron `29,59 1-7 * * 1-5`（UTC 周一至周五，提前 1 分钟错峰派发以避开整点/半点全球排队高峰；若 Runner 提前到达，`gha_runner.py` 自动等待至计划时间 `+2s` 再抓数），自动跳过 `10:59` / `13:29` / `14:59` / `15:59` 及周末；法定节假日由 `trading_calendar.py` 自动识别跳过。

| 北京时间 | UTC 派发时刻 | 抓数档位 | 迟到容差上限 | 推送 / 汇总行为 |
| :--- | :--- | :--- | :--- | :--- |
| `09:30` | `01:29` | 档位 3 | 20 分钟 | 仅即时提醒（买入区间 / 15%安全边际 / 数据源异常） |
| `10:00` | `01:59` | 档位 2 | 20 分钟 | 仅即时提醒 |
| `10:30` | `02:29` | 档位 3 | 20 分钟 | 仅即时提醒 |
| `11:30` | `03:29` | 档位 3 | 20 分钟 | 仅即时提醒 |
| `12:00` | `03:59` | 档位 1、2 | 25 分钟 | 即时提醒 + 档位 1 `\|涨跌幅\| ≥ 1%` 波动提醒 |
| `12:30` | `04:29` | 无抓数 | 25 分钟 | **午间日报**：推送 `12:30` 前数据（仅档位 2/3，无则静默） |
| `13:00` | `04:59` | 档位 3 | 20 分钟 | 仅即时提醒 |
| `14:00` | `05:59` | 档位 3 | 20 分钟 | 仅即时提醒 |
| `14:30` | `06:29` | 档位 2、3 | 20 分钟 | 即时提醒 + **尾盘日报**：推送 `12:30`～`14:30` 余下数据（仅档位 2/3） |
| `15:30` | `07:29` | **全 5 股（档位 1/2/3）** | 60 分钟 | **收盘判据**（2 日收盘 `+2%` 降档与恢复）；默认静默，仅满足三重条件时补推【收盘触及提醒】 |

---

## 四、当前 5 只监控标的与估值阈值

详见 [`config.json`](./config.json)：

| 标的 | 代码 | 估值法 | 合理价值区间 | 合理均值 (`fair_mid`) | 理想买入区间 | 15% 安全边际 (`L3`) | 初始档位 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 中国神华 | `601088.SH` | PE 法 | `42.00 – 46.00` | `44.00` | `35.00 – 39.00` | `36.98` | 高于合理价值区间（1） |
| 长江电力 | `600900.SH` | PE 法 | `26.00 – 29.00` | `27.50` | `22.00 – 24.00` | `23.58` | 高于合理价值区间（1） |
| 雅戈尔 | `600177.SH` | PE 法 | `7.60 – 9.12` | `8.36` | `7.00 – 7.50` | `7.11` | 高于合理价值区间（1） |
| 工商银行 | `601398.SH` | PB 法 | `6.74 – 7.87` | `7.305` | `6.05 – 6.40` | `6.21` | 高于合理价值区间（1） |
| 招商银行 | `600036.SH` | PB 法 | `42.18 – 46.87` | `44.525` | `37.00 – 40.00` | `37.85` | 低于合理价格均值（3） |

---

## 五、核心文件说明

- [`monitor.py`](./monitor.py)：核心行情抓取（新浪/腾讯/东方财富三源退避容灾）、估值状态机、15% 安全边际与理想买入区间推送、`15:30` 收盘判据及双路 Bark 脱敏推送。
- [`gha_runner.py`](./gha_runner.py)：GitHub Actions 编排入口（准点时间窗守卫、去重、`dry-run` 隔离、`monitor-state` 白名单恢复与非强制快进持久化）。
- [`trading_calendar.py`](./trading_calendar.py)：多源自动 A 股交易日历（深交所 API → `holiday-cn` 镜像 → 上证指数实时校验 → 14 天缓存与本地兜底）。
- [`keepalive.py`](./keepalive.py) / [`.github/workflows/keepalive.yml`](./.github/workflows/keepalive.yml)：每月自动保活与停用恢复。
- [`.github/workflows/stock_monitor.yml`](./.github/workflows/stock_monitor.yml)：监控主工作流（`workflow_dispatch` 入口，串行锁保护）。
- [`cloudflare-worker/`](./cloudflare-worker/README.md)：Cloudflare Workers 准点调度脚本、配置与部署指南。
- [`.env.example`](./.env.example)：Bark 推送环境变量示例（真实密钥仅配置于 GitHub Secrets，严禁入库）。
