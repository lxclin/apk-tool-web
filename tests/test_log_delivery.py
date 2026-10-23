from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import threading
from unittest.mock import patch

import pytest
import requests

from automation_report import AutomationReportStore
from log_receiver import ReceiverStore, create_server, receiver_token
from log_transport import build_bundle, decode_bundle, validate_bundle, redact_text
from log_upload import LogUploadManager, check_receiver, validate_config
from app_paths import app_data_dir

TOKEN = 'a'*40
CLIENT = 'b'*32


def make_report(tmp_path, *, status='success', raw=True):
    store = AutomationReportStore(str(tmp_path/'automation_reports'))
    path = Path(store.begin_task(package_name='com.example.game'))
    store.finish(str(path), status=status, result_code='TEST', message='finished', data={'fields':{
        '最终判断':'MAX聚合', '激励视频聚合id':'1234567890abcdef',
        'SDK Key':'sdk-diagnostic-key', 'access_token':'never-upload-this', 'debug':'operator-secret-123'}})
    if raw:
        log = tmp_path/'automation_logs'/path.parent.name/(path.stem+'.logcat.log')
        log.parent.mkdir(parents=True)
        log.write_text('AppLovinSdk: Mediation Provider: max\nAuthorization: Bearer private-value\noperator-secret-123\n')
    return path


def pack(path):
    return build_bundle(path, path.parent.parent, client_id=CLIENT, client_name='test-machine', secrets=['operator-secret-123'])


