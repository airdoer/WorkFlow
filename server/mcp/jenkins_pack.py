# -*- coding: utf-8 -*-
"""
C7 Jenkins 部署触发器（本地 CLI / Skill 共用入口）——统一入口 c7-deploy-guy。

把原 Web 节点 jenkinsDeployExecutor 的能力抽成可在 Windows 本地直接发起的脚本，
摆脱前后端依赖。支持两类 Job：

  A) PublicServer 打包（外部/idc）：一次调用只打包，默认不触发海豹。
     mainline  -> Mainline_PublicServer_C7Deploy
     preonline -> Preonline_PublicServer_C7Deploy
     online    -> Online_PublicServer_C7Deploy

  B) 内部部署（--local）：一次调用完成「打包+部署」，直接把版本更新到内部服务器。
     mainline  -> Deploy_Local_Mainline         / Deploy_Local_Machine_Cross
     preonline -> Deploy_Local_Preonline        / Deploy_Local_Machine_Cross_Preonline
     online    -> Deploy_Local_Online           / Deploy_Local_Machine_Cross_Online
     （cross = True 表示跨服组部署）

设计要点：
  1. 零第三方依赖：本地 Python 3.13 未安装 requests，这里用标准库 urllib
     发起 buildWithParameters，并显式禁用系统代理（内网 Jenkins 直连）。
  2. 复用：JENKINS_AUTH / Job 映射 / KIM_NOTIFICATION_TAG 生成逻辑全部来自
     Implement.hotfixImpl.jenkins_config，与 Web 节点同源，不重复定义。
  3. 热更(hotfix) 不在本脚本范围；海豹操作(停服/开服/更新代码等)走 seal_ops.py。

CLI 用法示例：
  # 外部打包
  python jenkins_pack.py --branch mainline                       # 主干包 CL=2333201
  python jenkins_pack.py --branch mainline --version 2333201     # 显式版本
  python jenkins_pack.py --branch mainline --latest              # 最新包(CL 留空)
  python jenkins_pack.py --branch mainline --trigger-seal        # 例外：勾选触发海豹
  # 内部部署（一步，打包+部署）
  python jenkins_pack.py --local --branch mainline --server c7_dev --version 2333201
  python jenkins_pack.py --local --branch mainline --server c7_dev --latest
  python jenkins_pack.py --local --branch online --server c7_qa6 --cross --version 2333201
  python jenkins_pack.py --local --branch mainline --server c7_dev --dry-run

版本约定：
  - 外部打包：未指定 --version 且未指定 --latest 时默认 2333201（说"打一个主干包"即此版本）。
  - 内部部署：--latest 表示 CL 留空（部署最新）；--version 指定版本；两者都不给时报错，
    因为内部部署"最新"与"指定版本"是两种不同意图，不静默默认。
"""

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

# 允许脚本被直接执行（python jenkins_pack.py ...）时找到 server 包
_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

from Implement.hotfixImpl.jenkins_config import (  # noqa: E402
    JENKINS_AUTH,
    PUBLIC_SERVER_JENKINS_URL,
    PUBLIC_SERVER_PACK_JOB,
    LOCAL_DEPLOY_JOB,
    INTERNAL_CROSS_GROUPS,
    DEFAULT_PACK_CHANGELIST_ID,
    LATEST_VERSION_TOKEN,
    build_kim_notification_tag,
)

# 显式禁用代理：内网 Jenkins 域名不应被系统 HTTP_PROXY 拐到错误出口
# 同时禁用自动重定向：openresty 网关的 Set-Cookie 重定向会让 urllib 跳到无法解析的地址
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_NO_PROXY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect()
)


