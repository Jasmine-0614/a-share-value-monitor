# Cloudflare Workers 准点触发配置指南

本目录提供免费的 **Cloudflare Workers Cron** 调度器，用于按北京时间准点调用 GitHub Actions `workflow_dispatch` API，绕过 GitHub 自带 `schedule` 的高峰期排队延迟（通常延迟仅 1～3 秒）。

- **费用**：Cloudflare Workers 免费套餐（每天 10 万次额度，本任务工作日仅触发 14 次、实际请求 GitHub 10 次，完全免费、无需绑卡）。
- **安全**：
  - 使用**最小权限 Fine-Grained PAT**（仅限本仓库 `Actions: Read and write`），存在 Cloudflare 加密 Secret 中，不入库、不打印。
  - Worker 的公网 HTTP 接口仅为只读健康检查，**不提供**无鉴权触发能力。
  - 调用 `workflow_dispatch` 时强制传 `enforce_window="true"`，GitHub Actions 端仍会严格校验准点时间窗、A 股交易日历与每时点去重（与当前保留的兜底 `schedule` 不会重复推送）。

---

## 第一步：创建最小权限 GitHub Fine-Grained PAT

1. 打开 GitHub：**Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**。
2. 填写：
   - **Token name**：例如 `a-share-monitor-cf-cron`
   - **Expiration**：按需选择（如 90 天、1 年或个人仓库可选 `No expiration`）
   - **Repository access**：选择 **Only select repositories** → 仅勾选 `Jasmine-0614/a-share-value-monitor`
   - **Permissions → Repository permissions**：
     - **Actions**：选择 **Read and write**
     - （`Metadata: Read-only` 会自动勾选，其余权限全部保持 `No access`）
3. 点击 **Generate token**，复制生成的 Token（只显示一次，先暂存，下一步直接填入 Cloudflare Secret）。

---

## 第二步：部署 Cloudflare Worker（网页 2 分钟免命令行版）

> 如本机已有 Node.js，也可在仓库根目录运行 `cd cloudflare-worker && npx wrangler deploy && npx wrangler secret put GITHUB_TOKEN` 一键部署；若不想装命令行工具，直接按下面网页操作即可。

1. 登录 [Cloudflare Dashboard](https://dash.cloudflare.com/)（免费注册即可）。
2. 左侧进入 **Compute (Workers) → Workers & Pages → Create → Start with Hello World!**。
3. 名称填 `a-share-value-monitor-cron`，点击 **Deploy**。
4. 点击 **Edit code**，清空默认代码，将本仓库 [`cloudflare-worker/worker.js`](./worker.js) 的全部内容完整粘贴进去，点击右上角 **Deploy**。
5. 返回该 Worker 页面，进入 **Settings → Variables and Secrets → Add**：
   - **Type**：选择 **Secret**（加密保存）
   - **Variable name**：`GITHUB_TOKEN`
   - **Value**：粘贴第一步生成的 Fine-Grained PAT
   - 点击 **Deploy / Save**
   - *(可选)* 仓库名/分支已默认为 `Jasmine-0614` / `a-share-value-monitor` / `stock_monitor.yml` / `main`，无需额外填写普通环境变量。
6. 进入 **Settings → Trigger Events（或 Triggers）→ Cron Triggers → Add Cron Trigger**：
   - 输入单条表达式（提前 1 分钟错峰派发，避开全球 `:00`/`:30` UTC 高峰拥堵）：
     ```text
     29,59 1-7 * * 1-5
     ```
   - 点击 **Add** 保存。（Cloudflare 官方说明新增 Cron 约需几分钟至 15 分钟在全球生效。）

---

## 时点对照表（1 条 Cron 覆盖全部 10 个时点，提前 1 分钟错峰派发）

| UTC 触发时刻 | 北京时间（UTC+8） | 动作 |
| :--- | :--- | :--- |
| `01:29` | **`09:29`（对齐 `09:30`）** | 触发 `slot=09:30`（早到自动等至 `09:30:02` 抓数） |
| `01:59` | **`09:59`（对齐 `10:00`）** | 触发 `slot=10:00` |
| `02:29` | **`10:29`（对齐 `10:30`）** | 触发 `slot=10:30` |
| `02:59` | `10:59` | 跳过（不调用 GitHub） |
| `03:29` | **`11:29`（对齐 `11:30`）** | 触发 `slot=11:30` |
| `03:59` | **`11:59`（对齐 `12:00`）** | 触发 `slot=12:00` |
| `04:29` | **`12:29`（对齐 `12:30`）** | 触发 `slot=12:30`（午间日报） |
| `04:59` | **`12:59`（对齐 `13:00`）** | 触发 `slot=13:00` |
| `05:29` | `13:29` | 跳过（不调用 GitHub） |
| `05:59` | **`13:59`（对齐 `14:00`）** | 触发 `slot=14:00` |
| `06:29` | **`14:29`（对齐 `14:30`）** | 触发 `slot=14:30`（尾盘抓数 + 尾盘日报） |
| `06:59` | `14:59` | 跳过（不调用 GitHub） |
| `07:29` | **`15:29`（对齐 `15:30`）** | 触发 `slot=15:30`（静默收盘判据抓数，不推送） |
| `07:59` | `15:59` | 跳过（不调用 GitHub） |

---

## 第三步：验证运行状态

1. **查看 Worker 运行状态**：在 Cloudflare Dashboard 进入 Worker 的 **Observability / Logs** 或 **Settings → Trigger Events → Cron Events**，交易日 `09:30`～`15:30` 应看到状态为 `Ok`。
2. **查看 GitHub Actions 触发结果**：在仓库 **Actions → A-Share Value Monitor** 中，准点触发的记录会显示 `Manually run by Jasmine-0614`（API 触发），且日志显示：
   `外部定时触发 workflow_dispatch (enforce_window=true) -> ... 延迟 X s`。
3. **触发方式说明**：`.github/workflows/stock_monitor.yml` 中原有的 GitHub 原生 `schedule:` 兜底已移除，现由 Cloudflare Workers Cron 统一准点触发，仍支持网页端手动 `Run workflow` 调试。
