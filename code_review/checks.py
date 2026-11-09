"""对固定 head 执行由调用者选定的构建与测试。"""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import tempfile
from time import monotonic

from .context import read_committed_text
from .findings import unique_object
from .git_input import MAX_OUTPUT_BYTES, InputError, decode_text, run_git


CHECK_PROFILES = ("contract",)
REQUIRED_CHECKS = ("build", "tests")
MAX_LOG_BYTES = 16 * 1024
CONTRACT_SOURCES = ("label.cpp", "caller.cpp")
CONTRACT_HARNESS = Path(__file__).parent / "check_profiles" / "contract_check.cpp"
PROCESS_ENV = {"PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}
MAX_CONFIG_BYTES = 32 * 1024
MAX_STAGE_COMMANDS = 8
MAX_SNAPSHOT_FILES = 512
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class CheckConfig:
    """经校验的构建、测试参数和配置来源。"""

    _path: Path
    _digest: str
    _commands: dict[str, list[list[str]]]


def load_check_config(path: str) -> CheckConfig:
    """读取调用者指定的 JSON，校验两组命令的参数结构。"""
    source = Path(path).expanduser().resolve()
    with source.open("rb") as stream:
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise InputError("检查配置超过 32 KiB。")
    try:
        commands = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise InputError(f"检查配置不是有效的 JSON：{exc}") from exc
    if not isinstance(commands, dict) or set(commands) != set(REQUIRED_CHECKS):
        raise InputError("检查配置必须只包含 build 和 tests。")
    for name in REQUIRED_CHECKS:
        steps = commands[name]
        if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STAGE_COMMANDS:
            raise InputError(f"{name} 必须包含 1 到 {MAX_STAGE_COMMANDS} 条命令。")
        for command in steps:
            if (not isinstance(command, list) or not command
                    or any(not isinstance(arg, str) or "\x00" in arg for arg in command)
                    or not command[0].strip()):
                raise InputError(f"{name} 的每条命令必须是以可执行文件开头的参数列表。")
    return CheckConfig(source, sha256(raw).hexdigest(), commands)
# load_check_config：读取显式配置，校验命令格式并记录文件指纹。


def _export_snapshot(repo: Path, head_sha: str, workspace: Path) -> None:
    """逐个导出提交中的普通 blob，保留字节和可执行权限。"""
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head_sha):
        raise InputError("自动检查需要固定的 head 提交哈希。")
    entries = run_git(repo, "ls-tree", "-r", "-l", "-z", "--full-tree", head_sha).split(b"\0")[:-1]
    if len(entries) > MAX_SNAPSHOT_FILES:
        raise InputError(f"固定提交超过 {MAX_SNAPSHOT_FILES} 个文件。")
    total_bytes = 0
    for entry in entries:
        metadata, raw_path = entry.split(b"\t", 1)
        mode, kind, object_id, size = metadata.split()
        path = decode_text(raw_path)
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise InputError(f"自动检查仅支持普通文件，无法导出 {path}。")
        parts = path.split("/")
        if any(
            part.lower() in {"", ".", "..", ".git"} or "\\" in part or ":" in part
            or (os.name == "nt" and (part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()))
            for part in parts
        ):
            raise InputError(f"无法安全导出路径 {path}。")
        file_size = int(size)
        total_bytes += file_size
        if file_size > MAX_OUTPUT_BYTES or total_bytes > MAX_SNAPSHOT_BYTES:
            raise InputError(f"导出 {path} 时超过单文件 2 MiB 或快照总量 64 MiB 的上限。")
        destination = workspace.joinpath(*parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        content = run_git(repo, "cat-file", "blob", object_id.decode("ascii"))
        with destination.open("xb") as stream:
            stream.write(content)
        if mode == b"100755" and os.name != "nt":
            destination.chmod(0o755)
# _export_snapshot：从固定提交导出有界源码快照，排除工作区改动和特殊文件。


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
            executable = command[0]
            if "/" in executable or "\\" in executable:
                executable = str((cwd / executable).resolve())
            process = subprocess.run([executable, *command[1:]], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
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


def _run_checks(state: dict, prepare, timeouts: tuple[int, int]) -> dict:
    """准备快照，按顺序执行构建和测试，保留各命令结果。"""
    head_sha = state["head_sha"]
    results = {
        name: {"head_sha": head_sha, "status": "not_run", "exit_code": None, "command": []}
        for name in REQUIRED_CHECKS
    }
    results["tests"]["reason"] = "等待构建通过。"
    try:
        with tempfile.TemporaryDirectory(prefix="review-check-") as temporary:
            workspace = Path(temporary)
            commands = prepare(Path(state["repo"]), head_sha, workspace)
            for name, timeout in zip(REQUIRED_CHECKS, timeouts):
                steps = []
                for command in commands[name]:
                    result = _run_command(command, workspace, head_sha, timeout)
                    steps.append(result)
                    if result["status"] != "passed":
                        break
                results[name] = {**steps[-1], "steps": steps} if len(commands[name]) > 1 else steps[-1]
                if results[name]["status"] != "passed":
                    break
    except (InputError, OSError) as exc:
        failed_step = "tests" if results["build"]["status"] == "passed" else "build"
        results[failed_step].update(status="error", reason=str(exc))
    return {
        "check_results": results,
        "checks": {**state.get("checks", {}), **{name: result["status"] for name, result in results.items()}},
        "check_gate": evaluate_check_gate(head_sha, results),
    }
# _run_checks：复用两阶段执行与门禁，失败时保留证据并停止后续命令。


def _prepare_contract(repo: Path, head_sha: str, workspace: Path) -> dict[str, list[list[str]]]:
    """复制样例源码和可信测试入口，生成固定命令。"""
    compiler = shutil.which("g++")
    if compiler is None:
        raise InputError("当前 PATH 中未找到 g++。")
    for name in CONTRACT_SOURCES:
        content = read_committed_text(repo, head_sha, name)
        if content is None:
            raise InputError(f"指定提交缺少 {name}。")
        (workspace / name).write_bytes(content.encode("utf-8"))
    shutil.copyfile(CONTRACT_HARNESS, workspace / CONTRACT_HARNESS.name)
    executable = workspace / ("contract-check.exe" if os.name == "nt" else "contract-check")
    return {
        "build": [[compiler, "-std=c++17", "-fno-builtin-strlen", *CONTRACT_SOURCES,
                   CONTRACT_HARNESS.name, "-Wl,--wrap=strlen", "-o", executable.name]],
        "tests": [[str(executable)]],
    }
# _prepare_contract：为成对样例准备源码和预设构建测试命令。


def run_contract_checks(state: dict) -> dict:
    return {"checks_profile": "contract", **_run_checks(state, _prepare_contract, (30, 10))}
# run_contract_checks：执行成对样例的预设检查。


def run_configured_checks(state: dict, *, config: CheckConfig) -> dict:
    def prepare(repo: Path, head_sha: str, workspace: Path) -> dict[str, list[list[str]]]:
        _export_snapshot(repo, head_sha, workspace)
        return config._commands
    # prepare：导出配置对应的固定提交，返回调用者提供的命令。

    return {
        "checks_profile": "configured",
        "checks_config": {"path": str(config._path), "sha256": config._digest},
        **_run_checks(state, prepare, (120, 60)),
    }
# run_configured_checks：执行自定义构建与测试，并记录配置来源。
