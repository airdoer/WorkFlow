# -*- coding: utf-8 -*-
"""
C7 多步骤部署编排器（build step pipeline）—— 供 Skill / CLI 直接调用。

把「一次需求拆成多步、步骤间传递结果」固化成可声明的 pipeline：
  - 步骤类型 jenkins_pack：触发打包/内部部署，可选等待完成并提取包名
  - 步骤类型 seal：对服务器/组执行海豹操作（停服/更新代码/热更等）
  - 步骤间通过 {{steps.<id>.<key>}} 引用上一步的输出
    典型：打包步骤输出 package_name → 海豹「更新代码」的 source_file

设计要点：
  1. 零第三方依赖：直接复用 mcp/jenkins_pack.py 与 mcp/seal_ops.py 的纯函数，
     不重复实现 HTTP / 认证 / 目标解析。
  2. 失败即停：任一步骤失败，后续步骤不执行（state=FAILED/SKIPPED），
     已执行步骤的输出与链接完整保留，便于排障。
  3. 等待语义：jenkins_pack 步骤设 wait=true 时轮询直到构建终态，
     再用 --with-package 等价逻辑从日志尾部提取包名。
  4. dry-run 全程不触发任何真实副作用，仅展示每步将要执行的动作。

CLI 用法：
  # 用内置示例（打包 mainline → 等待 → 更新代码到 c7_qa6）
  python deploy_pipeline.py --template pack_then_deploy --dry-run
  python deploy_pipeline.py --template pack_then_deploy

  # 自定义 pipeline 文件
  python deploy_pipeline.py --pipeline my_pipeline.json --dry-run
  python deploy_pipeline.py --pipeline my_pipeline.json --json

  # 运行时覆盖 pipeline 里的占位值
  python deploy_pipeline.py --pipeline my_pipeline.json --set version=2333201 --set server=c7_qa6

Pipeline JSON 格式：
{
  "name": "打包并更新代码",
  "steps": [
    {
      "id": "pack",
      "type": "jenkins_pack",
      "params": {"branch": "mainline", "version": "2333201", "wait": true,
                 "poll_interval": 15, "timeout": 1800, "local": false}
    },
    {
      "id": "deploy",
      "type": "seal",
      "params": {"server": "c7_qa6", "operation": "更新代码",
                 "args": {"source_file": "{{steps.pack.package_name}}", "mode": "full"}}
    }
  ]
}

可引用输出（由步骤类型决定）：
  jenkins_pack: state / build_number / build_url / result / tag / package_name / params.*
  seal:         state / task_id / task_url / operation / target
全局变量：{{vars.<key>}}（来自 --set 或 pipeline 顶层 vars）
"""

import argparse
import json
import os
import re
import sys
import time

# 同目录 import（脚本被直接执行时）
_MCP_DIR = os.path.dirname(os.path.abspath(__file__))
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

import jenkins_pack  # noqa: E402
import seal_ops  # noqa: E402

# ── 内置模板 ──────────────────────────────────────────────────────────────
BUILTIN_TEMPLATES = {
    "pack_then_deploy": {
        "name": "打包 mainline 并更新代码（外部服/海豹）",
        # server 必须是外部服（有 tree_id，可走海豹）；内部服用 jenkins_pack 的 --local
        "vars": {"version": "2333201", "server": "c7_partner"},
        "steps": [
            {
                "id": "pack",
                "type": "jenkins_pack",
                "params": {
                    "branch": "mainline",
                    "version": "{{vars.version}}",
                    "wait": True,
                    "poll_interval": 15,
                    "timeout": 1800,
                    "local": False,
                },
            },
            {
                "id": "deploy",
                "type": "seal",
                "params": {
                    "server": "{{vars.server}}",
                    "operation": "更新代码",
                    "args": {
                        "source_file": "{{steps.pack.package_name}}",
                        "mode": "full",
                    },
                },
            },
        ],
    },
}

