@echo off
rem Retired (CONT-20): the system runs in containers; control it from http://127.0.0.1:3110/system.
rem Rollback only: health -Legacy status | start | stop | restart  [-Only dashboard,receiver] [-WhatIf]
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\health_system.ps1" %*
exit /b %ERRORLEVEL%
