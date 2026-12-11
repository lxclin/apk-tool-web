"""Use offline fixture values for optional deployment configuration."""

import os

os.environ.setdefault("CP_ADAPT_WEB_ORIGIN", "https://adaptation.example.test")
os.environ.setdefault("CP_ADAPT_CACHE_CLEAR_URL", "https://cache.example.test/a2/delete_a2_package_cache")
os.environ.setdefault("CP_ADAPT_LIST_URL", "https://service.example.test/cp_adapt/list")
os.environ.setdefault("APK_TOOL_SHEET_ID", "fixture-sheet-id-1")
os.environ.setdefault("APK_TOOL_SHEET_NAME", "26年5-6月")
os.environ.setdefault("APK_TOOL_PROJECT_GID", "1000000000000002")
os.environ.setdefault("APK_TOOL_WORKSPACE_GID", "1000000000000003")
os.environ.setdefault("APK_TOOL_PARENT_TASK_GID", "1000000000000004")