_PLACEHOLDER = re.compile(r"\{\{\s*([^{} .]+(?:\.[^{} .]+)*)\s*\}\}")

_TERMINAL_STATES = {"SUCCESS", "FAILURE", "UNSTABLE", "ABORTED", "NOT_BUILT", "NOT_FOUND"}


def _resolve_vars(value, ctx):
    """递归替换 {{steps.<id>.<key>}} / {{vars.<key>}} 占位符。"""
    if isinstance(value, str):
        def repl(match):
            path = match.group(1)
            cur = ctx
            for part in path.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    return match.group(0)  # 未解析则原样保留
            return "" if cur is None else str(cur)
        return _PLACEHOLDER.sub(repl, value)
    if isinstance(value, list):
        return [_resolve_vars(v, ctx) for v in value]
    if isinstance(value, dict):
        return {k: _resolve_vars(v, ctx) for k, v in value.items()}
    return value


def _mark_unresolved(value):
    """把仍存在的 {{path}} 替换成 <path> 可视化标记（仅 dry-run 展示用）。"""
    if isinstance(value, str):
        return _PLACEHOLDER.sub(lambda m: f"<{m.group(1)}>", value)
    if isinstance(value, list):
        return [_mark_unresolved(v) for v in value]
    if isinstance(value, dict):
        return {k: _mark_unresolved(v) for k, v in value.items()}
    return value


def _unresolved(value):
    """检查嵌套结构中是否仍有未解析的占位符。"""
    if isinstance(value, str):
        return bool(_PLACEHOLDER.search(value))
    if isinstance(value, list):
        return any(_unresolved(v) for v in value)
    if isinstance(value, dict):
        return any(_unresolved(v) for v in value.values())
    return False


def _step_ctx(ctx):
    """构造模板上下文：vars + steps。"""
    return {"vars": ctx["vars"], "steps": ctx["step_outputs"]}


def _run_jenkins_pack(step_id, params, ctx, dry_run):
    """执行一个 jenkins_pack 步骤。"""
    branch = params.get("branch")
    local = bool(params.get("local", False))
    latest = bool(params.get("latest", False))
    version = params.get("version")

    if local:
        req = jenkins_pack.build_local_request(
            branch=branch,
            server=params.get("server"),
            version=version,
            latest=latest,
            cross=params.get("cross"),
            with_server_appendix=bool(params.get("with_server_appendix", False)),
            clean_all_db_data=bool(params.get("clean_all_db_data", False)),
            build_type=params.get("build_type", "full"),
        )
    else:
        req = jenkins_pack.build_request(
            branch=branch,
            version=version,
            latest=latest,
            trigger_seal=bool(params.get("trigger_seal", False)),
        )

    plan = {
        "job": req["job_name"],
        "job_url": req["job_url"],
        "params": req["params"],
        "tag": req["tag"],
        "wait": bool(params.get("wait", False)),
    }

    if dry_run:
        return {"success": True, "state": "DRY_RUN", "job": req["job_name"],
                "plan": plan, "build_url": req["job_url"]}

    triggered = jenkins_pack.trigger(req)
    if not triggered.get("success"):
        return {"success": False, "state": "FAILED", "job": req["job_name"],
                "error": triggered.get("error"), "plan": plan}

    out = {
        "success": True,
        "state": "TRIGGERED",
        "job": req["job_name"],
        "tag": req["tag"],
        "queue_url": triggered.get("queue_url", ""),
        "build_number": triggered.get("build_number", ""),  # 注意：这是 queue item id
        "build_url": req["job_url"],
        "plan": plan,
    }
    ctx["pending"].append({
        "step_id": step_id,
        "job": req["job_name"],
        "tag": req["tag"],
        "queue_id": triggered.get("build_number", ""),
    })

    if not params.get("wait", False):
        return out

    # 等待构建终态：优先 tag 反查（queue item 会过期）
    timeout = int(params.get("timeout", 1800))
    poll_interval = max(3, int(params.get("poll_interval", 15)))
    deadline = time.monotonic() + timeout
    status = None
    while time.monotonic() < deadline:
        status = jenkins_pack.query_status(req["job_name"], tag=req["tag"])
        if status.get("success") and status.get("state") in _TERMINAL_STATES:
            break
        time.sleep(poll_interval)
    else:
        return {**out, "success": False, "state": "TIMEOUT",
                "error": f"等待构建超过 {timeout}s 仍未终止", "build_url": req["job_url"]}

    if not status.get("success"):
        return {**out, "success": False, "state": status.get("state", "UNKNOWN"),
                "error": status.get("error"), "build_url": req["job_url"]}

    # 构建完成：再取一次带包名的详情
    detail = jenkins_pack.query_status(
        req["job_name"], build_number=status["build_number"], with_package=True
    )
    merged = {**out, **detail}
    merged["plan"] = plan
    merged["success"] = detail.get("state") == "SUCCESS"
    return merged


