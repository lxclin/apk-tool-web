"""Writable per-user runtime data for macOS bundles; preserve source paths."""
import os
from pathlib import Path
import sys


def app_data_dir():
    if not getattr(sys, 'frozen', False):
        return Path(__file__).resolve().parent
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/APK Tool'
    if sys.platform == 'win32':
        return Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'APK Tool'
    return Path(os.environ.get('XDG_DATA_HOME', str(Path.home()/'.local/share'))) / 'apk-tool'