def build_request(branch, version=None, latest=False, trigger_seal=False):
    """
    构造一次打包触发的完整请求信息（纯函数，不发网络请求）。

    Args:
        branch: mainline / preonline / online
        version: ChangelistID 版本号；None 表示走默认/最新逻辑
        latest: True -> ChangelistID 留空，tag 版本段用 latest
        trigger_seal: 是否触发海豹，默认 False（不勾选）

    Returns:
        dict: branch/version/job_name/job_url/trigger_url/params/tag
    """
    branch = (branch or "").strip().lower()
    if branch not in PUBLIC_SERVER_PACK_JOB:
        raise ValueError(
            f"未知分支 {branch!r}，可选：{', '.join(PUBLIC_SERVER_PACK_JOB)}"
        )

    if latest:
        changelist_id = ""
        tag_version = LATEST_VERSION_TOKEN
    else:
        changelist_id = str(version).strip() if version not in (None, "") else DEFAULT_PACK_CHANGELIST_ID
        tag_version = changelist_id

    tag = build_kim_notification_tag(branch, tag_version)

    params = {
        "ChangelistID": changelist_id,
        "trigger_seal": "true" if trigger_seal else "false",
        "KIM_NOTIFICATION_TAG": tag,
    }

    job_name = PUBLIC_SERVER_PACK_JOB[branch]
    job_url = f"{PUBLIC_SERVER_JENKINS_URL}/job/{job_name}/"
    trigger_url = f"{job_url}buildWithParameters"

    return {
        "branch": branch,
        "version": tag_version,
        "changelist_id": changelist_id,
        "job_name": job_name,
        "job_url": job_url,
        "trigger_url": trigger_url,
        "params": params,
        "tag": tag,
        "trigger_seal": trigger_seal,
    }


def build_local_request(branch, server, version=None, latest=False, cross=None,
                        with_server_appendix=False, clean_all_db_data=False,
                        build_type="full"):
    """
    构造一次「内部部署」请求信息（纯函数，不发网络请求）。

    内部部署 Job 一次调用完成「打包+部署」，直接把指定版本更新到内部服务器，
    没有 trigger_seal 参数。参数集对齐 Web 节点 jenkinsDeployExecutor 的 pack/dev 分支。

    Args:
        branch: mainline / preonline / online
        server: 目标服务器 namespace 或跨服组名（必填）
        version: ChangelistID 版本号；None 表示走默认逻辑
        latest: True -> ChangelistID 留空（部署最新），tag 版本段用 latest
        cross: True/False；None 时按 server 是否在 INTERNAL_CROSS_GROUPS 自动判定
        with_server_appendix / clean_all_db_data / build_type: 与 Web 节点一致的布尔/枚举参数

    Returns:
        dict: branch/server/job_name/job_url/trigger_url/params/tag/cross
    """
    branch = (branch or "").strip().lower()
    server = (server or "").strip()
    if not server:
        raise ValueError("内部部署必须指定 --server（目标服务器/跨服组）")
    if branch not in PUBLIC_SERVER_PACK_JOB:
        raise ValueError(
            f"未知分支 {branch!r}，可选：{', '.join(PUBLIC_SERVER_PACK_JOB)}"
        )

    # 跨服判定：显式 --cross 优先，否则按目标是否在跨服集合自动判定
    if cross is None:
        cross = server in INTERNAL_CROSS_GROUPS
    cross = bool(cross)

    if latest:
        changelist_id = ""
        tag_version = LATEST_VERSION_TOKEN
    elif version not in (None, ""):
        changelist_id = str(version).strip()
        tag_version = changelist_id
    else:
        # 内部部署不静默默认版本：最新与指定是两种不同意图
        raise ValueError("内部部署请显式指定 --version <ChangelistID> 或 --latest（部署最新）")

    tag = build_kim_notification_tag(branch, tag_version)

    # 内部 pack/dev Job 参数集（对齐 jenkinsDeployExecutor pack 分支，去掉 trigger_seal）
    params = {
        "ChangelistID": changelist_id,
        "SERVER_DEPLOY_NAMESPACE": server,
        "with_server_appendix": "true" if with_server_appendix else "false",
        "CLEAN_ALL_DB_DATA": "true" if clean_all_db_data else "false",
        "SERVER_BUILD_TYPE": build_type or "full",
        "KIM_NOTIFICATION_TAG": tag,
    }

    job_name = LOCAL_DEPLOY_JOB[(branch, cross)]
    job_url = f"{PUBLIC_SERVER_JENKINS_URL}/job/{job_name}/"
    trigger_url = f"{job_url}buildWithParameters"

    return {
        "mode": "local",
        "branch": branch,
        "server": server,
        "cross": cross,
        "version": tag_version,
        "changelist_id": changelist_id,
        "job_name": job_name,
        "job_url": job_url,
        "trigger_url": trigger_url,
        "params": params,
        "tag": tag,
    }


