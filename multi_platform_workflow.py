"""A bounded MAX/TopOn trial with a guarded, recoverable CP rollback."""

import json

import requests

from automation_adaptation import (
    _find_backend_package_record, _verify_backend_response_record,
    backend_package_missing_result, clear_backend_adaptation_via_api,
    derive_backend_list_url, derive_backend_submit_url, submit_backend_via_api,
)
from backend_write_guard import BackendWriteJournal, FIELDS, text
from multi_mediation import INSERT, REWARD, may_try_other_platform, split_units


def same_record(expected, current):
    return isinstance(expected, dict) and isinstance(current, dict) and not (
        _verify_backend_response_record(expected, current))


class PlatformTrialBackend:
    """Use CP's existing submit, cache refresh, and read-back implementation."""

    def __init__(self, package, *, api_url, x_token, token, user_name, journal=None):
        self.package = package
        self.options = dict(api_url=api_url, x_token=x_token, token=token, user_name=user_name)
        self.journal = journal or BackendWriteJournal()
        endpoint = derive_backend_submit_url(api_url)
        self.path = self.journal.folder(endpoint, package) / 'platform-trial.state'

    def load_pending(self):
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return None
        if (not isinstance(data, dict) or set(data) != {'original', 'previous', 'proposed'}
                or any(not isinstance(row, dict) or set(row) != set(FIELDS)
                       or row.get('package_name') != self.package for row in data.values())):
            raise ValueError('多聚合试播断点不完整，需核对后台')
        return data

    def prepare(self, original, previous, proposed):
        self.journal.write(self.path, {
            key: {field: row.get(field) for field in FIELDS}
            for key, row in (('original', original), ('previous', previous), ('proposed', proposed))})

    def finish(self):
        self.path.unlink(missing_ok=True)

    def read(self):
        o = self.options
        with requests.Session() as http:
            return _find_backend_package_record(
                http, list_url=derive_backend_list_url(o['api_url']),
                headers={'X-Token': o['x_token'], 'token': o['token'],
                         'Content-Type': 'application/json;charset=UTF-8'},
                query={'is_adapted': 'all', 'hide_remarked': False, 'hide_no_up2_appid': False,
                       'assign': '', 'package_name': self.package, 'limit': 100},
                timeout_seconds=10, total_timeout_seconds=15)

    def submit(self, fields, *, original, previous, allow_missing_af_key, stop_event):
        return submit_backend_via_api(
            fields, self.package, **self.options, timeout_seconds=15, journal=self.journal,
            allow_missing_af_key=allow_missing_af_key, stop_event=stop_event,
            trial_before=previous,
            on_trial_prepared=lambda payload: self.prepare(original, previous, payload))

    def restore(self):
        state = self.load_pending()
        if state is None:
            return {'ok': True, 'code': 'NO_PENDING_TRIAL'}
        current = self.read()
        if not any(same_record(row, current) for row in state.values()):
            return _blocked('后台记录已被修改，已保留当前记录，请核对试播断点。')
        result = clear_backend_adaptation_via_api(
            self.package, **self.options, timeout_seconds=15, note='', journal=self.journal,
            preserve_parameters=True, expected_record=current, restore_record=state['original'],
            platform_trial=True)
        if result.get('ok'):
            self.finish()
            return {'ok': True, 'code': 'PLATFORM_TRIAL_RESTORED'}
        return _blocked('试播前参数恢复未确认：' + str(result.get('message') or result.get('code') or ''))


def _blocked(message):
    return {'ok': False, 'code': 'BACKEND_PROTECTION_FAILED', 'message': message, 'review': True}


def _matches_known_baseline(record, known):
    if text(record.get('block_ps')):
        return False
    platform = text(record.get('aggr_platform')).lower()
    inter, reward = text(record.get('aggr_chaping_id')), text(record.get('aggr_jilishipin_id'))
    if not (platform or inter or reward):
        return str(record.get('is_adapted', '')).lower() not in {'1', 'true', 'yes'}
    units = known.get(platform) or {}
    return (bool(units) and bool(inter or reward)
            and (not inter or inter in split_units(units.get(INSERT)))
            and (not reward or reward in split_units(units.get(REWARD))))


def run_platform_trials(backend, known, candidates, *, stop_event, replay, admit, cleanup, report):
    """Persist each write intent before submitting; confirm or restore at exit."""
    original = None
    result = _blocked('未完成多聚合试播。')
    won = False
    try:
        if backend.load_pending() is not None:
            recovered = backend.restore()
            report('platform_trial_restore', '', recovered)
            if not recovered.get('ok'):
                return recovered
        if not candidates:
            return _blocked('多聚合参数未通过提交校验，需复检。')
        original = backend.read()
        if original is None:
            return backend_package_missing_result(backend.package)
        if not _matches_known_baseline(original, known):
            return _blocked('后台已有未核验的聚合参数或 Block 原因，已保留原记录。')
        previous = original
        for pos, (platform, fields, af_only) in enumerate(candidates):
            if stop_event.is_set() or not admit(platform, pos):
                result = {'ok': False, 'code': 'REPLAY_CANCELLED' if stop_event.is_set()
                          else 'REPLAY_BUDGET_REVIEW', 'message': '已停止或剩余回放时间不足。'}
                break
            submitted = backend.submit(fields, original=original, previous=previous,
                                       allow_missing_af_key=af_only, stop_event=stop_event)
            report('platform_trial_submit', platform, submitted)
            if not submitted.get('ok'):
                result = submitted
                break
            previous = submitted.get('backend_record')
            if not previous:
                result = _blocked('提交后缺少后台回读记录。')
                break
            if stop_event.is_set():
                result = {'ok': False, 'code': 'REPLAY_CANCELLED', 'message': '用户已停止试播。'}
                break
            result = replay(platform, fields)
            report('platform_trial_replay', platform, result)
            if (result.get('ok') and result.get('code') in {
                    'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'}
                    and any((result.get(kind) or {}).get('displayed')
                            for kind in ('interstitial', 'rewarded')) and not stop_event.is_set()):
                if not cleanup() or not same_record(previous, backend.read()):
                    result = _blocked('已看到展示，但清理或最终后台回读未确认。')
                    break
                backend.finish()
                won = True
                return dict(result, winning_fields=fields, winning_platform=platform,
                            missing_af_key_replay_verified=af_only and not text(previous.get('af_key')))
            if not may_try_other_platform(result):
                break
    except (requests.RequestException, OSError, ValueError) as exc:
        result = _blocked('多聚合试播校验未完成：' + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
    finally:
        if original is not None and not won:
            try:
                restored = backend.restore()
            except (requests.RequestException, OSError, ValueError) as exc:
                restored = _blocked('试播前参数恢复未确认：' + type(exc).__name__)
            if restored.get('code') != 'NO_PENDING_TRIAL':
                report('platform_trial_restore', '', restored)
            if not restored.get('ok'):
                result = restored
    return result
