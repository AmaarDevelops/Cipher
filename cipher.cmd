@echo off
setlocal EnableExtensions
set "CIPHER_ROOT=%~dp0"
if "%CIPHER_ROOT:~-1%"=="\" set "CIPHER_ROOT=%CIPHER_ROOT:~0,-1%"
REM Pass all args through to PowerShell so -Phone binds as a switch
powershell -NoProfile -ExecutionPolicy Bypass -File "%CIPHER_ROOT%\cipher.ps1" %*
exit /b %ERRORLEVEL%
