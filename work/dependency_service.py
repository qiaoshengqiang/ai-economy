"""Task 级依赖安装与外部资料下载（受控 / 默认 ask）。

边界：
    · 依赖安装到 tasks/<task_id>/.aieos/env/，不写公共 .venv / 全局环境；
    · 第一阶段只实现 pip / npm provider；其他语言走 environment_request；
    · asset_fetch 仅允许公开 https 地址，保存到当前 workdir 内；
    · 默认 ask：Agent 先创建审批请求并暂停任务，人类批准后由 Controller
      执行并把结果回喂 Agent；
    · 这不是 OS 级安全沙箱：真正强制隔离在后续阶段。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

MAX_OUTPUT_CHARS = 12_000
MAX_PACKAGES = 50
_PACKAGE_RE = re.compile(r"^[A-Za-z0-9_.@/+~=<>!\[\]-][A-Za-z0-9_.@/+~=<>!\[\], -]*$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.@/-]+$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    return f"{text[:head]}\n...（输出已截断）...\n{text[-tail:]}"


def _read_json(path: Path, default: Any) -> Any:
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _append_json_list(path: Path, item: Mapping[str, Any]) -> None:
    items = _read_json(path, [])
    if not isinstance(items, list):
        items = []
    items.append(dict(item))
    _write_json(path, items)


@dataclass(frozen=True)
class DependencyPolicy:
    mode: str = "ask"
    pip_enabled: bool = True
    npm_enabled: bool = True
    npm_allow_scripts: bool = False
    asset_fetch_enabled: bool = True
    allowed_domains: Tuple[str, ...] = ()
    max_file_mb: int = 200
    max_total_mb: int = 500
    timeout_seconds: int = 300
    allow_system_packages: bool = False
    allow_global_install: bool = False
    allow_remote_code: bool = False

    @classmethod
    def from_config(cls, config: Any) -> "DependencyPolicy":
        raw: Mapping[str, Any] = {}
        if isinstance(config, Mapping):
            candidate = config.get("dependencies")
            if isinstance(candidate, Mapping):
                raw = candidate
        mode = str(raw.get("mode") or "ask").strip().lower()
        if mode not in ("deny", "ask", "allow"):
            mode = "ask"
        providers = raw.get("providers")
        providers = providers if isinstance(providers, Mapping) else {}
        pip_raw = providers.get("pip")
        pip_raw = pip_raw if isinstance(pip_raw, Mapping) else {}
        npm_raw = providers.get("npm")
        npm_raw = npm_raw if isinstance(npm_raw, Mapping) else {}
        asset_raw = raw.get("asset_fetch")
        asset_raw = asset_raw if isinstance(asset_raw, Mapping) else {}
        domains = raw.get("allowed_domains")
        if domains is None:
            domains = asset_raw.get("allowed_domains")
        if isinstance(domains, str):
            domains = [x.strip() for x in domains.split(",") if x.strip()]
        if not isinstance(domains, (list, tuple)):
            domains = []
        clean_domains = tuple(
            str(item).strip().lower().lstrip(".")
            for item in domains if str(item).strip())
        return cls(
            mode=mode,
            pip_enabled=bool(pip_raw.get("enabled", True)),
            npm_enabled=bool(npm_raw.get("enabled", True)),
            npm_allow_scripts=bool(npm_raw.get("allow_scripts", False)),
            asset_fetch_enabled=bool(asset_raw.get("enabled", True)),
            allowed_domains=clean_domains,
            max_file_mb=max(1, int(asset_raw.get(
                "max_file_mb", raw.get("max_file_mb", 200)) or 200)),
            max_total_mb=max(1, int(asset_raw.get(
                "max_total_mb", raw.get("max_total_mb", 500)) or 500)),
            timeout_seconds=max(10, int(raw.get(
                "timeout_seconds", 300) or 300)),
            allow_system_packages=bool(raw.get(
                "allow_system_packages", False)),
            allow_global_install=bool(raw.get("allow_global_install", False)),
            allow_remote_code=bool(raw.get("allow_remote_code", False)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "providers": {
                "pip": {"enabled": self.pip_enabled},
                "npm": {
                    "enabled": self.npm_enabled,
                    "allow_scripts": self.npm_allow_scripts,
                },
            },
            "asset_fetch": {
                "enabled": self.asset_fetch_enabled,
                "allowed_domains": list(self.allowed_domains),
                "max_file_mb": self.max_file_mb,
                "max_total_mb": self.max_total_mb,
            },
            "timeout_seconds": self.timeout_seconds,
            "allow_system_packages": self.allow_system_packages,
            "allow_global_install": self.allow_global_install,
            "allow_remote_code": self.allow_remote_code,
        }


@dataclass
class _CommandResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""


class DependencyService:
    """依赖策略、安装/下载执行、审批记录与审计。"""

    def __init__(
        self,
        *,
        config: Any = None,
        policy: Optional[DependencyPolicy] = None,
        command_runner: Optional[
            Callable[[List[str], Path, Dict[str, str], int], _CommandResult]
        ] = None,
        download_fn: Optional[
            Callable[[str, int, int], Tuple[bytes, str]]
        ] = None,
        host_resolver: Optional[Callable[[str], List[str]]] = None,
    ) -> None:
        self.policy = policy or DependencyPolicy.from_config(config)
        self._command_runner = command_runner
        self._download_fn = download_fn
        self._host_resolver = host_resolver

    # ------------------------------------------------------------
    # 公共入口：依赖安装
    # ------------------------------------------------------------
    def plan_install(
        self,
        *,
        manager: str,
        manifest: str = "",
        packages: Any = None,
        reason: str = "",
        workdir: Path,
    ) -> Dict[str, Any]:
        mgr = str(manager or "").strip().lower()
        if mgr not in ("pip", "npm"):
            return {
                "ok": False,
                "code": "unsupported_manager",
                "message": f"第一阶段只支持 pip / npm，收到：{mgr or '空'}",
            }
        if mgr == "pip" and not self.policy.pip_enabled:
            return {"ok": False, "code": "provider_disabled",
                    "message": "pip provider 未启用"}
        if mgr == "npm" and not self.policy.npm_enabled:
            return {"ok": False, "code": "provider_disabled",
                    "message": "npm provider 未启用"}
        if (mgr == "npm" and self._command_runner is None
                and shutil.which("npm") is None):
            return {
                "ok": False, "code": "provider_unavailable",
                "message": "找不到 npm 可执行文件",
            }
        work = Path(workdir).expanduser().resolve()
        manifest_rel = str(manifest or "").strip().replace("\\", "/")
        if manifest_rel:
            if manifest_rel.startswith("/") or ".." in Path(manifest_rel).parts:
                return {"ok": False, "code": "bad_manifest",
                        "message": "manifest 必须是工作目录内的相对路径"}
            manifest_path = (work / manifest_rel).resolve()
            if work not in manifest_path.parents and manifest_path != work:
                return {"ok": False, "code": "bad_manifest",
                        "message": "manifest 不能跑出工作目录"}
            if not manifest_path.is_file():
                return {"ok": False, "code": "manifest_not_found",
                        "message": f"找不到 manifest：{manifest_rel}"}
        clean_packages: List[str] = []
        if isinstance(packages, str):
            packages = [packages]
        if isinstance(packages, (list, tuple)):
            for item in packages:
                spec = str(item or "").strip()
                if not spec:
                    continue
                low = spec.lower()
                if not self.policy.allow_remote_code and (
                        "://" in low or low.startswith(("git+", "file:", "ssh:"))):
                    return {"ok": False, "code": "remote_source_not_allowed",
                            "message": "不允许 URL / git 来源的包（allow_remote_code=false）"}
                if len(spec) > 160 or not _PACKAGE_RE.match(spec):
                    return {"ok": False, "code": "bad_package_spec",
                            "message": f"非法包声明：{spec[:80]}"}
                if low.startswith("-"):
                    return {"ok": False, "code": "bad_package_spec",
                            "message": "包声明不能以 - 开头"}
                if spec not in clean_packages:
                    clean_packages.append(spec)
        if len(clean_packages) > MAX_PACKAGES:
            return {"ok": False, "code": "too_many_packages",
                    "message": f"一次最多安装 {MAX_PACKAGES} 个包"}
        if not manifest_rel and not clean_packages:
            return {"ok": False, "code": "missing_dependency_spec",
                    "message": "需要 manifest 或 packages 至少一个"}
        if not self.policy.allow_system_packages and any(
                item in clean_packages for item in ("brew", "apt", "apt-get")):
            return {"ok": False, "code": "system_package_not_allowed",
                    "message": "不允许系统包管理器"}
        plan = {
            "kind": "dependency_install",
            "manager": mgr,
            "manifest": manifest_rel,
            "packages": clean_packages,
            "reason": str(reason or "").strip()[:500],
            "workdir": str(work),
            "created_at": _now(),
        }
        return {"ok": True, "plan": plan}

    def plan_asset_fetch(
        self,
        *,
        url: str,
        path: str,
        sha256: str = "",
        reason: str = "",
        workdir: Path,
    ) -> Dict[str, Any]:
        if not self.policy.asset_fetch_enabled:
            return {"ok": False, "code": "asset_fetch_disabled",
                    "message": "资料下载未启用"}
        raw_url = str(url or "").strip()
        if not raw_url:
            return {"ok": False, "code": "missing_url",
                    "message": "asset_fetch 需要 url"}
        error = self._validate_url(raw_url)
        if error:
            return {"ok": False, "code": "bad_url", "message": error}
        rel = str(path or "").strip().replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            return {"ok": False, "code": "bad_path",
                    "message": "path 必须是工作目录内的相对路径"}
        work = Path(workdir).expanduser().resolve()
        target = (work / rel).resolve()
        if target != work and work not in target.parents:
            return {"ok": False, "code": "bad_path",
                    "message": "path 不能跑出工作目录"}
        if target == work or target.is_dir():
            return {"ok": False, "code": "bad_path",
                    "message": "path 必须指向文件"}
        digest = str(sha256 or "").strip().lower()
        if digest and not re.fullmatch(r"[0-9a-f]{64}", digest):
            return {"ok": False, "code": "bad_sha256",
                    "message": "sha256 必须是 64 位十六进制"}
        plan = {
            "kind": "asset_fetch",
            "url": raw_url,
            "path": rel,
            "sha256": digest,
            "reason": str(reason or "").strip()[:500],
            "workdir": str(work),
            "created_at": _now(),
        }
        return {"ok": True, "plan": plan}

    # ------------------------------------------------------------
    # 审批记录
    # ------------------------------------------------------------
    def create_pending(
        self,
        *,
        aieos_dir: Path,
        task_id: str,
        agent_id: str,
        kind: str,
        plan: Mapping[str, Any],
    ) -> Dict[str, Any]:
        request_id = f"dep_{uuid.uuid4().hex[:12]}"
        at = _now()
        if kind == "dependency_approval":
            lines = [
                "是否允许安装依赖？",
                f"管理器：{plan.get('manager')}",
            ]
            if plan.get("manifest"):
                lines.append(f"清单：{plan.get('manifest')}")
            if plan.get("packages"):
                lines.append("包：" + ", ".join(plan.get("packages") or []))
            if plan.get("reason"):
                lines.append(f"原因：{plan.get('reason')}")
            question_text = "\n".join(lines)
        else:
            lines = [
                "是否允许下载资料？",
                f"URL：{plan.get('url')}",
                f"保存到：{plan.get('path')}",
            ]
            if plan.get("reason"):
                lines.append(f"原因：{plan.get('reason')}")
            question_text = "\n".join(lines)
        question = {
            "task_id": str(task_id),
            "kind": kind,
            "request_id": request_id,
            "question": question_text,
            "options": ["批准", "拒绝"],
            "allow_free_text": False,
            "asked_at": at,
        }
        record = {
            "request_id": request_id,
            "task_id": str(task_id),
            "agent_id": str(agent_id),
            "kind": kind,
            "status": "pending",
            "created_at": at,
            "plan": dict(plan),
            "question": question,
        }
        approvals_dir = Path(aieos_dir) / "approvals"
        _write_json(approvals_dir / f"{request_id}.json", record)
        return record

    def resolve_approval(
        self,
        *,
        aieos_dir: Path,
        request_id: str,
        approved: bool,
        answer: str = "",
    ) -> Dict[str, Any]:
        path = Path(aieos_dir) / "approvals" / f"{request_id}.json"
        record = _read_json(path, None)
        if not isinstance(record, dict):
            return {"ok": False, "code": "approval_not_found",
                    "message": "找不到待审批请求"}
        if str(record.get("status") or "") != "pending":
            return {"ok": False, "code": "approval_already_resolved",
                    "message": "这个审批已经处理过了"}
        if not approved:
            record.update({
                "status": "rejected",
                "resolved_at": _now(),
                "answer": str(answer or ""),
                "result": {"ok": False, "status": "rejected",
                           "code": "approval_rejected",
                           "message": "人类拒绝了该请求"},
            })
            _write_json(path, record)
            self._append_audit(aieos_dir, {
                "type": "approval_rejected",
                "request_id": request_id,
                "kind": record.get("kind"),
                "at": _now(),
            })
            return dict(record["result"])
        plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
        workdir = Path(str(plan.get("workdir") or ""))
        if record.get("kind") == "dependency_approval":
            result = self._execute_install(plan, Path(aieos_dir), workdir)
        else:
            result = self._execute_asset_fetch(
                plan, Path(aieos_dir), workdir)
        record.update({
            "status": "approved" if result.get("ok") else "approved_failed",
            "resolved_at": _now(),
            "answer": str(answer or ""),
            "result": result,
        })
        _write_json(path, record)
        self._append_audit(aieos_dir, {
            "type": "approval_resolved",
            "request_id": request_id,
            "kind": record.get("kind"),
            "ok": bool(result.get("ok")),
            "at": _now(),
        })
        return result

    def execute_direct(
        self,
        *,
        aieos_dir: Path,
        task_id: str,
        agent_id: str,
        kind: str,
        plan: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """allow 模式直接执行；仍写审计。"""
        workdir = Path(str(plan.get("workdir") or ""))
        if kind == "dependency_approval":
            result = self._execute_install(dict(plan), Path(aieos_dir), workdir)
        else:
            result = self._execute_asset_fetch(
                dict(plan), Path(aieos_dir), workdir)
        self._append_audit(aieos_dir, {
            "type": "direct_execute",
            "task_id": task_id,
            "agent_id": agent_id,
            "kind": kind,
            "ok": bool(result.get("ok")),
            "plan": dict(plan),
            "at": _now(),
        })
        return result

    # ------------------------------------------------------------
    # 依赖安装执行
    # ------------------------------------------------------------
    def _execute_install(
        self, plan: Mapping[str, Any], aieos_dir: Path, workdir: Path,
    ) -> Dict[str, Any]:
        manager = str(plan.get("manager") or "")
        manifest = str(plan.get("manifest") or "")
        packages = [str(x) for x in (plan.get("packages") or [])]
        workdir = Path(workdir)
        env_root = Path(aieos_dir) / "env"
        env_root.mkdir(parents=True, exist_ok=True)
        cache_root = env_root / "cache"
        cache_root.mkdir(parents=True, exist_ok=True)
        if manager == "pip":
            target = env_root / "python" / "site-packages"
            target.mkdir(parents=True, exist_ok=True)
            python = sys.executable
            command = [
                python, "-m", "pip", "install",
                "--disable-pip-version-check", "--no-input",
                "--target", str(target),
            ]
            if manifest:
                manifest_path = (workdir / manifest).resolve()
                if (workdir not in manifest_path.parents
                        and manifest_path != workdir):
                    return {"ok": False, "code": "bad_manifest",
                            "message": "manifest 跑出工作目录"}
                command.extend(["-r", str(manifest_path)])
            command.extend(packages)
            env = self._command_env(cache_root, {"PIP_CACHE_DIR": str(cache_root / "pip")})
            result = self._run_command(command, workdir, env)
            ok = result.exit_code == 0
            payload = {
                "ok": ok,
                "ran": True,
                "manager": "pip",
                "manifest": manifest,
                "packages": packages,
                "env_path": str(target),
                "exit_code": result.exit_code,
                "stdout": _clip(result.stdout),
                "stderr": _clip(result.stderr),
                "code": "" if ok else "install_failed",
                "message": "" if ok else f"pip 安装失败（exit={result.exit_code}）",
            }
        elif manager == "npm":
            node_root = env_root / "node"
            node_root.mkdir(parents=True, exist_ok=True)
            if manifest:
                manifest_path = (workdir / manifest).resolve()
                if (workdir not in manifest_path.parents
                        and manifest_path != workdir):
                    return {"ok": False, "code": "bad_manifest",
                            "message": "manifest 跑出工作目录"}
                for name in ("package.json", "package-lock.json"):
                    src = manifest_path if manifest_path.name == name else (
                        manifest_path.parent / name)
                    if src.is_file():
                        shutil.copy2(src, node_root / name)
            command = [
                shutil.which("npm") or "npm", "install",
                "--prefix", str(node_root),
                "--no-audit", "--no-fund",
            ]
            if not self.policy.npm_allow_scripts:
                command.append("--ignore-scripts")
            command.extend(packages)
            env = self._command_env(
                cache_root, {"NPM_CONFIG_CACHE": str(cache_root / "npm")})
            result = self._run_command(command, workdir, env)
            ok = result.exit_code == 0
            payload = {
                "ok": ok,
                "ran": True,
                "manager": "npm",
                "manifest": manifest,
                "packages": packages,
                "env_path": str(node_root / "node_modules"),
                "exit_code": result.exit_code,
                "stdout": _clip(result.stdout),
                "stderr": _clip(result.stderr),
                "code": "" if ok else "install_failed",
                "message": "" if ok else f"npm 安装失败（exit={result.exit_code}）",
            }
        else:
            return {"ok": False, "code": "unsupported_manager",
                    "message": f"不支持的 manager：{manager}"}
        _append_json_list(Path(aieos_dir) / "dependency_audit.json", {
            "type": "execute", "at": _now(), "plan": dict(plan),
            "result": {k: v for k, v in payload.items()
                       if k not in ("stdout", "stderr")},
        })
        return payload

    def _command_env(self, base: Path, extra: Mapping[str, str]) -> Dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
            "HOME": str(base / "home"),
            "TMPDIR": str(base / "tmp"),
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
            "CI": "1",
        }
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
        env.update({str(k): str(v) for k, v in extra.items()})
        return env

    def _run_command(
        self, command: List[str], cwd: Path, env: Dict[str, str],
    ) -> _CommandResult:
        if self._command_runner is not None:
            return self._command_runner(
                command, cwd, env, self.policy.timeout_seconds)
        started = time.monotonic()
        try:
            proc = subprocess.run(
                command,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.policy.timeout_seconds,
                shell=False,
            )
            return _CommandResult(
                exit_code=int(proc.returncode or 0),
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
            )
        except subprocess.TimeoutExpired as exc:
            return _CommandResult(
                exit_code=124,
                stdout=str(exc.stdout or ""),
                stderr=(str(exc.stderr or "") + "\n安装超时").strip(),
            )
        except Exception as exc:                              # noqa: BLE001
            return _CommandResult(
                exit_code=127, stdout="",
                stderr=f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------
    # 资料下载执行
    # ------------------------------------------------------------
    def _execute_asset_fetch(
        self, plan: Mapping[str, Any], aieos_dir: Path, workdir: Path,
    ) -> Dict[str, Any]:
        url = str(plan.get("url") or "")
        error = self._validate_url(url)
        if error:
            return {"ok": False, "code": "bad_url", "message": error}
        rel = str(plan.get("path") or "")
        work = Path(workdir).expanduser().resolve()
        target = (work / rel).resolve()
        if target == work or work not in target.parents:
            return {"ok": False, "code": "bad_path",
                    "message": "path 不能跑出工作目录"}
        max_bytes = self.policy.max_file_mb * 1024 * 1024
        audit_path = Path(aieos_dir) / "asset_audit.json"
        previous = _read_json(audit_path, [])
        if not isinstance(previous, list):
            previous = []
        used = sum(int(item.get("bytes") or 0) for item in previous
                   if isinstance(item, dict) and item.get("ok"))
        started = time.monotonic()
        try:
            if self._download_fn is not None:
                content, content_type = self._download_fn(
                    url, max_bytes, self.policy.timeout_seconds)
            else:
                content, content_type = self._default_download(
                    url, max_bytes, self.policy.timeout_seconds)
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "code": "download_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        if len(content) > max_bytes:
            return {"ok": False, "code": "file_too_large",
                    "message": f"文件超过单文件上限 {self.policy.max_file_mb}MB"}
        if used + len(content) > self.policy.max_total_mb * 1024 * 1024:
            return {"ok": False, "code": "quota_exceeded",
                    "message": f"下载总量超过上限 {self.policy.max_total_mb}MB"}
        digest = hashlib.sha256(content).hexdigest()
        expected = str(plan.get("sha256") or "").lower()
        if expected and digest != expected:
            return {"ok": False, "code": "sha256_mismatch",
                    "message": "下载内容 sha256 与期望不一致"}
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(
                f".{target.name}.{uuid.uuid4().hex[:8]}.part")
            tmp.write_bytes(content)
            os.replace(tmp, target)
            try:
                os.chmod(target, 0o644)
            except OSError:
                pass
        except OSError as exc:
            return {"ok": False, "code": "write_failed",
                    "message": f"{type(exc).__name__}: {exc}"}
        asset_id = f"asset_{uuid.uuid4().hex[:12]}"
        record = {
            "asset_id": asset_id,
            "url": url,
            "path": rel,
            "bytes": len(content),
            "sha256": digest,
            "content_type": str(content_type or ""),
            "fetched_at": _now(),
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
            "ok": True,
        }
        _append_json_list(audit_path, record)
        return {"ok": True, **record, "code": "", "message": "下载完成"}

    def _validate_url(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme != "https":
            return "只允许 https URL"
        if parsed.username or parsed.password:
            return "URL 不能包含用户名或密码"
        host = (parsed.hostname or "").strip().lower()
        if not host:
            return "URL 缺少主机名"
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return "不允许访问本地地址"
        try:
            infos = self._resolve_host(host)
        except Exception:
            return "无法解析主机名"
        if not infos:
            return "无法解析主机名"
        for raw in infos:
            try:
                ip = ipaddress.ip_address(str(raw))
            except ValueError:
                continue
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_multicast or ip.is_reserved
                    or ip.is_unspecified):
                return "不允许访问内网 / 保留地址"
        if self.policy.allowed_domains:
            allowed = any(
                host == item or host.endswith("." + item)
                for item in self.policy.allowed_domains)
            if not allowed:
                return f"域名不在 allowlist 中：{host}"
        return ""

    def _resolve_host(self, host: str) -> List[str]:
        if self._host_resolver is not None:
            return list(self._host_resolver(host))
        out: List[str] = []
        for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
            sockaddr = item[4]
            if sockaddr and sockaddr[0] not in out:
                out.append(str(sockaddr[0]))
        return out

    def _default_download(
        self, url: str, max_bytes: int, timeout: int,
    ) -> Tuple[bytes, str]:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "AIEOS/0.3.2 asset-fetch"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = str(resp.geturl() or url)
            error = self._validate_url(final_url)
            if error:
                raise ValueError(f"redirect blocked: {error}")
            length = resp.headers.get("Content-Length")
            if length:
                try:
                    if int(length) > max_bytes:
                        raise ValueError("file_too_large")
                except ValueError as exc:
                    if str(exc) == "file_too_large":
                        raise
            content = resp.read(max_bytes + 1)
            if len(content) > max_bytes:
                raise ValueError("file_too_large")
            content_type = str(resp.headers.get("Content-Type") or "")
        return content, content_type

    # ------------------------------------------------------------
    # environment_request / 环境变量注入 / 审计
    # ------------------------------------------------------------
    def record_environment_request(
        self,
        *,
        aieos_dir: Path,
        task_id: str,
        agent_id: str,
        kind: str,
        name: str,
        reason: str = "",
        suggested_command: str = "",
    ) -> Dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            return {"ok": False, "code": "missing_name",
                    "message": "environment_request 需要 name"}
        request_id = f"env_{uuid.uuid4().hex[:12]}"
        record = {
            "request_id": request_id,
            "task_id": str(task_id),
            "agent_id": str(agent_id),
            "kind": str(kind or "runtime").strip() or "runtime",
            "name": clean_name[:120],
            "reason": str(reason or "").strip()[:500],
            "suggested_command": str(suggested_command or "").strip()[:500],
            "status": "requested",
            "created_at": _now(),
        }
        path = Path(aieos_dir) / "environment_requests.json"
        _append_json_list(path, record)
        return {"ok": True, **record,
                "message": "已记录环境需求，等待人类处理；不会自动安装"}

    def list_environment_requests(self, aieos_dir: Path) -> List[Dict[str, Any]]:
        items = _read_json(Path(aieos_dir) / "environment_requests.json", [])
        return [dict(item) for item in items if isinstance(item, dict)] \
            if isinstance(items, list) else []

    def env_overrides(self, aieos_dir: Path) -> Dict[str, str]:
        root = Path(aieos_dir) / "env"
        out: Dict[str, str] = {}
        py_site = root / "python" / "site-packages"
        if py_site.is_dir():
            out["PYTHONPATH"] = str(py_site)
        node_modules = root / "node" / "node_modules"
        if node_modules.is_dir():
            out["NODE_PATH"] = str(node_modules)
        return out

    def status(self, aieos_dir: Path) -> Dict[str, Any]:
        env_root = Path(aieos_dir) / "env"
        approvals: List[Dict[str, Any]] = []
        approvals_dir = Path(aieos_dir) / "approvals"
        if approvals_dir.is_dir():
            for path in sorted(approvals_dir.glob("dep_*.json")):
                data = _read_json(path, None)
                if isinstance(data, dict):
                    approvals.append({
                        "request_id": data.get("request_id"),
                        "kind": data.get("kind"),
                        "status": data.get("status"),
                    })
        return {
            "policy": self.policy.to_dict(),
            "env_root": str(env_root),
            "approvals": approvals,
            "environment_requests": self.list_environment_requests(
                aieos_dir),
        }

    @staticmethod
    def _append_audit(aieos_dir: Path, item: Mapping[str, Any]) -> None:
        _append_json_list(Path(aieos_dir) / "dependency_audit.json", item)
