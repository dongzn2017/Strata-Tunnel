@echo off
setlocal
if /i not "%CD%\"=="%~dp0" (echo Run from %~dp0 & exit /b 2)
set "PINNED=e654c31512de7dce66cd767c210ffb28d8e26fb9"
set "WORKER_PATCH=strata-v0.2.28-worker.patch"
set "PATCHED_SOURCES=engine/src/program/generate.cpp engine/src/core/expert_source.cpp engine/src/core/verify.cpp engine/include/strata/core/verify.hpp engine/src/prefill/prefill.cpp engine/include/strata/prefill/prefill.hpp"
if /i "%~1"=="check-patches" goto :check_patches
set "CUDA_ARCH=120-real"
set "ENGINE_BUILD=artifacts\shm-engine"
set "SKIP_BRIDGE_BUILD="
set "ARG1=%~1"
if not defined ARG1 goto :arch_ready
if /i not "%ARG1:~0,2%"=="sm" goto :arch_ready
set "SM_NUM=%ARG1:~2%"
if not defined SM_NUM (echo Invalid CUDA architecture: %ARG1%. Example: sm86, sm89, sm120 & exit /b 2)
set "CUDA_ARCH=%SM_NUM%-real"
set "ENGINE_BUILD=artifacts\shm-engine-sm%SM_NUM%"
set "SKIP_BRIDGE_BUILD=1"
:arch_ready
set "VSCMD_START_DIR=%CD%"
for /f "usebackq tokens=*" %%V in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSROOT=%%V"
if not defined VSROOT (echo Visual Studio C++ Build Tools not found & exit /b 2)
call "%VSROOT%\Common7\Tools\VsDevCmd.bat" -arch=x64 -host_arch=x64 >nul
if errorlevel 1 exit /b 1
if not defined CUDA_PATH if exist "D:\WorkSpace\LocalLlama\runtime\cuda-13.0.1\bin\nvcc.exe" set "CUDA_PATH=D:\WorkSpace\LocalLlama\runtime\cuda-13.0.1"
if defined CUDA_PATH set "PATH=%CUDA_PATH%\bin;%PATH%"
where nvcc.exe >nul 2>nul
if errorlevel 1 (echo CUDA compiler not found. Set CUDA_PATH to a CUDA 13+ Toolkit with %CUDA_ARCH% support. & exit /b 2)
for /f "tokens=2 delims=V" %%C in ('nvcc.exe --version ^| findstr /C:"release "') do set "NVCC_VER=%%C"
for /f "tokens=1 delims=." %%M in ("%NVCC_VER%") do set "CUDA_MAJOR=%%M"
if not defined CUDA_MAJOR (echo Unable to parse CUDA version from nvcc.exe --version & exit /b 2)
if %CUDA_MAJOR% LSS 13 (echo Strata Tunnel requires CUDA 13 or newer ^(found CUDA %NVCC_VER%^). & exit /b 2)
set "PATH=%ProgramFiles%\CMake\bin;%VSROOT%\Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja;%PATH%"
if /i not "%~1"=="configure" if not defined SKIP_BRIDGE_BUILD (
	cmake -S . -B artifacts\shm-tools -G Ninja -DCMAKE_BUILD_TYPE=Release || exit /b 1
	cmake --build artifacts\shm-tools --target strata_bridge strata_bridge_probe || exit /b 1
	ctest --test-dir artifacts\shm-tools --output-on-failure || exit /b 1
)
if /i "%~1"=="bridge-check" exit /b 0
for /f %%H in ('git -C upstream rev-parse HEAD') do set "UPSTREAM_HEAD=%%H"
if /i not "%UPSTREAM_HEAD%"=="%PINNED%" (echo Expected the pinned Strata v0.2.28 checkout in upstream & exit /b 2)
call :apply_patch "%CD%\patches\%WORKER_PATCH%" || exit /b 1
call :check_patches || exit /b 1
set "CL=/DSTRATA_TUNNEL_WORKER /DSTRATA_TUNNEL_EXPERT_LAN %CL%"
set "INCLUDE=%CD%;%INCLUDE%"
cmake -S upstream\engine -B "%ENGINE_BUILD%" -G Ninja -DCMAKE_PROJECT_INCLUDE="%CD%\tunnel-worker-build.cmake" -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=%CUDA_ARCH% -DSTRATA_ENABLE_CUDA=ON -DSTRATA_BUILD_TESTS=OFF -DSTRATA_NATIVE_EXPERTS=ON -DSTRATA_PORTABLE=ON -DSTRATA_Q6K_EXPERTS=ON
if errorlevel 1 exit /b 1
if /i "%~1"=="configure" exit /b 0
cmake --build "%ENGINE_BUILD%" --target strata --parallel 4
exit /b %ERRORLEVEL%

:apply_patch
git -C upstream apply --reverse --check --recount "%~1" >nul 2>nul
if not errorlevel 1 exit /b 0
git -C upstream apply --check --recount "%~1" || exit /b 1
git -C upstream apply --recount "%~1"
exit /b %ERRORLEVEL%

:check_patches
setlocal
set "CHECKDIR=%CD%\artifacts\patch-check-%RANDOM%-%RANDOM%"
if exist "%CHECKDIR%" exit /b 2
mkdir "%CHECKDIR%" || exit /b 1
set "GIT_INDEX_FILE=%CHECKDIR%\temp-index"
git -C upstream read-tree %PINNED% || exit /b 1
git -C upstream checkout-index --prefix="%CHECKDIR:\=/%/" -- %PATCHED_SOURCES% || exit /b 1
git -C "%CHECKDIR%" --git-dir="%CD%\upstream\.git" --work-tree="%CHECKDIR%" apply --recount "%CD%\patches\%WORKER_PATCH%" || exit /b 1
for %%F in (%PATCHED_SOURCES%) do call :check_source %%F || exit /b 1
echo PASS: the v0.2.28 patch reproduces the worker sources
exit /b 0

:check_source
set "FRESH_HASH="
set "BUILD_HASH="
for /f %%H in ('git -C upstream hash-object --path=%1 "%CHECKDIR%/%1"') do set "FRESH_HASH=%%H"
for /f %%H in ('git -C upstream hash-object --path=%1 %1') do set "BUILD_HASH=%%H"
if not defined FRESH_HASH exit /b 1
if not "%FRESH_HASH%"=="%BUILD_HASH%" (echo Replayed source differs from the built source: %1 & exit /b 1)
exit /b 0
