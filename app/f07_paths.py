"""Portable data lives beside the executable, outside PyInstaller's _internal."""
from pathlib import Path
import sys

APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
