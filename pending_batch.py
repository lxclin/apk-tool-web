"""Restore unfinished parent-batch work without inventing an execution checkpoint."""
import json
from pathlib import Path

from batch_progress import BatchProgress


def unfinished_tasks(operation, tasks):
    """Exact package/GID intersection; current task decisions always win."""
    if operation is None:
        return []
    pending = {r['package_name']: str(r.get('gid') or '') for r in operation.pending_rows()}
    return [(item, task) for item, task in tasks
            if getattr(task, 'package_name', '') in pending
            and pending[task.package_name] == str(getattr(task, 'gid', '') or '')
            and pending[task.package_name]
            and not getattr(task, 'completed', False)
            and not getattr(task, 'workflow_terminal', False)]


def load_latest_operation(directory, tasks):
    """Newest matching batch wins, including a newer completed batch.

    Older unfinished batches cannot revive work completed in the newer record.
    History contains identities/counters, not executable parameters or secrets.
    Restoring never starts a task or changes a current row status.
    """
    identities = {(getattr(t, 'package_name', ''), str(getattr(t, 'gid', '') or ''))
                  for _, t in tasks if getattr(t, 'gid', '')}
    if not identities:
        return None
    try:
        paths = sorted(Path(directory).glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in paths[:100]:
        try:
            if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
                continue
            data = json.loads(path.read_text())
            state = data.get('operation_progress')
            if not isinstance(state, dict) or not isinstance(state.get('rows'), dict):
                continue
            operation = BatchProgress(state)
            if not any((package, row['gid']) in identities for package, row in operation.state()['rows'].items()):
                continue
            return operation if unfinished_tasks(operation, tasks) else None
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None
