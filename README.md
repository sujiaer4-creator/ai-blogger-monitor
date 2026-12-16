# X 中文圈 AI 博主动态监控台

访问地址：https://sujiaer4-creator.github.io/ai-blogger-monitor/

## 自动更新架构

本监控台采用 **GitHub Actions 定时抓取 + `data.json` 静态分发** 架构，彻底解决纯前端直连 `rsshub.app` 被浏览器 CORS 拦截和无实时数据源的问题：

1. `.github/workflows/update-tweets.yml` 每小时（`:17` 分）自动运行，也支持在 Actions 页面随时手动触发。
2. `scripts/fetch_tweets.py` 读取 `bloggers.json` 中已配置 `@handle` 的博主，默认优先使用 `twikit` 快速抓取；若 X 接口变动导致 `twikit` 失败，自动切换至 **Playwright 无头 Chromium 拦截 `UserTweets` GraphQL** 兜底。
3. 抓取结果增量合并写入 `data.json` 并自动提交推送，`index.html` 启动或点击「刷新动态」时自动加载最新 `data.json`。

## 启用自动更新（一次性配置）

### 1. 获取 X Cookie (`auth_token` 和可选 `ct0`)
1. 在浏览器登录 [x.com](https://x.com)（建议使用小号/日常阅读号）。
2. 按 `F12` 打开开发者工具 → **Application（应用）** → **Cookies** → `https://x.com`。
3. 找到并复制 `auth_token` 的值（建议同时复制 `ct0` 的值，可启用更快的 `twikit` 模式）。

### 2. 添加到 GitHub Repository Secrets
打开本仓库的 **Settings → Secrets and variables → Actions → New repository secret**：
- `X_AUTH_TOKEN`：粘贴 `auth_token` 的值（必填）
- `X_CT0`：粘贴 `ct0` 的值（选填，不填时会自动通过 Playwright 或动态获取）

### 3. 手动触发首次抓取
1. 进入仓库的 **Actions → Update X Tweets → Run workflow**。
2. 等待约 1~2 分钟运行完成并自动提交 `data.json`。
3. 刷新监控台页面，即可看到真实最新推文与实际更新时间。

> 提示：若未来提示 `X_AUTH_TOKEN 已过期或无效`，重新复制浏览器中最新的 `auth_token` / `ct0` 更新 Secret 即可。

## 自定义监控博主
直接编辑 `bloggers.json`，为更多博主补全 `"handle"` 字段（不含 `@`）或调整 `"vip": true`，下次定时抓取即会自动生效。
