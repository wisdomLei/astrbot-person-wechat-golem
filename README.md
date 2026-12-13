# 微信（Golem）AstrBot 平台适配器

把 [Golem Core](https://golem.apifox.cn) 的个人微信能力接入 AstrBot。插件不改 AstrBot 上游，
只注册一个平台适配器 `wechat_golem`。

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
| 引用 | ✅ 已支持 | 入站 `<refermsg>` → `Reply`；出站 `Reply` → `POST /api/message/quote` |
| @ | ⚠️ 部分 | 入站 `source/atuserlist` → `At`；出站群聊 `At` → `remind` + 正文 `@昵称`；`@所有人`/`AtAll` 未单独支持 |
| 拍一拍 | ⚠️ 部分 | 出站 `Poke` → `POST /api/message/pat`；入站没有可靠的拍一拍事件 |
| 撤回（出站） | ✅ 已支持 | 仅限本适配器发出且保存过回执的消息 |
| 撤回（入站） | ✅ 已支持 | `type=10002` 的 `revokemsg` 系统消息 → 撤回通知事件 |
| 输入状态 | ✅ 已支持 | `start_typing` / `stop_typing` |
| 群资料与成员 | ✅ 已支持 | 群名、成员数、成员表；公告已抓取但 `Group` 没有公告字段 |
| 主动发送 | ✅ 已支持 | `send_by_session` 直接把 `session_id` 当 receiver |
| 流式输出 | ❌ 不支持 | Core 没有流式接口，`send_streaming` 降级为一次性/分段发送 |
| 入站 appmsg 卡片 | ✅ 已支持 | 链接/视频号/直播/小程序/聊天记录/转账/红包 → 可读文本；无 CDN 字段的文件只保留 `[文件] 名称`；`type=74` 文件上传通知直接丢弃 |
| 合并转发 | ❌ 不支持 | 聊天记录只转成 `[聊天记录] 标题` 文本 |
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

注意：

* 管理员撤回他人消息时，微信只给出管理员，作者未知，`author_id` 留空而不是张冠李戴。
* 入站撤回**无法还原正文**，只能知道“哪条消息被谁撤回了”。
* 撤回收到的 `newmsgid` 与服务端 `new_id` 对应；可用于清理自己保存的消息索引。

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
* `get_group` 还会补查：
  * `GET /api/chatroom/members/{chatroom}`：成员数 + 更完整的成员资料；
  * `GET /api/chatroom/info/{chatroom}`：群公告。
* 群名来源是 `contact/detail`（以及入站消息里的 `room_name`）。`/api/chatroom/name/{chatroom}`
  **只有 PUT**（设置群名），没有查询群名的 GET。
* AstrBot 的 `Group` 只有 `group_name / member_count / members / group_avatar / group_owner /
  group_admins`，没有公告字段，因此公告只保留在 `GolemGroupProfile` 里。
  Core 也没有返回群主/管理员标识，这两个字段留空。
* 非 wxid 前缀（如 `zhangsan`）只有精确命中成员表时才当身份，否则只当显示名。

## 配置

WebUI →「平台」→ 新增平台 → 选「微信（Golem）」。字段：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `base_url` | `http://127.0.0.1:18080` | Golem Core 地址 |
| `token` | 空 | Core 的 `server.token`，密文显示，不写日志 |
| `token_file` | 空 | `token` 为空时从文件读第一行（如 relaybot 的 `core-token.txt`） |
| `group_info_cache_ttl_s` | `300` | 缓存入站消息里出现的群名，供 `get_group` 兜底；0 关闭 |
| `group_profile_cache_ttl_s` | `600` | 群资料（群名/成员数/公告/成员表）缓存；失败固定 60 秒后重试 |
| `download_images` | `true` | 是否下载入站图片/表情；关闭后只保留占位文本，不产生 Image，也不请求 CDN |
| `download_voice` | `true` | 是否下载入站语音；关闭后不产生 Record，但转写仍可单独开启 |
| `download_video` | `true` | 是否下载入站视频；关闭后只保留 `[视频]` 占位文本 |
| `download_files` | `true` | 是否下载入站文件；关闭后只保留 `[文件] 名称` |
| `transcribe_voice` | `true` | 入站语音自动调用 Core 转文字；失败仍保留 `[语音]`。宿主也配了 STT 时建议只开一边 |
| `media_cache_mb` | `200` | 入站媒体缓存目录总上限（MB），超限后按 mtime 从旧到新淘汰，直到低于上限 |
| `media_cache_ttl_h` | `24` | 入站媒体保留时长（小时）；0 表示只按大小清理 |

- `token` 和 `token_file` 二选一，`token` 优先。
- 平台配置由适配器的 `config_metadata` 渲染；仓库里的 `_conf_schema.json` 声明同一组字段，
  方便插件页查看/兜底，**真正生效的是「平台」页里的配置**。
- Core 的推送渠道必须启用 SSE：

  ```toml
  [push]
  channels = ["sse"]
  ```

  否则 `/api/message/sync` 返回 HTTP 503，日志会明确提示。

## 安装

1. 把整个 `wechat_golem` 目录放到 AstrBot 的 `data/plugins/` 下（或 `plugins/` 后复制/软链过去）。
2. 安装依赖（AstrBot 通常已自带 aiohttp）：

   ```powershell
   C:\path\to\astrbot-person\AstrBot\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. 重载插件或重启 AstrBot。日志出现 `wechat_golem: platform adapter registered.` 即注册成功。

## 已知限制

- 群 @ 出站时只有在 `At` 组件自带 `name` 时才会在正文拼 `@昵称`；没有 name 时只发 `remind`
  （宁可少拼，也不拼错名字）。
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
出站撤回/拍一拍、配置 schema 解析等。

```powershell
cd <仓库>\plugins\wechat_golem\tests
$env:PYTHONPATH = "C:\path\to\astrbot-person\AstrBot"
C:\path\to\astrbot-person\AstrBot\.venv\Scripts\python.exe -m unittest discover -s . -t . -p "test_*.py"
```

没有 pytest 也能跑；有 pytest 时同目录 `python -m pytest . -v`（需同样设置 `PYTHONPATH`）。

### 测试数据与敏感标识

fixture 里的账号、群 id、昵称一律**手写合成值**：调试时贴进测试的真实报文，必须先把
wxid、群号、昵称、消息 id 换掉再提交。真实 payload 只放在本机未跟踪的目录，不进仓库。

仓库带一道自动检查：`tools/check_no_leaks.py` 扫描所有已跟踪文本文件，出现
allowlist（`tests/leak_allowlist.txt`）之外的 `wxid_xxx`、`NNN@chatroom` 或
`C:\Users\<名字>` 路径就失败。`tests/test_no_leaks.py` 让它随正常测试一起跑；
想让它拦在提交前，每个 clone 执行一次：

```powershell
git config core.hooksPath .githooks
```

## 排查：看哪行日志

| 现象 | 日志关键字 |
| --- | --- |
| 插件没注册 | `wechat_golem: platform adapter registered.` 是否出现 |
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
| 入站撤回 | `inbound recall session=... target=... operator=...`（debug） |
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

## 安全

- `token` 只放在请求头，不写日志、不写仓库；`token_file` 只读取第一行。
- 不要把 Core 的 `data/`（含 `session.json`、`device.json`）提交到任何仓库。
- 联调时只给已登录账号自己发消息，避免打扰真实联系人和群。
- 撤回和拍一拍都是“真动作”：不要在测试里对真实会话调用。
