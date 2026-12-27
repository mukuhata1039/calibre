@echo off
setlocal
chcp 65001 >nul
echo ebookjapan spine retrieval test - isolated from calibre
echo Output: D:\calibre-spine-test
echo.
where py >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    py -3 "%~dp0ebookjapan_spine_probe.py" --demo --output "D:\calibre-spine-test"
) else (
    python "%~dp0ebookjapan_spine_probe.py" --demo --output "D:\calibre-spine-test"
)
set "RESULT=%ERRORLEVEL%"
echo.
if exist "D:\calibre-spine-test" start "" "D:\calibre-spine-test"
if not "%RESULT%"=="0" echo Some works were skipped or failed. Check messages above.
echo.
pause
exit /b %RESULT%
