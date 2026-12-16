# 奔云动画控制台 · BurnCloud 中转插件（视频 + 图片）

字字动画自定义插件（视频 + 图片）+ `apihk.burncloud.com` 站点侧配套服务的源码与发布脚本都集中在这里。

以前这些代码散落在字字动画安装目录（`user_resources/plugins/...`）和临时目录里，现在统一收拢到本目录：
**这里是唯一源码源，字字动画目录里的插件只是"已安装副本"**。

## 目录结构

```text
奔云动画控制台/
├── plugin/                     客户端插件
│   ├── burncloud_seedance/     视频插件（放进 user_resources/plugins/video_plugins/）
│   │   ├── main.py             逻辑：上传参考图、建任务、轮询、下载、记录上报、更新检查
│   │   ├── info.json           插件元信息（版本号唯一来源）
│   │   └── ui/                 插件窗口界面（原生 HTML/JS）
│   ├── burncloud_image/        图片插件（放进 user_resources/plugins/image_plugins/）
│   │   ├── main.py             逻辑：上传参考图、调图片接口、落盘、记录上报、更新检查
│   │   ├── info.json           插件元信息（版本号唯一来源）
│   │   └── ui/                 插件窗口界面（原生 HTML/JS）
│   ├── installer/              安装包模板（构建时注入版本号）
│   └── CHANGELOG.md            版本说明，构建时写进线上 changelog
│   └── CHANGELOG-image.md      图片插件版本说明
├── server/                     站点侧（apihk.burncloud.com）
│   ├── gateway/                上传 + 记录网关（独立容器 burncloud-upload）
│   │   ├── burncloud_upload_service.py
│   │   └── docker-compose.yml
│   ├── web/records.html        后台查看页（部署到更新目录）
│   └── nginx/                 站点 Nginx 配置快照（含 /v1/uploads、/v1/plugin/records、/comfyUI）
├── tools/                      构建 / 发布 / 部署 / 校验脚本
├── dist/                       构建产物（market/、安装包、历史归档）
└── docs/                       架构说明与操作手册
```

## 常用命令

```powershell
# 1. 打版：读取 info.json 版本 → 生成更新包、安装包、安装说明、manifest
powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_release.ps1

# 2. 发布到站点更新目录（自动比对远端 sha256）
powershell -NoProfile -ExecutionPolicy Bypass -File tools\publish_market.ps1

# 3. 部署站点侧（网关服务 + 查看页 + Nginx，Nginx 失败自动回滚）
powershell -NoProfile -ExecutionPolicy Bypass -File tools\deploy_server.ps1

# 4. 上线后自检（清单、包哈希、接口鉴权、容器状态）
powershell -NoProfile -ExecutionPolicy Bypass -File tools\verify_deploy.ps1 -RecordToken <查看页口令>
```

## 线上关键位置（apihk.burncloud.com）

| 用途 | 位置 |
|---|---|
| 网关容器 | `burncloud-upload`（独立容器，不动 NewAPI） |
| 网关代码 | `/home/core/data/burncloud-upload/` |
| 上传素材 | `/home/core/data/nginx/html/uploads/`（**24 小时自动清理**） |
| 请求记录 | `/home/core/data/burncloud-upload/records/records-YYYYMMDD.jsonl`（保留 90 天） |
| 控制台账号 | **不另存**：只读复用站点库 `new-api`.`users` / `tokens`（只读账号 `plugin_ro`） |
| 登录会话 | `/home/core/data/burncloud-upload/data/sessions.json`（重建容器不丢） |
| 更新目录 | `/home/core/data/nginx/html/plugin-market/burncloud_seedance/`（视频）<br>`.../plugin-market/burncloud_image/`（图片） |
| 更新清单 | 两个目录各放一份**内容完全相同**的 `manifest.json`，两个插件都读它，发版即一起升级 |
| Nginx 配置 | `/home/core/data/nginx/conf.d/apihk.burncloud.com.conf` |
| 查看页 | <https://apihk.burncloud.com/comfyUI> |

打开页面先登录（**站点账号 + 站点密码**，见下面「用户管理」一节），登录后再切视图（右上角切换）：

- **生成记录**：卡片列表 + 详情弹窗（提示词 / 参考图 / 请求体 / 输出）
- **模型管理**：手动维护的模型清单（增删改、启用停用、排序、导入导出），支持**视频模型**与**图片模型**两类，
  每行显示该模型在站点上的真实渠道（渠道号、类型、启用状态、余额、分组）
- **用户管理**（仅管理员）：**只读镜像**站点账号 —— 名册卡片（账号 / 名称 / 角色 / 状态 / 用户 Token / 密钥数量）
  + 搜索框（按账号 / 名称 / 分组 / 角色过滤）+ 详情抽屉（账号 / 名称 / 角色 / 状态 / 分组 / 额度 /
  完整用户 Token，逐条可复制）；普通用户登录后只看到「我的密钥」。

