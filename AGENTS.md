# AGENTS.md · 奔云动画控制台

本目录是「字字动画自定义插件（视频 + 图片）＋ `apihk.burncloud.com` 站点侧服务」的**唯一源码源**；
字字动画安装目录里的插件只是"已安装副本"，不要在那里改代码。

## 先查知识库

本地知识库：`E:\AI知识库`（Markdown 单一事实源，直接读文件；语义检索用 MCP 工具 `kb_search` / `kb_ask`，
或 `python E:\AI知识库\.lightrag\kb.py query "关键词"`；改动 `.md` 后要重新 `kb_ingest` 才生效）。

做下面这些任务前，**先读知识库对应文档，再动手**：

- **前端 / 界面 / 排版类任务**（`server\web\records.html`、`plugin\*\ui\`）
  - `E:\AI知识库\02-技术参考\UI组件库\现代UI组件库总览.md`
    ——「先找参照 → 再让 AI 照着实现」的四步工作流、参考图 Prompt 模板、**改老页面 Prompt 模板**、关键观点
  - `E:\AI知识库\02-技术参考\前端规范\`（目前是「待补充」，有前端规范就写在这里）
- **部署 / 站点 / 服务器 / 排查类任务**
  - `E:\AI知识库\01-工作项目\newapi\部署站点与服务器.md`、`E:\AI知识库\01-工作项目\newapi\运维文档\`
  - 本仓库的 `README.md` 与 `docs\部署手册.md`（打版 / 发布 / 部署流程）

## 前端界面类任务的硬性流程

按知识库里「改老页面 Prompt 模板」的三条约束执行：

1. **先给 2-3 个排版方向让我挑**，每个方向说明改了什么、风险在哪、对留白与信息密度的影响；我确认后再出代码。
2. **只改布局 / 间距 / 字号 / 颜色 / 圆角 / 阴影**；数据字段、接口出入参、`id` 与 `data-*` 钩子一律不动。
3. **不引入新依赖**。`records.html` 是无构建的原生 HTML/CSS/JS 单文件，优先用页面里已有的能力。
4. 复用页面既有设计令牌（`:root` 的 `--ink / --ink-2 / --ink-3 / --line / --accent / --radius / --mono`），
   不要引入第二套色板；参考图只借留白与层级，不照搬品牌元素与整页布局。
5. 交付前用无头浏览器（本机 Playwright 的 chromium，在 `%LOCALAPPDATA%\ms-playwright`）**真实渲染截图**验证：
   宽屏 + 窄屏，以及空列表 / 加载中 / 加载失败三种状态。
6. 说明用了哪些现成组件、来源与许可；没引入第三方组件就直接写"无外部组件"。

## 发布 / 部署

- 打版：`tools\build_release.ps1`　发更新目录：`tools\publish_market.ps1`　站点侧：`tools\deploy_server.ps1`
- **只改了 `server\web\records.html` 时不要跑整套 `deploy_server.ps1`**：不必重建 `burncloud-upload` 容器、不必动 Nginx。
  该文件由 Nginx 直接从磁盘读、且带 `Cache-Control: no-store`，`scp` 覆盖
  `root@apihk.burncloud.com:/home/core/data/nginx/html/plugin-market/burncloud_seedance/records.html` 即可。
- 覆盖前先 `cp -a` 备份成 `.bak-<时间>`；覆盖后核对本地与远端 `sha256sum` 一致，再抓一次公网页面确认。
- 上线后自检：`tools\verify_deploy.ps1 -RecordToken <查看页口令>`。

## 规矩

- 任何密钥、令牌都不许写进代码、日志、文档、提交记录；报告里也不要出现明文密钥。
- `tools\*.ps1` 含中文注释，**必须存成带 BOM 的 UTF-8**（PowerShell 5.1 否则按 GBK 读，语法会崩）。
- 线上 `manifest.json` 必须是**无 BOM** 的 UTF-8，且顶层不能出现 `plugin_id` / `version` / `download_url`。
- 改线上 Nginx 配置前必须备份（`deploy_server.ps1` 已内置备份 + 语法测试 + 失败回滚）。
