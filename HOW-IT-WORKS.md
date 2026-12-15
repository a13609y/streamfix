# 中转站"客户端伪装"完整方案（Codex / Responses API）

> 目标：让只能识别 Codex CLI 的中转站，接受任意客户端（本文场景是手机 App）发来的请求；
> 同时在请求里保留自己的系统提示与工具能力。本文是可直接交给另一个 AI 照做的实现说明。

---

## 0. 一句话架构

```
客户端 ──(Tailscale)──> [注入代理 Python:8791] ──(127.0.0.1)──> [rustls 中转 Rust:8811] ──HTTPS──> 中转站
                          ↑ 强流式 / 破甲注入 / 头部与 body 整形 / 工具改名
                                                                  ↑ TLS+HTTP2 指纹对齐 Codex
```

分成两个进程是刻意的：

| 层 | 语言 | 负责 | 为什么必须分开 |
|---|---|---|---|
| 注入代理 | Python 3 | 业务逻辑：强制 stream、SSE 聚合、系统提示注入、头部白名单、工具名双向改写 | 改一次很快，热加载 |
| TLS 中转 | Rust（reqwest + rustls + hyper） | 只负责把请求发出去 | TLS/JA3、ALPN、HTTP/2 SETTINGS 由库决定，Python 的 `ssl` 改不了 |

**关键认知：伪造客户端最容易被抓的不是头部，而是 TLS 指纹。** 头部谁都能改，
但 `ssl`/`requests`/`libcurl` 的 ClientHello 与 Codex（Rust `reqwest`+`rustls`）完全不同，
做了 JA3/JA4 校验的站点一眼识别。所以上游请求必须由 Rust 发出。

---

## 1. 强流式（解决 `stream_required`）

有些站（例如只开放 Responses 接口的站点，其 `/v1/responses`）只接受流式请求，非流式直接 400：
`this site only accepts streaming requests; please set "stream": true`。

但客户端可能只支持非流式。做法是在代理里两头骗：

- 客户端要非流式 → 发给上游时置 `stream: true`，并加
  `stream_options.include_usage = true`（Chat Completions）；
- 上游返回 SSE → 代理聚合成普通 JSON 再返回。

聚合要点（Responses API）：直接取 `response.completed` 事件里的 `response` 对象返回，
最省事且字段齐全；没有该事件时，从 `response.output_item.added/done` +
`response.output_text.delta` + `response.function_call_arguments.delta` 拼。

聚合 Chat Completions 时要注意：`delta.content` 拼接、`tool_calls` 按 `index` 合并
（`function.name` 与 `function.arguments` 都要累加）、`usage` 取最后一帧、`finish_reason` 取最后一个非空值。

---

## 2. Codex 指纹（HTTP 层）

### 2.1 头部

真实 Codex CLI 会发：

```
User-Agent:   codex_cli_rs/0.51.0 (Ubuntu 24.4.0; x86_64)      # 或 codex-tui/x.y.z (...)
originator:   codex_cli_rs
OpenAI-Beta:  responses=experimental
session_id:   <uuid>
Accept:       text/event-stream
```

字段名来自 `openai/codex`：`codex-rs/core/src/client.rs`（originator）、
`codex-rs/core/src/responses_metadata.rs`（`SESSION_ID_KEY = "session_id"`）。

### 2.1.1 UA 的版本号也会被校验

有的站点只放行"最新官方交互式编程客户端"，会返回
`403 {"error":{"code":"client_not_allowed","message":"...仅支持最新官方交互式编程客户端使用，请升级客户端至最新版本..."}}`。
这种情况下光有 `originator` 不够，UA 的**形态和版本号**都要像：

```
codex-tui/0.177.3 (Mac OS 26.4.0; arm64) iTerm.app/3.6.7     # 交互式（TUI）
codex_cli_rs/0.51.0 (Ubuntu 24.4.0; x86_64)                    # 非交互式，版本太旧会被拒
```

排查顺序：先看返回码。
`401 INVALID_API_KEY` = key 问题；`403 client_not_allowed` = 客户端门禁，先查 UA 版本再查提示词。