## 用户管理（只读复用 apihk 站点账号）

- **账号不再另存一份**：网关只读读站点库 `new-api` 的 `users` + `tokens` 两张表
  （原本就用只读账号 `plugin_ro` 读 `abilities` / `channels`，现在多授这两张表的 SELECT）。
- **登录 = 站点账号 + 站点登录密码**：密码按站点自己的规则在网关侧**只读比对**（站点存的是
  argon2id 或 bcrypt 哈希，两种都支持），**不调用站点的登录接口**，也不会在站点上留下登录会话。
- 登录成功后把该账号的**用户 Token**（站点 `users.access_token`）一并返回，后续接口（密钥列表、余额等）都用它。
- 可见性与权限：`deleted_at IS NULL`（软删的不出现）；`status != 1`（停用）拒绝登录；`role >= 10` 视为管理员。
- 控制台「用户管理」是**只读镜像**：账号（登录名）/ **名称**（站点 `users.display_name`）/ 角色 / 状态 /
  用户 Token / 账号下的 API 密钥数量，都能复制；**新增 / 停用 / 改密 / 发令牌一律去站点后台做**
  （站点自带 `custom-users` 模块）。
- 抽屉里**只看账号信息，不展开密钥**：每人的密钥数量在卡片右上角（"N 把密钥 / 无密钥"）；
  密钥明细（名称、值、额度）只在站点后台看与改。
- 会话文件：`data/sessions.json`，默认 12 小时（`SESSION_TTL_SECONDS`）；登录失败按来源 IP 节流
  （`LOGIN_MAX_FAILURES` 次 / `LOGIN_FAILURE_WINDOW` 秒，成功即清零）。
- **原有「访问口令」照旧可用**：读写仍然认 `RECORD_TOKEN` / `ADMIN_TOKEN`（等价万能管理员），只当后门用。

### 大语言模型配置（每账号一份，客户端启动后自动取）

「字字动画」的「软件设置 → 大语言模型设置」整块交给控制台管：**地址全站固定**（`LLM_BASE_URL`，部署在
`docker-compose.yml` 里），**密钥与模型每个账号一套**。运营在用户管理抽屉里配，客户端登录后自动套用。

- **名单制：用户管理不再默认铺全站账号**，只显示「已添加」的；账号是开好并配好之后才交付给用户的。
- 存储：`/home/core/data/burncloud-upload/data/llm_credentials.json`（和 `models.json` 一样挂载，重建容器不丢）
- **密钥是「从该账号在站点上的密钥里选一把」**，存的只是引用（`token_id` + 名称快照）：
  客户端每次取配置时再按 id 取最新的密钥值，所以站点上换过 key / 重建过令牌都不用重新配；
  密钥被删/停用后客户端会拿到 404，保持原样而不是继续用旧值。
- 接口：
  - `GET /api/plugin/llm-accounts`（管理员）—— 我们的名单（含站点信息与配置状态）
  - `POST /api/plugin/llm-accounts`（管理员）—— `{user, action:"add"|"remove"}`：
    add 会校验站点上确实有这个账号；remove 连同配置一起删掉
  - `GET /api/plugin/site-users?q=<关键词>`（管理员）—— 站点账号搜索（按账号或名称），供「添加账号」用；
    只回必要字段（无 password、无密钥），并标记谁已在名单里
  - `GET /api/plugin/user-tokens?user=<账号>`（管理员）—— 该账号的密钥清单，**只回名称 / 分组 / 尾号，不回完整 key**
  - `GET /api/plugin/llm-credential?user=<账号>`（管理员）—— 读该账号的配置（密钥引用 + 模型 + 固定地址）
  - `POST /api/plugin/llm-credential`（管理员）—— 存 `{user, token_id, model}`；密钥与模型都留空 = **清除配置**
    （清配置不等于移出名单）；只接受「这个账号自己的、站点上启用中的」密钥
  - `GET /v1/plugin/llm-credential`（客户端，`Authorization: Bearer <用户 Token 或该账号任意一把可用密钥>`）
    —— 回 `base_url` + 该账号的密钥值 + 模型；没配过 / 绑定的密钥失效一律 404
- 站点账号里相当一部分没有 `users.access_token`，所以客户端认证**两种都认**：用户 Token，或该账号自己的一把可用密钥。

## 模型管理（手动维护）

- 清单文件：`/home/core/data/burncloud-upload/data/models.json`（挂载出来的，重建容器不丢）
- 每个模型配置：模型名、显示名、启用状态、**模型类型**（视频 / 图片）、**适配器类型**（视频 4 种 + 图片 1 种）、
  参考图上限、备注；列表顺序即插件里的显示顺序
