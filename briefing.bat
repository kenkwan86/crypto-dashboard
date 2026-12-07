@echo off
rem Double-click to generate a fresh Claude market briefing (uses your Max plan).
cd /d "C:\01. Coding\Crypto-Dashboard"
rem Data is collected on the VPS, so a local run only sees data in this folder.
python -m briefing.generate
start "" "briefing\reports"
pause