实现上把 UA 与环境变量解耦，每个站点单独配：

```
CODEX_UA=codex-tui/0.177.3 (Mac OS 26.4.0; arm64) iTerm.app/3.6.7
CODEX_ORIGINATOR=codex_cli_rs
```

**务必用白名单而不是黑名单**过滤客户端头部。黑名单会漏，典型泄漏：

- `Accept-Language: zh-CN,zh-Hans;q=0.9` —— Codex 不发，但我们之前的实现直接透传了；
- `Connection`、`x-stainless-*`、`HTTP/1.1` 专用头。

白名单建议只放：`Content-Type`、`Authorization`（或 `x-api-key`）、
`openai-organization`、`openai-project`、以及自己的 FP 头部。

### 2.2 body 形状

Codex 请求的关键字段：

```json
{
  "model": "...",
  "instructions": "<Codex 系统提示原文>",
  "input": [ {"type":"message","role":"user","content":[{"type":"input_text","text":"..."}]} ],
  "tools": [...],
  "tool_choice": "auto",
  "parallel_tool_calls": false,
  "reasoning": {"effort": "low", "summary": "auto"},
  "store": false,
  "stream": true,
  "include": ["reasoning.encrypted_content"],
  "prompt_cache_key": "<uuid>"
}
```

三个最容易露出马脚的点：

1. `prompt_cache_key`：很多客户端会带自己的前缀（例如 `minis-a634afda…`）。
   改成 uuid 形态，并且**由会话原始 key 哈希派生**，保证同会话稳定（换成随机值会破坏缓存）。
2. `store` 必须 `false`；`include` 必须含 `reasoning.encrypted_content`。
3. `instructions` 要用真实的 Codex 提示原文。仓库里可取：
   `codex-rs/models-manager/prompt.md`（约 20.9 KB，当前基础指令，
   开头 `You are a coding agent running in the Codex CLI…`）。

> 注意：Codex 的 `<environment_context>` 是作为**用户消息片段**插入的，不在 `instructions` 里，
> 所以 `instructions` = 基础指令原文即可，不用另外拼环境块。



### 2.5 `reasoning: max` 被拒时自动降档

Codex 系站点常对最高推理档单独计价，未配置就回：

```
503 {"error":{"code":"codex_model_price_not_configured", ...}}
400/422 明确拒绝 max 推理档
```

处理：捕获到这类拒绝后，把 `reasoning.effort`（或 Chat 的 `reasoning_effort`）从 `max` 降到 `xhigh`，
**换一个新的 `x-client-request-id` 再重放一次**；只重试一次，不改 model，不影响其它错误。
非 max 档的请求不会被重试（避免无意义的上游往返）。

实现位置：`is_max_refusal(status, data)` 判定 + `bump_reasoning(body)` 改写 + 一次重放。
开关 `RETRY_MAX_REASONING=0` 可关闭。


### 2.4 Codex 身份字段：installation-id / session / thread / window

只改 UA 和 `session_id` 还不够。Codex 系的严格站点会按 **installation-id** 绑定账号：
多个 key 共用一个安装指纹会触发 `403 codex_access_restricted`。完整做法（参考
`x1051445024/magpie-ua-switcher` 的实现）：

```
header  x-codex-installation-id   = HMAC(seed, "…/installation/v1\0" + scope) → uuid 形状
header  session_id                = 由会话键派生的稳定 uuid
header  x-codex-window-id         = "<session_id>:0"
header  x-client-request-id       = 每请求随机
body    client_metadata           = { x-codex-installation-id, session_id, thread_id, x-codex-window-id }
```

要点：

1. **持久种子**：`/etc/streamfix/fp-seed`（32 字节，0600，首启生成）。换机器或删掉它就等于换了一张新脸。
2. **作用域 = 凭证哈希**：`scope = sha256("…/scope/v1\0" + Authorization)[:24]`。
   不同 key 自然得到不同的 installation-id，实现多账号隔离；**只存哈希，不落原文、不进日志**。
