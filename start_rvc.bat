@echo off
chcp 65001 >nul
title RVC API - Mambo
set TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1
cd /d D:\rvc
D:\rvc\env\python.exe -m rvc_python api -p 5050 -md D:\rvc\rvc_models -de cpu:0 -me rmvpe -pm mambo
pause
