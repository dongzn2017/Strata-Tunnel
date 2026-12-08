@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

set "CUDA_ARCH=%~1"
set "BUILD_DIR=%~2"
set "EDGE0_SRC=%~3"
if not defined CUDA_ARCH set "CUDA_ARCH=120-real"
if not defined EDGE0_SRC set "EDGE0_SRC=%ROOT%\upstream\edge0-strata"
if not defined BUILD_DIR set "BUILD_DIR=%ROOT%\artifacts\edge0-sm%CUDA_ARCH:-real=%"

for /f "usebackq tokens=*" %%V in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSROOT=%%V"
if not defined VSROOT (echo Visual Studio C++ Build Tools not found & exit /b 2)
call "%VSROOT%\Common7\Tools\VsDevCmd.bat" -arch=x64 -host_arch=x64 >nul
if errorlevel 1 exit /b 1

if defined CUDA_PATH set "PATH=%CUDA_PATH%\bin;%PATH%"
set "PATH=%ProgramFiles%\CMake\bin;%VSROOT%\Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja;%PATH%"

set "CL=/DSTRATA_TUNNEL_WORKER %CL%"
set "INCLUDE=%ROOT%;%INCLUDE%"

cmake -S "%EDGE0_SRC%" -B "%BUILD_DIR%" -G Ninja ^
  -DCMAKE_PROJECT_INCLUDE="%ROOT%\tunnel-worker-build.cmake" ^
  -DCMAKE_BUILD_TYPE=Release ^
  -DCMAKE_CUDA_ARCHITECTURES=%CUDA_ARCH% ^
  -DSTRATA_ENABLE_CUDA=ON ^
  -DSTRATA_BUILD_TESTS=OFF ^
  -DSTRATA_PORTABLE=ON ^
  -DSTRATA_GGML_DIR="%EDGE0_SRC%\third_party\llama.cpp"
if errorlevel 1 exit /b 1

cmake --build "%BUILD_DIR%" --target strata --parallel 4
exit /b %ERRORLEVEL%
