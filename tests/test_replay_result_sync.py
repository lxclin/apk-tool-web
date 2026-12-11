import json
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from automation_report import AutomationReportStore
from replay_result_sync import (queue_replay_sync, current_replay_sync,
                                deliver_replay_sync, replay_status_text, replay_failure_text)

PKG = 'com.demo.app'
FIELDS = {'最终判断': 'AdMob聚合（自动化检测确认）', '初始Activity': PKG+'.Main',
          '插屏聚合id': 'ca-app-pub-1234567890123456/1234567890', '归因平台': 'Adjust'}
CODE = 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
RESULT = {'ok': True, 'partial_success': True,
          'interstitial': {'required': True, 'displayed': True},
          'rewarded': {'required': True, 'displayed': False, 'request_observed': False}}


def saved_job(tmp_path):
    store = AutomationReportStore(str(tmp_path/'reports'))
    path = store.begin_task(package_name=PKG, appid='app-one', task_gid='task-one')
    store.finish(path, status='success', result_code=CODE, data={'fields': FIELDS})
    return store, path, queue_replay_sync(store, path, CODE, '插屏回放成功；激励未确认展示', RESULT)


def test_pending_result_survives_restart_and_does_not_mutate_finished_report(tmp_path):
    store, path, job = saved_job(tmp_path); before = Path(path).read_bytes()
    restored = current_replay_sync(AutomationReportStore(store.directory), PKG, 'app-one')
    assert restored == job and restored['status'] == 'pending'
    assert Path(path).read_bytes() == before
    assert len(list(Path(store.directory).rglob('*.json'))) == 1
    assert '激励未确认展示' in replay_status_text(job['result'], 'pending')


def test_delivering_verified_trial_does_not_reopen_parameter_gate(tmp_path):
    from manual_replay_review import current_task_context
    store = AutomationReportStore(str(tmp_path/'reports'))
    path = store.begin_task(package_name=PKG, appid='app-one', task_gid='task-one')
    fields = dict(FIELDS, _aggregation_type_inferred=True,
                  最终判断='AdMob聚合（推断，待验证）')
    store.finish(path, status='success', result_code=CODE, data={'fields': fields})
    # An operator cannot start a new snapshot replay from these uncertain fields.
    assert current_task_context(store, PKG, 'app-one') is None
    # The already verified successful trial still needs its result delivered.
    job = queue_replay_sync(store, path, CODE, '本轮已真实展示', RESULT)
    send = Mock()
    assert deliver_replay_sync(store, job, send)['status'] == 'synced'
    send.assert_called_once()


def test_failed_delivery_keeps_local_success_and_retry_only_sends_saved_comment(tmp_path):
    store, path, job = saved_job(tmp_path); before = Path(path).read_bytes()
    sender = Mock(side_effect=[TimeoutError('offline'), False])
    failed = deliver_replay_sync(store, job, sender)
    assert failed['status'] == 'failed' and failed['attempts'] == 1
    assert Path(path).read_bytes() == before and store.load(path)['status'] == 'success'
    sent = deliver_replay_sync(store, failed, sender)
    assert sent['status'] == 'synced' and sent['attempts'] == 2
    assert sender.call_args.args == ('task-one', CODE, job['text'])
    assert Path(path).read_bytes() == before
    assert deliver_replay_sync(store, sent, sender)['status'] == 'synced'
    assert sender.call_count == 2


@pytest.mark.parametrize('change', ['new_blacklist', 'new_failure', 'appid', 'corrupt', 'fields',
                                  'attempts', 'text', 'result'])
def test_retry_cannot_publish_stale_or_changed_results(tmp_path, change):
    store, path, job = saved_job(tmp_path)
    if change in {'new_blacklist', 'new_failure'}:
        import datetime
        newer = store.begin_task(package_name=PKG, appid='app-one', task_gid='task-one')
        store.finish(newer, status='failed', result_code='BLACKLISTED' if change == 'new_blacklist' else 'REPLAY_UNVERIFIED',
                     data={'fields': FIELDS})
        row = store.load(newer)
        row['updated_at'] = (datetime.datetime.now().astimezone()+datetime.timedelta(seconds=1)).isoformat()
        store._write(newer, row)
    elif change == 'corrupt':
        Path(path+'.asana-sync').write_text('{broken')
    elif change in {'attempts', 'text', 'result'}:
        damaged = dict(job)
        damaged[change] = {'attempts': 'bad', 'text': None, 'result': []}[change]
        Path(path+'.asana-sync').write_text(json.dumps(damaged))
    else:
        row = store.load(path)
        if change == 'appid': row['appid'] = 'app-two'
        else: row['fields']['插屏聚合id'] = 'other'
        store._write(path, row)
    send = Mock()
    assert deliver_replay_sync(store, job, send)['status'] == 'stale'
    send.assert_not_called()


@pytest.mark.parametrize('result', [{'ok': True}, {'ok': False, **{'interstitial': {'displayed': True}}},
                                   {'ok': True, 'interstitial': {'request_observed': True}}])
def test_loaded_or_unverified_result_cannot_create_a_delivery_job(tmp_path, result):
    store, path, _ = saved_job(tmp_path)
    with pytest.raises(ValueError):
        queue_replay_sync(store, path, CODE, 'no proof', result)


