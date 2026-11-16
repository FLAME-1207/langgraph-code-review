"""用同一份本地设置启动 Webhook 或评审指定 PR。"""

import argparse
from functools import partial
from getpass import getpass
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from .git_input import InputError
from .platform_gate import gitee_ci_gate


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / ".env.review.json"
DEFAULTS = {
    "repo": ".",
    "reports_dir": "reports",
    "webhook_reports_dir": "reports/gitee-live-webhook",
    "checks": "contract",
    "credentials": {},
}
CREDENTIALS = {
    "GITEE_WEBHOOK_PASSWORD": "Gitee Webhook 密码",
    "GITEE_TOKEN": "Gitee 私人令牌",
    "DEEPSEEK_API_KEY": "DeepSeek API Key",
}


def _read_settings(path: Path) -> dict:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DEFAULTS.copy()
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise InputError(f"{path.name} 必须是有效的 UTF-8 JSON。") from exc
    if not isinstance(saved, dict) or set(saved) - set(DEFAULTS):
        raise InputError(f"{path.name} 含有未知设置。")
    settings = {**DEFAULTS, **saved}
    for key in ("repo", "reports_dir", "webhook_reports_dir"):
        if not isinstance(settings[key], str) or not settings[key].strip():
            raise InputError(f"{key} 必须是非空路径。")
    checks = settings["checks"]
    if checks is not None and (not isinstance(checks, str) or not checks.strip()):
        raise InputError("checks 必须是 contract、构建测试 JSON 的路径或 null。")
    credentials = settings["credentials"]
    if not isinstance(credentials, dict) or any(
        name not in CREDENTIALS or not isinstance(value, str) for name, value in credentials.items()
    ):
        raise InputError("credentials 只接受 Webhook 密码、Gitee 令牌和 DeepSeek 密钥。")
    return settings
# _read_settings：读取本地配置，补齐默认路径并校验检查与凭据字段。


def _setup(path: Path, settings: dict) -> None:
    credentials = {}
    for name, prompt in CREDENTIALS.items():
        value = os.environ.get(name, "") or settings["credentials"].get(name, "")
        if not value.strip():
            if not sys.stdin.isatty():
                raise InputError(f"请在交互终端输入{prompt}，或先设置 {name}。")
            value = getpass(f"{prompt}: ")
        if not value.strip():
            raise InputError(f"{prompt}不能为空。")
        credentials[name] = value
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".env.review.", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({**settings, "credentials": credentials}, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print(f"配置已保存到 {path}")
# _setup：隐藏输入缺少的凭据，使用当前用户可读写的临时文件原子保存配置。


def _project_path(value: str) -> str:
    return str((PROJECT_ROOT / Path(value).expanduser()).resolve())
# _project_path：以项目目录解析相对配置路径。


def _show_review(summary: dict, *, as_json: bool, observe_ci: bool) -> None:
    pr = summary["gitee_pr"]
    ci = gitee_ci_gate(pr, ["cpp-contract"]) if observe_ci else None
    if as_json:
        record = {**summary, "gitee_ci": ci} if ci is not None else summary
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return

    gate = summary["review_gate"]
    checks = summary.get("checks", {})
    print(f"PR #{pr['number']} · 源 {pr['head_sha'][:7]} → 目标 {pr['target_sha'][:7]}")
    print(f"评审 {summary['status']} · 本地门禁 {gate['status']} · "
          f"确认 {len(summary['findings'])} · 待定 {len(summary['uncertain_findings'])}")
    print(f"本机构建 {checks.get('build', 'not_run')} · 本地测试 {checks.get('tests', 'not_run')}")
    if ci is not None:
        check = ci["checks"][0]
        print(f"Gitee CI cpp-contract · {check.get('reason') or check['conclusion']}")
    findings = {item["id"]: item for item in (*summary["findings"], *summary["uncertain_findings"])}
    blockers = gate["blockers"]
    for item in blockers[:3]:
        finding = findings.get(item.get("finding_id"))
        if finding is not None:
            title = " ".join(finding["title"].split())
            if len(title) > 100:
                title = title[:100] + "…"
            print(f"阻塞 {finding['id']} · {finding['path']}:{finding['start_line']} · {title}")
        else:
            detail = item.get("phase") or item.get("check") or item.get("finding_id")
            fields = (item["source"], detail, item["reason"])
            print("阻塞 " + " · ".join(field for field in fields if field))
    if len(blockers) > 3:
        print(f"另有 {len(blockers) - 3} 项阻塞，见完整报告")
    print(f"报告 {summary['report_paths']['markdown']}")
# _show_review：展示本地评审门禁和源提交的 Gitee 检查，详细报告仍由主图保存。


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reviewctl", description="配置、启动 Webhook 和评审 Gitee PR")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="一次性保存本地设置和凭据")
    commands.add_parser("webhook", help="启动 Gitee Webhook")
    review = commands.add_parser("pr", help="评审指定 PR")
    review.add_argument("number", type=int, metavar="PR 编号")
    review.add_argument("--json", action="store_true", help="输出结构化评审结果")
    args = parser.parse_args(argv)
    try:
        settings = _read_settings(CONFIG_PATH)
        if args.command == "setup":
            _setup(CONFIG_PATH, settings)
            return 0
        for key, value in settings["credentials"].items():
            if not os.environ.get(key, "").strip():
                os.environ[key] = value
        checks = settings["checks"]
        contract = checks == "contract"
        common = ["--repo", _project_path(settings["repo"])]
        if contract:
            common += ["--checks-profile", "contract"]
        elif checks is not None:
            common += ["--checks-config", _project_path(checks)]
        if args.command == "webhook":
            from .gitee_webhook import main as webhook_main

            options = ["--reports-dir", _project_path(settings["webhook_reports_dir"]), "--publish-comments"]
            if contract:
                options.append("--publish-contract-ci")
            return webhook_main([*common, *options])
        from .__main__ import main as review_main

        options = ["--gitee-pr", str(args.number), "--review-pipeline",
                   "--reports-dir", _project_path(settings["reports_dir"])]
        presenter = partial(_show_review, as_json=args.json, observe_ci=contract)
        return review_main([*common, *options], present_review=presenter)
    except (InputError, OSError) as exc:
        print(f"运行失败，{exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("操作已取消", file=sys.stderr)
        return 130
# main：将简短命令交给已有入口，复用流程、退出码和报告生成。


if __name__ == "__main__":
    raise SystemExit(main())
