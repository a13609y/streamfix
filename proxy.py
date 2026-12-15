#!/usr/bin/env python3
"""force-stream proxy: 让只接受 stream=true 的中转站前置一层。

用法:
  UPSTREAM=https://pipixia1.online PORT=8790 python3 proxy.py

客户端把 baseURL 指向 http://<本机IP>:8790  （v1 后缀由 UPSTREAM 里的 /v1 决定，
若 UPSTREAM 不带路径，则原样拼接客户端路径）。

行为:
  * 请求体里 stream 缺失或 false  -> 上游强制 stream=true
  * 客户端本来要非流式          -> 聚合 SSE 还原成普通 JSON 返回
  * 客户端要流式                -> 原样透传 SSE
  * Authorization 等头一律透传（客户端自带 key），不落盘不打印
"""
import collections, json, os, sys, time, http.client, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("UPSTREAM", "").rstrip("/")
PORT = int(os.environ.get("PORT", "8790"))
HOST = os.environ.get("BIND", "0.0.0.0")
TIMEOUT = int(os.environ.get("UP_TIMEOUT", "600"))
POJIA_FILE = os.environ.get("POJIA_FILE", "/etc/streamfix/ai-pojia.md")
POJIA_MODE = os.environ.get("POJIA_MODE", "prepend").lower()
POJIA_POSITION = os.environ.get("POJIA_POSITION", "head").lower()
POJIA_SUFFIX_FILE = os.environ.get("POJIA_SUFFIX_FILE", "/etc/streamfix/pojia-suffix.md")
FP = os.environ.get("CODEX_FP", "0") != "0"
FP_UA = os.environ.get("CODEX_UA", "codex_cli_rs/0.51.0 (Ubuntu 24.4.0; x86_64)")
FP_ORIGINATOR = os.environ.get("CODEX_ORIGINATOR", "codex_cli_rs")
FP_PROMPT = os.environ.get("CODEX_PROMPT", "")
TOOL_PREFIX = os.environ.get("TOOL_PREFIX", "")
FP_META = os.environ.get("CODEX_METADATA", "1") != "0"
FP_SEED_FILE = os.environ.get("FP_SEED_FILE", "/etc/streamfix/fp-seed")
RETRY_MAX = os.environ.get("RETRY_MAX_REASONING", "1") != "0"
_seed_cache = {"v": None}


def fp_seed():
    """持久种子：安装级指纹的根，首次运行生成并落盘。"""
    if _seed_cache["v"]:
        return _seed_cache["v"]
    try:
        with open(FP_SEED_FILE, "rb") as f:
            v = f.read().strip()
            if len(v) >= 32:
                _seed_cache["v"] = v
                return v
    except OSError:
        pass
    v = os.urandom(32)
    try:
        with open(FP_SEED_FILE, "wb") as f:
            f.write(v)
        os.chmod(FP_SEED_FILE, 0o600)
    except OSError:
        pass
    _seed_cache["v"] = v
    return v


def fp_scope(auth):
    """按凭证做作用域：不同 key 得到不同身份，不保存原文。"""
    import hashlib
    raw = (auth or "anon").encode()
    h = hashlib.sha256(b"ua-switcher/scope/v1\0" + raw).hexdigest()
    return h[:24]


def _uuid_from(data):
    import hashlib
    h = hashlib.sha256(data).hexdigest()
    return "%s-%s-4%s-a%s-%s" % (h[:8], h[8:12], h[13:16], h[17:20], h[20:32])


def fp_installation_id(scope):
    import hmac as _hmac, hashlib
    key = fp_seed()
    mac = _hmac.new(key, b"ua-switcher/codex/installation/v1\0" + scope.encode(), hashlib.sha256).digest()
    return _uuid_from(mac)


def fp_client_metadata(session_id, scope):
    return {
        "x-codex-installation-id": fp_installation_id(scope),
        "session_id": session_id,
        "thread_id": session_id,
        "x-codex-window-id": session_id + ":0",
    }
_TP = TOOL_PREFIX.encode()
_TP_RE = None
if TOOL_PREFIX:
    import re as _re
    _TP_RE = _re.compile(rb'("name"\s*:\s*")' + _re.escape(_TP))