- 视频模型另有：可用分辨率、默认分辨率、可用时长（可多选，插件的「时长」下拉）、默认时长、画幅
- 图片模型另有：可用尺寸（如 `1024x1024` / `1536x1024` / `1024x1536` / `auto`）、默认尺寸、
  质量档、**单次张数上限**（插件里"张数"下拉的最大值）
- 接口：
  - `GET /api/plugin/models`（`X-Record-Token: <查看口令>`）—— 管理页读取（附带站点渠道信息）
  - `POST /api/plugin/models`（`X-Record-Token: <管理口令>`）—— 保存整份清单
  - `GET /v1/plugin/models?kind=video|image`（`Authorization: Bearer <用户密钥>`）—— 插件读取，只返回已启用的同类模型；
    **不带 `kind` 时只回视频**，保证线上旧版视频插件看不到图片模型
- 控制台账号 / 登录接口：
  - `POST /api/plugin/login`（`{username, password}`）—— 控制台登录，返回本站会话令牌（`X-Session`）与用户 Token
  - `POST /api/plugin/logout` —— 退出，注销当前会话
  - `GET /api/plugin/me` —— 当前账号（账号 / 名称 / 角色 / 分组 / 状态 / 用户 Token / 密钥数量，不含任何密码字段）
  - `GET /api/plugin/my-tokens` —— 当前账号在站点上的 API 密钥（只读）
  - `GET /api/plugin/users`（管理员）—— **只读**账号列表（账号 / 名称 / 角色 / 状态 / 分组 / 用户 Token / 每人密钥数量）；写接口已移除
- 客户端（字字动画）登录接口：
  - `POST /v1/plugin/login`（`{username, password}`）—— 按站点账号密码校验，返回 `api_base` + **用户 Token**
    + 该账号的 API 密钥列表；不发本站会话，客户端直接拿密钥去调 apihk
  - `GET /v1/plugin/me`（`Authorization: Bearer <用户 Token>`）—— 账号面板用：返回账号名、分组与余额额度原值（只读）
- 插件行为：打开插件时先取密钥列表，再用这份清单**过滤+排序**（清单里没有的密钥不显示），
  并按所选模型的适配器/分辨率/时长/画幅（图片则按尺寸/质量/张数）提交；清单读取失败时回退到默认值。

渠道/分组信息由网关用**只读数据库账号**实时查 `abilities` + `channels` 得到，只做展示，不影响提交。

口令：**页面上只填一个口令就能看也能存**——读写都接受查看口令（`RECORD_TOKEN`）；
如果单独配了 `ADMIN_TOKEN`，两个口令都能写。两个地址都允许留空（图片留空 = 内置默认地址，视频留空 = 与站点相同）。
登录：**站点账号 + 站点登录密码**（登录页；`POST /api/plugin/login` 拿 `X-Session`），登录页右下角有「用访问口令直连」保留老习惯；
服务端口令与会话都认，管理员会话可读可写，普通用户会话只读自己的密钥。登录后会带出该账号的**用户 Token**，供后续接口使用。

## 支持的模型

插件按模型名自动切换协议与参数；**分辨率与时长取自后台模型清单**——每个模型可配多个「可用分辨率 / 可用时长」，
插件界面里就能选，只配一个时按固定值显示；清单没读到或没配时兜底 720p / 15 秒（H3 为 768P）。
共 **4 套请求模板**。

| 模型 | 提交接口 | 关键参数 | 参考图 |
|---|---|---|---|
| ① `sp-sd-2.0-mini-720p` / `sp-sd-2.0-fast-720p` / `sp-sd-2.0-720p` / `sp-sd-2.5-720p`（OpenAI V1） | `POST /v1/video/generations` | `seconds=15`、`resolution=720p`、`ratio` | `image_urls[]` |
| ② `doubao-sd-*` / `sd-2.*-*-57`（Seedance V3 原生） | `POST /api/v3/contents/generations/tasks` | `duration=15`、`resolution=720p`、`ratio` | `content[]` 里 `image_url` |
| ③ `grok-imagine-video-1.5` / `grok-imagine-video`（xAI） | `POST /v1/video/generations` | `seconds=15`、`resolution=720p`、`aspect_ratio` | 1 张走 `image`，多张走 `reference_images[]` |
| ④ `MiniMax-H3` / `MiniMax-H3-Turbo` / `MiniMax-H3-Flash`（/v2） | `POST /v2/video_generation` | `duration=15`、`resolution=768P`、`ratio` | `content[]` 里 `role=reference_image` |

查询任务与创建同入口：①③ 走 `GET /v1/video/generations/<task_id>`，② 走
`GET /api/v3/contents/generations/tasks/<task_id>`，④ 走 `GET /v2/query/video_generation/<task_id>`。

客户端里"模型"下拉来自用户的令牌列表，所以要用哪个模型，就在站点上建一个**同名令牌**
（例如名为 `MiniMax-H3`），并把它放进包含该模型的分组。

