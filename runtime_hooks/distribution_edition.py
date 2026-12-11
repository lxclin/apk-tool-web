"""Distribution build: hide and deny CP filtering; retain other license checks."""
import os
from pathlib import Path
import sys

os.environ['APK_TOOL_BUILD_EDITION'] = 'distribution'
os.environ['APK_TOOL_PRIVATE_CP_CANDIDATE_ASSIGNMENT'] = '0'

# Finder-launched apps do not inherit the operator's shell PATH.
if getattr(sys, '_MEIPASS', ''):
    tools = Path(sys._MEIPASS) / 'adb'
    os.environ['PATH'] = str(tools) + os.pathsep + os.environ.get('PATH', '')