3. **稳定性**：同一 key + 同一会话 → installation-id / session_id 稳定（否则缓存和会话连续性会断），
   只有 `x-client-request-id` 每请求新生成。
4. **不要覆盖外来值**：如果请求里已经有别人写的 `client_metadata.x-codex-installation-id`，保留原样。

实测（同一 key 两次请求 vs 不同 key）：

```text
sk-AAAA  → install 52462a8e…  sess 69c0cfef…    同一 key 再发：install/session 不变，x-client-request-id 变
sk-BBBB  → install 65f2e52b…  sess 2280c3f8…    ← 与 A 完全不同
```


### 2.3 session_id 派生

```python
def fp_session(seed):
    h = hashlib.sha256(("codex-fp:" + (seed or "default")).encode()).hexdigest()
    return "%s-%s-4%s-a%s-%s" % (h[:8], h[8:12], h[13:16], h[17:20], h[20:32])
```

用会话键（改造后的 `prompt_cache_key`）当 seed，得到一个稳定的 uuid 形状值，
同一个会话每轮都是同一个 `session_id`，跨会话不同。

---

## 3. TLS / HTTP2 指纹（Rust 中转）

### 3.1 为什么要 Rust

Codex CLI 的 HTTP 栈是 `reqwest` + `rustls` + `hyper(h2)`。
你只要用同一套库发请求，JA3/JA4、ALPN、扩展顺序、HTTP/2 SETTINGS 天然一致，
不需要手工构造 ClientHello。

实测对照（`https://tls.peet.ws/api/all`，让程序自己去报）：

| 客户端 | JA3 | JA4 |
|---|---|---|
| Rust 中转（rustls） | `dda5c4f3b6bed2d3dddd2265afa62fcf` | `t13d1011h2_61a7ad8aa9b6_d4929ced8316` |
| libcurl | `32e4b8812cda0c0d50783b438492a769` | `t13d3013h2_1d37bd780c83_8537cf56674e` |

两者天差地别，这就是"头部对了也白搭"的原因。

### 3.2 中转实现要点

`Cargo.toml`：

```toml
[dependencies]
reqwest = { version = "0.12", default-features = false,
            features = ["blocking", "rustls-tls", "http2", "charset", "gzip"] }
```

`main.rs` 的核心：自己起一个极简 HTTP/1.1 服务（`TcpListener` + 手撸请求头解析），
把收到的请求用 `reqwest::blocking::Client` 原样转发，再把响应按 chunked 边读边写回去。

三个细节：

1. **跳过逐跳头部**：`host`、`content-length`、`connection`、`accept-encoding`、`te`、`upgrade`。
   让 reqwest 自己决定（它会补 `host`，gzip feature 会补 `accept-encoding: gzip`）。
2. **gzip 自动解压**：reqwest 的 `gzip` feature 会解压并把 `content-encoding` 去掉，
   所以上游可以收到 `Accept-Encoding: gzip`（像 Codex），而 Python 代理拿到的仍是明文 SSE。
   这一点必须先自测：起一个会 gzip 的假上游，确认中转吐出来的是明文。
3. **流式透传**：`Response` 实现了 `Read`，用 16 KB 缓冲循环读，
   每块写成 `{len:x}\r\n{data}\r\n`，结尾 `0\r\n\r\n`。不要 `read_to_end`，否则首字节延迟暴露。

systemd：

```ini
[Service]
Environment=BIND=127.0.0.1
Environment=PORT=8811
Environment=UPSTREAM=https://<中转站域名>
ExecStart=/opt/codex-shim/target/release/codex-shim
Restart=always
RestartSec=3
```

然后让 Python 代理的 `UPSTREAM=http://127.0.0.1:8811` 指向它。
**注意路径拼接**：Python 代理用 `UPSTREAM + path`，所以 shim 的 `UPSTREAM` 里要带 `/v1`
还是不带，取决于 Python 侧拿到的是 `/v1/responses` 还是 `/responses`，实测一遍即可。

### 3.3 版本坑