def _run_seal(step_id, params, ctx, dry_run):
    """执行一个 seal 步骤。"""
    server = params.get("server")
    operation = params.get("operation")
    arg_kv = dict(params.get("args") or {})

    req = seal_ops.build_request(server, operation, arg_kv,
                                 executor=params.get("executor", "chenzhixu"))
    plan = {
        "server": req["server"],
        "target": req["target_display"],
        "env": req["env"],
        "operation": req["operation"],
        "operation_label": req["operation_label"],
        "source_file": req["source_file"],
        "task_name": req["task_name"],
        "host_ids": req["host_ids"],
    }

    if dry_run:
        return {"success": True, "state": "DRY_RUN", "operation": req["operation"],
                "plan": plan, "task_url": ""}

    result = seal_ops.execute(req)
    if not result.get("success"):
        return {"success": False, "state": "FAILED", "operation": req["operation"],
                "error": result.get("error"), "plan": plan}
    return {
        "success": True,
        "state": "STARTED",
        "operation": result["operation"],
        "operation_label": result.get("operation_label", ""),
        "target": result.get("target", ""),
        "env": result.get("env", ""),
        "task_id": result["task_id"],
        "task_url": result.get("task_url", ""),
        "plan": plan,
    }


def run_pipeline(pipeline, overrides=None, dry_run=False):
    """
    执行 pipeline。

    Args:
        pipeline: dict，含 name / vars / steps
        overrides: dict，运行时覆盖 vars（来自 --set）
        dry_run: 只解析不执行

    Returns:
        dict: success / name / steps / outputs / dry_run
    """
    variables = dict(pipeline.get("vars") or {})
    variables.update(overrides or {})
    ctx = {"vars": variables, "step_outputs": {}, "pending": []}
    step_results = []
    all_ok = True

    for raw_step in pipeline.get("steps") or []:
        step_id = raw_step.get("id") or f"step{len(step_results) + 1}"
        step_type = raw_step.get("type")
        raw_params = raw_step.get("params") or {}
        params = _resolve_vars(raw_params, _step_ctx(ctx))

        if all_ok is False:
            # 前序失败：标记跳过，但仍解析参数以便展示
            step_results.append({"id": step_id, "type": step_type, "state": "SKIPPED",
                                 "success": False, "params": params})
            ctx["step_outputs"][step_id] = {"state": "SKIPPED"}
            continue

        if step_type not in ("jenkins_pack", "seal"):
            step_results.append({"id": step_id, "type": step_type, "state": "FAILED",
                                 "success": False, "error": f"未知步骤类型: {step_type}"})
            all_ok = False
            ctx["step_outputs"][step_id] = {"state": "FAILED"}
            continue

        if _unresolved(params) and not dry_run:
            step_results.append({"id": step_id, "type": step_type, "state": "FAILED",
                                 "success": False, "error": f"参数含未解析占位符: {params}",
                                 "params": params})
            all_ok = False
            ctx["step_outputs"][step_id] = {"state": "FAILED"}
            continue
        # dry-run 下允许未解析占位符（上游产出尚不存在），原样展示以便核对流程

        try:
            # dry-run 下把未解析占位符替换成可视化标记，避免 build_request 因非法值报错
            effective_params = params
            if dry_run and _unresolved(params):
                effective_params = _resolve_vars(params, _step_ctx(ctx))
                effective_params = _mark_unresolved(effective_params)
            if step_type == "jenkins_pack":
                result = _run_jenkins_pack(step_id, effective_params, ctx, dry_run)
            else:
                result = _run_seal(step_id, effective_params, ctx, dry_run)
        except Exception as exc:  # noqa: BLE001 - 单步异常不应中断整体结果汇总
            result = {"success": False, "state": "FAILED", "error": f"{type(exc).__name__}: {exc}"}

        result = {"id": step_id, "type": step_type, **result}
        step_results.append(result)
        ctx["step_outputs"][step_id] = result
        if not result.get("success"):
            all_ok = False

    return {
        "success": all_ok,
        "name": pipeline.get("name", ""),
        "dry_run": dry_run,
        "vars": variables,
        "steps": step_results,
        "outputs": ctx["step_outputs"],
    }