def _basic_auth_header():
    user, token = JENKINS_AUTH
    raw = f"{user}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


# ── 状态查询（build step 编排的地基）────────────────────────────────────────

# Jenkins result 原值 -> 归一化状态。building=True 时统一返回 BUILDING。
# result=None 且 building=False 多见于刚入队/异常，归为 QUEUED。
_STATUS_NORMALIZE = {
    "SUCCESS": "SUCCESS",
    "FAILURE": "FAILURE",
    "UNSTABLE": "UNSTABLE",
    "ABORTED": "ABORTED",
    "NOT_BUILT": "NOT_BUILT",
}


def _api_get(path, timeout=15, retries=2):
    """GET Jenkins API，返回 (http_status, text)。DNS/代理/超时统一转为 (None, 错误串)。"""
    url = f"{PUBLIC_SERVER_JENKINS_URL}{path}"
    request = urllib.request.Request(url)
    request.add_header("Authorization", _basic_auth_header())
    last_err = ""
    for attempt in range(retries + 1):
        try:
            response = _NO_PROXY_OPENER.open(request, timeout=timeout)
            text = response.read().decode("utf-8", errors="replace")
            status = response.status
            response.close()
            return status, text
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300] if exc.fp else ""
            return exc.code, body
        except Exception as exc:  # noqa: BLE001 - 网络抖动（如 DNS 瞬时失败）重试
            last_err = str(exc)
    return None, last_err


def _api_get_json(path, timeout=15):
    status, text = _api_get(path, timeout)
    if status != 200:
        return None, status, text
    try:
        return json.loads(text), status, ""
    except json.JSONDecodeError as exc:
        return None, status, f"JSON 解析失败: {exc}"


def _extract_build(build, job_name, with_package=False, timeout=15):
    """把 Jenkins build API 的 JSON 归一化成统一的 status 结构。"""
    parameters = {}
    for action in build.get("actions") or []:
        for param in action.get("parameters") or []:
            if param.get("name"):
                parameters[param["name"]] = param.get("value")
    building = bool(build.get("building"))
    result = build.get("result")
    if building:
        state = "BUILDING"
    else:
        state = _STATUS_NORMALIZE.get(result, "QUEUED" if result is None else str(result))

    out = {
        "success": True,
        "state": state,
        "job": job_name,
        "build_number": build.get("number"),
        "build_url": build.get("url") or "",
        "result": result,
        "building": building,
        "tag": parameters.get("KIM_NOTIFICATION_TAG") or "",
        "timestamp": build.get("timestamp"),
        "duration_ms": build.get("duration"),
        "params": parameters,
    }
    if with_package and not building:
        out["package_name"] = query_package_name(job_name, build.get("number"), timeout=timeout)
    return out


def query_package_name(job_name, build_number, timeout=15):
    """
    从构建日志尾部提取 Package_name=xxx.tar.gz（包名在日志最后几十 KB，避免下载百 MB 全量）。

    Returns:
        str or None: 包名；未找到/构建无输出时返回 None。
    """
    job_enc = urllib.parse.quote(job_name, safe="")
    base = f"/job/{job_enc}/{build_number}"
    # Step 1: HEAD progressiveText?start=0 拿 X-Text-Size（带重试应对 DNS 抖动）
    url = f"{PUBLIC_SERVER_JENKINS_URL}{base}/logText/progressiveText?start=0"
    text_size = 0
    for _ in range(3):
        try:
            request = urllib.request.Request(url, method="HEAD")
            request.add_header("Authorization", _basic_auth_header())
            response = _NO_PROXY_OPENER.open(request, timeout=timeout)
            text_size = int(response.headers.get("X-Text-Size") or 0)
            response.close()
            break
        except Exception:  # noqa: BLE001 - 日志读不到不应中断状态查询
            continue
    if not text_size:
        return None

    # Step 2: 从尾部回退 128KB（日志中的包名在末尾几行）
    start = max(0, text_size - 131072)
    status, tail = _api_get(f"{base}/logText/progressiveText?start={start}", timeout)
    if status != 200:
        return None
    matches = re.findall(r"Package_name=(\S+\.tar\.gz)", tail)
    if matches:
        return matches[-1]
    matches = re.findall(r"包名[，,]\s*复制到后续海豹流程中使用[：:]\s*(\S+\.tar\.gz)", tail)
    return matches[-1] if matches else None


