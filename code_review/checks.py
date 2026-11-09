"""为受控 C++ 样例执行固定 head 的构建与测试。"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import monotonic

from .context import read_committed_text
from .git_input import InputError


CHECK_PROFILES = ("contract",)
REQUIRED_CHECKS = ("build", "tests")
MAX_LOG_BYTES = 16 * 1024
CONTRACT_SOURCES = ("label.cpp", "caller.cpp")
CONTRACT_HARNESS = Path(__file__).parent / "check_profiles" / "contract_check.cpp"
PROCESS_ENV = {"PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}


def evaluate_check_gate(head_sha: str, results: dict) -> dict:
    """只有同一提交的必需检查全部成功时才通过。"""
    blockers = []
    for name in REQUIRED_CHECKS:
        result = results.get(name)
        if result is None:
            reason = "missing"
        elif result.get("head_sha") != head_sha:
            reason = "head_mismatch"
        elif result.get("status") != "passed":
            reason = result.get("status", "missing_status")
        elif type(result.get("exit_code")) is not int or result["exit_code"] != 0:
            reason = "invalid_exit_code"
        else:
            continue
        blockers.append({"check": name, "reason": reason})
    return {"head_sha": head_sha, "status": "blocked" if blockers else "passed", "blockers": blockers}
# evaluate_check_gate：区分缺失、版本不符、未执行和实际失败的必需检查。


def _run_command(command: list[str], cwd: Path, head_sha: str, timeout: int) -> dict:
    """执行预设命令，记录退出码、超时和有界日志。"""
    env = {key: value for key, value in os.environ.items() if key.upper() in PROCESS_ENV}
    started = monotonic()
    result = {"head_sha": head_sha, "command": command, "exit_code": None, "status": "error"}
    with tempfile.TemporaryFile() as log:
        try:
            process = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, timeout=timeout, check=False)
            result.update(exit_code=process.returncode, status="passed" if process.returncode == 0 else "failed")
        except subprocess.TimeoutExpired:
            result.update(status="timeout", reason=f"命令超过 {timeout} 秒。")
        except OSError as exc:
            result["reason"] = str(exc)
        log.seek(0)
        output = log.read(MAX_LOG_BYTES + 1)
    return {**result, "elapsed_seconds": round(monotonic() - started, 3),
            "output": output[:MAX_LOG_BYTES].decode("utf-8", errors="replace"),
            "output_truncated": len(output) > MAX_LOG_BYTES}
# _run_command：直接执行参数列表，将标准输出与标准错误合并留档。


def run_contract_checks(state: dict) -> dict:
    """复制固定 head 的样例源码，构建并运行可信测试入口。"""
    head_sha = state["head_sha"]
    results = {
        name: {"head_sha": head_sha, "status": "not_run", "exit_code": None, "command": []}
        for name in REQUIRED_CHECKS
    }
    results["tests"]["reason"] = "等待构建通过。"
    try:
        compiler = shutil.which("g++")
        if compiler is None:
            raise InputError("当前 PATH 中未找到 g++。")
        repo = Path(state["repo"])
        with tempfile.TemporaryDirectory(prefix="contract-check-") as temporary:
            workspace = Path(temporary)
            for name in CONTRACT_SOURCES:
                content = read_committed_text(repo, head_sha, name)
                if content is None:
                    raise InputError(f"指定提交缺少 {name}。")
                (workspace / name).write_bytes(content.encode("utf-8"))
            shutil.copyfile(CONTRACT_HARNESS, workspace / CONTRACT_HARNESS.name)
            executable = workspace / ("contract-check.exe" if os.name == "nt" else "contract-check")
            command = [compiler, "-std=c++17", "-fno-builtin-strlen", *CONTRACT_SOURCES,
                       CONTRACT_HARNESS.name, "-Wl,--wrap=strlen", "-o", executable.name]
            results["build"] = _run_command(command, workspace, head_sha, timeout=30)
            if results["build"]["status"] == "passed":
                results["tests"] = _run_command([str(executable)], workspace, head_sha, timeout=10)
    except (InputError, OSError) as exc:
        failed_step = "tests" if results["build"]["status"] == "passed" else "build"
        results[failed_step].update(status="error", reason=str(exc))
    return {
        "checks_profile": "contract", "check_results": results,
        "checks": {**state.get("checks", {}), **{name: result["status"] for name, result in results.items()}},
        "check_gate": evaluate_check_gate(head_sha, results),
    }
# run_contract_checks：运行预设构建和测试，并将检查证据及门禁状态写回评审状态。
