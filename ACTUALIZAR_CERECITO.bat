@echo off
setlocal
cd /d "%~dp0"
echo ==========================================
echo    ACTUALIZACION PUNTUAL DE CERECITO
echo ==========================================
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" "%~dp0recuperar_cerecito.py" --solo-parche
  goto fin
)
if defined CERECITO_PYTHON (
  "%CERECITO_PYTHON%" "%~dp0recuperar_cerecito.py" --solo-parche
  goto fin
)
where py >nul 2>&1
if not errorlevel 1 (
  py -3 "%~dp0recuperar_cerecito.py" --solo-parche
  goto fin
)
where python >nul 2>&1
if not errorlevel 1 (
  python "%~dp0recuperar_cerecito.py" --solo-parche
  goto fin
)
echo ERROR: No se encontro Python. Ejecuta primero INSTALAR.bat.
:fin
echo.
pause
