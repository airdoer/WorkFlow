# -*- coding: utf-8 -*-
"""GameWatch（C7 网页工具）本地查询触发器。

在 Windows 本地直接调用 game-watchman 暴露的 MCP（streamable HTTP）只读接口，
查询服务器数据（运行信息 / 开关 / 在线人数 / Hotfix 等）并拿到页面深链 URL，
可选在系统浏览器中打开该 URL。零第三方依赖（标准库 urllib），与 jenkins_pack.py /
seal_ops.py 同属 server/mcp 本地触发层。

链路（与网页同一条，无本地源码依赖）：
  1) POST /flask_backend_api/auth/login  {username} -> token（服务端签发，无需长期密钥）
  2) POST /flask_backend_api/mcp/<token>?base=<BASE>  JSON-RPC tools/call
  3) 解析 result.content[].text，提取数据 + 页面 URL
  4) 可选 webbrowser.open(URL)

v1.1 健壮性（自动处理，调用方无需关心）：
  - 瞬时故障（ECONNREFUSED / 5xx）自动重试 3 次（指数退避）
  - MCP 返回 16KB 截断时，组目标自动展开为单台重查并合并，重建整组 URL
  - 任何情况下拿不到页面 URL 都本地构造兜底
  - Git Bash 把 --page 改写成 Windows 路径时自动还原

用法示例：
  # 查 c7_partner 运行信息（默认 run-info），返回数据并打开浏览器
  python game_watch_query.py --s c7_partner

  # 只看版本/分支字段（英文 key，子串匹配），不打开浏览器
  python game_watch_query.py --s c7_partner --page /server-data/run-info \\
      --filter version,branch --no-browser

  # 生成页面 URL 但不查询数据（整页表格）
  python game_watch_query.py --s group:online --page /server-data/switch-state --open-page

  # 查服务器候选
  python game_watch_query.py --list-servers --keyword partner

  # 切正式服
  python game_watch_query.py --host http://172.28.193.12:8008 --s c7_online_1101
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# 默认配置（可用命令行覆盖；用户名/主机可用环境变量覆盖）
# ---------------------------------------------------------------------------
DEFAULT_HOST = os.environ.get("GAME_WATCH_HOST", "http://172.28.195.228:8008")
DEFAULT_USERNAME = os.environ.get("GAME_WATCH_USERNAME", "chenzhixu")
API_PREFIX = "/flask_backend_api"

# 常用页面（供 --page 提示，实际只做白名单转发，页面合法性由服务端校验）
COMMON_PAGES = {
    "run-info": "/server-data/run-info",
    "version": "/server-data/run-info",   # 版本在 run-info 的 version/branch 字段
    "switch": "/server-data/switch-state",
    "hotfix": "/server-data/hotfix-info",
    "player-count": "/server-data/player-count",
    "engine": "/server-data/engine-options",
}

# 从 MCP 返回文本里提取页面 URL 的兜底正则（正常情况服务端会在文本末尾附上）
_URL_RE = re.compile(r"https?://[^\s]+")

# 本地服务器组数据（用于把 group:xxx 展开为单台，绕过 MCP 返回截断）
_SERVER_TAGS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "data", "C7", "c7ServerTags.json"
)

# 服务端 mcp_tools._TEXT_LIMIT 截断标记；命中即说明数据不完整
_TRUNCATION_MARK = "结果过长已截断"


# ---------------------------------------------------------------------------
# HTTP 基础（禁用系统代理：内网直连，与 c7KimRobot / seal_ops 一致）
# ---------------------------------------------------------------------------
def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


_RETRYABLE = (urllib.error.URLError, ConnectionError, TimeoutError, OSError)


def _post_json(url, obj, timeout=12, retries=3, backoff=1.0):
    """POST 一个 JSON 报文，返回 (status, parsed_json_or_raw_text)。

    瞬时故障（后端容器重启 / 代理 ECONNREFUSED / 5xx）自动重试 retries 次，
    指数退避。这类故障实测几分钟内自愈，重试可避免"跑一次失败"的挫败。
    """
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    last_err = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with _opener().open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "ignore")
                status = resp.status
            parsed = _parse_body(raw)
            # 5xx 视为可重试（代理层 502/503/500 常见于后端瞬时不可用）
            if 500 <= status < 600 and attempt < retries:
                last_err = RuntimeError(f"HTTP {status}")
                time.sleep(backoff * (2 ** attempt))
                continue
            return status, parsed
        except _RETRYABLE as e:
            last_err = e
            if attempt < retries:
                time.sleep(backoff * (2 ** attempt))
                continue
            raise RuntimeError(f"无法连接 {url}（重试 {retries} 次后）：{getattr(e, 'reason', e)}")
        except urllib.error.HTTPError as e:
            # 4xx（权限/参数）不重试，直接返回
            return e.code, _parse_body(e.read().decode("utf-8", "ignore"))
    raise RuntimeError(f"请求失败：{last_err}")


def _parse_body(raw):
    try:
        return json.loads(raw)
    except Exception:
        return raw


# ---------------------------------------------------------------------------
# 认证 + JSON-RPC
# ---------------------------------------------------------------------------
def login(host, username):
    """换取 Access-Token。失败抛 RuntimeError。"""
    url = f"{host.rstrip('/')}{API_PREFIX}/auth/login"
    st, body = _post_json(url, {"username": username})
    if st != 200 or not isinstance(body, dict):
        raise RuntimeError(f"登录失败（HTTP {st}）：{_brief(body)}")
    token = (body.get("result") or {}).get("token")
    if not token:
        raise RuntimeError(f"登录未返回 token：{_brief(body)}")
    return token


def mcp_call(host, token, method, params, request_id=1):
    """调用 MCP JSON-RPC。返回 result 对象；出错抛 RuntimeError。"""
    # base 必须显式声明，否则服务端回退到 127.0.0.1:8008，用户打不开
    url = (f"{host.rstrip('/')}{API_PREFIX}/mcp/{token}"
           f"?base={urllib.parse.quote(host.rstrip('/'), safe='')}")
    st, body = _post_json(url, {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    if st != 200 or not isinstance(body, dict):
        raise RuntimeError(f"MCP {method} 失败（HTTP {st}）：{_brief(body)}")
    if "error" in body:
        raise RuntimeError(f"MCP {method} 报错：{_brief(body['error'])}")
    return body.get("result")


def _content_text(result):
    """从 MCP tools/call 的 result 中取拼接后的文本内容。"""
    if not isinstance(result, dict):
        return str(result)
    parts = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
    return "\n".join(parts) if parts else json.dumps(result, ensure_ascii=False)


def _extract_page_url(text):
    """从返回文本里提取页面 URL（优先找含目标路由的链接）。"""
    urls = _URL_RE.findall(text or "")
    for u in urls:
        if "/server-data/" in u or "/hotfix/" in u or "/config/" in u or "/p4/" in u:
            return u.rstrip("。；，,)）")
    return urls[0].rstrip("。；，,)）") if urls else None


def _build_page_url(host, page, s, filter_keys=""):
    """本地兜底构造页面 URL（服务端返回被截断时无 URL，用此补上）。

    与服务端 mcp_pages.build_page_url 同规则：base + route_path + ?query，
    s 放行逗号冒号，filter_keys 映射到页面自己的筛选参数（sw / filter）。
    """
    from urllib.parse import quote
    params = {"s": s}
    if filter_keys:
        # 只给支持筛选的页面加该参数，其余页面忽略
        if page in ("/server-data/switch-state", "/server-data/engine-options"):
            params["sw"] = filter_keys
        elif page == "/server-data/run-info":
            params["filter"] = filter_keys
    query = "&".join(f"{quote(k, safe='')}={quote(v, safe=',:')}" for k, v in params.items())
    return f"{host.rstrip('/')}{page}?{query}"


def _normalize_page(page):
    """规范化页面路径，兼容 Git Bash(MSYS2) 的路径转换坑。

    MSYS2 会把以 / 开头的参数（如 /server-data/switch-state）自动改写成
    Windows 绝对路径（如 D:/xxx/PortableGit/server-data/switch-state），
    后端白名单校验因此失败。这里把这类路径还原为 /<模块>/<页面> 形态。
    """
    page = str(page or "").strip().replace("\\", "/")
    m = re.search(r"(/(?:server-data|hotfix|config|p4|tools)/.+)$", page)
    return m.group(1) if m else page


def _brief(obj, limit=300):
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return text[:limit]


# ---------------------------------------------------------------------------
# 业务封装
# ---------------------------------------------------------------------------
def query_server_data(host, token, page, s, filter_keys="", use_cache=False):
    """gw_query_server_data：返回 (text, page_url)。"""
    args = {"page": page, "s": s, "use_cache": bool(use_cache)}
    if filter_keys:
        args["filter_keys"] = filter_keys
    result = mcp_call(host, token, "tools/call", {"name": "gw_query_server_data", "arguments": args})
    text = _content_text(result)
    return text, _extract_page_url(text)


def open_page(host, token, page, s, extra_params=None):
    """gw_open_page：返回 (text, page_url)。"""
    params = {"s": s}
    if extra_params:
        params.update(extra_params)
    result = mcp_call(host, token, "tools/call", {
        "name": "gw_open_page", "arguments": {"page": page, "params": params},
    })
    text = _content_text(result)
    return text, _extract_page_url(text)


def list_servers(host, token, keyword=""):
    result = mcp_call(host, token, "tools/call", {
        "name": "gw_list_servers", "arguments": {"keyword": keyword},
    })
    return _content_text(result)


def expand_group(s_value):
    """把 --s 里的 group:xxx 展开为单台 namespace 列表。

    - 若 s 不含 group: → 返回 None（无需展开）
    - 若展开成功 → 返回 namespace 列表（去重保序）
    - 若本地组数据不可读 / 组不存在 → 返回 []，调用方据此给出提示
    """
    if "group:" not in s_value:
        return None
    try:
        with open(_SERVER_TAGS_PATH, "r", encoding="utf-8") as fp:
            tags = json.load(fp) or {}
    except (OSError, json.JSONDecodeError):
        return []
    result, seen = [], set()
    for part in s_value.split(","):
        part = part.strip()
        if not part.startswith("group:"):
            if part and part not in seen:
                seen.add(part)
                result.append(part)
            continue
        key = part[len("group:"):].strip()
        members = (tags.get(key) or {}).get("namespaces") or []
        if not members:
            return []
        for ns in members:
            ns = str(ns)
            if ns not in seen:
                seen.add(ns)
                result.append(ns)
    return result


def query_auto_split(host, token, page, s, filter_keys="", use_cache=False):
    """带截断规避的查询。

    组查询若命中服务端 16KB 截断标记，自动展开为单台逐个查询（强制读缓存
    避免 KDIP 冷却），合并结果并重写页面 URL 为原组参数。返回 (text, page_url, note)。
    """
    text, page_url = query_server_data(host, token, page, s, filter_keys, use_cache)
    note = ""
    if _TRUNCATION_MARK in text:
        members = expand_group(s)
        if members:
            blocks = [f"【整组查询结果】共 {len(members)} 台，已自动拆分为单台查询（规避返回截断）：\n"]
            ok = 0
            for ns in members:
                try:
                    sub_text, _ = query_server_data(host, token, page, ns, filter_keys, True)
                    blocks.append(sub_text)
                    ok += 1
                except Exception as e:  # noqa: BLE001
                    blocks.append(f"【{ns}】查询失败：{_brief(e)}")
            text = "\n\n".join(blocks)
            # 用组参数重建页面 URL（子查询结果里的 URL 指向单台，需改回组）
            page_url = _rebuild_group_url(page_url, s) or _build_page_url(host, page, s, filter_keys)
            note = f"自动拆分 {len(members)} 台（成功 {ok}）；原始数据因超 16KB 被服务端截断。"
        else:
            note = ("查询结果被服务端 16KB 上限截断，且无法从本地组数据展开为单台；"
                    "请把 --s 拆成多个 namespace 分别查询。")
    return text, page_url, note


def _rebuild_group_url(page_url, s):
    """把单台子查询结果里的页面 URL 改回原组 s 参数（用于浏览器打开整组页）。"""
    if not page_url or "group:" not in s:
        return page_url
    group_part = next((p for p in s.split(",") if p.strip().startswith("group:")), None)
    if not group_part:
        return page_url
    m = re.match(r"(https?://[^/]+)(/[^?]+)(\?.*)?$", page_url)
    if not m:
        return page_url
    from urllib.parse import quote
    return f"{m.group(1)}{m.group(2)}?s={quote(group_part.strip(), safe=':,')}"


def open_browser(url):
    """在系统默认浏览器打开 URL。返回 (ok, message)。"""
    try:
        import webbrowser
        opened = webbrowser.open(url, new=2)
        return bool(opened), "已请求系统浏览器打开" if opened else "浏览器未返回成功状态"
    except Exception as e:  # noqa: BLE001
        return False, f"打开浏览器失败：{e}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(
        description="GameWatch 本地查询触发器（只读）：查服务器数据 / 生成页面 URL / 打开浏览器"
    )
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"GameWatch 服务地址（默认 {DEFAULT_HOST}，正式服 http://172.28.193.12:8008）")
    parser.add_argument("--username", default=DEFAULT_USERNAME,
                        help=f"登录用户名（默认 {DEFAULT_USERNAME}）")
    parser.add_argument("--s", default="",
                        help="目标服务器：namespace（如 c7_partner）或 group:组名，多个逗号分隔")
    parser.add_argument("--page", default="/server-data/run-info",
                        help="页面路径（默认 /server-data/run-info，版本在其 version/branch 字段）")
    parser.add_argument("--filter", dest="filter_keys", default="",
                        help="只取这些数据项（英文 key 子串匹配，逗号分隔，如 version,branch,serverDate）")
    parser.add_argument("--use-cache", action="store_true", help="只读缓存不触发实时查询（同一指令有冷却）")
    parser.add_argument("--open-page", action="store_true", help="只生成页面 URL，不查询数据")
    parser.add_argument("--list-servers", action="store_true", help="列出服务器分组与 namespace")
    parser.add_argument("--keyword", default="", help="配合 --list-servers 按名称/namespace 过滤")
    parser.add_argument("--no-browser", action="store_true", help="不打开系统浏览器（默认会打开）")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON-RPC 结果")
    args = parser.parse_args(argv)

    # 规范化 --page：兼容 Git Bash 把 /server-data/xxx 改写成 Windows 绝对路径的问题
    args.page = _normalize_page(args.page)

    try:
        token = login(args.host, args.username)
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] {e}", file=sys.stderr)
        return 2

    try:
        page_url = None
        note = ""
        if args.list_servers:
            text = list_servers(args.host, token, args.keyword)
        elif args.open_page:
            if not args.s:
                print("[FAIL] --open-page 需要 --s（服务器）", file=sys.stderr)
                return 2
            text, page_url = open_page(args.host, token, args.page, args.s)
        else:
            if not args.s:
                print("[FAIL] 需要 --s（服务器，如 c7_partner 或 group:online）", file=sys.stderr)
                return 2
            text, page_url, note = query_auto_split(
                args.host, token, args.page, args.s, args.filter_keys, args.use_cache
            )
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] {e}", file=sys.stderr)
        return 3

    # 页面 URL 统一兜底：任何路径下没拿到 URL，都用 host+page+s 本地构造，
    # 保证用户总能拿到可打开的链接（截断时服务端会把 URL 一起截掉）
    if not page_url and args.s and not args.list_servers:
        page_url = _build_page_url(args.host, args.page, args.s, args.filter_keys)

    if note:
        print(f"[提示] {note}", file=sys.stderr)

    if args.json:
        print(json.dumps({
            "host": args.host, "page": args.page, "s": args.s,
            "text": text, "page_url": page_url, "note": note,
        }, ensure_ascii=False, indent=2))
    else:
        print(text)
        if page_url:
            print(f"\n页面 URL: {page_url}")

    if page_url and not args.no_browser and not args.list_servers:
        ok, msg = open_browser(page_url)
        print(f"[浏览器] {msg}：{page_url}" if ok else f"[浏览器] {msg}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
