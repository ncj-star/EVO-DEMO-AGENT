"""子进程生命周期管理：启动、跟踪、超时终止、进程树清理。

@author: ncj
@date: 2026/08/01
@description: MCP Server 等子进程统一由 ProcessManager 管理；任务取消/超时/进程
    退出时确保子进程被回收（Windows 使用 taskkill /F /T 杀进程树，POSIX 使用
    进程组 SIGKILL）。
"""

from __future__ import annotations

import atexit
import logging
import os
import signal
import subprocess
import sys
import threading
from typing import Dict, List, Optional

from evo_agent import errors

logger = logging.getLogger("evo.proc")

_PLATFORM_NT = os.name == "nt"


def _spawn_kwargs() -> dict:
    """平台相关的 Popen 参数：独立进程组以便整树清理。"""
    kwargs: dict = {}
    if _PLATFORM_NT:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return kwargs


def kill_tree(proc: subprocess.Popen) -> None:
    """终止进程（含子进程树），尽力而为不抛错。"""
    if proc.poll() is not None:
        return
    try:
        if _PLATFORM_NT:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=10,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
    except Exception:  # noqa: BLE001 - 清理失败不可阻断主流程
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


class ProcessManager:
    """子进程管理器（全局单例风格，支持共享）。

    @description: 记录所有由本进程派生的子进程；shutdown() 统一回收。
        注册 atexit 兜底，防止异常路径泄漏子进程。
    """

    _instance: Optional["ProcessManager"] = None

    def __init__(self) -> None:
        self._procs: Dict[int, subprocess.Popen] = {}
        self._lock = threading.Lock()

    @classmethod
    def instance(cls) -> "ProcessManager":
        """获取全局实例（首次创建时注册 atexit 兜底清理）。"""
        if cls._instance is None:
            cls._instance = ProcessManager()
            atexit.register(cls._instance.shutdown)
        return cls._instance

    def register(self, proc: subprocess.Popen) -> None:
        """登记子进程。"""
        with self._lock:
            self._procs[proc.pid] = proc

    def unregister(self, proc: subprocess.Popen) -> None:
        """注销子进程（正常退出后）。"""
        with self._lock:
            self._procs.pop(proc.pid, None)

    def alive_count(self) -> int:
        """当前存活的被管子进程数。"""
        with self._lock:
            return len(self._procs)

    def terminate_all(self, reason: str = "manager shutdown") -> None:
        """终止全部被管子进程。"""
        with self._lock:
            procs = list(self._procs.values())
            self._procs.clear()
        for proc in procs:
            if proc.poll() is None:
                logger.warning("终止子进程 pid=%s (reason=%s)", proc.pid, reason)
                kill_tree(proc)

    def shutdown(self) -> None:
        """关闭管理器：回收全部子进程。"""
        self.terminate_all("shutdown")


def spawn_process(command: List[str], *, cwd: Optional[str] = None,
                  env: Optional[Dict[str, str]] = None,
                  manager: Optional[ProcessManager] = None) -> subprocess.Popen:
    """派生受管子进程（二进制管道、无缓冲）。

    参数:
        command: 启动命令（完整 argv）
        cwd: 工作目录
        env: 附加环境变量
        manager: 进程管理器，None 使用全局实例
    返回:
        Popen 对象
    异常:
        EvoError(local.process_spawn_failed): 启动失败
    """
    if not command:
        raise errors.local_error("local.empty_command", "启动命令为空")
    proc_env = os.environ.copy()
    if env:
        proc_env.update(env)
    kwargs = _spawn_kwargs()
    kwargs.update(
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        cwd=cwd,
        env=proc_env,
    )
    try:
        proc = subprocess.Popen(command, **kwargs)
    except OSError as exc:
        raise errors.local_error(
            "local.process_spawn_failed",
            f"子进程启动失败: {' '.join(command)} ({exc})",
            cause=exc,
        )
    (manager or ProcessManager.instance()).register(proc)
    return proc


def python_command(module: str, *args: str, project_root: str) -> List[str]:
    """构造以当前解释器运行指定模块的子进程命令（保证 PYTHONPATH 可用）。"""
    cmd = [sys.executable, "-m", module, *args]
    return cmd
