"""python -m evo_agent 入口。

@author: ncj
@date: 2026/08/01
@description: 等价于 evo-agent 命令。
"""

import sys

from evo_agent.cli import main

if __name__ == "__main__":
    sys.exit(main())