def query_status(job_name, build_number=None, tag=None, queue_id=None,
                 with_package=False, timeout=15):
    """
    查询 Jenkins 任务状态。四种入口优先级：build_number > tag > queue_id > lastBuild。

    Args:
        with_package: 构建已完成时额外读取尾部日志提取 package_name（供下游海豹使用）。

    Returns:
        dict: success / state / job / build_number / build_url / result / building / tag / ...
              success 表示「查询本身成功」，构建成功与否看 state。
    """
    if not job_name:
        return {"success": False, "error": "查询状态必须指定 --job 或 --branch"}
    job_enc = urllib.parse.quote(job_name, safe="")
    job_base = f"/job/{job_enc}"

    # 精确构建号直查
    if build_number not in (None, ""):
        tree = "number,url,result,building,duration,timestamp,actions[parameters[name,value]]"
        path = f"{job_base}/{build_number}/api/json?tree={urllib.parse.quote(tree, safe='')}"
        data, status, err = _api_get_json(path, timeout)
        if data is None:
            return {"success": False, "state": "NOT_FOUND", "job": job_name,
                    "build_number": build_number, "error": f"HTTP {status}: {err}"}
        return _extract_build(data, job_name, with_package=with_package, timeout=timeout)

    # 按 KIM_NOTIFICATION_TAG 反查（遍历近期构建，取匹配的最大构建号）
    if tag:
        tree = "builds[number,url,result,building,duration,timestamp,actions[parameters[name,value]]]"
        path = f"{job_base}/api/json?tree={urllib.parse.quote(tree, safe='')}"
        data, status, err = _api_get_json(path, timeout)
        if data is None:
            return {"success": False, "state": "NOT_FOUND", "job": job_name,
                    "tag": tag, "error": f"HTTP {status}: {err}"}
        matched = None
        for build in data.get("builds") or []:
            params = {}
            for action in build.get("actions") or []:
                for param in action.get("parameters") or []:
                    if param.get("name"):
                        params[param["name"]] = param.get("value")
            if (params.get("KIM_NOTIFICATION_TAG") or "") == tag:
                if matched is None or (build.get("number") or 0) > (matched.get("number") or 0):
                    matched = build
        if matched is None:
            return {"success": False, "state": "NOT_FOUND", "job": job_name,
                    "tag": tag, "error": f"未找到 tag={tag!r} 对应的构建"}
        return _extract_build(matched, job_name, with_package=with_package, timeout=timeout)

    # 按 queue id 查：先拿 executable，再转 build number
    if queue_id not in (None, ""):
        tree = "id,cancelled,why,executable[number,url]"
        path = f"/queue/item/{queue_id}/api/json?tree={urllib.parse.quote(tree, safe='')}"
        data, status, err = _api_get_json(path, timeout)
        if status == 404 or data is None:
            return {"success": False, "state": "QUEUE_EXPIRED", "job": job_name,
                    "queue_id": queue_id,
                    "error": f"queue item 已过期或不存在（HTTP {status}），请用 --build 或 --tag 查询"}
        executable = data.get("executable")
        if not executable:
            return {"success": True, "state": "QUEUED", "job": job_name,
                    "queue_id": queue_id, "why": data.get("why", "")}
        return query_status(job_name, build_number=executable.get("number"),
                            with_package=with_package, timeout=timeout)

    # 默认：lastBuild
    tree = "lastBuild[number,url,result,building,duration,timestamp,actions[parameters[name,value]]]"
    path = f"{job_base}/api/json?tree={urllib.parse.quote(tree, safe='')}"
    data, status, err = _api_get_json(path, timeout)
    if data is None:
        return {"success": False, "state": "NOT_FOUND", "job": job_name,
                "error": f"HTTP {status}: {err}"}
    last = data.get("lastBuild")
    if not last:
        return {"success": False, "state": "NOT_FOUND", "job": job_name,
                "error": "该 Job 尚无构建记录"}
    return _extract_build(last, job_name, with_package=with_package, timeout=timeout)