@pytest.fixture
def receiver(tmp_path):
    store = ReceiverStore(tmp_path/'received')
    server = create_server(('127.0.0.1', 0), store, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', store
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_bundle_preserves_diagnostic_ids_and_redacts_credentials(tmp_path):
    path = make_report(tmp_path)
    (tmp_path/'gui_settings.json').write_text('account-private-file')
    decoded = decode_bundle(pack(path))
    assert decoded['report']['fields']['激励视频聚合id'] == '1234567890abcdef'
    assert decoded['report']['fields']['SDK Key'] == 'sdk-diagnostic-key'
    text = json.dumps(decoded)
    for value in ('never-upload-this', 'operator-secret-123', 'private-value', 'account-private-file'):
        assert value not in text
    assert decoded['log_status'] == 'complete'


def test_missing_and_partial_log_are_explicit_not_successfully_complete(tmp_path):
    path = make_report(tmp_path, raw=False)
    assert decode_bundle(pack(path))['log_status'] == 'missing'
    partial = tmp_path/'automation_logs'/path.parent.name/(path.stem+'.logcat.log.partial')
    partial.parent.mkdir(parents=True)
    partial.write_text('partial log')
    assert decode_bundle(pack(path))['log_status'] == 'partial'


def test_size_limited_archive_marked_partial_even_with_final_filename(tmp_path):
    path = make_report(tmp_path)
    report = json.loads(path.read_text())
    report['events'].append({'stage':'raw_log_archive_finished', 'data':{'details':{'status':'size_limit_reached'}}})
    path.write_text(json.dumps(report))
    assert decode_bundle(pack(path))['log_status'] == 'partial'


def test_recovered_log_with_gap_stays_partial(tmp_path):
    path = make_report(tmp_path)
    report = json.loads(path.read_text())
    report['events'].append({'stage': 'raw_log_archive_finished',
                            'data': {'details': {'status': 'stopped', 'had_interruptions': True}}})
    path.write_text(json.dumps(report))
    assert decode_bundle(pack(path))['log_status'] == 'partial'


def test_report_path_escape_and_symlink_rejected(tmp_path):
    path = make_report(tmp_path)
    with pytest.raises(ValueError):
        build_bundle(path, tmp_path/'other', client_id=CLIENT, client_name='x')
    link = path.with_name('link.json')
    link.symlink_to(path)
    with pytest.raises(ValueError):
        pack(link)


@pytest.mark.parametrize('field,value', [('client_id','../../bad'),('client_name','x'*65)])
def test_invalid_identity_rejected(tmp_path, field, value):
    bundle = decode_bundle(pack(make_report(tmp_path)))
    bundle[field] = value
    with pytest.raises(ValueError):
        validate_bundle(bundle)


def test_gzip_truncation_bomb_and_concatenation_rejected(tmp_path):
    body = pack(make_report(tmp_path))
    for data in (body[:-3], body+body):
        with pytest.raises(ValueError):
            decode_bundle(data)
    with patch('log_transport.MAX_BODY', 1024):
        with pytest.raises(ValueError):
            decode_bundle(gzip.compress(b'x'*10000))


def test_receiver_token_stable_and_private_permissions(tmp_path):
    token = receiver_token(tmp_path)
    assert len(token) >= 32
    assert receiver_token(tmp_path) == token
    assert os.stat(tmp_path/'access_token.txt').st_mode & 0o777 == 0o600


def test_health_and_unauthorized_upload(receiver, tmp_path):
    url, store = receiver
    assert '连接成功' in check_receiver(url, TOKEN)
    response = requests.post(url+'/api/logs/v1/runs', data=pack(make_report(tmp_path)), headers={
        'X-Log-Token':'wrong', 'Content-Encoding':'gzip'}, timeout=3)
    assert response.status_code == 401
    assert store.received == 0


def test_receiver_deduplicates_and_conflict_never_overwrites(receiver, tmp_path):
    url, store = receiver
    data = pack(make_report(tmp_path))
    headers = {'X-Log-Token':TOKEN, 'Content-Encoding':'gzip'}
    first = requests.post(url+'/api/logs/v1/runs', data=data, headers=headers, timeout=3)
    second = requests.post(url+'/api/logs/v1/runs', data=data, headers=headers, timeout=3)
    assert first.status_code == second.status_code == 200
    assert second.json()['duplicate']
    bundle = decode_bundle(data)
    bundle['report']['package_name'] = 'com.other.game'
    conflict = requests.post(url+'/api/logs/v1/runs', data=gzip.compress(json.dumps(bundle).encode()), headers=headers, timeout=3)
    assert conflict.status_code == 409
    assert store.received == 1 and store.duplicates == 1
    assert len(list(store.directory.glob('*/*/report.json'))) == 1


def test_offline_queue_survives_restart_and_then_delivers(receiver, tmp_path):
    url, store = receiver
    path = make_report(tmp_path)
    manager = LogUploadManager(tmp_path, path.parent.parent, secret_supplier=lambda:['operator-secret-123'])
    manager.configure(enabled=True, url=url, token=TOKEN, client_name='qa-mac')
    assert manager.enqueue(path)
    original_id = manager.config['client_id']
    with patch.object(requests.Session, 'post', side_effect=requests.ConnectionError('offline')):
        manager.process_once()
    assert manager.status()['pending'] == 1
    assert list(manager.spool.glob('*.gz'))
    restored = LogUploadManager(tmp_path, path.parent.parent, secret_supplier=lambda:['operator-secret-123'])
    assert restored.config['client_id'] == original_id
    restored.retry_now()
    restored.process_once()
    assert restored.status()['pending'] == 0
    assert store.received == 1
    received = json.loads(next(store.directory.glob('*/*/report.json')).read_text())
    assert received['fields']['access_token'] == '[REDACTED]'
    assert restored.enqueue(path)
    restored.process_once()
    assert store.received == 1


def test_lost_ack_retry_does_not_create_second_copy(receiver, tmp_path):
    url, store = receiver
    path = make_report(tmp_path)
    manager = LogUploadManager(tmp_path, path.parent.parent)
    manager.configure(enabled=True, url=url, token=TOKEN, client_name='qa')
    manager.enqueue(path)
    real_post = requests.Session.post
    def lose_ack(session, *args, **kwargs):
        response = real_post(session, *args, **kwargs)
        response.close()
        raise requests.ConnectionError('ack lost after save')
    with patch.object(requests.Session, 'post', lose_ack):
        manager.process_once()
    assert store.received == 1
    assert manager.status()['pending'] == 1
    manager.retry_now()
    manager.process_once()
    assert store.received == 1 and store.duplicates == 1
    assert manager.status()['pending'] == 0


def test_disabled_never_enqueues_or_uploads(tmp_path):
    path = make_report(tmp_path)
    manager = LogUploadManager(tmp_path, path.parent.parent)
    assert not manager.enqueue(path)
    with patch.object(requests.Session, 'post') as post:
        manager.process_once()
    post.assert_not_called()
    assert not manager.spool.exists()


def test_disable_during_preparation_prevents_sending(receiver, tmp_path):
    url, store = receiver
    path = make_report(tmp_path)
    manager = LogUploadManager(tmp_path, path.parent.parent)
    manager.configure(enabled=True, url=url, token=TOKEN, client_name='qa')
    manager.enqueue(path)
    prepare = manager._prepare
    def disable(config):
        prepare(config)
        manager.configure(enabled=False, url=url, token=TOKEN, client_name='qa')
    with patch.object(manager, '_prepare', side_effect=disable):
        manager.process_once()
    assert store.received == 0
    assert manager.status()['pending'] == 1


def test_wrong_key_preserves_queue_and_configuration_fix_retries(receiver, tmp_path):
    url, store = receiver
    path = make_report(tmp_path)
    manager = LogUploadManager(tmp_path, path.parent.parent)
    manager.configure(enabled=True, url=url, token='wrong'*10, client_name='qa')
    manager.enqueue(path)
    manager.process_once()
    assert store.received == 0
    assert manager.status()['pending'] == 1
    manager.configure(enabled=True, url=url, token=TOKEN, client_name='qa')
    manager.process_once()
    assert store.received == 1
    assert manager.status()['pending'] == 0


def test_rejected_and_backoff_items_do_not_starve_ready_upload(receiver, tmp_path):
    import time
    url, store = receiver
    path = make_report(tmp_path)
    report = json.loads(path.read_text())
    report['report_id'] = 'f'*12
    renamed = path.with_name(path.name.replace(path.stem.rsplit('_', 1)[1], 'f'*12))
    path.rename(renamed)
    renamed.write_text(json.dumps(report))
    manager = LogUploadManager(tmp_path, renamed.parent.parent)
    manager.configure(enabled=True, url=url, token=TOKEN, client_name='qa')
    manager.enqueue(renamed)
    for i in range(12):
        (manager.spool/(f'{i:012x}'+'.rejected.gz')).write_bytes(b'rejected')
    for i in range(12, 24):
        (manager.spool/(f'{i:012x}'+'.gz')).write_bytes(b'waiting')
        (manager.spool/(f'{i:012x}'+'.retry.json')).write_text(json.dumps({'next_retry':time.time()+3600}))
    manager.process_once()
    assert store.received == 1
    assert manager.status()['pending'] == 12


def test_client_dialog_open_does_not_enable_or_send(tmp_path):
    import gc
    import tkinter as tk
    from unittest.mock import MagicMock
    from gui import APKToolApp
    root = tk.Tk()
    root.withdraw()
    try:
        app = object.__new__(APKToolApp)
        app.root = root
        app._log_uploader = LogUploadManager(tmp_path, tmp_path/'automation_reports')
        app._safe_after = MagicMock()
        app._show_log_upload_dialog()
        dialogs = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
        assert len(dialogs) == 1 and dialogs[0].title() == '日志共享'
        assert app._log_uploader.thread is None
        assert not app._log_uploader.config_path.exists()
    finally:
        root.destroy()
        del app
        gc.collect()


def test_receiver_window_controls_and_local_storage(tmp_path):
    import gc
    import tkinter as tk
    from unittest.mock import MagicMock
    from log_receiver_app import ReceiverApp
    root = tk.Tk()
    root.withdraw()
    try:
        app = ReceiverApp(root)
        app.folder.set(str(tmp_path/'receiver'))
        with patch('log_receiver_app.create_server', return_value=MagicMock()), patch('log_receiver_app.local_address', return_value='192.168.1.20'):
            app.start()
        assert app.address.get() == 'http://192.168.1.20:8766'
        assert str(app.folder_entry.cget('state')) == 'disabled'
        assert len(app.token) >= 32
        app.stop()
        assert str(app.folder_entry.cget('state')) == 'normal'
        app.close()
    except BaseException:
        root.destroy()
        raise
    finally:
        del app
        gc.collect()


def test_capacity_rejects_without_deleting_local_evidence(tmp_path):
    path = make_report(tmp_path)
    store = ReceiverStore(tmp_path/'received', max_bytes=1)
    with pytest.raises(OSError):
        store.save(decode_bundle(pack(path)))
    manager = LogUploadManager(tmp_path, path.parent.parent)
    manager.configure(enabled=True, url='http://127.0.0.1:8766', token=TOKEN, client_name='qa')
    manager.spool.mkdir()
    with patch('log_upload.MAX_QUEUE_BYTES', 0):
        assert not manager.enqueue(path)
    assert path.exists()


@pytest.mark.parametrize('url', ['ftp://192.168.1.2', 'http://user:pass@host', 'http://host/path', 'http://host?q=secret', 'http://host:bad'])
def test_bad_receiver_address_rejected(url):
    with pytest.raises(ValueError):
        validate_config(url, TOKEN, 'qa')


def test_packaged_data_outside_app_and_source_paths_preserved(monkeypatch):
    monkeypatch.setattr('sys.frozen', True, raising=False)
    monkeypatch.setattr('sys.platform', 'darwin')
    assert app_data_dir() == Path.home()/'Library/Application Support/APK Tool'
    monkeypatch.setattr('sys.frozen', False)
    assert app_data_dir() == Path(__file__).resolve().parents[1]


def test_recover_interrupted_since_opt_in(tmp_path):
    path = make_report(tmp_path, status='interrupted')
    report = json.loads(path.read_text())
    report['result_code'] = 'AUTOMATION_INTERRUPTED'
    path.write_text(json.dumps(report))
    manager = LogUploadManager(tmp_path, path.parent.parent)
    manager.configure(enabled=True, url='http://127.0.0.1:8766', token=TOKEN, client_name='qa')
    manager.config['enabled_since'] = (datetime.now(timezone.utc)-timedelta(days=1)).isoformat()
    manager._recover_interrupted()
    assert manager.status()['pending'] == 1


def test_gui_report_finish_enqueues_after_archive_and_final_report(tmp_path):
    from gui import APKToolApp
    from unittest.mock import MagicMock
    app = object.__new__(APKToolApp)
    path = make_report(tmp_path, status='failed')
    report = json.loads(path.read_text())
    report['status'] = 'running'
    path.write_text(json.dumps(report))
    app._automation_report_path = str(path)
    app._automation_report_store = AutomationReportStore(str(path.parent.parent))
    app._automation_fields = {'最终判断':'MAX聚合'}
    app._automation_stop_log_archive = MagicMock()
    app._safe_after = MagicMock()
    app._automation_log = MagicMock()
    app._log_uploader = MagicMock()
    def verify(target):
        assert json.loads(Path(target).read_text())['status'] == 'failed'
        app._automation_stop_log_archive.assert_called_once()
    app._log_uploader.enqueue.side_effect = verify
    app._automation_finish_report('failed', 'REPLAY_TIMEOUT', 'timeout')
    app._log_uploader.enqueue.assert_called_once_with(str(path))
    report = json.loads(path.read_text())
    report['status'] = 'running'
    path.write_text(json.dumps(report))
    app._log_uploader.enqueue.side_effect = RuntimeError('transport failure')
    app._automation_finish_report('failed', 'REPLAY_TIMEOUT', 'timeout')
    assert json.loads(path.read_text())['status'] == 'failed'
    assert '入队失败' in app._safe_after.call_args.args[2]
