"""Partial backend application is verified independently from response echoes."""
from unittest.mock import Mock, patch
from types import SimpleNamespace
import threading

import pytest
import requests

from automation_adaptation import submit_precheck_blacklist_via_api, PRECHECK_BLACKLIST_REASONS

PKG='com.example.partial'
REASON=PRECHECK_BLACKLIST_REASONS['IAP_ONLY']
BEFORE={'package_name':PKG,'a2_open':True,'block_ps':None,'ps':'人工备注',
        'aggr_platform':'max','aggr_chaping_id':'old-inter','aggr_jilishipin_id':'old-reward','af_key':'old-key'}
AFTER={**BEFORE,'a2_open':False,'block_ps':REASON}


def response(body):
    r=Mock();r.json.return_value=body;return r


def listed(record):
    return response({'code':200,'data':{'data':[record] if record else [],'total':1 if record else 0}})


def run(echo=None, records=None, cache=None):
    records=records or [AFTER]
    session=Mock()
    seq=[listed(BEFORE),response(echo if echo is not None else {'code':200,'data':AFTER})]
    seq.extend(x if isinstance(x,Exception) else listed(x) for x in records)
    if (isinstance(records[-1], dict) and records[-1].get('a2_open') is False
            and not records[-1].get('block_ps')):
        # Legacy partial-backend fixture: even the bounded edit-form repair
        # is rejected. A2 remains applied; the business result stays partial.
        seq.extend([response({'code':400}), *[listed(records[-1]) for _ in records]])
    session.post.side_effect=seq
    session.get.side_effect=cache if isinstance(cache,Exception) else None
    session.get.return_value=cache or response({'code':200,'message':'success'})
    r=submit_precheck_blacklist_via_api({'code':'IAP_ONLY','package_name':PKG},
        api_url='https://backend.test/cp_adapt/list',x_token='x',token='t',session=session,
        readback_attempts=len(records),readback_delay_seconds=0)
    return r,session


@pytest.mark.parametrize('echo',[{'code':200},{'code':200,'data':None},{'code':200,'data':[]},
                                 {'code':200,'data':{'block_ps':None}}, {'code':200,'data':{'block_ps':'wrong'}}])
def test_incomplete_echo_still_refreshes_and_verifies_authoritative_list(echo):
    r,s=run(echo)
    assert r['ok'] and r['a2_disable_verified'] and r['reason_verified'] and r['cache_refresh_verified']
    assert r['pending_steps']==[] and not r['partial_applied']
    assert s.post.call_count==3;s.get.assert_called_once()


def test_actual_a2_disabled_reason_missing_is_partial_not_total_rejection():
    r,s=run({'code':200,'data':{'a2_open':False}},[{**AFTER,'block_ps':None}])
    assert not r['ok'] and r['code']=='PRECHECK_BLACKLIST_PARTIAL'
    assert r['a2_disable_verified'] and not r['reason_verified']
    assert r['cache_refresh_verified'] and r['pending_steps']==['block_reason']
    assert 'A2 已关闭' in r['message'] and '部分生效' in r['message']
    payload=s.post.call_args_list[1].kwargs['json']
    for key in ['ps','af_key','aggr_platform','aggr_chaping_id','aggr_jilishipin_id']:
        assert payload[key]==BEFORE[key]
    assert len([c for c in s.post.call_args_list if c.args[0].endswith('/s10_package_info')])==2
    assert 'a2_open' not in s.post.call_args_list[3].kwargs['json']


@pytest.mark.parametrize('failure',[requests.Timeout(),requests.ConnectionError(),response({'code':500}),response({'code':200,'message':'failed'})])
def test_cache_failure_cannot_skip_a2_and_reason_readback(failure):
    r,s=run(cache=failure)
    assert not r['ok'] and r['code']=='PRECHECK_BLACKLIST_PARTIAL'
    assert r['a2_disable_verified'] and r['reason_verified'] and not r['cache_refresh_verified']
    assert r['pending_steps']==['cache_refresh'] and r['cache_error_code'].startswith('PRECHECK_BLACKLIST_CACHE_')
    assert s.post.call_count==3


def test_full_echo_does_not_prove_saved_state():
    r,s=run(records=[BEFORE])
    assert not r['ok'] and not r['a2_disable_verified'] and not r['reason_verified']
    assert r['code']=='PRECHECK_BLACKLIST_READBACK_FAILED'
    assert r['pending_steps']==['a2_disable','block_reason']


@pytest.mark.parametrize('submit_error',[requests.Timeout(),requests.ConnectionError()])
def test_ambiguous_submit_reads_actual_state_without_repeating_write(submit_error):
    session=Mock();session.post.side_effect=[listed(BEFORE),submit_error,listed(AFTER)]
    session.get.return_value=response({'code':200,'message':'success'})
    r=submit_precheck_blacklist_via_api({'code':'IAP_ONLY','package_name':PKG},
        api_url='https://backend.test/cp_adapt/list',x_token='x',token='t',session=session,readback_attempts=1)
    assert r['ok'] and r['readback_status']=='verified' and r['cache_refresh_verified']
    assert session.post.call_count==3
    assert r['submit_status'] in ['timeout','unconfirmed']


def test_explicit_rejection_is_verified_but_does_not_flush_without_applied_fields():
    r,s=run({'code':400,'message':'rejected'},[BEFORE])
    assert r['code']=='PRECHECK_BLACKLIST_SUBMIT_REJECTED' and not r['partial_applied']
    assert s.post.call_count==3;s.get.assert_not_called()


