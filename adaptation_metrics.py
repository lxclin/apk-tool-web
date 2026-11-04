"""Observational version/mode metrics from saved reports; never a verdict."""
from collections import Counter
from datetime import datetime
import math


def _number(value, *, invalid=0):
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else invalid
    except (ValueError, TypeError, OverflowError):
        return invalid


def metrics_by_version(reports):
    groups = {}
    for report in reports:
        # Use the code actually loaded by the report owner, never today's disk.
        version = str(report.get('loaded_rules_version') or 'unknown')
        mode = str(report.get('mode') or 'unknown')
        group = groups.setdefault((version, mode), {'counts': Counter(), 'packages': set()})
        counts = group['counts']
        counts['attempts'] += 1
        if report.get('package_name'):
            group['packages'].add(str(report['package_name']))
        running = report.get('status') == 'running'
        counts['running_attempts' if running else 'finished_attempts'] += 1
        if report.get('status') == 'interrupted':
            counts['interrupted_attempts'] += 1
        if (report.get('status') == 'success' and report.get('result_code') in {
                'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'}):
            counts['aggregation_success_attempts'] += 1
        if not running:
            try:
                duration = (datetime.fromisoformat(report['finished_at'])
                            - datetime.fromisoformat(report['started_at'])).total_seconds()
                if duration >= 0:
                    counts['timed_finished_attempts'] += 1
                    counts['finished_wall_seconds'] += duration
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        recovered = submitted = False
        for event in report.get('events') or []:
            data = event.get('data') or {}
            details = data.get('details') or {}
            stage = event.get('stage')
            if stage == 'device_supplements':
                counts['supplement_passes'] += 1
                for step in details.get('steps') or []:
                    counts['supplement_commands'] += int(_number(step.get('device_commands')))
                    counts['supplement_step_seconds'] += _number(step.get('elapsed_seconds'))
            elif stage == 'device_supplements_deferred':
                counts['deferred_polls'] += 1
            elif stage == 'backend_submitted' and data.get('status') == 'success':
                submitted = True
            elif stage == 'replay_archive_recheck':
                recovered |= details.get('recovered') is True
            elif stage == 'replay_attempt':
                counts['replay_attempts'] += 1
                recovered |= (details.get('archive_recheck') or {}).get('recovered') is True
                if details.get('code') == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS':
                    counts['partial_success_replay_attempts'] += 1
                live = details.get('live_log_diagnostics') or {}
                if _number(live.get('matched_target_events'), invalid=None) == 0:
                    counts['replay_attempts_without_target_events'] += 1
        counts['reports_with_archive_recovery'] += int(recovered)
        counts['reports_with_backend_success'] += int(submitted)
        fields = report.get('fields') or {}
        counts['reports_with_platform_correction'] += int(bool(fields.get('_aggregation_platform_corrected')))
    names = ('attempts', 'running_attempts', 'finished_attempts', 'interrupted_attempts',
             'aggregation_success_attempts', 'timed_finished_attempts', 'finished_wall_seconds',
             'supplement_passes', 'supplement_commands', 'supplement_step_seconds', 'deferred_polls',
             'reports_with_backend_success', 'reports_with_archive_recovery', 'replay_attempts',
             'partial_success_replay_attempts', 'replay_attempts_without_target_events',
             'reports_with_platform_correction')
    return [{'loaded_rules_version': version, 'mode': mode, 'packages': len(group['packages']),
             **{key: round(group['counts'][key], 3) for key in names}}
            for (version, mode), group in sorted(groups.items())]
