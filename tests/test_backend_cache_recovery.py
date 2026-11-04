import json
import threading
from unittest.mock import Mock

import pytest
import requests

from automation_adaptation import clear_backend_adaptation_via_api, derive_backend_submit_url
from backend_cache import refresh_cache
from backend_write_guard import BackendWriteJournal
from tests.test_backend_write_guard import Backend, before, URL

NOTE='疑似白包，暂不适配'


def run(backend,journal,**kwargs):
    return clear_backend_adaptation_via_api('com.example',api_url=URL,x_token='secret-x',token='secret-token',
        note=NOTE,session=backend.session,journal=journal,sleep=lambda n:None,readback_delay_seconds=0,**kwargs)


def response(body=None,status=200):
    obj=Mock();obj.json.return_value=body or {'code':200,'message':'success'}
    obj.status_code=status
    if status>=400:obj.raise_for_status.side_effect=requests.HTTPError(response=obj)
    return obj


def refresh(get,**kwargs):
    return refresh_cache(get,url='https://cache.test',headers={},package='com.example',
                         timeout=10,sleep=Mock(),**kwargs)


def test_connection_resets_retry_only_cache_not_backend_write(tmp_path):
    backend=Backend(before());journal=BackendWriteJournal(tmp_path)
    backend.session.get.side_effect=[requests.ConnectionError('connection reset'),requests.Timeout(),response()]
    progress=Mock();result=run(backend,journal,on_progress=progress)
    assert result['ok'] and result['cache_refresh']['attempts']==3
    assert len(backend.writes)==1 and progress.call_count==2
    assert journal.pending_cache(derive_backend_submit_url(URL),'com.example') is None


def test_persistent_cache_failure_still_reads_back_then_resumes_without_write(tmp_path):
    backend=Backend(before(ps='人工备注'));journal=BackendWriteJournal(tmp_path)
    backend.session.get.side_effect=requests.ConnectionError('connection reset')
    result=run(backend,journal,cache_context={'kind':'suspected_white','fields':{'test':'value'},'appid':'app'})
    assert not result['ok'] and result['code']=='BACKEND_CLEAR_CACHE_PENDING'
    assert result['backend_readback_verified'] and result['cache_pending']
    receipt=json.loads(open(result['snapshot_path']).read())
    assert receipt['verified'] and receipt['cache_pending'] and receipt['cache_context']['appid']=='app'
    assert 'secret-token' not in json.dumps(receipt) and 'secret-x' not in json.dumps(receipt)
    backend.session.get.side_effect=None
    result=run(backend,journal)
    assert result['ok'] and result['resumed_cache_only'] and len(backend.writes)==1
    assert backend.record['ps']=='人工备注\n'+NOTE


@pytest.mark.parametrize('change',[{'aggr_chaping_id':'new-id'},{'ps':'人工已更改备注'},{'block_ps':'人工加黑'}])
def test_pending_step_cannot_overwrite_remote_changes(tmp_path,change):
    backend=Backend(before());journal=BackendWriteJournal(tmp_path)
    backend.session.get.side_effect=requests.ConnectionError('reset')
    assert run(backend,journal)['cache_pending']
    backend.record.update(change);calls=backend.session.get.call_count
    result=run(backend,journal)
    assert result['code']=='BACKEND_CLEAR_PENDING_CHANGED' and len(backend.writes)==1
    assert backend.session.get.call_count==calls


def test_failed_readback_is_not_a_verified_cache_only_failure(tmp_path):
    backend=Backend(before());journal=BackendWriteJournal(tmp_path)
    backend.session.get.side_effect=requests.ConnectionError('reset')
    real=backend.session.post.side_effect
    def post(url,**kwargs):
        r=real(url,**kwargs)
        if not url.endswith('/list'):backend.record['ps']='concurrent note'
        return r
    backend.session.post.side_effect=post
    result=run(backend,journal,readback_attempts=1)
    assert result['code']=='BACKEND_CLEAR_READBACK_FAILED' and not result.get('backend_readback_verified')
    receipt=json.loads(open(result['snapshot_path']).read())
    assert not receipt['verified'] and receipt['cache_pending']


@pytest.mark.parametrize('problem',[requests.exceptions.SSLError('certificate'),ValueError('bad json')])
def test_permanent_cache_errors_do_not_loop(problem):
    get=Mock(side_effect=problem)
    assert not refresh(get)['ok'] and get.call_count==1


@pytest.mark.parametrize('status,attempts',[(400,1),(401,1),(403,1),(429,3),(500,3),(503,3)])
def test_only_retryable_http_codes_repeat(status,attempts):
    get=Mock(return_value=response(status=status))
    assert not refresh(get)['ok'] and get.call_count==attempts