def trigger(req, timeout=15):
    """
    真正发起 Jenkins buildWithParameters。

    Returns:
        dict: success / job_url / build_number / params / error
    """
    data = urllib.parse.urlencode(req["params"]).encode("utf-8")
    request = urllib.request.Request(req["trigger_url"], data=data, method="POST")
    request.add_header("Authorization", _basic_auth_header())
    request.add_header("Content-Type", "application/x-www-form-urlencoded")

    try:
        response = _NO_PROXY_OPENER.open(request, timeout=timeout)
        status = response.status
        location = response.headers.get("Location", "") or ""
        response.close()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300] if exc.fp else ""
        return {
            "success": False,
            "error": f"Jenkins 返回 HTTP {exc.code}: {body}",
            "job_url": req["job_url"],
            "params": req["params"],
        }
    except Exception as exc:  # noqa: BLE001 - 网络类异常统一转成结构化结果
        return {
            "success": False,
            "error": f"Jenkins 请求异常: {exc}",
            "job_url": req["job_url"],
            "params": req["params"],
        }

    if status not in (200, 201):
        return {
            "success": False,
            "error": f"Jenkins 请求失败: HTTP {status}",
            "job_url": req["job_url"],
            "params": req["params"],
        }

    build_number = ""
    if location:
        parts = location.rstrip("/").split("/")
        if parts:
            build_number = parts[-1]

    return {
        "success": True,
        "job": req["job_name"],
        "job_url": req["job_url"],
        "build_number": build_number or "pending",
        "queue_url": location,
        "params": req["params"],
        "tag": req["tag"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="触发或查询 C7 Jenkins 打包/内部部署 Job")
    parser.add_argument(
        "--branch", choices=sorted(PUBLIC_SERVER_PACK_JOB),
        help="分支：mainline(主干) / preonline / online；--status 时用于反推 Job 名（可省略，改用 --job）",
    )
    parser.add_argument(
        "--status", action="store_true",
        help="查询模式：不触发构建，只查询状态（配合 --build / --tag / --queue-id / --job / --branch）",
    )
    parser.add_argument("--job", default=None, help="[仅 --status] 直接指定 Job 名（优先于 --branch 推导）")
    parser.add_argument("--build", default=None, help="[仅 --status] 按构建号查询")
    parser.add_argument("--tag", default=None, help="[仅 --status] 按 KIM_NOTIFICATION_TAG 反查")
    parser.add_argument("--queue-id", default=None, help="[仅 --status] 按 queue item id 查询")
    parser.add_argument(
        "--with-package", action="store_true",
        help="[仅 --status] 构建已完成时，额外从日志尾部提取 package_name（供下游海豹 source_file 使用）",
    )
    parser.add_argument("--version", default=None, help="ChangelistID 版本号，如 2333201")
    parser.add_argument(
        "--latest", action="store_true",
        help="ChangelistID 留空，KIM_NOTIFICATION_TAG 版本段用 latest（外部=最新包；内部=部署最新）",
    )
    parser.add_argument(
        "--trigger-seal", action="store_true",
        help="[仅外部打包] 触发海豹（默认不勾选，即 trigger_seal=false）",
    )
    parser.add_argument(
        "--local", action="store_true",
        help="内部部署模式：一次调用完成「打包+部署」（Deploy_Local_*，无 trigger_seal）",
    )
    parser.add_argument(
        "--server", default=None,
        help="[仅 --local] 目标服务器 namespace 或跨服组名，如 c7_dev / c7_qa6",
    )
    parser.add_argument(
        "--cross", action="store_true", default=None,
        help="[仅 --local] 跨服组部署；不给则按 --server 是否属已知跨服组自动判定",
    )
    parser.add_argument(
        "--with-server-appendix", action="store_true",
        help="[仅 --local] with_server_appendix=true（默认 false）",
    )
    parser.add_argument(
        "--clean-all-db-data", action="store_true",
        help="[仅 --local] CLEAN_ALL_DB_DATA=true（默认 false）",
    )
    parser.add_argument(
        "--build-type", default="full", choices=["full", "script", "lua"],
        help="[仅 --local] SERVER_BUILD_TYPE，默认 full",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只打印将要发起的请求，不真正触发 Jenkins",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = parser.parse_args(argv)

    # ── 查询模式 ──────────────────────────────────────────────────────────
    if args.status:
        if args.local or args.version or args.latest or args.trigger_seal or args.server:
            print("[FAIL] --status 查询模式不接受 --local/--version/--latest/--trigger-seal/--server", file=sys.stderr)
            return 2
        if args.job:
            job_name = args.job
        elif args.branch:
            job_name = PUBLIC_SERVER_PACK_JOB[args.branch]
        else:
            print("[FAIL] --status 需要 --job 或 --branch 指定目标 Job", file=sys.stderr)
            return 2
        result = query_status(
            job_name,
            build_number=args.build,
            tag=args.tag,
            queue_id=args.queue_id,
            with_package=args.with_package,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            if result["success"]:
                state = result["state"]
                icon = {"SUCCESS": "[OK]", "FAILURE": "[FAIL]", "BUILDING": "[RUN]"}.get(state, "[--]")
                print(f"{icon} 状态: {state}  Job: {result['job']}  Build: {result.get('build_number')}")
                print(f"  构建页  : {result.get('build_url') or '(无)'}")
                print(f"  结果值  : {result.get('result')}  building={result.get('building')}")
                if result.get("tag"):
                    print(f"  TAG     : {result['tag']}")
                if result.get("duration_ms") is not None:
                    print(f"  耗时     : {result['duration_ms']} ms")
                if result.get("package_name"):
                    print(f"  包名     : {result['package_name']}")
            else:
                print(f"[FAIL] 查询失败：{result.get('error')}（state={result.get('state')}）")
        return 0 if result["success"] else 1

    if not args.branch:
        print("[FAIL] 缺少 --branch（mainline / preonline / online）", file=sys.stderr)
        return 2

    try:
        if args.local:
            req = build_local_request(
                branch=args.branch,
                server=args.server,
                version=args.version,
                latest=args.latest,
                cross=True if args.cross else (False if args.cross is False else None),
                with_server_appendix=args.with_server_appendix,
                clean_all_db_data=args.clean_all_db_data,
                build_type=args.build_type,
            )
        else:
            if args.server or args.cross:
                raise ValueError("--server/--cross 仅用于 --local 内部部署模式")
            req = build_request(
                branch=args.branch,
                version=args.version,
                latest=args.latest,
                trigger_seal=args.trigger_seal,
            )
    except ValueError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        out = {"dry_run": True, **req}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("[DRY-RUN] 不会真正触发 Jenkins")
            print(f"  模式        : {'内部部署(打包+部署)' if req.get('mode')=='local' else '外部打包'}")
            print(f"  分支        : {req['branch']}")
            print(f"  Job         : {req['job_name']}")
            if req.get("mode") == "local":
                print(f"  目标        : {req['server']}（{'跨服' if req['cross'] else '普通'}）")
            print(f"  ChangelistID: '{req['changelist_id']}'")
            if "trigger_seal" in req["params"]:
                print(f"  trigger_seal: {req['params']['trigger_seal']}")
            print(f"  TAG         : {req['tag']}")
            print(f"  POST        : {req['trigger_url']}")
            print(f"  params      : {json.dumps(req['params'], ensure_ascii=False)}")
        return 0

    result = trigger(req)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result["success"]:
            label = "内部部署" if req.get("mode") == "local" else "打包"
            print(f"[OK] 已触发{label}：{result['job']}")
            print(f"  版本/标签 : {req['version']} / {result['tag']}")
            print(f"  构建编号  : {result['build_number']}")
            print(f"  任务页面  : {result['job_url']}")
        else:
            print(f"[FAIL] 触发失败：{result['error']}")
    return 0 if result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