def test_simultaneous_retries_send_only_once(tmp_path):
    store, _, job = saved_job(tmp_path); send = Mock(); results = []
    threads = [Thread(target=lambda: results.append(deliver_replay_sync(store, job, send))) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=2)
    assert len(results) == 2 and all(r['status'] == 'synced' for r in results)
    send.assert_called_once()


def test_post_send_disk_failure_keeps_retryable_job_and_original_success(tmp_path, monkeypatch):
    import replay_result_sync as module
    store, path, job = saved_job(tmp_path); original = Path(path).read_bytes()
    write = module._write
    def fail_after_send(path, row):
        if row.get('status') == 'synced': raise OSError('disk unavailable')
        write(path, row)
    send = Mock(return_value=False)  # Existing remote marker is also a successful delivery.
    monkeypatch.setattr(module, '_write', fail_after_send)
    with pytest.raises(OSError): deliver_replay_sync(store, job, send)
    assert current_replay_sync(store, PKG, 'app-one')['status'] == 'pending'
    assert Path(path).read_bytes() == original
    monkeypatch.setattr(module, '_write', write)
    assert deliver_replay_sync(store, job, send)['status'] == 'synced'


@pytest.mark.parametrize('missing_af_key_verified', [False, True])
def test_gui_delivery_failure_is_separate_from_success_and_retry_never_calls_adb(
    tmp_path, monkeypatch, missing_af_key_verified,
):
    from gui import APKToolApp
    store = AutomationReportStore(str(tmp_path/'reports'))
    path = store.begin_task(package_name=PKG, appid='app-one', task_gid='task-one')
    app = object.__new__(APKToolApp)
    app._automation_report_store = store; app._automation_report_path = path
    app._automation_current_task_gid = lambda: 'task-one'
    app._automation_current_package_name = lambda: PKG
    app._automation_asana_client = lambda: object()
    app._automation_fields = dict(FIELDS)
    if missing_af_key_verified:
        app._automation_fields.update(归因平台='AppsFlyer', af_key='', _af_key_missing_replay_verified=True)
    app._automation_finish_report = lambda status, code, message: store.finish(path,
        status=status, result_code=code, message=message, data={'fields': app._automation_fields})
    app._automation_write_sheet_outcome_sync = Mock(); app._automation_log = Mock()
    app._safe_after = lambda _, fn, *args: fn(*args)
    app.manual_replay_status_var = Mock(); app._automation_running = False
    app._automation_replay_with_id_rotation_sync = Mock(); app._automation_submit_backend_sync = Mock()
    sender = Mock(side_effect=[TimeoutError('offline'), True])
    monkeypatch.setattr('gui.add_automation_comment_once', sender)
    monkeypatch.setattr('gui.threading.Thread', lambda target, **kw: SimpleNamespace(start=target))
    adb = Mock(side_effect=AssertionError('retry must not touch device'))
    monkeypatch.setattr('gui.get_adb_path', adb)
    app._automation_comment_success(dict(RESULT))
    assert app._replay_sync_job['status'] == 'failed' and store.load(path)['status'] == 'success'
    assert store.load(path)['result_code'] == CODE
    comment = sender.call_args.args[3]
    assert ('af_key为空，聚合回放成功' in comment.splitlines()) is missing_af_key_verified
    before = Path(path).read_bytes()
    app._on_retry_replay_sync()
    assert app._replay_sync_job['status'] == 'synced'
    assert sender.call_args.args[1:] == ('task-one', CODE, comment)
    assert 'Asana已同步' in app.manual_replay_status_var.set.call_args.args[0]
    assert Path(path).read_bytes() == before
    app._automation_write_sheet_outcome_sync.assert_called_once()
    app._automation_replay_with_id_rotation_sync.assert_not_called()
    app._automation_submit_backend_sync.assert_not_called(); adb.assert_not_called()


@pytest.mark.parametrize('code,word', [('SDK_INITIALIZATION_NOT_READY', '625'),
    ('REPLAY_MEDIATION_UNAVAILABLE', 'adMediation=null'), ('REPLAY_NOT_TRIGGERED', '未观察到')])
def test_failure_summary_explains_the_actual_stage(code, word):
    assert word in replay_failure_text({'code': code})
    assert 'No fill' in replay_failure_text({'code': 'REPLAY_TIMEOUT',
        'interstitial': {'last_failure_reason': 'No fill.'}})


def test_gui_cannot_publish_when_no_display_was_verified():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._safe_after = lambda _, fn, *args: fn(*args)
    app._automation_log = Mock(); app._automation_finish_report = Mock()
    app._automation_comment_success({'ok': True, 'interstitial': {'displayed': False}})
    app._automation_finish_report.assert_not_called()


def test_sync_retry_control_is_hidden_after_delivery_instead_of_always_present():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app.manual_replay_status_var = Mock(); app._replay_retry_sync_btn = Mock()
    job = dict(package=PKG, result=RESULT, status='failed')
    app._render_replay_sync_state(job)
    app._replay_retry_sync_btn.pack.assert_called_once()
    app._render_replay_sync_state(dict(job, status='synced'))
    app._replay_retry_sync_btn.pack_forget.assert_called_once()
