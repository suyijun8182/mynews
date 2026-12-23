# 我的新闻 MyNews

每半小时抓取国际与国内新闻，由 AI 选出大事再推送到 Telegram、企业微信、飞书、钉钉、邮件等 14 种渠道。内建 24 个新闻源，也可连接 FreshRSS、另开早中晚三报。
Checks 24 built-in feeds and your FreshRSS every 30 minutes; AI pushes only the major stories to 14 channels. Optional morning, midday and evening digests.

源码与完整文档 / Source & docs：<https://github.com/suyijun8182/mynews>

## 快速开始

已有 MySQL：

```yaml
services:
  mynews:
    image: suyijun8182/mynews:latest
    container_name: mynews
    restart: unless-stopped
    ports:
      - "8844:8844/tcp"
    environment:
      TZ: Asia/Shanghai
      ADMIN_PASSWORD: ""
    volumes:
      - ./data:/app/data
```

`docker compose up -d` 后打开 `http://<本机IP>:8844`，安装向导依次是：填写 MySQL → 设置管理员 → 连接 FreshRSS（可跳过）→ 选推送渠道。
还没有 MySQL：用仓库里的 `docker-compose.with-mysql.yml`（自带 MySQL 8.4）。

不想装 MySQL：用 Linux 一键安装（SQLite）：

```bash
curl -fsSL https://raw.githubusercontent.com/suyijun8182/mynews/main/install.sh | sudo bash
```

## 功能

- 新闻播报：每 30 分钟抓取，AI 写成分节播报，事实附来源、解读单独标注，可接续前几期主线（需开启 AI）；夜间 23:00～07:00 不打扰
- 早报 08:00 / 午间报 12:00 / 晚报 20:00（新安装默认关闭，可分别开启），每篇只推一次
- 三报按分类归并相似报道，每类最多 8 件事，只发送代表标题与链接，网页保留全部新闻
- 本地精选：综合来源覆盖、信息量和时效性排序，不调用 AI
- 14 种渠道，和 EasySub 一致；超长自动拆分，失败重试 3 次，网页上可重推
- 网页版：本期报纸式版面、历史期、推送记录、「查看全部」只读链接
- 只读 FreshRSS（API 密码），密钥加密存储；数据保留 10 天（可改）

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATABASE_URL` | 空 | 留空走安装向导；也可直接写 `mysql+pymysql://…` |
| `TZ` | `Asia/Shanghai` | 早晚报的时区 |
| `HTTP_PORT` | `8844` | Web 端口 |
| `ADMIN_PASSWORD` | 空 | 管理员 admin 的初始密码 |
| `SECRET_KEY` | 自动生成 | 登录签名和密钥加密 |

## 升级

```bash
docker compose pull && docker compose up -d
```

## What's new

- **0.1.8**: 快讯改为新闻播报：分节事实附来源、AI 解读、接续前几期主线、「与你相关」；新增新浪财经 7×24。News broadcast with sourced facts, labeled analysis and running story lines; adds Sina Finance 7x24.
- **0.1.7**: 每 30 分钟抓取、有大事才推的 AI 快讯；24 个内建国际与国内新闻源；AI 总结改为今日总览 + 主题归纳。AI news flash every 30 minutes, 24 built-in feeds, themed summaries.
- **0.1.2**: 本地归并与精选，每类最多 8 件事，只发标题和链接；网页保留全部报道，不调用 AI。Local highlights: up to 8 events per category, headlines and links only, no AI calls.

- **0.1.1**: 修复新闻较多时立即推送出现 DataError；启动时自动扩大旧数据库的整期内容字段，无需手动执行 SQL。Fix large digest storage on MySQL; automatically migrate existing databases.

- **0.1.0**: 首个版本：FreshRSS 早晚报、按分类汇总与去重、可选 AI 今日要点、14 种推送渠道（自动排版拆分、失败重试）、网页版与「查看全部」只读链接、Docker（MySQL）与 Linux 一键安装（SQLite）。First release.

维护者：suyijun8182 与 Claude Code · MIT
