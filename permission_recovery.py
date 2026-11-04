"""Pure ownership parsing for a bounded retry of an existing notification action."""
import re

CONTROLLERS = frozenset({'com.android.permissioncontroller','com.google.android.permissioncontroller'})
COMPONENT = r'(?:com\.android|com\.google\.android)\.permissioncontroller/[\w.$]*GrantPermissionsActivity'


def permission_owner(text, package, uid):
    """Require a unique resumed record and its own caller package/UID, never global matches."""
    if len(text) > 2 * 1024 * 1024 or not str(uid or '').isdigit():
        return None
    resumed = set(re.findall(r'(?:topResumedActivity|mResumedActivity)\s*[:=]\s*ActivityRecord\{([^\s}]+)[^\n]*\b' + COMPONENT, text))
    if len(resumed) != 1:
        return None
    token = next(iter(resumed))
    headers = list(re.finditer(r'(?m)^\s*(?:\*\s*Hist\s+#\d+:|ACTIVITY\s+)[^\n]*', text))
    matches = []
    for i, header in enumerate(headers):
        if not re.search(r'ActivityRecord\{' + re.escape(token) + r'\s[^\n]*\b' + COMPONENT, header[0]):
            continue
        block = text[header.start():headers[i+1].start() if i+1<len(headers) else len(text)]
        callers = set(re.findall(r'\blaunchedFromPackage=([\w.]+)', block))
        uids = set(re.findall(r'\blaunchedFromUid=(\d+)', block))
        if callers == {package} and uids == {str(uid)}:
            matches.append({'activity_token':token,'package':package,'uid':str(uid)})
    return matches[0] if len(matches) == 1 else None
