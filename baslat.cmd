@echo off
rem CadyBot'u ve ngrok tunelini baslatir. Cift tiklayarak calistir.
rem -ExecutionPolicy Bypass sadece bu calistirma icindir; Windows ayarini degistirmez.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0baslat.ps1" %*
