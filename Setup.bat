@echo off
cd /d "%~dp0"
chcp 65001 >nul
title Codex Account Manager - Setup

where pwsh >nul 2>nul
if %errorlevel% equ 0 (
    pwsh -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
)
if %errorlevel% neq 0 pause
