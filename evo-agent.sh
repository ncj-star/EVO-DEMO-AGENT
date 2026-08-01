#!/usr/bin/env bash
# evo-agent 启动器（POSIX）：免安装运行（零第三方依赖）
# 用法: ./evo-agent.sh <子命令> 或加入 PATH 后直接使用
DIR="$(cd "$(dirname "$0")" && pwd)"
export PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}"
exec python -m evo_agent "$@"
