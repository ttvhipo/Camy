@echo off
pip install av pyvirtualcam numpy pillow zeroconf customtkinter pyinstaller
pyinstaller --onefile --windowed --name CamStream --collect-all av --collect-all pyvirtualcam --collect-all zeroconf --collect-all customtkinter camstream_pc.py
echo Done: dist\CamStream.exe