def _print_human(result):
    label = "[DRY-RUN] " if result["dry_run"] else ""
    print(f"{label}Pipeline: {result['name'] or '(未命名)'}")
    for i, step in enumerate(result["steps"], 1):
        state = step.get("state", "?")
        icon = {"SUCCESS": "[OK]", "STARTED": "[OK]", "DRY_RUN": "[--]",
                "SKIPPED": "[SKIP]", "FAILED": "[FAIL]", "TIMEOUT": "[FAIL]"}.get(state, "[--]")
        print(f"\n  {i}. {icon} [{step['id']}] {step['type']}  state={state}")
        plan = step.get("plan") or step.get("params") or {}
        if plan:
            print(f"     plan: {json.dumps(plan, ensure_ascii=False)}")
        if step.get("build_url"):
            print(f"     链接: {step['build_url']}")
        if step.get("task_url"):
            print(f"     任务: {step['task_url']}")
        if step.get("error"):
            print(f"     错误: {step['error']}")
    summary = "全部成功" if result["success"] else "存在失败/跳过步骤"
    print(f"\n结果: {summary}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="C7 多步骤部署编排（Jenkins / 海豹）")
    parser.add_argument("--pipeline", default=None, help="pipeline JSON 文件路径")
    parser.add_argument("--template", choices=sorted(BUILTIN_TEMPLATES),
                        help=f"内置模板：{', '.join(BUILTIN_TEMPLATES)}")
    parser.add_argument("--set", action="append", dest="overrides", default=[],
                        help="覆盖 vars，key=value，可多次；如 --set version=2333201 --set server=c7_qa6")
    parser.add_argument("--dry-run", action="store_true", help="只解析与展示，不触发任何真实操作")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = parser.parse_args(argv)

    if not args.pipeline and not args.template:
        print("[FAIL] 需指定 --pipeline <file> 或 --template <name>", file=sys.stderr)
        return 2

    if args.template:
        pipeline = BUILTIN_TEMPLATES[args.template]
    else:
        try:
            with open(args.pipeline, encoding="utf-8") as fh:
                pipeline = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[FAIL] 读取 pipeline 失败: {exc}", file=sys.stderr)
            return 2

    overrides = {}
    for pair in args.overrides:
        if "=" not in pair:
            print(f"[FAIL] --set 需为 key=value 形式: {pair}", file=sys.stderr)
            return 2
        k, v = pair.split("=", 1)
        overrides[k.strip()] = v.strip()

    result = run_pipeline(pipeline, overrides=overrides, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    return 0 if result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
