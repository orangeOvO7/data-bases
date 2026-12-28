@echo off
call "%~dp0Run.cmd" --install-task %*
if "%~1"=="" pause
