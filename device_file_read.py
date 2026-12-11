"""Classify command failures without treating diagnostic text as file data."""
import re


def file_read_failure(response, path):
    """Return missing/unreadable/empty for one attempted device file read.

    exec-out/su can hide a child's exit code. Only an explicit missing-file
    diagnostic for this path permits callers to ignore an optional sidecar.
    Arbitrary invalid file contents remain the parser's responsibility.
    """
    missing = False
    for name in ('stdout', 'stderr'):
        raw = getattr(response, name, '') or ''
        line = (raw[:1024].decode('utf-8', errors='replace')
                if isinstance(raw, bytes) else str(raw)[:1024]).strip().split('\n')[0].rstrip('\r')
        diagnostic = re.fullmatch(
            r'(?:head|cat|ls): (?:cannot open |cannot access )?[\'"]?'
            + re.escape(path) + r'[\'"]?(?: for reading)?: (.+)', line)
        if diagnostic:
            if diagnostic[1] != 'No such file or directory':
                return 'unreadable'
            missing = True
            continue
        if re.match(r'^(?:head:|cat:|ls:|run-as:|su:|(?:/system/bin/)?sh:)', line):
            return 'unreadable'
        if line in {'Permission denied', 'Operation not permitted'}:
            return 'unreadable'
    if missing:
        return 'missing'
    return 'unreadable' if response.returncode else ''
