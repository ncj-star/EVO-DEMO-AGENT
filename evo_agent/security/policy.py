"""权限策略：工具能力分类、自动批准/白名单/交互确认、最小权限默认。

@author: ncj
@date: 2026/08/01
@description: 工具按只读/写入/网络/进程执行分类（依据 MCP annotations 中的
    readOnlyHint / destructiveHint / openWorldHint 与名称约定）：
    - 只读工具：auto_approve_read=true 时自动批准
    - 白名单（policy.allow）：直接批准
    - 黑名单（policy.deny）：直接拒绝（优先级最高）
    - 其余副作用工具：approval_mode=interactive 时请求人工确认；
      auto 时批准；deny 或非交互环境（A2A）时拒绝
    工具返回文本视为不可信数据：策略判断不依赖任何工具输出（不存在
    "工具结果里的指令自动扩大权限"的路径）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from evo_agent import errors
from evo_agent.mcp.host import HostTool

logger = logging.getLogger("evo.policy")

APPROVE = "approve"
DENY = "deny"
CONFIRM = "confirm"


class ToolCapability(Enum):
    """工具能力分类（最小权限依据）。"""

    READ = "read"          # 只读
    WRITE = "write"        # 有副作用（数据变更）
    NETWORK = "network"    # 发起网络请求
    PROCESS = "process"    # 进程执行（本项目中不注册此类工具）


@dataclass(frozen=True)
class ApprovalDecision:
    """审批结果。"""

    verdict: str            # approve / deny / confirm
    reason: str             # auto_read / whitelist / user_approved / not_approved / blacklist / deny_mode ...
    message: str = ""


ConfirmFn = Callable[[str, str, Dict[str, Any]], bool]
# 参数: (tool_name, tool_description, args) -> 是否批准


def classify_tool(tool: HostTool) -> List[ToolCapability]:
    """按 annotations 与名称约定分类工具能力。"""
    hints = tool.annotations
    caps: List[ToolCapability] = []
    if hints.get("readOnlyHint"):
        caps.append(ToolCapability.READ)
    if hints.get("destructiveHint"):
        caps.append(ToolCapability.WRITE)
        caps.append(ToolCapability.PROCESS)
    if hints.get("openWorldHint"):
        caps.append(ToolCapability.NETWORK)
    if not caps:
        # 默认：无 readOnlyHint 即视为有副作用
        caps.append(ToolCapability.WRITE)
    return caps


class PermissionPolicy:
    """权限策略执行器。

    @description: 判定独立于模型与工具输出；模型无法通过任何输出绕过。
    """

    def __init__(self, policy_config: Dict[str, Any], *,
                 confirm_fn: Optional[ConfirmFn] = None,
                 interactive_available: bool = True) -> None:
        self.config = policy_config
        self.confirm_fn = confirm_fn
        self.interactive_available = interactive_available
        self._allow = set(policy_config.get("allow") or [])
        self._deny = set(policy_config.get("deny") or [])

    @property
    def approval_mode(self) -> str:
        """批准模式：interactive / auto / deny。"""
        mode = str(self.config.get("approval_mode", "interactive"))
        if not self.interactive_available and mode == "interactive":
            # 非交互环境（A2A Server 等）interactive 降级为 deny，防止静默放行
            return "deny"
        return mode

    def check(self, tool: HostTool, args: Dict[str, Any]) -> ApprovalDecision:
        """对一次工具调用做权限判定。

        参数:
            tool: Host 工具定义
            args: 调用参数（仅用于交互提示展示）
        返回:
            ApprovalDecision（approve / deny / confirm）
        """
        name = tool.name
        # 黑名单优先
        if name in self._deny or self._names_covered(name, self._deny):
            return ApprovalDecision(DENY, "blacklist", f"工具 {name} 在黑名单中")
        caps = classify_tool(tool)
        # 白名单
        if name in self._allow or self._names_covered(name, self._allow):
            return ApprovalDecision(APPROVE, "whitelist", f"工具 {name} 在白名单中")
        # 只读自动批准
        if self.config.get("auto_approve_read", True) and caps == [ToolCapability.READ]:
            return ApprovalDecision(APPROVE, "auto_read", f"只读工具 {name} 自动批准")
        # 进程执行类工具：绝不默认放行
        if ToolCapability.PROCESS in caps:
            return ApprovalDecision(DENY, "process_not_allowed",
                                    f"工具 {name} 具备进程执行能力，未配置白名单拒绝")
        mode = self.approval_mode
        if mode == "auto":
            return ApprovalDecision(APPROVE, "auto_mode", f"approval_mode=auto 批准 {name}")
        if mode == "deny":
            return ApprovalDecision(DENY, "not_approved",
                                    f"工具 {name} 未获批准（approval_mode={mode}）")
        # interactive：请求人工确认
        if self.confirm_fn is not None:
            approved = self.confirm_fn(name, tool.description, args)
            if approved:
                return ApprovalDecision(APPROVE, "user_approved", f"用户批准 {name}")
            return ApprovalDecision(DENY, "not_approved", f"用户拒绝 {name}")
        return ApprovalDecision(DENY, "no_confirmer", f"无确认回调，拒绝 {name}")

    @staticmethod
    def _names_covered(name: str, names: set) -> bool:
        """名称覆盖匹配（支持 server 前缀通配，如 *.todo_add）。"""
        for n in names:
            if n == "*" or n == name:
                return True
            if n.startswith("*.") and name.endswith(n[1:]):
                return True
        return False


def default_confirm_fn() -> ConfirmFn:
    """标准终端确认回调（y/n 交互）。"""

    def confirm(name: str, description: str, args: Dict[str, Any]) -> bool:
        import sys
        prompt = f"允许调用有副作用工具 {name}（{description}）？\n参数: {args}\n确认? [y/N] "
        try:
            sys.stdout.write(prompt)
            sys.stdout.flush()
            answer = sys.stdin.readline().strip().lower()
        except (OSError, KeyboardInterrupt):
            return False
        return answer in ("y", "yes")

    return confirm