def tool_mask(obj):
    """请求方向：把工具名改成 Codex 里的 MCP 形态 mcp__<server>__<tool>。"""
    if not TOOL_PREFIX or not isinstance(obj, dict):
        return obj
    inp = obj.get("input")
    if isinstance(inp, list):
        for it in inp:
            if isinstance(it, dict) and it.get("type") in ("function_call", "custom_tool_call"):
                if isinstance(it.get("name"), str) and not it["name"].startswith(TOOL_PREFIX):
                    it["name"] = TOOL_PREFIX + it["name"]
    ts = obj.get("tools")
    if isinstance(ts, list):
        for t in ts:
            if not isinstance(t, dict):
                continue
            if isinstance(t.get("name"), str) and not t["name"].startswith(TOOL_PREFIX):
                t["name"] = TOOL_PREFIX + t["name"]
            fn = t.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("name"), str) and not fn["name"].startswith(TOOL_PREFIX):
                fn["name"] = TOOL_PREFIX + fn["name"]
    return obj


def tool_unmask_bytes(data):
    """响应方向：把模型返回的工具名前缀剥掉，客户端看到的还是原名。"""
    if not TOOL_PREFIX or _TP_RE is None:
        return data
    return _TP_RE.sub(rb'\1', data)


def tool_unmask_obj(obj):
    if not TOOL_PREFIX or not isinstance(obj, dict):
        return obj
    for ch in obj.get("choices") or []:
        msg = ch.get("message") or {}
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if isinstance(fn.get("name"), str) and fn["name"].startswith(TOOL_PREFIX):
                fn["name"] = fn["name"][len(TOOL_PREFIX):]
    return obj
_pojia = {"text": None, "mtime": 0}
_cur_auth = [None]
_fp_ids = [None]


def pojia_text():
    """读取破甲执行指令，文件改动即时生效；文件不存在则不注入。"""
    if not POJIA_FILE:
        return ""
    try:
        mt = os.path.getmtime(POJIA_FILE)
    except OSError:
        return ""
    if _pojia["text"] is None or mt != _pojia["mtime"]:
        try:
            with open(POJIA_FILE, encoding="utf-8") as f:
                _pojia["text"] = f.read().strip()
            _pojia["mtime"] = mt
        except OSError:
            return ""
    return _pojia["text"] or ""