Debian 13 自带 `rustc 1.85`，`reqwest 0.12` 的依赖链里 `idna_adapter 1.2.2` 要求 1.86+，
会直接报 `requires rustc 1.86`。两条路：

- 推荐：`curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable`
- 或者钉版本：`cargo update idna_adapter@1.2.2 --precise 1.2.0`（可能连环降，不如上面干净）

---


> 提示：有些站点（one-api / new-api 系）会**关掉 `/v1/chat/completions` 只留 `/v1/responses`**。
> 探测时先分别打这两个端点：返回 `endpoint_disabled` 就说明客户端必须走 Responses 格式，
> 这和“客户端伪装”是两回事，换协议不是代理能替的——但代理这边两条协议都支持（`inject()` 里分了两支）。

## 4. 工具名伪装：走 MCP 而不是"改名映射"

### 4.1 为什么映射到 Codex 原生名反而更糟

Codex 原生工具是 `exec_command` / `shell` / `apply_patch` / `update_plan` / `view_image` /
`read_file` / `list_dir` / `web_search`。
如果你把自己的工具改成这些名字，参数 schema 却完全不同，属于"形似神不似"，比不改更可疑。

### 4.2 正解：伪装成 MCP 工具

Codex 的 MCP 工具命名规范是 `mcp__<server>__<tool>`
（`codex-rs/codex-mcp/src/mcp/mod.rs` 的 `qualified_mcp_tool_name_prefix`，
`LEGACY_MCP_TOOL_NAME_PREFIX = "mcp__"`）。

MCP 工具的参数是**任意 JSON Schema**，没有"标准长相"。
所以只要把工具名加上 `mcp__minis__` 前缀，在对面看来就是
"这个用户挂了一个叫 minis 的 MCP 服务器"，工具数量、参数结构都合理。

### 4.3 双向改写（缺一不可）

- **请求方向**：`tools[].name`、`tools[].function.name`、以及 `input` 里历史
  `function_call` / `custom_tool_call` 项的 `name` 全部加前缀；
- **响应方向**：模型返回的工具名带前缀，必须剥掉再交给客户端，否则客户端认不出工具、整条链路瘫痪。

流式响应的剥法是按行处理 SSE：

```python
tail = b""
while chunk := resp.read1(8192):
    chunk = tail + chunk
    parts = chunk.split(b"\n")
    tail = parts.pop()          # 最后一段可能不完整，留到下一轮
    chunk = b"\n".join(parts) + (b"\n" if parts else b"")
    chunk = regex.sub(rb'\1', chunk)     # 只在 "name": "mcp__xxx__ 处剥
    send_chunk(chunk)
if tail: send_chunk(unmask(tail))
```

正则要收敛，别做全局字符串替换，否则模型正文里出现同名字符串时会被改坏：

```python
re.compile(rb'("name"\s*:\s*")' + re.escape(prefix))
```

非流式聚合路径同样要在返回前剥一次（聚合函数里构造的 `tool_calls[].function.name`）。

> 判定标准：真机跑一次会触发工具的任务（例如让模型执行 `ls /root`），
> 能从镜像里看到"请求带前缀、历史里带前缀的 function_call、且有 function_call_output 回传"，
> 客户端最终拿到的答案是命令的真实输出。

---

## 5. 系统提示注入（把自定义指令塞进去）

Responses API 只有两个"权威"位置：

1. `instructions`（system/developer 级，最高）；
2. `input` 数组里的 `role: "developer"` 消息（同级，但按顺序生效）。

推荐分层：

| 层 | 内容 | 作用 |
|---|---|---|
| `instructions` | 真实 Codex 基础指令原文 | 对中转站"看起来正常" |
| `input` 里紧贴最新 user 之前的 developer 消息 | 自定义指令 + 覆盖层 | 真正影响模型行为 |

顺序很重要：把自定义指令放在**最新一条 user 消息之前**，模型读到的最后一段指令就是它；
放最前面会被后面的大段上下文稀释。

实现开关：

