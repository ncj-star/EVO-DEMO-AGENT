@echo off
rem Evo Agent Relay 安装脚本（一条命令完成安装/构建）
rem 方案 A（推荐，零依赖）：无需安装，直接使用 evo-agent.cmd / python -m evo_agent
rem 方案 B（可选）：pip 安装为系统命令（需要可用的 pip/setuptools 环境）
echo [1/2] 校验 Python 环境...
python -c "import sys; assert sys.version_info >= (3, 10), '需要 Python 3.10+'; print('Python OK:', sys.version.split()[0])" || exit /b 1
echo [2/2] 尝试 pip 安装（失败不影响使用：可改用 evo-agent.cmd 启动器）...
python -m pip install -e . --no-build-isolation >nul 2>nul
if %errorlevel%==0 (
    echo 安装成功: evo-agent 命令可用
) else (
    echo 环境不支持 pip 构建（网络受限或 setuptools 问题），已跳过。
    echo 请使用启动器: evo-agent.cmd 或 python -m evo_agent
)
echo 验证: evo-agent.cmd --version