def test_later_failed_read_preserves_observed_a2_but_not_completion():
    r,s=run(records=[{**AFTER,'block_ps':None},requests.Timeout()])
    assert not r['ok'] and r['a2_disable_verified']
    assert r['readback_status']=='unavailable' and 'readback' in r['pending_steps']
    assert '最近一次成功读取' in r['message']


def test_latest_successful_read_replaces_old_a2_observation():
    r,s=run(records=[{**AFTER,'block_ps':None},BEFORE])
    assert not r['ok'] and not r['a2_disable_verified']


def test_asana_partial_comment_separates_each_verified_step():
    from auto_asana.main import build_precheck_asana_comment, classify_precheck_workflow_stages
    r,_=run(records=[{**AFTER,'block_ps':None}])
    text=build_precheck_asana_comment({'code':'IAP_ONLY','package_name':PKG,'backend_blacklist':r})
    assert 'A2 已关闭' in text and 'Block 原因未确认' in text and '刷新已确认' in text
    stages=classify_precheck_workflow_stages([
        {'resource_subtype':'comment_added','text':text},
        {'resource_subtype':'comment_added','text':'【APK Tool 自动化适配：PRECHECK_BLACKLIST_PARTIAL】\n'+r['message']},
    ])
    assert stages.backend_submission_status=='加黑部分生效待确认'
    assert stages.final_business_status=='已加黑'


def test_gui_partial_result_preserves_business_code_and_finishes_as_review():
    from gui import APKToolApp
    a=object.__new__(APKToolApp);a._automation_current_task_gid=lambda:'task'
    a._automation_asana_client=lambda:Mock();a._automation_comment_review=Mock()
    a._automation_comment_business_outcome=Mock()
    backend,_=run(records=[{**AFTER,'block_ps':None}])
    result={'code':'IAP_ONLY','package_name':PKG,'detail':'应用内购，无广告，加黑','backend_blacklist':backend}
    with patch('gui.add_precheck_comment_once') as comment:
        assert a._automation_complete_precheck_backend_review_sync(result)
    assert a._automation_fields['_precheck_business_code']=='IAP_ONLY'
    assert a._automation_fields['_backend_blacklist_verification']['a2_disable_verified'] is True
    comment.assert_called_once()
    assert a._automation_comment_review.call_args.args[0]=='PRECHECK_BLACKLIST_PARTIAL'
    a._automation_comment_business_outcome.assert_not_called()


@pytest.mark.parametrize('backend',[{}, {'ok':True}])
def test_gui_complete_or_no_backend_result_needs_no_extra_review(backend):
    from gui import APKToolApp
    a=object.__new__(APKToolApp)
    assert not a._automation_complete_precheck_backend_review_sync({'backend_blacklist':backend})


def test_g99_no_package_ignores_legacy_blacklist_sync_for_business_outcome():
    from gui import APKToolApp
    a=object.__new__(APKToolApp)
    a._precheck_task_is_blacklisted=Mock(return_value=False)
    a.precheck_task_tree=Mock();a.precheck_task_tree.item.return_value=('row',PKG,'url','第三方下载待确认')
    a._automation_stop_event=threading.Event()
    a._automation_set_batch_stage=Mock();a._automation_log=Mock();a._safe_after=Mock()
    a._automation_comment_review=Mock();a._automation_comment_business_outcome=Mock()
    a._automation_current_task_gid=lambda:'task';a._automation_asana_client=lambda:Mock()
    backend,_=run(records=[{**AFTER,'block_ps':None}])
    a._submit_precheck_blacklist=lambda result:{**result,'backend_blacklist':backend}
    a._download_third_party_package=Mock(return_value={'ok':False,'code':'THIRD_PARTY_NOT_FOUND'})
    with patch('gui.is_package_installed',return_value=False),patch('gui.add_precheck_comment_once'):
        assert a._automation_prepare_g99_task_sync('row',SimpleNamespace(package_name=PKG),{'is_g99':True}) is False
    a._automation_comment_review.assert_not_called()
    assert a._automation_comment_business_outcome.call_args.args[0]=='ALL_NETWORK_NO_PACKAGE'


def test_structured_report_retains_business_and_backend_step_results():
    from gui import APKToolApp
    a=object.__new__(APKToolApp);a._automation_report_path='current.json'
    a._automation_current_package_name=lambda:PKG;a._automation_report_event=Mock()
    for name in ['cp_adapt_api_url_var','cp_adapt_x_token_var','cp_adapt_token_var','cp_adapt_assign_var']:
        setattr(a,name,Mock());getattr(a,name).get.return_value='configured'
    backend,_=run(records=[{**AFTER,'block_ps':None}])
    with patch('gui.private_feature_enabled',return_value=True),patch('gui.submit_precheck_blacklist_via_api',return_value=backend):
        r=a._submit_precheck_blacklist({'code':'IAP_ONLY','package_name':PKG})
    assert r['backend_blacklist']['code']=='PRECHECK_BLACKLIST_PARTIAL'
    event=a._automation_report_event.call_args
    assert event.args[0]=='precheck_backend_verification'
    assert event.kwargs['details']['business_code']=='IAP_ONLY'
    assert event.kwargs['details']['pending_steps']==['block_reason']