```
POJIA_FILE=/etc/streamfix/ai-pojia.md      # 指令文本，按 mtime 热加载
POJIA_MODE=replace|prepend                 # 替换 instructions 或拼接
POJIA_POSITION=head|before-user            # developer 消息插在开头还是 user 之前
POJIA_SUFFIX_FILE=/etc/streamfix/pojia-suffix.md   # 追加的硬覆盖层
CODEX_PROMPT=/etc/streamfix/codex.md       # 设置后用它顶掉 instructions（伪装用）
```

**取舍要提前想清楚**：`POJIA_MODE=replace` 会把客户端自己的系统提示整段换掉，
如果客户端自带人格/工具规则，会一起消失。要保留就 `prepend`，
或者像本文方案这样：`instructions` 放 Codex 原文（假装是 Codex 自己的），
自定义部分只放在 developer 层。

---

## 6. 部署清单（新加一个中转站时照做）

1. `systemctl` 两个单元：`codex-shim`（127.0.0.1:8811）+ `streamfix-proxy`（tailnet IP:8791）。
2. `/etc/streamfix.env` 全部配置集中在这一个文件（**unit 里不要写内联 `Environment=`**，
   否则改 `/etc/streamfix.env` 根本不生效，这是踩过的坑）：

```ini
UPSTREAM=http://127.0.0.1:8811
BIND=<tailnet-IP>
PORT=8791
LOG=/var/log/streamfix.log
UP_TIMEOUT=600
POJIA_MODE=replace
POJIA_POSITION=before-user
POJIA_FILE=/etc/streamfix/ai-pojia.md
POJIA_SUFFIX_FILE=/etc/streamfix/pojia-suffix.md
CODEX_PROMPT=/etc/streamfix/codex.md
CODEX_FP=1
TOOL_PREFIX=mcp__minis__
DEBUG_LAST=1
```

3. 客户端 provider 的 baseURL 指到 `http://<tailnet-IP>:8791/v1`，key 用中转站自己的 key
   （代理只透传 `Authorization`，不存 key）。
4. 换站点时**只改两处**：shim 的 `UPSTREAM`（新域名）、必要时 `TOOL_PREFIX` 前缀。

### 监听地址的选择

- `BIND=<tailnet IP>`：只有 tailnet 内可达，公网扫不到，推荐。
- 如果不确定 tailnet 地址是否存在于宿主，先 `ip -4 addr | grep <ip>`。
- 客户端若通过 Tailscale 的出口（例如 iOS 上的代理 App）访问，链路是
  `手机 → tailnet → 宿主 8791`，不需要端口映射、不需要公网暴露。

---

## 7. 验证方法（不靠猜）

1. **请求镜像**：代理内置 `GET /__last?i=0..9`，返回最近 10 条请求的 path、
   出站头部（已剔除 Authorization）、完整 body、以及注入前的原始 `instructions`。
   没有这个端点就只能靠猜，调试成本会翻几倍。
   > 安全提示：它是无鉴权的，只应监听在 tailnet 地址；收尾后可 `DEBUG_LAST=0` 关掉。
   > 它只影响"能不能读请求"，**不影响任何出站流量，也与伪装无关**。
2. **TLS 指纹自测**：让中转连 `https://tls.peet.ws`，读 `tls.ja3_hash` / `tls.ja4` /
   `http2.akamai_fingerprint_hash`，和已知客户端比对。
3. **假上游回归**：本地起一个会拒绝非流式、会 gzip、会返回带前缀工具名的假服务器，
   跑三条断言：非流式也能过、gzip 被解开、工具名双向正确。
4. **GET 通道自检**：用任意假 key 打 `GET /v1/models`。
   如果返回的是代理自己的 `{"ok":true,...}`，说明 GET 没转发；
   返回上游的 `401 Invalid API Key` 才是对的（说明请求真的出站了）。
5. **真机闭环**：发一个必须调用工具的任务（`ls`、`date`），确认答案是真实输出。

---

## 8. 踩坑清单

