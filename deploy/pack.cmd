@echo off
REM Build the deployment package into deploy\assetrealm-deploy.tgz (only the latest is kept).
REM Run from anywhere: this script locates the repo root itself.
setlocal
cd /d "%~dp0.."

if not exist deploy mkdir deploy
del /q deploy\assetrealm-deploy*.tgz 2>nul

set NAME=deploy\assetrealm-deploy.tgz

REM Windows tar.exe is bsdtar: no single quotes, and a bare dir pattern does not cover children.
tar -czf "%NAME%" --exclude=*__pycache__* --exclude=backend/.env --exclude=backend/logs --exclude=backend/tools --exclude=backend/tools/* --exclude=frontend/node_modules --exclude=frontend/dist --exclude=frontend/test-results backend frontend docker-compose.yml .env.example
if errorlevel 1 (
  echo [FAIL] tar failed
  exit /b 1
)

REM Guard: the dev .env must never leave this machine.
REM Note: call System32 tools by full path - if Git Bash's usr\bin is on PATH, "find" is GNU find,
REM which treats /c as a directory and scans the whole C: drive forever.
set SYS32=%SystemRoot%\System32
tar -tzf "%NAME%" | "%SYS32%\findstr.exe" /x /c:"backend/.env" >nul && (
  echo [FAIL] backend/.env leaked into the package - deleted
  del /q "%NAME%"
  exit /b 1
)

for /f %%C in ('tar -tzf "%NAME%" ^| "%SYS32%\find.exe" /c /v ""') do set COUNT=%%C
for %%F in ("%NAME%") do set SIZE=%%~zF
echo [OK] %NAME%  entries=%COUNT%  bytes=%SIZE%
echo Next: scp %NAME% root@SERVER:/opt/assetrealm/ ^&^& tar -xzf assetrealm-deploy.tgz
endlocal