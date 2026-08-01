@echo off
rem evo-agent 启动器：免安装运行（零第三方依赖）
rem 用法: evo-agent <子命令> 或把本目录加入 PATH 后直接使用
set PYTHONPATH=%~dp0;%PYTHONPATH%
python -m evo_agent %*
