@echo off
rem ============================================
rem  手动立即推送一次（等价于计划任务每天 09:00 做的事）
rem  双击即可运行，窗口保留输出方便查看结果
rem ============================================
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0auto_push.ps1"
echo.
pause