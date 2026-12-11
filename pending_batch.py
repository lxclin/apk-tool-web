"""Restore unfinished parent-batch work without inventing an execution checkpoint."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from batch_progress import BatchProgress, PARAMETER_RETRY_LIMIT


def _recent_operations(directory):
    try:
        paths = sorted(Path(directory).glob('*.json'), key=lambda p: p.stat().st_mtime,
                       reverse=True)
    except OSError:
        return
    for path in paths[:100]:
        try:
            if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
                continue
            data = json.loads(path.read_text())
            state = data.get('operation_progress')
            if isinstance(state, dict) and isinstance(state.get('rows'), dict):
                yield BatchProgress(state), data.get('updated_at')
        except (OSError, ValueError, TypeError, AttributeError):
            continue


def restore_recent_parameter_holds(operation, directory, tasks, *, now=None):
    """Carry a recent confirmed stall across new batches for the same task."""
    outstanding = {(t.package_name, str(t.gid)) for _, t in tasks if getattr(t, 'gid', '')}
    if not outstanding:
        return
    now = now or datetime.now(timezone.utc)
    for previous, updated_at in _recent_operations(directory):
        state = previous.state()
        for package, row in state['rows'].items():
            identity = (package, row['gid'])
            if identity not in outstanding or not row['outcome']:
                continue
            outstanding.remove(identity)
            review = (state.get('parameter_reviews') or {}).get(package) or {}
            if review.get('consecutive', 0) < PARAMETER_RETRY_LIMIT or len(review.get('scope', [])) != 4:
                continue
            observed_at = review.get('observed_at') or updated_at
            try:
                age = now - datetime.fromisoformat(observed_at)
            except (TypeError, ValueError):
                continue
            if timedelta(0) <= age < timedelta(days=1):
                operation.parameter_reviews.setdefault(package, dict(
                    review, attempts=0, observed_at=observed_at))
        if not outstanding:
            break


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
    for operation, _ in _recent_operations(directory):
        if any((package, row['gid']) in identities for package, row in operation.state()['rows'].items()):
            return operation if unfinished_tasks(operation, tasks) else None
    return None
