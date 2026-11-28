@echo off
rem MalStore Bot - serverni sozlash (bir marta): kompyuter yonganda, Windows'ga kirmasdan ishga tushish.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server_setup.ps1"
