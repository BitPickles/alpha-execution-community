"""The protected execution service installed alongside this workspace."""

from dataclasses import dataclass
import re
from typing import Callable


@dataclass(frozen=True)
class LocalExecutionRuntime:
    """Bound by the product host at startup. Browsers and Agents cannot replace this reader."""
    installation_id: str
    read_observation: Callable[[], dict]
    read_settled_group: Callable[[str, str], dict | None] | None = None
    read_trade_history: Callable[[str, str | None, str | None], dict] | None = None

    def __post_init__(self):
        if (not isinstance(self.installation_id, str) or not re.fullmatch(r"[0-9a-f]{32,64}", self.installation_id)
                or not callable(self.read_observation)
                or self.read_settled_group is not None and not callable(self.read_settled_group)
                or self.read_trade_history is not None and not callable(self.read_trade_history)):
            raise ValueError("本机执行服务的安装标识或状态读取器无效。")