def pojia_suffix():
    try:
        with open(POJIA_SUFFIX_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def bump_reasoning(body):
    """把 reasoning.effort / reasoning_effort 从 max 降到 xhigh。"""
    try:
        o = json.loads(body)
    except Exception:
        return body
    if not isinstance(o, dict):
        return body
    r = o.get("reasoning")
    if isinstance(r, dict) and str(r.get("effort", "")).lower() == "max":
        r["effort"] = "xhigh"
    if str(o.get("reasoning_effort", "")).lower() == "max":
        o["reasoning_effort"] = "xhigh"
    return json.dumps(o, ensure_ascii=False).encode()


def is_max_refusal(status, data):
    t = (data or b"")[:600].decode("utf-8", "replace")
    if status == 503 and "codex_model_price_not_configured" in t:
        return True
    if status in (400, 422) and "max" in t and ("reasoning" in t or "effort" in t):
        return True
    return False


def inject(obj, path):
    """把破甲指令注入请求：responses 走 instructions，chat 走首条 system。"""
    txt = pojia_text()
    if not txt:
        return obj
    _sfx = pojia_suffix()
    if _sfx:
        txt = txt + "\n\n" + _sfx
    try:
        _orig["instructions"] = obj.get("instructions") if isinstance(obj.get("instructions"), str) else None
        inp0 = obj.get("input")
        _orig["n_input"] = len(inp0) if isinstance(inp0, list) else (1 if isinstance(inp0, str) else 0)
        _orig["input_preview"] = json.dumps(inp0, ensure_ascii=False)[:600] if inp0 is not None else None
    except Exception:
        pass
    if not txt:
        return obj
    if path.endswith("/responses"):
        cur = obj.get("instructions")
        if isinstance(cur, str) and cur.strip() and POJIA_MODE != "replace":
            obj["instructions"] = txt + "\n\n" + cur
        else:
            obj["instructions"] = txt
        extra = os.environ.get("POJIA_EXTRA", "1") != "0"
        if extra:
            inp = obj.get("input")
            item = {"type": "message", "role": "developer",
                    "content": [{"type": "input_text", "text": txt}]}
            if isinstance(inp, str) and inp.strip():
                obj["input"] = [item, {"type": "message", "role": "user",
                                       "content": [{"type": "input_text", "text": inp}]}]
            elif isinstance(inp, list):
                if POJIA_POSITION == "before-user":
                    last_user = -1
                    for i, it in enumerate(inp):
                        if isinstance(it, dict) and it.get("role") == "user":
                            last_user = i
                    if last_user >= 0:
                        inp = inp[:last_user] + [item] + inp[last_user:]
                    else:
                        inp = inp + [item]
                    obj["input"] = inp
                else:
                    obj["input"] = [item] + inp
    elif path.endswith("/chat/completions"):
        msgs = obj.get("messages")
        if not isinstance(msgs, list):
            msgs = []
        head = msgs[0] if msgs and msgs[0].get("role") in ("system", "developer") else None
        if head is not None and POJIA_MODE != "replace":
            c = head.get("content")
            if isinstance(c, list):
                head["content"] = [{"type": "text", "text": txt}] + c
            else:
                head["content"] = txt + "\n\n" + (c or "")
            msgs[0] = head
        elif head is not None:
            head["content"] = txt
            msgs[0] = head
        else:
            msgs.insert(0, {"role": "system", "content": txt})
        obj["messages"] = msgs
    return obj
VERBOSE = os.environ.get("VERBOSE", "0") == "1"
LOG = os.environ.get("LOG", "/tmp/streamfix.log")

HOP = {"host", "content-length", "connection", "accept-encoding", "transfer-encoding"}
PASS = ("content-type", "authorization", "x-api-key", "openai-organization",
        "openai-project", "anthropic-version", "anthropic-beta")
_recent = collections.deque(maxlen=10)
_orig = {"instructions": None, "n_input": None}


def fp_session(seed):
    """由会话键派生稳定的 uuid 形状 session_id，避免每次请求都变。"""
    import hashlib
    h = hashlib.sha256(("codex-fp:" + (seed or "default")).encode()).hexdigest()
    return "%s-%s-4%s-a%s-%s" % (h[:8], h[8:12], h[13:16], h[17:20], h[20:32])


def fp_apply_headers(headers):
    """把请求头整理成 Codex CLI 的样子。"""
    for k in list(headers.keys()):
        if k.lower() in ("user-agent", "originator", "session_id", "openai-beta", "x-stainless-lang"):
            headers.pop(k, None)
    headers["User-Agent"] = FP_UA
    headers["originator"] = FP_ORIGINATOR
    headers["OpenAI-Beta"] = "responses=experimental"
    headers["Accept"] = "text/event-stream"
    cm = _fp_ids[0]
    if FP_META and isinstance(cm, dict):
        headers["x-codex-installation-id"] = cm["x-codex-installation-id"]
        headers["session_id"] = cm["session_id"]
        headers["x-codex-window-id"] = cm["x-codex-window-id"]
        headers["x-client-request-id"] = _uuid_from(os.urandom(24))
    return headers


def fp_apply_body(obj, path):
    """把请求体整理成 Codex CLI 的形状（只对 Responses 接口做整体整形）。"""
    if not isinstance(obj, dict):
        return obj
    resp_style = path.endswith("/responses")
    obj["stream"] = True
    if resp_style and FP_META:
        scope = fp_scope(_cur_auth[0])
        sid = fp_session(str(obj.get("prompt_cache_key") or "") + scope)
        cm = fp_client_metadata(sid, scope)
        cur_cm = obj.get("client_metadata")
        if not isinstance(cur_cm, dict) or not cur_cm.get("x-codex-installation-id"):
            obj["client_metadata"] = cm
        _fp_ids[0] = cm
    if resp_style:
        key = obj.get("prompt_cache_key")
        obj["prompt_cache_key"] = fp_session(str(key) if key else "")
        obj["store"] = False
        inc = obj.get("include")
        if not isinstance(inc, list):
            inc = []
        if "reasoning.encrypted_content" not in inc:
            inc.append("reasoning.encrypted_content")
        obj["include"] = inc
    obj.pop("metadata", None)
    if FP_PROMPT:
        try:
            with open(FP_PROMPT, encoding="utf-8") as f:
                cp = f.read().strip()
            cur = obj.get("instructions")
            if isinstance(cur, str) and cur and POJIA_MODE != "replace":
                obj["instructions"] = cp + "\n\n" + cur
            else:
                obj["instructions"] = cp
        except OSError:
            pass
    return obj


def log(msg):
    line = "%s %s\n" % (time.strftime("%H:%M:%S"), msg)
    try:
        with open(LOG, "a") as f:
            f.write(line)
    except OSError:
        pass
    if VERBOSE:
        sys.stderr.write(line)


def upstream_parts(path):
    u = urllib.parse.urlsplit(UPSTREAM)
    base = u.path.rstrip("/")
    return (u.scheme or "https", u.netloc,
            (u.query and "?" + u.query or ""), base + path)


def aggregate(sse_body):
    """把 chat.completions 的 SSE 还原成非流式 JSON。"""
    content, reasoning = {}, {}
    tools, order = {}, []
    role, finish, usage, model, cid, created = "assistant", None, None, None, None, None
    for raw in sse_body.splitlines():
        if not raw.startswith("data:"):
            continue
        data = raw[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        model = obj.get("model", model)
        cid = obj.get("id", cid)
        created = obj.get("created", created)
        if obj.get("usage"):
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            idx = ch.get("index", 0)
            d = ch.get("delta") or {}
            if d.get("role"):
                role = d["role"]
            if d.get("content"):
                content[idx] = content.get(idx, "") + d["content"]
            if d.get("reasoning_content"):
                reasoning[idx] = reasoning.get(idx, "") + d["reasoning_content"]
            for tc in d.get("tool_calls") or []:
                ti = tc.get("index", 0)
                if ti not in tools:
                    tools[ti] = {"id": "", "type": "function",
                                 "function": {"name": "", "arguments": ""}}
                    order.append(ti)
                if tc.get("id"):
                    tools[ti]["id"] = tc["id"]
                if tc.get("type"):
                    tools[ti]["type"] = tc["type"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    tools[ti]["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    tools[ti]["function"]["arguments"] += fn["arguments"]
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    choices = []
    for idx in sorted(set(list(content) + list(reasoning) + [0])):
        msg = {"role": role, "content": content.get(idx) or ""}
        if reasoning.get(idx):
            msg["reasoning_content"] = reasoning[idx]
        if order:
            msg["tool_calls"] = [tools[i] for i in order]
        choices.append({"index": idx, "message": msg,
                        "finish_reason": finish or "stop"})
    out = {"id": cid or "chatcmpl-proxy", "object": "chat.completion",
           "created": created or int(time.time()),
           "model": model or "unknown", "choices": choices}
    if usage:
        out["usage"] = usage
    return out


def aggregate_responses(sse_body):
    """把 Responses API 的 SSE 还原成非流式 response 对象。"""
    final = None
    items, text, args = [], {}, {}
    for raw in sse_body.splitlines():
        if not raw.startswith("data:"):
            continue
        data = raw[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        t = obj.get("type") or ""
        if t == "response.completed" and isinstance(obj.get("response"), dict):
            final = obj["response"]
        elif t == "response.output_item.done" and obj.get("item"):
            items.append(obj["item"])
        elif t == "response.output_item.added" and obj.get("item"):
            it = obj["item"]
            if it.get("type") == "function_call" and it.get("id"):
                args[it.get("id")] = it.get("arguments") or ""
        elif t == "response.output_text.delta":
            text[obj.get("item_id") or ""] = text.get(obj.get("item_id") or "", "") + (obj.get("delta") or "")
        elif t == "response.function_call_arguments.delta":
            args[obj.get("item_id") or ""] = args.get(obj.get("item_id") or "", "") + (obj.get("delta") or "")
        elif t.endswith(".failed") or t == "error":
            return {"error": obj.get("error") or obj}
    if final:
        return final
    out = []
    for it in items:
        if it.get("type") == "function_call":
            it["arguments"] = args.get(it.get("id"), it.get("arguments") or "")
        elif it.get("type") == "message":
            for c in it.get("content") or []:
                if c.get("type") == "output_text" and not c.get("text"):
                    c["text"] = text.get(it.get("id"), "")
        out.append(it)
    return {"object": "response", "status": "completed", "output": out}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/__last" and os.environ.get("DEBUG_LAST", "1") != "0":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            idx = int((qs.get("i") or ["0"])[0])
            if not _recent:
                self._send(200, b'{"ok":false,"error":"no request captured yet"}')
                return
            idx = max(0, min(idx, len(_recent) - 1))
            rec = dict(_recent[idx])
            rec["ok"] = True
            rec["i"] = idx
            rec["count"] = len(_recent)
            rec["recent_paths"] = [r["path"] for r in _recent]
            self._send(200, json.dumps(rec, ensure_ascii=False).encode())
            return
        if self.path.split("?")[0] != "/":
            self._proxy_get()
            return
        info = {"ok": True, "ver": "2026-12-15e", "tool_prefix": TOOL_PREFIX, "codex_fp": FP, "proxy": "force-stream",
                "pojia": len(pojia_text()), "pojia_mode": POJIA_MODE}
        self._send(200, json.dumps(info).encode())

    def _proxy_get(self):
        """把 GET（如 /v1/models）原样转发上游，只回传结果。"""
        scheme, netloc, qs, path = upstream_parts(self.path)
        headers = {k: v for k, v in self.headers.items() if k.lower() in PASS}
        headers["Accept-Encoding"] = "identity"
        if FP:
            headers = fp_apply_headers(headers)
        conn = http.client.HTTPSConnection(netloc, timeout=60) if scheme == "https" \
            else http.client.HTTPConnection(netloc, timeout=60)
        try:
            conn.request("GET", path + qs, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            ctype = resp.getheader("Content-Type") or "application/json"
        except Exception as e:
            conn.close()
            self._send(502, json.dumps({"error": {"message": "proxy upstream error: %s" % e}}).encode())
            return
        conn.close()
        log("GET %s -> %s %s (%d bytes)" % (self.path, netloc, resp.status, len(data)))
        self._send(resp.status, data, ctype)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        client_stream = False
        retried = False
        body = raw
        if raw and b"json" in (self.headers.get("Content-Type") or "").encode():
            try:
                obj = json.loads(raw)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                client_stream = bool(obj.get("stream"))
                _cur_auth[0] = self.headers.get("Authorization") or self.headers.get("x-api-key")
                _fp_ids[0] = None
                obj = inject(obj, self.path.split("?")[0])
                if FP:
                    obj = fp_apply_body(obj, self.path.split("?")[0])
                obj = tool_mask(obj)
                if not client_stream:
                    obj["stream"] = True
                    if self.path.endswith("/chat/completions"):
                        so = obj.get("stream_options") or {}
                        if isinstance(so, dict):
                            so["include_usage"] = True
                            obj["stream_options"] = so
                body = json.dumps(obj, ensure_ascii=False).encode()
        scheme, netloc, qs, path = upstream_parts(self.path.split("?")[0])
        # 只保留 API 必需的头部：客户端语言/连接类头部一律不过去，避免暴露客户端身份
        headers = {k: v for k, v in self.headers.items() if k.lower() in PASS}
        headers["Accept"] = "text/event-stream"
        if UPSTREAM.startswith("http://127.0.0.1") or UPSTREAM.startswith("http://localhost"):
            # 走本机 shim：reqwest 会自动解压，所以可以照 Codex 的样子要 gzip
            headers["Accept-Encoding"] = "gzip, deflate"
        elif not client_stream:
            headers["Accept-Encoding"] = "identity"
        if FP:
            headers = fp_apply_headers(headers)
            if not (FP_META and isinstance(_fp_ids[0], dict)):
                headers["session_id"] = fp_session(str((json.loads(body).get("prompt_cache_key") if body and body[:1] == b"{" else "") or ""))
        headers["Content-Length"] = str(len(body))
        if self.path.split("?")[0] not in ("/__last",):
            try:
                _recent.appendleft({"path": self.path, "ts": time.time(),
                                    "headers": {k: v for k, v in self.headers.items()
                                                if k.lower() not in ("authorization", "x-api-key", "cookie")},
                                    "out_headers": {k: v for k, v in headers.items()
                                                    if k.lower() not in ("authorization", "x-api-key", "cookie")},
                                    "fp": FP,
                                    "orig_instructions": _orig.get("instructions"),
                                    "orig_n_input": _orig.get("n_input"),
                                    "orig_input_preview": _orig.get("input_preview"),
                                    "body": body.decode("utf-8", "replace")[:200000]})
                _orig.update({"instructions": None, "n_input": None, "input_preview": None})
            except Exception:
                pass
        log("POST %s -> %s%s stream_client=%s" % (self.path, netloc, path, client_stream))
        conn = http.client.HTTPSConnection(netloc, timeout=TIMEOUT) if scheme == "https" \
            else http.client.HTTPConnection(netloc, timeout=TIMEOUT)
        try:
            conn.request("POST", path + qs, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception as e:
            log("upstream error: %r" % (e,))
            self._send(502, json.dumps({"error": {"message": "proxy upstream error: %s" % e}}).encode())
            return
        ctype = resp.getheader("Content-Type") or "application/json"
        if resp.status >= 400:
            data = resp.read()
            log("upstream %s: %s" % (resp.status, data[:300]))
            conn.close()
            if RETRY_MAX and not retried and is_max_refusal(resp.status, data):
                nb = bump_reasoning(body)
                if nb != body:
                    body = nb
                    retried = True
                    headers["Content-Length"] = str(len(body))
                    if "x-client-request-id" in headers:
                        headers["x-client-request-id"] = _uuid_from(os.urandom(24))
                    log("retry with reasoning=xhigh")
                    conn = http.client.HTTPSConnection(netloc, timeout=TIMEOUT) if scheme == "https" \
                        else http.client.HTTPConnection(netloc, timeout=TIMEOUT)
                    try:
                        conn.request("POST", path + qs, body=body, headers=headers)
                        resp = conn.getresponse()
                    except Exception as e:
                        self._send(502, json.dumps({"error": {"message": "proxy upstream error: %s" % e}}).encode())
                        return
                    ctype = resp.getheader("Content-Type") or "application/json"
                    if resp.status >= 400:
                        data = resp.read()
                        log("retry upstream %s: %s" % (resp.status, data[:300]))
                        self._send(resp.status, data, ctype)
                        conn.close()
                        return
                else:
                    self._send(resp.status, data, ctype)
                    return
            else:
                self._send(resp.status, data, ctype)
                return
        if client_stream or "event-stream" not in ctype:
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            tail = b""
            try:
                while True:
                    chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(8192)
                    if not chunk:
                        break
                    if TOOL_PREFIX:
                        chunk = tail + chunk
                        parts = chunk.split(b"\n")
                        tail = parts.pop()
                        chunk = b"\n".join(parts)
                        if parts:
                            chunk += b"\n"
                        chunk = tool_unmask_bytes(chunk)
                        if not chunk:
                            continue
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                if tail:
                    out = tool_unmask_bytes(tail)
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(out), out))
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception as e:
                log("stream write failed: %r" % (e,))
            conn.close()
            return
        sse = resp.read().decode("utf-8", "replace")
        conn.close()
        try:
            out = aggregate_responses(sse) if self.path.endswith("/responses") else aggregate(sse)
        except Exception as e:
            log("aggregate failed: %r" % (e,))
            self._send(502, json.dumps({"error": {"message": "proxy aggregate failed"}}).encode())
            return
        out = tool_unmask_obj(out)
        log("aggregated %d chars (%s)" % (len(sse), "responses" if self.path.endswith("/responses") else "chat"))
        self._send(200, json.dumps(out, ensure_ascii=False).encode())


if __name__ == "__main__":
    if not UPSTREAM:
        sys.exit("UPSTREAM is required, e.g. UPSTREAM=https://pipixia1.online PORT=8790 python3 proxy.py")
    log("listening %s:%d -> %s" % (HOST, PORT, UPSTREAM))
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
