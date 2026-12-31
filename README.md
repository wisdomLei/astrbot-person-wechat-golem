# 微信（Golem）AstrBot 平台适配器

把 [Golem Core](https://golem.apifox.cn) 的个人微信能力接入 AstrBot。插件不改 AstrBot 上游，
只注册一个平台适配器 `wechat_golem`。

> **重要：本插件只是 AstrBot 与 Golem Core 之间的桥，不包含 Golem Core 本体。**
> 使用前需要自己部署并运行一个已登录微信的 Golem Core 服务，再在插件里填写它的 HTTP
> 地址和鉴权 token。只安装本插件即可正常收发消息；消息归档增强是可选的，见下文
> 「与消息归档插件 message_archive 的关系（可选）」。

## 前提条件

1. **AstrBot**：版本 >= `4.0.0`（见 `metadata.yaml` 的 `astrbot_version`；本仓库在
   AstrBot 4.30.4 上验证）。插件是 AstrBot 平台适配器，不能脱离 AstrBot 单独运行。
2. **Golem Core（必须自备，插件不包含）**：一个独立运行、已登录微信的 Golem Core 服务。
   请按 Golem Core 的文档自行部署（插件不提供 Golem Core 本体、安装包或部署脚本）；
   插件侧只需要知道：
   * `base_url`：Golem Core 的 HTTP API 地址，必须能从 **运行 AstrBot 的机器**访问
     （例如 `http://127.0.0.1:18080` 仅当 Core 与 AstrBot 在同一台机器，跨机器请填实际
     可达的域名/IP 和端口）；
   * 鉴权：Core 配置了 `server.token` 时，填到 `token`，或用 `token_file` 指向保存该
     token 第一行的文件；只有明确未启用 token 的本机 Core 才可以留空；
   * Core 的推送渠道启用 SSE：`[push] channels = ["sse"]`。
3. **Python 依赖**：`aiohttp>=3.9`（见 `requirements.txt`；AstrBot 通常已自带）。
4. **可选配套插件**：希望 AI 能按消息 ID 查询历史归档原文/图片/事件时，再安装
   [`message_archive`](https://github.com/wisdomLei/astrbot-person-memory)（0.3.0+，
   提供 AI 归档查询工具）；本适配器不读取归档目录，不装也完全不影响核心聊天，详见下一节。

## 与消息归档插件 message_archive 的关系（可选，无代码耦合）

**只安装 `wechat_golem` 即可正常收发消息；`message_archive` 是完全可选的独立插件。**
适配器不探测、不读取、不写入任何消息归档目录，也不依赖 `memory_person` 或其它插件的数据
结构；它只通过 AstrBot 标准事件与平台中立的 `archive_event` 约定交接信息。

| 能力 | 本适配器本身 | 同时安装 `message_archive` 0.3.0+ 后 |
| --- | --- | --- |
| 核心消息收发、群名片优先、`[@名字]` 真实 @、合并转发、引用、拍一拍、撤回事件投递 | ✅ 完全可用 | 不变 |
| 入站撤回事件 | ✅ 正常送达；空消息链事件，`raw_message["archive_event"]` 含 `kind=recall`、`target_message_id`、操作者/作者、提示文本等平台中立字段（同时保留 `golem_event` 兼容字段）；`recalled_*` 为空、`recalled_source=miss`；适配器只提供事件与数据，不向 LLM 注入任何撤回提示词 | 归档按标准事件落盘；归档插件自行根据 `archive_event` 生成近期撤回提示并注册 `archive_get_message`，AI 可据此查询原文/附件/图片 |
| 引用合并转发时按自身索引回查正文/图片 | ✅ 正常；转发索引永远写适配器自己的 `data/plugin_data/wechat_golem/forward_records/<hex(scope)>.json`（有界 7 天缓存；过期/未命中时给出明确提示） | 不变；适配器不会读取归档里的任何旧转发索引 |
| 其它历史消息/撤回原文/原图查询 | 不做；普通引用仍直接来自 `refermsg` 副本 | 由归档插件注册的 AI 工具 `archive_search_messages` / `archive_get_message` / `archive_recent_messages` 提供（默认仅当前会话，跨会话需归档插件管理员配置开启） |

### 数据目录

* 适配器自己的运行数据全部在 `data/plugin_data/wechat_golem/`：
  * `inbound/`：入站媒体缓存（按大小/TTL 清理）；
  * `forward_records/<hex(scope)>.json`：合并转发小索引（7 天 / 每会话 200 条 / 单文件
    2 MiB），只存渲染文本、图片 CDN 下载标识与已落盘本地路径，不存原始 XML。
* 适配器不会创建或读取 `plugin_data/message_archive/`、`plugin_data/memory_person/` 等
  其它插件目录；归档插件未安装、不可用、目录损坏都不会让适配器产生 ERROR。
* **旧索引提示**：如果历史版本曾把转发索引写在其它插件数据目录（例如旧版
  `message_archive/forward_records/`），新版本会直接忽略它，不读也不报错；这些旧条目本就有
  7 天 TTL。确需保留时可手动把其中的 `*.json` 复制到
  `data/plugin_data/wechat_golem/forward_records/`，不复制也不会影响入站与引用占位降级。

### 隐私提示

`message_archive` 会把收到的消息明文与媒体保存在其数据目录（默认永久保留）。是否安装、
数据目录与保留策略完全由归档插件自己的配置决定；如介意隐私可以不安装，或按归档插件
README 调整数据目录/保留天数。本适配器自身只保留 7 天有界转发文本索引和 24 小时默认
入站媒体缓存。

## 能力矩阵

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| 文本（私聊/群聊） | ✅ 已支持 | 入站 `type=1` → `Plain`；出站 `POST /api/message/text` |
| 图片 | ✅ 已支持（可关下载） | 入站 `type=3` 下载后 → `Image`；`download_images=false` 时只保留 `[图片]`；出站 `POST /api/message/image` |
| 表情 | ✅ 已支持（入站，可关下载） | 入站 `type=47` 下载后 → `Image`；`download_images=false` 时只保留 `[表情]`；出站未单独识别 |
| 语音 | ✅ 已支持（可关下载） | 入站 `type=34` → `Record`，原始 SILK/AMR 等编码；`download_voice=false` 时不产生 `Record`；出站 `POST /api/message/voice` |
| 语音转写 | ✅ 已支持（可关） | 入站语音调用 `POST /api/message/transcribe/voice`，成功时保留 `Record` 并追加文字；与 `download_voice` 可独立组合，见下文策略 |
| 视频 | ✅ 已支持（可关下载） | 入站 `type=43` → `Video`；`download_video=false` 时只保留 `[视频]`；出站 `POST /api/message/video` |
| 文件 | ✅ 已支持（可关下载） | 入站 appmsg 文件 → `File`；`download_files=false` 时只保留 `[文件] 名称`；出站 `POST /api/message/file` |
| 引用 | ✅ 已支持 | 入站 `<refermsg>` → `Reply`（外围 XML 损坏时也能从原文恢复 `refermsg`）；被引用的图片/语音/文件按同一套 `MediaSpec` 下载后挂进 `Reply.chain`，并在消息上标记 `quoted_media_kind/state` 与全部候选消息 ID（`quoted_message_ids`，来自 `svrid`/`newid`/`new_id`，过滤 `"0"`）；引用副本只有缩略图字段（`cdnthumburl` + `cdnthumbaeskey`）时用缩略图自己的 key 下载；`refermsg` 的 `svrid`/`newid`/`new_id` 逐字段跳过微信的 `"0"` 占位，`fromusr` 是 `xxx@chatroom` 群号时不当作发送者（改用引用者作为候选 sender）；`POST /api/message/download/image` 兜底会按主身份、单个 `svrid`/`newid` 身份与备选 sender 依次重试，Core 返回 HTTP 404/405/501（接口不存在）时立即停止重试；引用「合并转发」且引用副本为空/退化时按 `svrid`/`newid`/`new_id` 回查插件自己的转发索引，补全正文并把记录里的图片挂进 `Reply.chain`（索引未命中时保留标题并给出“已过期/无法展开”的明确提示，不读其它插件目录）；`on_llm_request` 兜底把转发正文与 `[图片]` 占位注入当前请求且不重复；出站 `Reply` → `POST /api/message/quote` |
| @ | ✅ 已支持 | 入站 `source/atuserlist` → `At`；出站群聊 `At` → `remind` + 正文 `@昵称`；群聊 AI 用 `[@名字]` 标记真实 @ 成员（见下文）；`@所有人`/`AtAll` 未单独支持 |
| 拍一拍 | ⚠️ 部分 | 出站 `Poke` → `POST /api/message/pat`；入站没有可靠的拍一拍事件 |
| 撤回（出站） | ✅ 已支持 | 仅限本适配器发出且保存过回执的消息 |
| 撤回（入站） | ✅ 已支持 | `type=10002` 的 `revokemsg` 系统消息 → 撤回通知事件（空消息链 + `archive_event`/`golem_event` 平台中立信息）；适配器只投递事件与字段，不做 LLM 提示词注入；如安装 `message_archive`，由归档插件按自己的记录注入近期撤回提示并提供 `archive_get_message` 工具 |
| 输入状态 | ✅ 已支持 | `start_typing` / `stop_typing` |
| 群资料与成员 | ✅ 已支持 | 群名、成员数、成员表；群聊发送者名字优先群名片（`display_name`），成员目录注入群聊 LLM 请求；公告已抓取但 `Group` 没有公告字段 |
| 主动发送 | ✅ 已支持 | `send_by_session` 直接把 `session_id` 当 receiver |
| 流式输出 | ❌ 不支持 | Core 没有流式接口，`send_streaming` 降级为一次性/分段发送 |
| 入站 appmsg 卡片 | ✅ 已支持 | 链接/视频号/直播/小程序/聊天记录/转账/红包 → 可读文本；无 CDN 字段的文件只保留 `[文件] 名称`；`type=74` 文件上传通知直接丢弃 |
| 合并转发 | ✅ 已支持（可关） | `type=19` 的 `recorditem` 展开成逐行文本（发送者/时间/正文）并写入自己的转发索引；记录里的图片按 `forward_record_max_images` 下载后作为 `Image` 附在正文之后；`forward_record_render=false` 时只保留 `[聊天记录] 标题` |
| 朋友圈 / 支付 | ❌ 不支持 | 不在平台适配器范围内 |

入站任何解析或下载失败都降级成占位文本（`[图片]`/`[语音]`/`[视频]`/`[表情]`/`[文件] 名称`），
不会丢事件；不支持的消息类型只记 debug 日志并丢弃。

## 出站组件对应接口

| AstrBot 组件 | Golem 接口 | 说明 |
| --- | --- | --- |
| `Plain` | `POST /api/message/text` | 链里所有文字合并成一条 |
| `Image` | `POST /api/message/image` | 本地路径/base64/`data:` 走 multipart `file`；http(s) 走 `url` |
| `Record` | `POST /api/message/voice` | 支持 MP3（`format=2`）、AMR、SPEEX、WAVE、SILK；格式由文件内容/扩展名判断 |
| `Video` | `POST /api/message/video` | `cover` 作为 `thumb_file`/`thumb_url`；时长交给 Core 自动提取 |
| `File` | `POST /api/message/file` | `name` 作为文件名，本地/base64 走 `file`，URL 走 `url` |
| `Reply` | `POST /api/message/quote` | 必须最先处理；合并后的文字作为引用正文 |
| `At` | `text` 的 `remind` + 正文 `@昵称` | 仅群聊；私聊 `At` 忽略 |
| `AtAll` | — | 暂不支持，记入 unsupported |
| `Poke` | `POST /api/message/pat` | 由 `event.send` / `event.send_pat` 触发 |

拆分顺序固定为：引用最前；其余组件按消息链顺序，媒体逐条发送；所有文字
（含群聊 `At` 拼出的 `@昵称`）合并成一条，放在链里第一个文字组件的位置。

## 语音转写策略

入站语音会调用 Core 的 `POST /api/message/transcribe/voice`，但 AstrBot 自身如果也配置了
STT provider，同一个 `Record` 可能被再转写一次。策略如下：

- 配置项 `transcribe_voice` 默认 **true**：Core 转写成功时**仍然保留 `Record` 语音气泡**，
  同时把转写文字追加到消息链（`Plain`）。转写参数直接来自 `<voicemsg>`：
  `new_id`（或 `id`）+ `length` 作为 `size` + `voiceformat` 作为 `format`；
  `new_id` 按十进制整数解析，避免 17 位 ID 被浮点数截断。
- Core 返回空字符串表示“没识别出文字”，只保留 `[语音]`，不算失败；只有接口异常
  或网络失败才会打 WARN 日志。
- **如果宿主也配置了 STT，建议只开一边**：关闭本适配器的 `transcribe_voice`，让 AstrBot
  的 STT 处理 `Record`；或者关掉宿主的 STT，使用 Core 的转写结果。适配器**不会**检测
  宿主配置后偷偷改行为，是否重复转写完全由这两个开关决定。
- 两边都开着不会报错，但同一段语音会出现两次转写文字，属于重复内容。
- `download_voice=false` + `transcribe_voice=true`：**不下载音频，也不产生 `Record`**，
  只保留 `[语音]` 占位文本，同时仍调用 Core 的转写接口（该接口只依赖
  `message_id`/`new_id`/`size`，不需要本地文件）。转写成功时消息链是
  `[Plain("[语音]"), Plain("转写文字")]`，`message_str` 为转写文字；转写失败则只有
  `[语音]`。这个组合可用，不会发任何语音下载请求。
- `download_voice=false` + `transcribe_voice=false`：完全没有网络请求，只有 `[语音]`。

语音编码说明：入站保存的是 Core 返回的原始编码（`.amr`/`.speex`/`.silk`/MP3 等），
**不做转码**。AstrBot 侧不一定能播放 SILK/AMR，但 `Record` 组件和转写文字都会保留。
出站语音只支持 MP3/AMR/SPEEX/WAVE/SILK；`.m4a`、`.aac`、`.ogg` 等会给出明确错误并跳过该段。

## 入站撤回事件

Core 没有单独的撤回推送事件；撤回通知混在 `sync::new_message` 里，是一条
`type = 10002`（微信系统消息）的普通消息，正文形如：

```xml
<sysmsg type="revokemsg">
  <revokemsg>
    <newmsgid>目标消息ID</newmsgid>
    <replacemsg>"某甲" 撤回了一条消息</replacemsg>
  </revokemsg>
</sysmsg>
```

适配器在入站解析前识别它，并提交一个 AstrBot 事件：

* 消息链为空（`message=[]`、`message_str=""`），避免触发 LLM 回复；
* 群聊保持 `GROUP_MESSAGE` + 群会话 ID，私聊保持 `FRIEND_MESSAGE`；
* 细节放在 `raw_message["golem_event"]`，插件可直接读：

```python
notice = event.get_recall_notice()  # GolemMessageEvent 的便捷方法
if notice:
    target_id = notice["target_message_id"]   # 被撤回消息的服务端 ID
    operator = notice["operator_name"]        # 操作者（撤回人）
    author = notice["author_name"]            # 作者；管理员撤回成员消息时为空
    text = notice["text"]                     # 微信提示语
```

### 撤回事件字段与平台中立约定

撤回通知本身没有正文，适配器**不读取任何归档目录，也不另存一份持久化消息缓存**，撤回事件
照常送达。适配器在 `raw_message` 里同时写入：

* `raw_message["archive_event"]`（平台中立、消息归档插件按约定读取）：包含
  `kind="recall"`、`target_message_id`（被撤回消息 ID）、`text`（提示语）、
  `operator_id`/`operator_name`、`author_id`/`author_name`（管理员撤回成员消息时为空）、
  `room_id`、`member_revoke`；
* `raw_message["golem_event"]`（本适配器兼容字段）：同样字段加上空的 `recalled_text` /
  `recalled_sender_id` / `recalled_sender_name` / `recalled_message_type` / `recalled_at`，
  `recalled_source="miss"`。

`event.get_recall_notice()` 优先读 `golem_event`，缺失时回退读 `archive_event`。上层插件可
按平台中立字段处理，不需要依赖适配器专属字段名。

| 字段 | 说明 |
| --- | --- |
| `target_message_id` | 被撤回消息的服务端 ID（`newmsgid`） |
| `operator_id` / `operator_name` | 操作者（撤回人） |
| `author_id` / `author_name` | 作者；管理员撤回成员消息时为空，不张冠李戴 |
| `text` | 微信提示语 |
| `kind` | 固定为 `recall` |
| `recalled_*` / `recalled_source` | 兼容字段：适配器不再反查原文，固定为空与 `miss` |

### 撤回事件只提供数据，不注入 LLM 提示词

本适配器只负责**投递撤回事件并按通用约定填写 `raw_message["archive_event"]` 数据**
（`kind=recall`、`target_message_id`、操作者/作者、提示文本等），不保存进程内撤回上下文，
不注册撤回相关的 `on_llm_request` 钩子，也不生成任何面向 AI 的撤回提示文案；
`WechatGolemPlugin` 的 `on_llm_request` 仅保留引用合并转发与群成员目录等功能。

面向 AI 的撤回提示词属于人格描述或消息归档插件：安装 [`message_archive`](https://github.com/wisdomLei/astrbot-person-memory)
0.3.0+ 后，归档插件会根据自己采集到的标准事件与 `archive_event.kind == "recall"` 记录，
在下一轮 LLM 请求里以平台中立文案注入近期撤回事件提示（含被撤回消息 ID 与工具用法），
并注册 `archive_get_message` 供 AI 查询原文、附件与原图；本适配器不读取归档，也不依赖
该插件。撤回提交通知日志仍为 INFO：`inbound recall target=... operator=...`。

## 引用「合并转发」聊天记录

微信引用合并转发时，`refermsg` 里的 `<recorditem>` 往往为空（线上实测是
`<datalist count="0"/>`），只能渲染出 `[聊天记录] 标题`，图片的 CDN 字段也
不在引用副本里。适配器在 `forward_record_render=true` 时这样处理：

* **入站时**把整条转发记录的渲染文本（纯文本记录也写；图片下载关闭或
  `forward_record_max_images=0` 时仍写文本）和图片下载标识写进适配器自己的有界转发索引
  `data/plugin_data/wechat_golem/forward_records/<hex(scope)>.json`；不探测、不读取、
  不写入任何其它插件目录，写失败返回失败并打 WARNING，不影响消息投递。
  索引按 scope 分文件，保留 **7 天**、每个会话最多 **200** 条、单文件最多
  **2 MiB**，只存文本和 `cdndataurl`/`cdndatakey` 等下载标识（以及下载成功后
  的本地路径），不存原始 XML。损坏的索引文件按空索引处理并在下次写入时覆盖。
* **保留期评估**：索引已按 scope 落盘为 JSON（`forward_records/<hex(scope)>.json`），
  重启不丢；当前默认保留 7 天、每会话 200 条、2 MiB，是偏保守的上限。延长保留期
  实现上只需改 `FORWARD_INDEX_TTL_S`（或新增配置项、默认仍为 168 小时），落盘持久化
  已是现状、无需额外改造；考虑到隐私与磁盘占用、且引用通常发生在转发后数分钟内，
  本次保持 7 天不变，仅把“过期/查不到”从模糊占位改为明确提示。
* 读取时只查上述自己的索引；其它插件目录里的旧索引会被忽略（有 7 天 TTL，过期自动失效）。
* 取 `refermsg` 的 `svrid` / `newid` / `new_id` 作为候选 ID，查上面的索引；
  命中后替换引用正文，并把图片 Spec 追加进 `QuoteInfo.media`，随后由
  `_materialize_quote_media` 下载（优先复用已落盘的本地文件）后挂进
  `Reply.chain`。模型看到的 `<Quoted Message>` 里既有转发正文，也有记录里的图片。
* 索引未命中时（例如本功能上线前收到的转发、索引过期或损坏）保留 `[聊天记录] 标题`
  并追加**明确提示**：命中过期条目时为 `（转发内容已过期，无法展开）`，完全查不到时
  为 `（转发内容无法展开）`，不再只是模糊占位；同样不读取其它插件归档。若同时装有
  `message_archive`，AI 可在需要时用 `archive_search_messages` / `archive_get_message`
  查询归档里保存的转发文本（但本适配器不会自动改写成引用块，图片仍只能靠自身索引回查）。
* 识别引用转发卡片时兼容以下失真形态：`refermsg/content` 为空或退化成
  `[应用消息]`/纯文本占位、副本只有标题/`<des>` 预览且 `<recorditem>` 为空或
  `<datalist count="0"/>`、外围 appmsg XML 因未转义字符解析失败（仍从原文正则
  恢复 `<refermsg>`）。副本本身已带完整条目时仍沿用副本文本，不覆盖。
* 索引写入和查询都不依赖 `forward_record_max_images > 0`：即使配置为 0（不下载/不挂图）
  或 `download_images=false`，入站仍写文本索引，引用时仍能读到转发正文，只是不附图片。
* 兜底注入：事件消息对象带上 `quoted_forward` / `quoted_forward_text` /
  `quoted_forward_sender_name` 标记；`WechatGolemPlugin` 在 `on_llm_request`
  检查请求，若 AstrBot 尚未把 `<Quoted Message>`（或同一段转发正文）放进
  `extra_user_content_parts`/`prompt`，就把转发正文（含 `[图片]` 占位）以
  `<Quoted Message>` 块追加到 `req.prompt`；重复调用或宿主已生成引用块时跳过，
  普通文本/图片引用不受影响。
* 查不到、索引损坏/过期、开关关闭、引用副本本身已内嵌完整
  `recorditem` 或普通文本/图片引用时，都保持原有行为；不影响被引用图片的下载与
  `quoted_media_*` 标记。

### 合并转发里的图片

* 只下载 `datatype=2` 且能拿到 CDN 标识的条目，按记录顺序最多
  `forward_record_max_images` 张（默认 6，0 关闭，硬上限 20）。
  `forward_record_render=false` 时记录不展开，图片也不下载（共用同一份解析结果）。
* 文本渲染不变：`[图片]` 占位保持在原条目位置；下载成功的 `Image` 组件按记录
  顺序附在正文之后。这样模型既能看到「哪一条是图」，也能真正看图。
* 单张上限 10 MiB；超过上限、下载失败或字段缺失时保留占位并打 WARNING，
  绝不让整条入站消息失败。
* 转发事件本身带 @/唤醒词时，图片会进入该事件的消息链；如果只是普通群消息
  进入上下文、没有触发 LLM，AstrBot 的群上下文仍只保存文本占位，模型看不到图。
  实际可用的是「先转发，再引用它 @bot」这条路径。
* 图片条目字段兼容：`cdndataurl`/`cdndatakey` + `cdnthumburl`/`cdnthumbkey`、
  `cdnbigimgurl`/`cdnmidimgurl` + `aeskey`、`<group><fileid/><midfileid/>…`、
  老报文里嵌套的 `<img>`，以及 http 图片直链。

## 拍一拍

两种用法等价：

```python
from astrbot.api.message_components import Poke

await event.send(MessageChain([Poke(id="wxid_target")]))
await event.send_pat("wxid_target")   # 私聊可省略，默认拍对端
```

群里必须给目标 wxid；私聊省略时默认拍会话对端。实际调用 `POST /api/message/pat`。

## 出站撤回

只能撤回本适配器自己发出、并且保存过回执的消息：

```python
await event.revoke(message_id)                       # 当前会话
await event.platform.revoke_message(receiver, mid)   # 指定会话
```

撤回需要 `new_id + client_id + create_time`。`client_id` / `create_time` 来自发送回执缓存；
没有回执时不会发请求，只记一条 warning，避免“撤回请求发了但微信侧没撤掉”。
别人发的消息无法通过这个能力撤回。

## 群资料与成员

* 入站解析用 `POST /api/contact/detail` 取群名和成员表，按群缓存 **600 秒**；
  查询失败（或成员表为空）只缓存 **60 秒**后重试。拿不到名字不影响消息投递。
  群聊入站只同步读缓存，缺失/过期时在后台预热刷新，不阻塞首条消息。
* `get_group` 还会补查：
  * `GET /api/chatroom/members/{chatroom}`：成员数 + 更完整的成员资料；
  * `GET /api/chatroom/info/{chatroom}`：群公告。
* 群名来源是 `contact/detail`（以及入站消息里的 `room_name`）。`/api/chatroom/name/{chatroom}`
  **只有 PUT**（设置群名），没有查询群名的 GET。
* AstrBot 的 `Group` 只有 `group_name / member_count / members / group_avatar / group_owner /
  group_admins`，没有公告字段，因此公告只保留在 `GolemGroupProfile` 里。
  Core 也没有返回群主/管理员标识，这两个字段留空。
* 非 wxid 前缀（如 `zhangsan`）只有精确命中成员表时才当身份，否则只当显示名。

## 群聊名字与 AI @ 成员

### 发送者名字优先群名片

* 群聊入站发送者名优先使用成员目录里的群名片（`display_name`），没有群名片时保留
  Core 给的原始昵称；私聊不应用成员目录。
* 成员目录来自 `GET /api/chatroom/members/{chatroom}`，与群资料共用缓存：
  成功缓存 600 秒，失败或成员表为空 60 秒后重试。
* 入站消息只同步读缓存，缓存缺失或过期时在后台预热刷新，**首条消息不阻塞**；
  预热完成前照常用原名字投递，后续消息使用群名片。`get_group` 拉取过的资料会直接复用。
* 重名成员按成员表精确匹配；目录为空或未就绪时完全保持旧行为。重名只在 @ 名单里
  通过后缀区分（见下节），发送者显示名仍是各自的群名片/昵称，不会互相覆盖。

### `[@名字]` 转真实 @

* `on_llm_request` 只对 `wechat_golem` 群聊事件注入
  `<wechat_group_member_directory>...</wechat_group_member_directory>` 成员目录提示；
  私聊和其他平台不注入，已有同标记时不重复注入。
* 名单列出所有有显示名的成员（群名片优先，其次昵称），**重名成员追加可区分后缀后仍列出**：
  username 尾部有数字时用 `名字（尾号xxxx）`，否则用 `名字（1）`、`名字（2）` 序号；
  sender id（username）不变，改写时把带后缀的标签精确映射回对应成员。
  最多 80 位、整块最多 1500 字符，超限时截断并注明未列出人数。
* 提示词约定模型想 @ 某人时在正文写 `[@名字]`，名字必须来自名单；
  名单外、真正的歧义名或 `@所有人` 不使用 @ 标记，重名成员请照抄带后缀的完整名字。
* `on_decorating_result` 在发送前把 `Plain` 里的 `[@名字]` 改写为
  `Plain + At(qq=username, name=显示名) + Plain`；匹配群名片或昵称均可，
  经昵称命中时正文显示仍用该成员群名片（没有则昵称）。名单外或歧义名字原样保留纯文本。
* 只有 `qq` 没有 `name` 的 `At` 会按成员目录补上显示名；`send_by_session` 绕过装饰钩子时
  也会在群聊出站前再补一次。
* 改写发生在 AstrBot 分段回复（`segmented_reply`）拆分之前：拆出后的 `At` 作为非 `Plain`
  组件保留在第一条分段的消息头，即使 `[@名字]` 前后是换行或句号，`@` 也恰好出现一次、
  不会重复或丢失；链里已有 `Reply` 时引用段仍正常生成。
* 仅在群聊生效；私聊 `At` 仍忽略。

## 配置

WebUI →「平台」→ 新增平台 → 选「微信（Golem）」。平台页里还需要给这个平台实例起一个
**平台 ID**（字段 `id`，默认 `wechat_golem`，不在 `_conf_schema.json` 里，由 AstrBot 平台
配置管理）；它会出现在日志 `wechat_golem(<id>)` 和会话 `unified_msg_origin` 的
`platform_id` 前缀里，多个实例请保持唯一。

### 必要配置（首次使用至少要填这些）

| 配置项 | 示例 / 默认值 | 说明 |
| --- | --- | --- |
| `base_url` | `http://127.0.0.1:18080` | **必填**。Golem Core 的 HTTP API 地址；AstrBot 必须能访问它。跨机器部署时不要填 `127.0.0.1`，填 Core 实际可达的 IP/域名和端口 |
| `token` | 空 | Golem Core 的 `server.token`；密文显示，不写日志 |
| `token_file` | 空 | `token` 为空时从该文件读第一行作为 token（例如 `core-token.txt` 的路径） |
| 平台实例 `id` | `wechat_golem` | 平台页里的实例 ID（AstrBot 平台配置字段）；用于日志和会话 scope 前缀 |

`token` 和 `token_file` 二选一，`token` 优先；Core 未启用 token 时才可都留空（仅建议用于
可信本机）。**不要**把真实 token 写进 README、截图或仓库。

### 行为开关

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `group_info_cache_ttl_s` | `300` | 缓存入站消息里出现的群名，供 `get_group` 兜底；0 关闭 |
| `group_profile_cache_ttl_s` | `600` | 群资料（群名/成员数/公告/成员表）缓存；失败固定 60 秒后重试 |
| `download_images` | `true` | 是否下载入站图片/表情；关闭后只保留占位文本，不产生 Image，也不请求 CDN |
| `download_voice` | `true` | 是否下载入站语音；关闭后不产生 Record，但转写仍可单独开启 |
| `download_video` | `true` | 是否下载入站视频；关闭后只保留 `[视频]` 占位文本 |
| `download_files` | `true` | 是否下载入站文件；关闭后只保留 `[文件] 名称` |
| `transcribe_voice` | `true` | 入站语音自动调用 Core 转文字；失败仍保留 `[语音]`。宿主也配了 STT 时建议只开一边 |
| `forward_record_render` | `true` | 是否把合并转发（appmsg type=19）展开成逐行文本；关闭后只保留 `[聊天记录] 标题` |
| `forward_record_max_items` | `50` | 合并转发最多展开条数；超出部分标注省略数量，单条/总长度也有上限 |
| `forward_record_max_images` | `6` | 合并转发记录里最多下载几张图片（0 关闭，硬上限 20）；超出或下载失败只保留 `[图片]` 占位 |
| `media_cache_mb` | `200` | 入站媒体缓存目录总上限（MB），超限后按 mtime 从旧到新淘汰，直到低于上限 |
| `media_cache_ttl_h` | `24` | 入站媒体保留时长（小时）；0 表示只按大小清理 |

### 配置位置与生效方式

- 平台配置由适配器的 `config_metadata` 渲染到 WebUI「平台」页；仓库里的
  `_conf_schema.json` 声明同一组字段，方便插件页查看/兜底，**真正生效的是「平台」页里的
  配置**。
- AstrBot 把平台配置保存在 `data/cmd_config.json` 的 `platform` 列表里；通过 WebUI 修改
  后保存并重载平台/重启 AstrBot 最稳妥。适配器自己的运行数据在
  `data/plugin_data/wechat_golem/`（入站媒体 `inbound/`、转发索引 `forward_records/`）。
- 若同时安装 `message_archive`，它完全由自己的配置控制（`data/config/message_archive_config.json`，
  `data_dir` / `ai_tools_enabled` / `ai_tool_cross_scope` 等字段按 `message_archive` 文档设置），
  本适配器不读取其目录或配置。
- Core 的推送渠道必须启用 SSE：

  ```toml
  [push]
  channels = ["sse"]
  ```

  否则 `/api/message/sync` 返回 HTTP 503，日志会明确提示。

## 安装与首次启动

### 1. 安装插件

方式 A：直接放目录。把整个 `wechat_golem` 插件目录放到 AstrBot 的
`data/plugins/wechat_golem/` 下（目录名保持 `wechat_golem`，其中应直接能看到
`metadata.yaml`、`main.py`）。如果本仓库根目录就是插件目录，就把整个仓库目录复制/软链到
`data/plugins/wechat_golem/`。

方式 B：WebUI 上传 zip。把插件目录打包成 zip（顶层目录名仍为 `wechat_golem/`），在
AstrBot WebUI 的插件管理页上传/安装。

安装依赖（`requirements.txt` 只有 `aiohttp>=3.9`，AstrBot 通常已自带）：

```powershell
C:\path\to\AstrBot\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 启用插件并重载

- 在 AstrBot WebUI 插件管理页确认 `wechat_golem` 已安装并启用；或重启 AstrBot / 在
  WebUI 重载插件。
- 如果使用会话级插件过滤，确认 `plugin_set` 包含 `wechat_golem`（或保持 `["*"]`），且
  `wechat_golem` 不在 `disabled_plugins` 里；否则平台适配器不会对相应会话生效。
- 日志出现 `wechat_golem: platform adapter registered.` 说明插件已加载、平台适配器已注册。

### 3. 添加并启动平台实例

1. 打开 WebUI →「平台」→ 新增平台 → 选择「微信（Golem）」。
2. 按上面的配置表填写 `base_url`、`token`（或 `token_file`）；确认 Golem Core 已启动且
   已登录微信、推送渠道启用 SSE。
3. 保存并启用平台，按 AstrBot 提示重载平台或重启。日志出现
   `wechat_golem(<id>): starting, core=http://...` 表示适配器开始连接 Core。

## 启动后确认与常见问题

### 怎么确认成功

1. **插件加载**：日志有 `wechat_golem: platform adapter registered.`。
2. **平台启动**：日志有 `wechat_golem(<id>): starting, core=<base_url>`。
3. **微信账号探测**：Core 返回账号后日志有 `wechat_golem(<id>): account=<wxid> online=True`；
   也可用 Core 的 `GET /api/login/status`（需要 Bearer token）确认登录状态。注意不要用
   `/health` 判断微信登录状态。
4. **收发测试**：用另一个微信账号给机器人微信发一条私聊文本（如「你好」），AstrBot 日志/事件
   应收到消息，并按你的唤醒/模型配置回复；再发一张图片或语音确认媒体下载（对应
   `download_*` 开关保持开启）。群聊里可以发「@机器人」或在回复里测试 `[@群成员名字]` 真实 @。
   联调时只给已登录账号自己或可信成员发测试消息，避免打扰真实联系人。
5. **单独安装（未装 `message_archive`）验证**：在微信里撤回一条消息，日志出现
   `inbound recall target=... operator=...`，撤回通知事件照常送出、`recalled_source=miss`；
   不需要归档插件就能正常聊天，也不会创建其它插件目录。

### 常见问题排查

| 现象 | 可能原因与处理 |
| --- | --- |
| 平台列表里没有「微信（Golem）」/日志没有 `platform adapter registered` | 插件目录层级不对（应在 `data/plugins/wechat_golem/` 且目录里有 `metadata.yaml`）；插件未启用或被 `disabled_plugins` / 会话 `plugin_set` 过滤；AstrBot 版本低于 `4.0.0`；改完重启/重载后再看日志 |
| 连不上 Golem Core / 一直重连 | `base_url` 地址或端口不对，或从 AstrBot 机器访问不到 Core（`127.0.0.1` 只指向 AstrBot 本机）；Core 未启动/被防火墙拦截；看 `sync disconnected`、`connection refused` 等日志 |
| token 无效 | 日志 `core rejected the token (401)`：核对 `token` 与 Core 的 `server.token` 完全一致；用 `token_file` 时确认文件存在、第一行是 token；不要在 token 里带多余空格/换行 |
| 提示 HTTP 503 / `core push is disabled` | Core 未开启 SSE 推送：在 Core 配置里设置 `[push] channels = ["sse"]` 后重启 Core |
| 日志 `wechat is not logged in yet` / 收不到入站消息 | Core 对应微信账号未登录或已掉线，按 Golem Core 文档重新登录并确认 `GET /api/login/status` 状态 |
| 消息发出去了但机器人不回复 | 适配器只负责收发；检查 AstrBot 的唤醒前缀、@ 唤醒、模型/provider 配置和插件启用状态 |
| 撤回通知能看到，但没有撤回原文 | 预期行为：适配器只投递事件与 `archive_event` 数据、不读取归档，`recalled_source=miss`；AI 提示词由人格或归档插件负责。安装并启用 [`message_archive`](https://github.com/wisdomLei/astrbot-person-memory) 0.3.0+ 且采集到该消息后，归档插件会注入平台中立的近期撤回提示并注册 `archive_get_message` 供 AI 查询原文/原图 |
| 引用合并转发只能看到 `[聊天记录] 标题`（或带“已过期/无法展开”提示） | 该转发入站时未写入自身 `forward_records` 索引（例如索引过期超过 7 天、功能上线前收到、关闭了 `forward_record_render`、或旧版本写在归档目录而新版忽略）。现在过期会明确提示“转发内容已过期，无法展开”，查不到会提示“转发内容无法展开”，不再静默；可让 AI 用 `archive_search_messages` 查归档里的转发文本（图片仍只能靠自身索引） |
| 群名片或 `[@名字]` 名单不更新 | 群资料/成员缓存默认 600 秒（`group_profile_cache_ttl_s`）；等待缓存过期重试或重启/重载，或确认 Core 能返回群成员资料 |
| 日志里看到 `forward index write failed ...`（WARN） | 适配器自己的 `data/plugin_data/wechat_golem/forward_records/` 不可写（权限/只读/路径被占用）；修复该目录权限即可，单条消息投递不受影响 |

## 排查：看哪行日志

| 现象 | 日志关键字 |
| --- | --- |
| 插件没注册 | `wechat_golem: platform adapter registered.` 是否出现 |
| 平台启动 | `wechat_golem(<id>): starting, core=` |
| 账号探测 | `wechat_golem(<id>): account=... online=...` |
| 连不上 Core | `wechat_golem(<id>): sync disconnected:` |
| token 错误 | `core rejected the token (401)` |
| 没开 SSE | `core push is disabled` / `HTTP 503` |
| 微信没登录 | `wechat is not logged in yet` |
| 重连节奏 | `event stream ended, reconnecting in Ns`（1→30s 翻倍） |
| 丢弃非文本 | `dropped unsupported inbound type=` |
| 丢弃空消息 | `dropped empty inbound` |
| 自己消息回显 | `skip own message` |
| 入站富媒体失败 | `inbound ... download failed` / `rich inbound failed, degrading to placeholder`（debug） |
| 语音转写失败 | `voice transcribe failed (message_id=... new_id=... size=... format=...)`（WARN） |
| 文件上传通知 | `skip appmsg upload notice`（debug，已丢弃） |
| 入站撤回 | `inbound recall target=... operator=...`（INFO） |
| 转发索引写失败 | `forward index write failed scope=...`（WARN；只写适配器自己的目录） |
| 发送结果未知 | `send outcome unknown, NOT retrying`（**不会重发**） |
| 撤回缺回执 | `cannot revoke message ... needs the stored client_id` |
| 撤回结果未知 | `revoke outcome unknown, NOT retrying` |
| 拍一拍失败 | `pat failed (receiver=... target=...)` |
| 输入状态失败 | `start typing failed` / `stop typing failed`（debug 级） |
| 群资料查询失败 | `group profile lookup failed` / `contact detail lookup failed`（debug 级） |
| 首条原始报文 | `first inbound raw keys=... shape=...`（debug 级，正文截断） |

说明：

- Core 对部分会话（例如给自己发消息）的输入状态接口会返回 `code=-1: Not Found`；
  适配器只记 debug，不影响文本收发。
- SSE 只验证到 `: connected` / `: heartbeat` 心跳不代表有消息；真正的消息事件形如
  `data: {"type":"sync::new_message","data":{...}}`。

健康检查用 `GET /api/login/status`（需要 Bearer token），不要用 `/health` 判断登录状态。

## 已知限制

- 群 @ 出站时只有在 `At` 组件自带 `name`（或能按成员目录补出显示名）时才会在正文拼
  `@昵称`；没有 name 时只发 `remind`（宁可少拼，也不拼错名字）。
- 群聊 AI 规则：`@所有人`/`AtAll` 不支持；重名成员在目录里带后缀（如 `名字（尾号xxxx）`
  或 `名字（1）`），需要 @ 时照抄带后缀的完整名字；真正的歧义名或名单外名字原样当文本发送；
  目录最多列出 80 位成员 / 1500 字符。成员目录后台预热完成前
  第一条群消息仍可能显示原始昵称；群名片修改后最多等缓存 TTL（默认 600 秒）刷新。
- 含真实 `At` 的回复不会触发 AstrBot 自带的 `reply_with_quote` 自动引用；链里已有
  `Reply` 时引用与 @ 都正常工作。
- 引用接口（`/api/message/quote`）没有 `remind` 字段，引用 + 群 @ 时只有正文里的 `@昵称`，
  没有协议层提醒。
- 图片/视频/文件优先走 `GET /api/cdn/download/*`（微信 4.x 的 `cdn*url + aeskey`）；
  图片失败时会再尝试 `POST /api/message/download/image`。旧版 `/api/message/download/file`
  的 `attachid` 形式 Core 不接受，故未使用。
- Core 1.0.3 上实测 `POST /api/message/download/image` 返回 HTTP 404（接口不存在），
  适配器收到 404 后不再换身份重试。若 Core 内部 CDN DNS 刷新失败
  （`[cdn::refresh::dns] 请求错误: 数据长度不足10`），所有依赖 `/api/cdn/download/*`
  的媒体（入站原图、引用图、转发记录图）都会下载失败；微信 4.x 图片只有 Core 能解密
  下载，适配器只能降级为占位文本并打 WARN，无法在插件侧绕过，需要修复/升级 Core 或
  其网络/DNS 环境。
- 视频依赖 `cdnvideourl + aeskey`（微信 4.x）；更老的纯 HTTP 视频 URL 暂不下载。
- appmsg 文件按 `cdnattachurl + aeskey` 下载；XML 缺少这两个字段时只保留 `[文件] 名称`。
- 语音时长由适配器估算（MP3 帧、AMR 帧数、WAV 头）；估不出来时按 1 秒发送，只影响气泡长度。
- 本地/base64 媒体在内存里处理，图片上限 20 MiB，语音/视频/文件上限 25 MiB；
  超过时建议改用 http(s) URL，让 Core 自己下载。
- 单段发送失败只记录日志并继续后面的段；只要有一段成功就不向上抛异常，避免上层重试导致
  重复发送。`OutcomeUnknown` 永不重试。
- 入站媒体按“总量 + TTL”清理，默认上限 200 MB / 24 小时，可在平台配置里调整；
  只扫描插件 data 下的 `wechat_golem/inbound/`，清理失败只记 debug，不影响消息投递。
- 关闭下载开关后，对应类型不会发起任何 CDN/下载请求，只保留占位文本；
  图片/表情、语音、视频、文件四类可分别关闭。
- 微信 4.x 发文件时会先推一条 `type=74` 的 appmsg 文件上传通知（只有
  `fileuploadtoken`/`totallen`，没有 `cdnattachurl`/`aeskey`），紧接着才是
  真正的 `type=6` 文件卡片。适配器直接丢弃 74 通知，避免同一文件出现两条事件。
- 过滤自己消息依赖启动时的 `GET /api/login/status` 探测（日志 `account=...`）。为覆盖探测
  完成前的窗口，适配器在启动后到探测完成前先把入站消息按原顺序缓存（不立即投递），探测
  成功后补投：命中自身 wxid 或本适配器发送回执的消息作为自己的回显丢弃，其余照常投递。
  若探测在 15 秒宽限内仍未完成、或缓存超过 500 条，会把缓存消息全部放行——宁可偶发一条
  自己的回显，也不漏掉真实入站消息。

## 自测 / 单测

测试数据取自 relaybot Go 适配器里的真实报文形状，覆盖私聊文本、群文本含 @、群文本无 @、
空消息、超大消息、`code=-1`、OutcomeUnknown 不重试、出站媒体拆分、入站富媒体与引用解析、
下载开关关闭时零下载请求、缓存超限按最旧淘汰、真实语音转写的 new_id/size/format 参数、
空转写与转写失败、74 号文件上传通知去重、群资料缓存命中/过期/失败退避、入站撤回与
平台中立 `archive_event` 字段、适配器不注入撤回提示词也不创建其它插件目录、
合并转发展开与记录图片下载、文本/图片转发索引与引用合并转发正文回查、兜底注入 LLM 请求、
单独安装时核心收发与降级（忽略其它插件目录里的旧索引、不创建其它插件目录、写入失败不抛错）、
群名片优先与成员目录、重名成员唯一化（带后缀仍可精确 @ 回正确 sender id）、
`[@名字]` 改写（歧义/名单外/分段回复/`Reply`）、转发索引过期/缺失的明确提示、
启动窗口内自消息兜底（缓存→探测后丢弃回显/补投、超时与溢出放行不漏消息）、
出站撤回/拍一拍、配置 schema 解析等。

在 AstrBot 插件布局（`plugins/wechat_golem/`）或公开适配器仓库根目录（根目录即插件目录）
都可以跑单测，测试引导会自动处理两种布局：

```powershell
# 在 AstrBot 插件布局：<仓库>\plugins\wechat_golem\tests
cd <仓库>\plugins\wechat_golem\tests
$env:PYTHONPATH = "C:\path\to\AstrBot"
C:\path\to\AstrBot\.venv\Scripts\python.exe -m unittest discover -s . -t . -p "test_*.py"

# 在本适配器独立仓库根目录（根目录即插件目录）：<仓库>\tests
cd <本仓库>\tests
$env:PYTHONPATH = "C:\path\to\AstrBot"
C:\path\to\AstrBot\.venv\Scripts\python.exe -m unittest discover -s . -t . -p "test_*.py"
```

没有 pytest 也能跑；有 pytest 时同目录 `python -m pytest . -v`（需同样设置 `PYTHONPATH`）。
公开适配器仓库的 `tests/_bootstrap.py` 会注册 `plugins.wechat_golem` 包别名以兼容根目录
即插件目录的布局。

### 测试数据与敏感标识

fixture 里的账号、群 id、昵称一律**手写合成值**：调试时贴进测试的真实报文，必须先把
wxid、群号、昵称、消息 id 换掉再提交。真实 payload 只放在本机未跟踪的目录，不进仓库。

本插件带一道自动检查：`tools/check_no_leaks.py` 扫描仓库里所有已跟踪文本文件
（排除上游 `AstrBot/` 与 `.venv/`，如存在），出现 allowlist（`tests/leak_allowlist.txt`）
之外的 `wxid_xxx`、`NNN@chatroom` 或 `C:\Users\<名字>` 路径就失败。
`tests/test_no_leaks.py` 让它随正常测试一起跑；想让它拦在提交前，每个 clone 执行一次
（路径相对仓库根目录）：

```powershell
# 本仓库根目录就是插件目录（独立仓库）
git config core.hooksPath .githooks
# 或插件位于 AstrBot 仓库的 plugins/wechat_golem/ 下（路径相对仓库根目录）
git config core.hooksPath plugins/wechat_golem/.githooks
```

也可以手动运行全量扫描（工作区 + 暂存区）：

```powershell
python tools/check_no_leaks.py --all
```

扫描范围覆盖仓库内全部已跟踪文本文件：真实标识无论在代码、测试还是文档里都会被拦下。

## 安全

- `token` 只放在请求头，不写日志、不写仓库；`token_file` 只读取第一行。
- 不要把 Core 的 `data/`（含 `session.json`、`device.json`）提交到任何仓库。
- 联调时只给已登录账号自己发消息，避免打扰真实联系人和群。
- 撤回和拍一拍都是“真动作”：不要在测试里对真实会话调用。

## 许可证

本项目采用 [GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）开源，与 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 宿主及同系列 astrbot-person-memory 插件一致。