## 图片插件（gpt-image-2 系列）

图片插件与视频插件**完全独立**：各自的 `info.json`、各自的 `config.json`、
各自保存自己的用户令牌，互不读取；只有更新清单和记录页是共用的。

| 环节 | 走哪里 | 说明 |
|---|---|---|
| 用户令牌校验 / 密钥列表 | **插件自己登录的站点**（不再由控制台下发） | 用户的令牌要在该站点有效 |
| 图片生成 | 同上，`POST /v1/images/generations` | `model / prompt / size / quality / n` |
| 图片模型清单（含尺寸/质量/张数上限） | `apihk.burncloud.com`，**公开只读**（`?kind=image&public=1`，不需要令牌） | 上游令牌在本站校验不了 |
| 参考图 | 直接随请求内联发送（本地图转 data URL），不再中转上传 | 上游只吃公网链接时再改上传 |
| 生成记录 | 只写插件本机日志（上游站点没有本站的记录接口） | 站点记录页目前只收视频 |

- 请求体：`model` / `prompt` / `size` / `quality` / `n`；参考图按 `image`（单张）或
  `images`（多张）随请求发出（字段名可用 `reference_field` 调整）。
- 上游地址**不再由控制台配置**（后台「插件管理」已下线），插件一律用自己登录时拿到的站点地址。
- 批量生图：`n` 取"张数"设置与分镜槽位数中的较大值（不超过后台配的单次张数上限），
  返回的图按 `output_position` 顺序落盘；上游只回一张时循环补齐槽位。
- 上游密钥默认留空，留空即使用密钥列表里选中的那把；需要单独的上游密钥时可在插件里另填。

## 版本规则

- 版本号只写在各自的 `plugin/<插件名>/info.json`；`main.py` 里的 `_PLUGIN_VERSION` 必须与它一致，
  构建脚本会校验并拒绝不一致的包。
- 视频插件写 `plugin/CHANGELOG.md`，图片插件写 `plugin/CHANGELOG-image.md`，都在顶部加一节
  `## <版本>` + 一行说明，构建时自动写进线上对应插件的 `changelog`。
- **两个插件共用同一个版本号，一起发版**（构建脚本会拒绝版本不一致的包）。
- `tools\build_release.ps1` 一次产出：完整安装包（`burncloud-plugins-<版本>.zip`，含两个插件）、两个单插件包、
  安装包目录、以及**一份共用更新清单**；`tools\publish_market.ps1` 会把这份清单同时发到两个插件目录。
- **更新 = 用户点「安装更新」后下载完整安装包覆盖安装**：插件检查清单时优先用 `bundle` 字段里的整包，
  下载后把清单里出现的插件（自己和配套的另一个）一起覆盖；包里的 `config.json` / `logs` / `.backup` 不会被覆盖。
- 只要配套插件不在（例如老用户只装了视频插件），即使版本号相同也会按当前发行版补装一次，
  所以**装过视频插件的老用户打开一次插件界面就会看到新版提示，点「安装更新」→重启软件，图片插件即一起补齐**。
- 单插件包只是给老客户端兜底：老版本插件读不懂 `bundle` 字段，会取自己那条 `download_url`（扁平单插件包），
  升级到新版后再由新版逻辑补齐配套插件。
- **插件不再自动安装新版**：打开插件界面只会自动**检查**是否有新版本，发现新版在界面上提示，
  由用户点「安装更新」才会下载安装，装完重启软件生效。更早的版本（1.3.0 以下）需要用户手动点一次"检查更新"。

## 规矩

- 任何密钥、令牌都不许写进代码、日志、文档、提交记录；网关服务在入库前还会再过滤一遍带 `key/token/password/secret/authorization` 的字段。
- 口令 / 会话**不要放 URL 查询串**：网关日志会把整个查询串掩码成 `?[redacted]`（调用方也请用 `X-Record-Token` 头）。
- 改站点 Nginx 前必须备份；`deploy_server.ps1` 会自动备份成 `apihk.burncloud.com.conf.bak-<时间>`，语法测试失败会回滚。
- 线上更新包的 `manifest.json` 必须是无 BOM 的 UTF-8，否则部分客户端解析会失败。
- `tools` 下的 `.ps1` 含中文注释，**必须保存为带 BOM 的 UTF-8**：PowerShell 5.1 会按 GBK 读无 BOM 文件，
  中文注释会吞掉换行导致脚本语法报错。
- 更新清单 `manifest.json` 的**顶层不能出现 `plugin_id` / `version` / `download_url`**：
  老客户端看到这三个键会把整份清单当成"自己的条目"，于是报"更新清单缺少 download_url"。
  版本、包地址都放在 `plugins[]` 条目和 `bundle` 块里。