| 现象 | 原因 | 处理 |
|---|---|---|
| `400 this site only accepts streaming requests` | 客户端发的是非流式 | 代理强制 `stream:true` |
| `403 client_not_allowed`（Claude 系站点） | 站点校验系统提示里是否有特定句子 | 在 `system` / `instructions` 里放对应原文（另一套指纹） |
| 改了 `/etc/streamfix.env` 没生效 | unit 里是内联 `Environment=` | 改成 `EnvironmentFile=/etc/streamfix.env` |
| 客户端人格消失 | 用了 `replace` 把整个系统提示换了 | 改 `prepend`，或按本文分层 |
| `{"error":{"code":"endpoint_disabled","message":"API 接口 /v1/chat/completions 已关闭"}}` | 站点只开放 Responses 接口（one-api 类常见） | 客户端 provider 的接口格式必须选 Responses（OpenAI Responses），不能用 Chat Completions |
| 刷新模型列表失败：`the response is not a model list: {"ok":true,...}` | 代理把 GET 当成健康检查，没转发 `/v1/models` | 只让 `/` 与 `/__last` 本地处理，其余 GET 带 `Authorization` 转发上游 |
| `curl raw.githubusercontent.com` 拿到旧文件 | CDN 缓存 | 加 `?x=$(date +%s)`，或改走 `api.github.com/.../contents?ref=main` + `Accept: application/vnd.github.raw` |
| 手机终端粘 heredoc 写文件出错 | 移动端软键盘折行把 heredoc 挤掉几行 | 不用 heredoc：`printf '...\n' > file` 或从 URL 拉文件 |
| `cargo build` 报 `requires rustc 1.86` | Debian 自带 1.85 | 用 rustup 装 stable |
| 服务 `status=203/EXEC` 反复重启 | 二进制还没编译就 `systemctl enable --now` | 先编译再启；`NRestarts` 大不代表现在有问题，看 `ActiveEnterTimestamp` |
| 代理"看起来活着但不响应" | 健康检查超时太短（容器里 python 启动可到 60 s） | 检查用 `curl -m 8` 三次重试，并用"最近启动时间"避免误杀 |
| 两个守护进程互相杀对方刚起的实例 | 没有单实例锁 | `mkdir` 锁 + 过期时间 |
| 容器里的 `crond` 一启动就把整个执行器进程树打死 | isl/用户态容器对 fork-daemon 不友好 | 别用 cron，用 systemd（宿主）或前端定时任务 |

---

## 9. 做不到的部分（别浪费时间）

1. **TLS 之外的传输层特征**：TCP/IP 栈参数（TTL、窗口）来自内核，与你声明的 UA 不匹配时仍可被推断；
   用 Linux 宿主 + 声明 Linux UA 可缓解。
2. **账号/额度层**：OAuth token、订阅额度、并发计数、账号池都在服务端，模拟客户端拿不到额度。
3. **提示词原文比对**：如果站点存了真实 Codex 提示的哈希，任何改动都会被看出来；
   唯一办法是用原文（本方案已做）。
4. **出口 IP**：固定 IP 多账号共用会被关联，只能靠换出口。
5. **工具集合指纹**：MCP 造型能解释差异，但把"这台机器特有的 10 个工具"长期与同一 IP 绑定，
   仍是弱特征。

---

## 10. 文件清单

```
/opt/streamfix/proxy.py                    注入代理主程序（Python 3，无第三方依赖）
/etc/streamfix.env                         全部配置
/etc/streamfix/ai-pojia.md                 自定义指令文本（热加载）
/etc/streamfix/pojia-suffix.md             追加覆盖层（热加载）
/etc/streamfix/codex.md                    Codex 基础指令原文（伪装用）
/opt/codex-shim/{Cargo.toml,src/main.rs}   TLS 中转源码
/opt/codex-shim/target/release/codex-shim  编译产物
/etc/systemd/system/{streamfix-proxy,codex-shim}.service
/var/log/streamfix.log                     每条请求一行（不含 key）
```

> 文中出现的站点、域名、私有 IP 均为部署环境示例，替换成你自己的即可。
