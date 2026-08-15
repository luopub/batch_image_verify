@echo off
chcp 65001 >nul
setlocal
title Batch Image Verify
set "REF=%~1"
set "CAND=%~2"
set "OUT=%~3"
set "MODEL=%~4"
echo ============================================
echo  Batch Image Verify
echo  product photo (reference) vs AI scene images
echo ============================================
echo.
if not "%REF%"=="" goto cand_prompt
echo Reference image file path(s) (max 4):
echo   Type one file path per line. Press Enter on an empty line to finish.
set "REFCOUNT=0"
:ref_loop
if %REFCOUNT% geq 4 (
    echo   Max 4 reference images reached, input finished.
    goto ref_done
)
set "LINE="
set /p "LINE=  > "
if "%LINE%"=="" goto ref_done
if "%REF%"=="" (set "REF=%LINE%") else (set "REF=%REF%;%LINE%")
set /a REFCOUNT+=1
goto ref_loop
:ref_done
:cand_prompt
if "%CAND%"=="" set /p "CAND=Candidates folder: "
rem Prompt for output folder; empty input defaults to the candidates folder
if "%OUT%"=="" set /p "OUT=Output folder [candidates folder]: "
if "%OUT%"=="" set "OUT=%CAND:"=%"
if not "%MODEL%"=="" goto model_chosen
echo.
echo Model options:
echo   1 = qwen3-vl:8b    (local, accurate, ~1-1.5 min per image)
echo   2 = qwen2.5vl:3b   (local, fast, ~10 s per image, may miss details)
echo   3 = Zhipu GLM-4.6V (cloud, most accurate, needs API key)
echo   4 = qwen3.8-max    (cloud, Aliyun DashScope, needs API key)
set "MODEL="
set /p "MODEL=Choose model [1/2/3/4, Enter=1]: "
if "%MODEL%"=="" set "MODEL=1"
set "MODEL=%MODEL: =%"
:model_chosen
set "PROVIDER=ollama"
set "API_BASE="
if "%MODEL%"=="1" set "MODEL=qwen3-vl:8b"
if "%MODEL%"=="2" set "MODEL=qwen2.5vl:3b"
if "%MODEL%"=="3" goto zhipu_model
if "%MODEL%"=="4" goto qwen_model
goto run_verify
:zhipu_model
set "MODEL=glm-4.6v"
set "PROVIDER=openai"
set "API_BASE=https://open.bigmodel.cn/api/paas/v4"
if defined ZHIPUAI_API_KEY goto have_key
set /p "ZHIPU_KEY=Enter Zhipu API key: "
set "ZHIPUAI_API_KEY=%ZHIPU_KEY%"
goto have_key
:qwen_model
set "MODEL=qwen3.8-max"
set "PROVIDER=openai"
set "API_BASE=https://dashscope.aliyuncs.com/compatible-mode/v1"
if defined DASHSCOPE_API_KEY goto have_key
set /p "DASHSCOPE_KEY=Enter DashScope API key: "
set "DASHSCOPE_API_KEY=%DASHSCOPE_KEY%"
goto have_key
:have_key
:run_verify
echo.
echo ============================================
echo  Confirm parameters:
echo ============================================
echo   Reference : %REF%
echo   Candidates: %CAND%
echo   Output    : %OUT%
echo   Model     : %MODEL% (%PROVIDER%)
if not "%API_BASE%"=="" echo   API base  : %API_BASE%
echo.
set "CONFIRM="
set /p "CONFIRM=Run with these parameters? [Y/n]: "
if /i "%CONFIRM%"=="n" (
    echo Aborted by user.
    pause
    exit /b 0
)
echo.
set "PY=python"
where python >nul 2>nul || set "PY=C:\Users\LENOVO\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
set "PROVIDER_ARGS="
if "%PROVIDER%"=="openai" set "PROVIDER_ARGS=--provider openai --api-base %API_BASE%"
echo Running: %PY% "%~dp0batch_verify.py" --reference "%REF%" --candidates "%CAND%" --output "%OUT%" --model "%MODEL%" %PROVIDER_ARGS%
echo.
"%PY%" "%~dp0batch_verify.py" --reference "%REF%" --candidates "%CAND%" --output "%OUT%" --model "%MODEL%" %PROVIDER_ARGS%
echo.
pause
