# A 股长期价值投资监控 — 云端精简版部署说明（Antigravity Remote Agents + Web `/automation`）

本包为纯云端直连精简版，包含全部核心估值参数、独立三档频率、连续 2 日收盘 +2% 自动降档/恢复规则、主备数据源重试与切换透明报告、SQLite 持久化及 Bark 脱敏推送。纯 Python 3.9+ 标准库实现（零第三方依赖），**不包含任何明文密钥**。

## 1. 在 Antigravity Remote Agents 创建项目

1. 在 Antigravity 中新建一个 Remote Agent 项目（例如 `a-share-value-monitor`）。
2. 选择以下任一方式导入代码：
   - **直接上传**：解压 `stock_monitor_cloud_deploy.zip`，将目录内全部文件上传至项目根目录。
   - **关联 GitHub 私有仓库**：新建 **Private** 仓库并推送源码，确保 `.env`、`data/`、`logs/` 已加入 `.gitignore`，切勿提交任何密钥。
3. 在项目终端执行一次初始化与自检：
   ```bash
   python3 -m unittest discover -s tests -v
   python3 monitor.py --init-db
   python3 monitor.py --date 2026-12-22 --slot 12:00 --dry-run
   ```

## 2. 安全配置环境变量（Project Settings > Environment）

打开 **Project Settings > Environment**，新增以下环境变量（不要写入代码或仓库）：

| 变量名 | 示例值 | 说明 |
| :--- | :--- | :--- |
| `BARK_ENABLED` | `true` | 首次试跑建议先设为 `false`，确认日志正常后再开启 |
| `BARK_SERVER_URL` | `https://api.day.app` | 自建 Bark 服务则改为你的域名（不带尾斜杠） |
| `BARK_KEY` | （你的 Bark 设备 Key） | 日志与推送会自动脱敏，严禁明文贴入代码/聊天 |

雅戈尔（600177.SH）初始档位说明：默认 `config.json` 中 `trigger_tier_on_intraday_low` 为 `false`，严格按监测时刻/收盘价判定（2026-12-22 收盘 9.28 > 9.12，保持**档位 1**）；若想按盘中触碰 9.12 元直接从**档位 2**开始，将其改为 `true` 或把该股 `initial_tier` 改为 `2` 即可。

## 3. Web `/automation` 推荐 Cron 与可复制提示词

要精确覆盖交易日 9 个候选时点（**09:30、10:00、10:30、11:30、12:00、13:00、14:00、15:00、15:30**），推荐使用 **2 条精确 cron**（避免多余唤醒；若平台仅允许单条 cron，可用备选 `0,30 9-15 * * 1-5`，`monitor.py` 会自动跳过非候选时点）：

- **Cron 1（整点时点：10:00 / 12:00 / 13:00 / 14:00 / 15:00）**：
  ```cron
  CRON_TZ=Asia/Shanghai
  0 10,12,13,14,15 * * 1-5
  ```
- **Cron 2（半点时点：09:30 / 10:30 / 11:30 / 15:30，其中 15:30 仅核实收盘数据）**：
  ```cron
  CRON_TZ=Asia/Shanghai
  30 9,10,11,15 * * 1-5
  ```

直接复制粘贴给 Web `/automation` 的任务提示词：

```text
请使用北京时间（Asia/Shanghai）运行本项目根目录下的 `python3 monitor.py`。
1. 脚本会自动校验上交所交易日历；非交易日或非候选时点会直接退出，无需额外操作。
2. 仅抓取 SQLite 中当前档位到点的股票（档位1仅12:00；档位2为10:00/12:00/15:00；档位3为09:30/10:30/11:30/13:00/14:00/15:00/15:30，15:30仅核实收盘数据）。
3. 严禁修改 config.json 估值参数、严禁在回复或日志中打印 BARK_KEY 等任何环境变量值。
4. 若命令退出码非 0，或日志出现数据源报错/超时/连续3次失败/通道切换/恢复记录，请原样摘要错误原因与发生时间；正常完成且无异常时保持简短汇报即可。
```

## 4. 首次试运行权限与连通性核实清单

首次跑通前请在云端环境逐项核实：

1. **基础权限**：允许执行 `python3` 脚本、读写 `data/stock_monitor.db` 与 `logs/stock_monitor.log`（确认目录在持久化存储卷上，而非每次运行重置的临时目录）。
2. **出站网络放行域名**：
   - `push2.eastmoney.com`（东方财富主行情源）
   - `hq.sinajs.cn`（新浪财经备行情源）
   - `api.day.app`（或你自建的 Bark 域名）
3. **连通性与限流自检（不打印密钥）**：
   ```bash
   python3 - << 'EOF'
   import urllib.request
   for name, url in [
       ("eastmoney", "https://push2.eastmoney.com/api/qt/stock/get?secid=1.601088&fields=f43,f58"),
       ("sina", "https://hq.sinajs.cn/list=sh601088"),
   ]:
       try:
           req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
           with urllib.request.urlopen(req, timeout=8) as r:
               print(name, "HTTP", r.status, "bytes:", len(r.read()))
       except Exception as e:
           print(name, "FAIL:", type(e).__name__, e)
   EOF
   ```

## 5. 云端环境未实测项（如实标注）

1. **海外云节点访问东方财富 / 新浪接口**：打包沙盒禁用出站网络，海外 IP 是否触发限流、延迟或 403/反爬需在你的 Antigravity Remote Agent 实际运行一次上述连通性脚本核实。
2. **真实 Bark 密钥推送**：未配置且未测试真实 `BARK_KEY` 与 `StockMonitor` 分组到达率。
3. **2027 年上交所完整休市日历表**：`config.json` 仅预置 `2027-01-01`，请在上交所发布 2027 全年休市安排后补齐 `sse_holidays["2027"]`。
4. **Remote Agent SQLite 持久化**：需确认 `data/stock_monitor.db` 在多次 `/automation` 触发之间会保留状态；若容器每次销毁重建，则需配合外部持久化存储或 Git 提交状态快照（注意不要提交 `.env`）。
