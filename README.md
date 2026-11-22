# 每日情报推送系统 Daily Digest Bot

> 自动聚合多源资讯 → 大模型摘要 → HTML 卡片式日报 → 推送到微信，全流程无人值守

一个自己每天在用的自动化服务。

## 它做什么

每天定时抓取技术资讯与 GitHub 热门项目，交给大模型摘要，渲染成排版精美的 HTML 卡片，通过 WxPusher 推送到微信。另有一套周报系统，每周汇总一周要点。

**它从 2026 年 10 月起每天自动运行，没有因为一次断网或关机而漏发** —— 这背后是几个工程细节。

## 工程设计上的三个关键点

### 1. 漏发自动补投（可靠性）

定时任务最大的敌人是「机器没开机」「网络断了」「接口挂了」。本系统不假设任务一定成功：

```
每天启动时检查「应发日期清单」与「已发记录」的差集
→ 发现漏发，最多回溯 14 天逐日补齐
→ 补发内容按当日历史数据重新生成，不是简单重发
```

这是「任务计划 + 状态文件」比 cron 裸跑可靠得多的原因。

### 2. 状态去重，保证不重不漏

用独立的 `delivery_ledger.json` 记账：

- 发送前写入「正在发送」，成功后改为「已发送」
- 进程崩溃导致状态不一致时，下次启动能识别并修复
- 多个项目副本共享同一状态目录时，通过文件锁避免重复发送

### 3. 失败降级与重试队列

- 单条资讯抓取失败 → 降级到备用源（头条 / 百度 / IT之家 / 36氪 / 少数派 依次尝试）
- 大模型调用失败 → 降级到模板生成（保证当天一定有内容）
- 推送失败 → 写入 `ai_retry_queue.json`，下次运行重试

## 功能模块

| 模块 | 说明 |
|---|---|
| 日报 | 每天 7:00 资讯 + GitHub 项目，HTML 卡片推送 |
| 周报 | 每周日 14:00 汇总，含数据统计与下周预告 |
| 漏发补投 | 开机后自动检查并补发，最长追溯 14 天 |
| 自动清理 | 存档保留 90 天、日志保留 30 天，自动滚动删除 |
| 配图 | GitHub 项目官方封面 + 新闻头图自动抓取 |

## 技术栈

Python 3 · feedparser（RSS）· requests · 大模型 API（OpenAI 兼容接口）· WxPusher（微信推送）· Windows 任务计划

无第三方框架依赖，单文件主逻辑 + 若干 PowerShell 启动脚本。

## 项目结构

```
daily-digest-bot/
├── daily_digest.py         主逻辑（抓取 / 摘要 / 渲染 / 推送 / 补投）
├── config.example.json     配置模板（复制为 config.json 后填写自己的 Token）
├── run_digest.ps1          日报启动脚本
├── run_weekly.ps1          周报启动脚本
├── run_retry.ps1           失败重试脚本
└── run_dsh_daily.ps1       插件日报脚本
```

## 使用

```bash
# 复制配置模板并填入自己的 Token
copy config.example.json config.json

python daily_digest.py --dry-run        # 只生成不推送
python daily_digest.py                  # 完整流程（含补发）
python daily_digest.py --date 2026-11-01 --dry-run   # 生成指定日期
```

配置好 Windows 任务计划每天 7:00 执行 `run_digest.ps1` 即可。

## 说明

仓库已移除所有真实 Token 与运行状态文件。`config.example.json` 中的 `app_token` 需替换为你自己的 WxPusher 应用 Token。
