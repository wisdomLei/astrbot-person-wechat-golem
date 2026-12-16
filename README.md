# 微信（Golem）AstrBot 平台适配器

把 [Golem Core](https://golem.apifox.cn) 的个人微信能力接入 AstrBot。插件不改 AstrBot 上游，
只注册一个平台适配器 `wechat_golem`。

> **重要：本插件只是 AstrBot 与 Golem Core 之间的桥，不包含 Golem Core 本体。**
> 使用前需要自己部署并运行一个已登录微信的 Golem Core 服务，再在插件里填写它的 HTTP
> 地址和鉴权 token。只安装本插件即可正常收发消息；消息归档增强是可选的，见下文
> 「与消息归档插件 message_archive 的依赖」。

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
4. **可选配套插件**：想完整使用「撤回原文反查」等增强时，再安装我们自己的
   [`message_archive`](https://github.com/wisdomLei/astrbot-person-memory)；不安装不影响
   核心聊天，详见下一节。

## 与消息归档插件 message_archive 的依赖

**只安装 `wechat_golem` 即可正常收发消息；`message_archive` 是可选配套插件，不装不影响
核心聊天，但下列增强能力需要安装我们自己的
[`message_archive`](https://github.com/wisdomLei/astrbot-person-memory)
（公开仓库 `astrbot-person-memory` 里的 `message_archive` 插件）才会完整可用。**

| 能力 | 只装 `wechat_golem`（不装 `message_archive` / 旧 `memory_person`） | 安装 `message_archive` 后 |
| --- | --- | --- |
| 核心消息收发：文本、图片、表情、语音、语音转写、视频、文件、引用、@、拍一拍（出站）、输入状态、主动发送、合并转发展开与记录图片下载 | ✅ 完全可用，不依赖归档插件 | 不变 |
| 群资料、成员表、群名片优先、群聊 `[@名字]` 转真实 @、普通引用（文本/图片/语音/文件副本） | ✅ 完全可用，不依赖归档插件 | 不变 |
| 入站撤回事件本身（`type=10002` 撤回通知、操作者/作者/提示语、进入后续 LLM 请求的撤回动作） | ✅ 正常送达；原文增强字段为空，`recalled_source=miss`，LLM 上下文注明“原文未找到” | ✅ 按 `newmsgid` 只读反查原文，附 `recalled_text` / `recalled_sender_id` / `recalled_sender_name` / `recalled_message_type` / `recalled_at`，`recalled_source=message_archive`；进入 LLM 上下文时带原文 |
| 合并转发的入站解析、记录图片下载、插件自己的转发索引（文本 + 图片元数据）及引用合并转发时按索引回查正文/图片 | ✅ 正常；索引写入适配器自己的 `data/plugin_data/wechat_golem/forward_records/`，不创建 `message_archive` 目录 | 索引主目录改为 `<message_archive data_dir>/forward_records/`，仍兼容回退读旧目录 |
| 引用合并转发但自身 `forward_records` 索引未命中（例如索引过期、功能上线前的旧转发），需要补全正文 | ❌ 保留 `[聊天记录] 标题` 占位，不报错、不影响消息投递 | ✅ 只读回查 `message_archive` 归档（兼容回退旧 `memory_person` 消息副本）补全文本；**只能补正文，拿不到记录里的图片** |
| 其它全量消息归档反查（如引用已撤回消息、普通文本/图片引用的历史正文） | ❌ 不做；普通引用的文本/图片/语音/文件直接来自 `refermsg` 副本，本就不依赖归档 | 当前版本同样不做；适配器只在「撤回原文」与「引用转发索引未命中」两处读取归档 |

### 归档与转发索引的实际存储位置

* **只读消息归档**： adapter 按 `scope` 目录读取
  `<message_archive data_dir>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl`
  （旧 `memory_person` 回退路径为 `<memory_person data_dir>/memory/messages/...` 或
  `<memory_person data_dir>/messages/...`，仅目录存在时读取）。
  `message_archive data_dir` 默认是 `data/plugin_data/message_archive/`；若
  `message_archive` 配置了 `data_dir`（配置文件 `data/config/message_archive_config.json`，
  相对路径相对 `data/plugin_data/message_archive/` 解析，绝对路径原样使用），则跟随该目录。
* **转发索引 `forward_records`**（插件自己的有界索引，7 天 / 每会话 200 条 / 单文件 2 MiB）：
  * **已安装 `message_archive`**（`data/plugin_data/message_archive/` 目录存在，或配置的
    `data_dir` 目录存在）：主写 `<message_archive data_dir>/forward_records/<hex(scope)>.json`；
    读取时先查归档目录，找不到再回退旧 `data/plugin_data/wechat_golem/forward_records/`；
    写归档目录失败时才尝试回退写旧目录。
  * **未安装 `message_archive`**：主写适配器自己的
    `data/plugin_data/wechat_golem/forward_records/<hex(scope)>.json`，**不会**替未安装的插件
    新建 `data/plugin_data/message_archive/`（也不会新建 `memory_person` 目录）。
  * 安装/卸载 `message_archive` 后建议重启 AstrBot，让适配器在启动时重新选择主索引目录；
    `message_archive` 启动时会按其文档幂等复制旧索引到自己的目录（不覆盖已有文件）。
  * 索引只保存渲染文本、图片 CDN 下载标识和已落盘本地路径，不保存原始 XML；文件损坏、
    目录只读或写入失败都会安静降级，只在所有候选目录都写失败时打一条 WARNING，不影响
    消息投递。

### 未安装时的降级表现

不安装 `message_archive` 或旧 `memory_person` 时：适配器正常加载、连接 Golem Core、收发
文本/图片/语音/视频/文件/群资料/@/拍一拍等核心能力；归档目录不存在、文件为空/损坏、
权限不足或配置损坏时，撤回反查与引用归档回查都静默返回未命中，不抛异常、不刷
ERROR/Traceback、不阻塞消息；转发索引仍写适配器自己的目录并可供引用回查。日志表现：
撤回为 INFO `inbound recall target=... hit=False source=miss`；引用转发索引未命中为 debug
日志并保留占位；只有转发索引所有候选目录都写失败时才有 WARNING。

### 安装建议与隐私提示

想让撤回原文和引用转发回查尽量完整，请同时安装
[`astrbot-person-memory`](https://github.com/wisdomLei/astrbot-person-memory) 仓库里的
`message_archive` 插件（安装方式见该仓库 README）。注意：归档会把消息明文保存在本地
数据目录，默认永久保留；如介意隐私，请按 `message_archive` 的文档调整数据目录或保留
策略，或不安装该插件。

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
| 引用 | ✅ 已支持 | 入站 `<refermsg>` → `Reply`（外围 XML 损坏时也能从原文恢复 `refermsg`）；被引用的图片/语音/文件按同一套 `MediaSpec` 下载后挂进 `Reply.chain`，并在消息上标记 `quoted_media_kind/state`；引用「合并转发」且引用副本为空/退化时按 `svrid`/`newid`/`new_id` 回查插件自己的转发索引（索引未命中时可选回退 `message_archive`/`memory_person` 文本归档），补全正文并把记录里的图片挂进 `Reply.chain`；`on_llm_request` 兜底把转发正文与 `[图片]` 占位注入当前请求且不重复；出站 `Reply` → `POST /api/message/quote` |
| @ | ✅ 已支持 | 入站 `source/atuserlist` → `At`；出站群聊 `At` → `remind` + 正文 `@昵称`；群聊 AI 用 `[@名字]` 标记真实 @ 成员（见下文）；`@所有人`/`AtAll` 未单独支持 |
| 拍一拍 | ⚠️ 部分 | 出站 `Poke` → `POST /api/message/pat`；入站没有可靠的拍一拍事件 |
| 撤回（出站） | ✅ 已支持 | 仅限本适配器发出且保存过回执的消息 |
| 撤回（入站） | ✅ 已支持 | `type=10002` 的 `revokemsg` 系统消息 → 撤回通知事件；可选借助 `message_archive`（回退旧 `memory_person` 副本）附上原文，并把撤回记录注入后续 LLM 请求 |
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

### 撤回原文：可选复用 message_archive 的消息归档

撤回通知本身没有正文。适配器**不另存一份消息缓存**；未安装 `message_archive` 时撤回通知
照常送达，只是 `recalled_*` 为空、`recalled_source=miss`。安装
[`message_archive`](https://github.com/wisdomLei/astrbot-person-memory) 后，适配器会在
收到撤回时按 `newmsgid` 去消息归档里只读反查原消息：

```text
<message_archive 数据目录>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl
```

* 优先读取 `message_archive` 的归档目录；找不到时回退旧 `memory_person` 的消息副本路径
  （兼容未迁移/旧数据）：`data/plugin_data/memory_person/memory/messages` 与
  `data/plugin_data/memory_person/messages`（先按 `memory_person` 配置的
  `messages_dir` / `data_dir` 推导，目录不存在就跳过）。
* `scope` 是 AstrBot 的 `unified_msg_origin`，格式
  `platform_id:message_type:session_id`；目录名是它的 UTF-8 hex，与
  `message_archive` / `memory_person` 的 `MessageStore` 一致。
* 每行的 `message_id` 就是平台消息 ID（适配器侧 `new_id or core_id`），与撤回
  通知里的 `newmsgid` 精确匹配。
* 查找顺序：先扫当前会话今天/昨天/前天三个文件；没命中再按修改时间从新到旧
  扫其他会话近一天的文件。上限为 32 个文件、单文件 8 MiB / 5 万行、单次
  1 秒；`text` 截断到 500 字。归档未命中时再按同样规则回退旧副本。
* 命中后 `golem_event` 增加：

| 字段 | 说明 |
| --- | --- |
| `recalled_text` | 原消息文本（富媒体是 `[图片]` 这类占位摘要），最多 500 字 |
| `recalled_sender_id` / `recalled_sender_name` | 原作者 |
| `recalled_message_type` | 原消息组件类型（`text` / `image` / `voice` / …） |
| `recalled_at` | 原消息时间（带时区 ISO 字符串） |
| `recalled_source` | `message_archive`（归档命中）/ `memory_person`（旧副本回退命中）/ `miss`（未命中/不可用） |

注意：

* 反查依赖 `message_archive`（或旧回退的 `memory_person`）已采集到这条消息；
  未安装、未启用、目录不存在、文件损坏、配置损坏、权限不足或消息早于采集开始时，
  静默降级为只有撤回通知，`recalled_*` 为空、`recalled_source=miss`，撤回事件本身
  不会失败，也不会创建 `message_archive` / `memory_person` 目录。
* 消息副本按天分文件，跨重启不影响；但重启前没有采集到的旧消息自然查不到。
* 机器人自己发出的消息在出站记录里没有平台消息 ID，按 `newmsgid`
  查不到；反查命中主要覆盖他人发来的入站消息。
* 撤回后的内容仍以微信提示语为准；反查成功只代表“适配器曾收到过这条消息”。
* 管理员撤回他人消息时，微信只给出管理员，作者未知，`author_id` 留空而不是张冠李戴；
  若反查命中，原作者以 `recalled_sender_id` / `recalled_sender_name` 为准。
* 撤回收到的 `newmsgid` 与服务端 `new_id` 对应；可用于清理自己保存的消息索引。

### 撤回信息进入后续 LLM 请求

AstrBot 的群上下文（`group_icl_enable` / `GroupChatContext`）和
`platform_message_history` 都只记录带 `Plain/Image/Json` 的消息；撤回事件保持空消息链，
不会自动进入这些上下文。插件因此在 `WechatGolemPlugin` 注册 `@filter.on_llm_request()`：

* 适配器每次提交撤回事件（命中或未命中原文都算）时，把 `golem_event` 通知抄一份到
  进程内的 `RecallContextStore`，按 `unified_msg_origin` 会话隔离；只存撤回通知元数据
  （操作者、原作者、时间、原文摘要等），**不另建持久化消息存储**。
* 每个会话保留最近 **5** 条、TTL **30 分钟**，全局最多 256 个会话；重复通知按
  `target_message_id` 去重。重启后内存队列清空，历史撤回不再注入。
* 该会话下一次 LLM 请求时，把命中的撤回记录以
  `<recent_message_recalls>...</recent_message_recalls>` 追加到 `req.system_prompt` 末尾
  （同一请求重复调用不会重复追加）；未命中原文时也会列出撤回动作并注明“原文未找到”。
* 其他平台或 `wechat_golem` 的其他会话不会看到这些记录；`get_recall_notice()` 行为不变。
* 撤回命中/未命中日志仍为 INFO：`inbound recall target=... hit=... source=...`。

## 引用「合并转发」聊天记录

微信引用合并转发时，`refermsg` 里的 `<recorditem>` 往往为空（线上实测是
`<datalist count="0"/>`），只能渲染出 `[聊天记录] 标题`，图片的 CDN 字段也
不在引用副本里。适配器在 `forward_record_render=true` 时这样处理：

* **入站时**把整条转发记录的渲染文本（纯文本记录也写；图片下载关闭或
  `forward_record_max_images=0` 时仍写文本）和图片下载标识写进有界转发索引：
  * 已安装 `message_archive`（`data/plugin_data/message_archive/` 或配置的
    `data_dir` 存在）时，主写 `<message_archive data_dir>/forward_records/<hex(scope)>.json`，
    写失败时才回退写 `data/plugin_data/wechat_golem/forward_records/`；
  * 未安装时直接写 `data/plugin_data/wechat_golem/forward_records/<hex(scope)>.json`，
    不会替未安装的插件创建 `data/plugin_data/message_archive/` 目录。
  索引按 scope 分文件，保留 **7 天**、每个会话最多 **200** 条、单文件最多
  **2 MiB**，只存文本和 `cdndataurl`/`cdndatakey` 等下载标识（以及下载成功后
  的本地路径），不存原始 XML。损坏的索引文件按空索引处理并在下次写入时覆盖；
  全部候选目录都写失败只打 WARNING，不影响消息投递。
* 读取时按同样优先级：已安装归档时先查归档目录，找不到（或旧文件尚未迁移）再查
  `data/plugin_data/wechat_golem/forward_records/`，两边都有时归档优先；未安装时只查
  适配器自己的目录。安装 `message_archive` 后建议重启 AstrBot，使其启动迁移逻辑和
  适配器目录选择生效。
* 取 `refermsg` 的 `svrid` / `newid` / `new_id` 作为候选 ID，先查上面的索引；
  命中后替换引用正文，并把图片 Spec 追加进 `QuoteInfo.media`，随后由
  `_materialize_quote_media` 下载（优先复用已落盘的本地文件）后挂进
  `Reply.chain`。模型看到的 `<Quoted Message>` 里既有转发正文，也有记录里的图片。
* 索引未命中时（例如本功能上线前收到的转发、索引过期或损坏）若装有
  `message_archive`，退回消息归档（回退旧 `memory_person` 副本）只读反查文本；此时只能
  补全正文，拿不到图片。未安装归档插件时保留 `[聊天记录] 标题` 占位并静默降级。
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
  普通文本/图片引用不受影响，撤回注入仍独立追加到 `system_prompt`。
* 查不到、归档不可用、开关关闭、引用副本本身已内嵌完整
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
* 重名成员按成员表精确匹配；目录为空或未就绪时完全保持旧行为。

### `[@名字]` 转真实 @

* `on_llm_request` 只对 `wechat_golem` 群聊事件注入
  `<wechat_group_member_directory>...</wechat_group_member_directory>` 成员目录提示；
  私聊和其他平台不注入，已有同标记时不重复注入。
* 名单只列出可唯一解析的显示名（群名片优先，其次昵称），重名成员不列出；
  最多 80 位、整块最多 1500 字符，超限时截断并注明未列出人数。
* 提示词约定模型想 @ 某人时在正文写 `[@名字]`，名字必须来自名单；
  名单外、重名或 `@所有人` 不使用 @ 标记。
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
- 若同时安装 `message_archive`，它的配置在 `data/config/message_archive_config.json`
  （`data_dir` 等字段按 `message_archive` 文档设置）。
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
   `inbound recall target=... hit=False source=miss` 是正常降级，撤回通知事件仍会送出；
   不需要安装归档插件就能正常聊天。

### 常见问题排查

| 现象 | 可能原因与处理 |
| --- | --- |
| 平台列表里没有「微信（Golem）」/日志没有 `platform adapter registered` | 插件目录层级不对（应在 `data/plugins/wechat_golem/` 且目录里有 `metadata.yaml`）；插件未启用或被 `disabled_plugins` / 会话 `plugin_set` 过滤；AstrBot 版本低于 `4.0.0`；改完重启/重载后再看日志 |
| 连不上 Golem Core / 一直重连 | `base_url` 地址或端口不对，或从 AstrBot 机器访问不到 Core（`127.0.0.1` 只指向 AstrBot 本机）；Core 未启动/被防火墙拦截；看 `sync disconnected`、`connection refused` 等日志 |
| token 无效 | 日志 `core rejected the token (401)`：核对 `token` 与 Core 的 `server.token` 完全一致；用 `token_file` 时确认文件存在、第一行是 token；不要在 token 里带多余空格/换行 |
| 提示 HTTP 503 / `core push is disabled` | Core 未开启 SSE 推送：在 Core 配置里设置 `[push] channels = ["sse"]` 后重启 Core |
| 日志 `wechat is not logged in yet` / 收不到入站消息 | Core 对应微信账号未登录或已掉线，按 Golem Core 文档重新登录并确认 `GET /api/login/status` 状态 |
| 消息发出去了但机器人不回复 | 适配器只负责收发；检查 AstrBot 的唤醒前缀、@ 唤醒、模型/provider 配置和插件启用状态 |
| 撤回通知能看到，但没有撤回原文 | 单独安装适配器时的预期行为（`hit=False source=miss`）；如需原文反查，安装并启用 [`message_archive`](https://github.com/wisdomLei/astrbot-person-memory)，并确认其 `data_dir` / `messages` 已采集到消息 |
| 引用合并转发只能看到 `[聊天记录] 标题` | 该转发入站时未写入自身 `forward_records` 索引（例如索引过期、功能上线前收到、关闭了 `forward_record_render`）；未装 `message_archive` 时只能保留占位；安装后可只读回查正文（图片仍只能靠自身索引） |
| 群名片或 `[@名字]` 名单不更新 | 群资料/成员缓存默认 600 秒（`group_profile_cache_ttl_s`）；等待缓存过期重试或重启/重载，或确认 Core 能返回群成员资料 |
| 日志里看到 `forward index write failed ...`（WARN） | 转发索引主目录和回退目录都不可写（权限/只读/路径被占用）；修复 `data/plugin_data/wechat_golem/forward_records/` 或归档数据目录权限，单条消息投递不受影响 |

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
| 入站撤回 | `inbound recall target=... hit=... source=...`（INFO，`hit=false` 表示未命中原文） |
| 转发索引写失败 | `forward index write failed scope=...`（WARN；只有全部候选目录都失败才出现） |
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
- 群聊 AI 规则：`@所有人`/`AtAll` 不支持；重名成员不进入目录也不会被 @；名单外或歧义
  `[@名字]` 原样当文本发送；目录最多列出 80 位成员 / 1500 字符。成员目录后台预热完成前
  第一条群消息仍可能显示原始昵称；群名片修改后最多等缓存 TTL（默认 600 秒）刷新。
- 含真实 `At` 的回复不会触发 AstrBot 自带的 `reply_with_quote` 自动引用；链里已有
  `Reply` 时引用与 @ 都正常工作。
- 引用接口（`/api/message/quote`）没有 `remind` 字段，引用 + 群 @ 时只有正文里的 `@昵称`，
  没有协议层提醒。
- 图片/视频/文件优先走 `GET /api/cdn/download/*`（微信 4.x 的 `cdn*url + aeskey`）；
  图片失败时会再尝试 `POST /api/message/download/image`。旧版 `/api/message/download/file`
  的 `attachid` 形式 Core 不接受，故未使用。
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
- 过滤自己消息依赖启动时的 `GET /api/login/status` 探测（日志 `account=...`）。探测完成前的
  极短窗口内，自己发出的消息可能被当成入站消息处理。

## 自测 / 单测

测试数据取自 relaybot Go 适配器里的真实报文形状，覆盖私聊文本、群文本含 @、群文本无 @、
空消息、超大消息、`code=-1`、OutcomeUnknown 不重试、出站媒体拆分、入站富媒体与引用解析、
下载开关关闭时零下载请求、缓存超限按最旧淘汰、真实语音转写的 new_id/size/format 参数、
空转写与转写失败、74 号文件上传通知去重、群资料缓存命中/过期/失败退避、入站撤回、
撤回原文反查（命中/未命中/目录缺失/坏行/跨 scope/截断/权限失败）、撤回记录注入 LLM 请求、
合并转发展开与记录图片下载、文本/图片转发索引与引用合并转发正文回查、兜底注入 LLM 请求、
单独安装（无 `message_archive` / `memory_person`）时核心收发与归档降级、群名片优先与成员目录、
`[@名字]` 改写（歧义/名单外/分段回复/`Reply`）、出站撤回/拍一拍、配置 schema 解析等。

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

本项目采用 [GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）开源，与 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 宿主及同系列 strbot-person-memory 插件一致。