def test_stop_during_retry_prevents_another_request():
    stop=threading.Event()
    get=Mock(side_effect=requests.ConnectionError('reset'))
    def progress(_):stop.set()
    result=refresh(get,stop_event=stop,on_progress=progress)
    assert result['cancelled'] and get.call_count==1


def test_newer_submission_supersedes_pending_receipt(tmp_path):
    journal=BackendWriteJournal(tmp_path);backend=Backend(before())
    backend.session.get.side_effect=requests.ConnectionError('reset')
    run(backend,journal)
    journal.prepare(derive_backend_submit_url(URL),before(),before(),owned_note='')
    assert journal.pending_cache(derive_backend_submit_url(URL),'com.example') is None


def test_verified_cache_pending_does_not_stop_batch():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_stop_event=threading.Event();app._automation_batch_active=True
    app._automation_current_package_name=lambda:'com.example'
    app._automation_clear_inferred_backend_sync=Mock(return_value={'ok':False,'cache_pending':True,'backend_readback_verified':True})
    app._safe_after=lambda _,fn,*args:fn(*args)
    app._automation_log=Mock();app._automation_comment_review=Mock();app._automation_fill_asana_sync=Mock()
    app._automation_mark_failed=Mock()
    assert app._automation_complete_suspected_white_package_sync('evidence') is False
    assert not app._automation_stop_event.is_set()
    app._automation_mark_failed.assert_not_called()
    assert app._automation_comment_review.call_args.args[0]=='BACKEND_CLEAR_CACHE_PENDING'


def test_saved_context_resumes_without_detection(tmp_path,monkeypatch):
    from gui import APKToolApp
    import backend_write_guard
    backend=Backend(before());journal=BackendWriteJournal(tmp_path)
    backend.session.get.side_effect=requests.ConnectionError('reset')
    fields={'最终判断':'','初始Activity':'com.example.Main'}
    run(backend,journal,cache_context={'kind':'suspected_white','fields':fields,'appid':'app'})
    monkeypatch.setattr(backend_write_guard,'ROOT',tmp_path)
    app=object.__new__(APKToolApp)
    app.cp_adapt_api_url_var=Mock();app.cp_adapt_api_url_var.get.return_value=URL
    app.cp_adapt_assign_var=Mock();app.cp_adapt_assign_var.get.return_value='rain'
    app._automation_current_package_name=lambda:'com.example';app._automation_current_appid=lambda:'app'
    app._automation_complete_suspected_white_package_sync=Mock(return_value=False)
    app._automation_log=Mock();app._safe_after=lambda _,fn,*args:fn(*args)
    app._automation_prepare_detection_sync=Mock(side_effect=AssertionError('must not re-detect'))
    app._automation_context_version=1
    assert app._automation_process_current_task_sync() is False
    assert app._automation_fields==fields
    app._automation_complete_suspected_white_package_sync.assert_called_once()
    app._automation_current_appid=lambda:'other-app'
    assert app._automation_resume_terminal_cache_sync() is None


def test_unconfirmed_backend_still_stops_white_package_batch():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_stop_event=threading.Event();app._automation_batch_active=True
    app._automation_current_package_name=lambda:'com.example'
    app._automation_clear_inferred_backend_sync=Mock(return_value={'ok':False,'code':'BACKEND_CLEAR_READBACK_FAILED',
                                                                  'cache_pending':True,'backend_readback_verified':False})
    app._safe_after=lambda _,fn,*args:fn(*args)
    app._automation_log=Mock();app._automation_mark_failed=Mock();app._automation_comment_failure=Mock()
    assert app._automation_complete_suspected_white_package_sync('evidence') is False
    assert app._automation_stop_event.is_set()
    app._automation_mark_failed.assert_called_once()


def test_cancel_after_clear_does_not_write_asana():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_stop_event=threading.Event()
    app._automation_current_package_name=lambda:'com.example'
    def cancel(**kwargs):
        app._automation_stop_event.set();return {'ok':False,'code':'AUTOMATION_CANCELLED'}
    app._automation_clear_inferred_backend_sync=cancel
    app._safe_after=lambda _,fn,*args:fn(*args);app._automation_log=Mock()
    app._automation_comment_failure=Mock();app._automation_comment_review=Mock()
    assert app._automation_complete_suspected_white_package_sync('evidence') is False
    app._automation_comment_failure.assert_not_called();app._automation_comment_review.assert_not_called()


def test_corrupt_pending_receipt_stops_before_external_write(tmp_path):
    journal=BackendWriteJournal(tmp_path);folder=journal.folder(derive_backend_submit_url(URL),'com.example')
    folder.mkdir(parents=True);(folder/'broken.json').write_text('[]')
    backend=Backend(before());result=run(backend,journal)
    assert result['code']=='BACKEND_PROTECTION_FAILED' and not backend.writes
