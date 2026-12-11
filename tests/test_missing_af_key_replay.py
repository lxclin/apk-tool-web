import threading
from unittest.mock import Mock, patch

import pytest

from automation_adaptation import validate_backend_fields, submit_backend_via_api, build_backend_submission_payload
from automation_adaptation import build_aggregation_assessment, format_aggregation_fields

PKG='com.crazywater.puzzlewater'


def fields():
    return {'ok':True,'最终判断':'MAX聚合（强关系证据确认）',
        '初始Activity':'com.example.MainActivity','归因平台':'AppsFlyer','af_key':'',
        'AppLovin SDK Key':'sdk-key','插屏聚合id':'1234567890abcdef',
        '激励视频聚合id':'abcdef1234567890'}


def app_for(result):
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_fields=fields()
    app._automation_stop_event=threading.Event()
    app._automation_precheck_item_id='row'
    app._automation_current_package_name=lambda:PKG
    for name in ('_automation_ensure_clash_vpn_sync','_automation_prepare_replay_id_candidates',
        '_automation_report_event','_automation_save_checkpoint','_automation_fill_asana_sync',
        '_automation_comment_success','_automation_mark_failed','_automation_comment_failure',
        '_automation_comment_review','_safe_after'):
        setattr(app,name,Mock())
    app._automation_submit_backend_sync=Mock(return_value={'ok':True})
    app._automation_confirm_cleanup_after_replay_sync=Mock(return_value=True)
    app._automation_wait_if_paused=Mock(return_value=True)
    app._automation_replay_with_id_rotation_sync=Mock(return_value=result)
    app._automation_handle_replay_environment=Mock(side_effect=lambda r:r.get('code') in {
        'REPLAY_CANCELLED','ADMOB_MODULE_ISOLATION','APP_RUNTIME_INJECTION_FAILED',
        'ADMOB_COMPAT_VERIFIED_REVIEW'})
    for name in ('cp_adapt_api_url_var','cp_adapt_x_token_var','cp_adapt_token_var','cp_adapt_assign_var'):
        setattr(app,name,Mock(get=Mock(return_value='configured')))
    return app


def test_api_exception_is_explicit_and_verified_marker_does_not_bypass_default_gate():
    data=fields()
    assert validate_backend_fields(data,PKG)
    assert validate_backend_fields(data,PKG,allow_missing_af_key=True)==[]
    data['_af_key_missing_replay_verified']=True
    assert validate_backend_fields(data,PKG)


def test_verified_empty_af_success_has_current_explanation_without_opening_submission_gate():
    data = fields()
    data['_af_key_missing_replay_verified'] = True
    assessment = build_aggregation_assessment(data)
    assert assessment['replay_verified_without_af_key'] is True
    assert assessment['auto_submit'] is False
    assert '本轮回放已通过' in assessment['policy']
    assert '再次提交' in assessment['policy']
    text = format_aggregation_fields(data)
    assert '阻断原因：af_key为空' not in text
    assert '自动提交策略:禁止自动提交' not in text
    assert 'AF Key已验证' in text  # Explicitly states this is NOT proven.
    assert '不代表' in text
    assert validate_backend_fields(data, PKG)  # No bypass from a historical marker.
    assert validate_backend_fields(data, PKG, allow_missing_af_key=True) == []


@pytest.mark.parametrize('changes', [{'_af_key_missing_replay_verified': False},
    {'初始Activity': ''}, {'插屏聚合id': '', '激励视频聚合id': ''},
    {'_aggregation_evidence_conflict': 'conflict'}, {'归因平台': 'Singular'},
    {'_runtime_code': 'LOGCAT_READ_FAILED'}])
def test_previous_empty_af_success_does_not_hide_new_field_or_environment_problems(changes):
    data = {**fields(), '_af_key_missing_replay_verified': True, **changes}
    assessment = build_aggregation_assessment(data)
    assert assessment['replay_verified_without_af_key'] is False
    assert '本轮回放已通过' not in assessment['policy']
    assert validate_backend_fields(data,PKG)


@pytest.mark.parametrize('extra',[{'插屏聚合id':'','激励视频聚合id':''},
    {'初始Activity':''},{'_admob_assets_pending_validation':True},
    {'_runtime_code':'LOGCAT_READ_FAILED'},{'_aggregation_evidence_conflict':'conflict'},
    {'归因平台':'Singular'}])
def test_other_missing_fields_or_conflicts_still_block_submission(extra):
    assert validate_backend_fields({**fields(),**extra},PKG,allow_missing_af_key=True)


def test_api_submits_real_empty_key_and_still_requires_cache_and_readback():
    data=fields(); payload=build_backend_submission_payload(data,PKG)
    http=Mock();http.post.return_value.json.return_value={'code':200,'data':payload}
    cache=Mock();cache.json.return_value={'code':200,'message':'success'}
    with patch('automation_adaptation.prepare_protected_backend_write',return_value=(payload,'receipt')), \
         patch('automation_adaptation._get_with_system_ca_retry',return_value=cache) as flush, \
         patch('automation_adaptation.verify_backend_persisted_record',return_value={'ok':True,'record':payload}) as read:
        result=submit_backend_via_api(data,PKG,api_url='https://example.com/cp_adapt/list',
            x_token='x',token='t',allow_missing_af_key=True,session=http,journal=Mock())
    assert result['ok']
    assert not http.post.call_args.kwargs['json']['af_key']
    flush.assert_called_once();read.assert_called_once()


def test_success_requires_real_display_and_runs_submit_before_replay():
    app=app_for({'ok':True,'interstitial':{'displayed':True}})
    order=[]
    def submit():
        assert app._automation_missing_af_key_trial_package==PKG
        order.append('submit');return {'ok':True}
    app._automation_submit_backend_sync.side_effect=submit
    app._automation_replay_with_id_rotation_sync.side_effect=lambda:order.append('replay') or {'ok':True,'interstitial':{'displayed':True}}
    assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is True
    assert order==['submit','replay']
    assert app._automation_fields['_af_key_missing_replay_verified'] is True
    assert app._automation_fields['af_key']==''
    app._automation_comment_success.assert_called_once()
    assert app._automation_missing_af_key_trial_package==''


@pytest.mark.parametrize(('code', 'expected_state'), [
    ('AGGREGATION_REPLAY_SUCCESS', 'success'),
    ('AGGREGATION_REPLAY_PARTIAL_SUCCESS', 'partial_success'),
])
def test_plain_success_comment_does_not_deduplicate_missing_key_annotation(code, expected_state):
    from automation_adaptation import add_automation_comment_once
    from daily_summary import DailyComment, classify_task_comments

    client = Mock()
    marker = f'【APK Tool 自动化适配：{code}】'
    plain_comment = {'text': marker + '\n聚合适配完成'}
    client.stories.get_stories_for_task.return_value = [plain_comment]
    note = 'af_key为空，聚合回放成功'

    assert add_automation_comment_once(client, 'task', code, note) is True
    annotated_comment = client.stories.create_comment.call_args.args[1]
    assert annotated_comment == marker + '\n' + note
    outcome = classify_task_comments(PKG, [DailyComment(annotated_comment)])
    assert outcome['aggregation_state'] == expected_state
    assert outcome['aggregation_reason'] == ''

    client.stories.get_stories_for_task.return_value = [plain_comment, {'text': annotated_comment}]
    assert add_automation_comment_once(client, 'task', code, note) is False
    client.stories.create_comment.assert_called_once()


def test_candidate_replay_annotation_describes_unverified_source_and_is_deduplicated():
    from af_key_validation import sanitize_detector_key
    from automation_adaptation import add_automation_comment_once, missing_af_key_replay_success_note
    from daily_summary import DailyComment, classify_task_comments

    result = {'ok': True, 'interstitial': {'displayed': True}}
    app = app_for(result)
    app._automation_fields = sanitize_detector_key({**fields(), 'af_key': 'ExampleDeveloperKey'})
    assert app._automation_try_missing_af_key_replay_sync({'code': 'AF_KEY_EMPTY'})
    note = app._automation_fill_asana_sync.call_args.kwargs['terminal_note']
    assert note == missing_af_key_replay_success_note(app._automation_fields)
    assert '候选值未提交' in note and '聚合回放成功' in note
    assert 'ExampleDeveloperKey' not in note

    client = Mock()
    code = 'AGGREGATION_REPLAY_SUCCESS'
    marker = f'【APK Tool 自动化适配：{code}】'
    client.stories.get_stories_for_task.return_value = [
        {'text': marker + '\n' + missing_af_key_replay_success_note(fields())}]
    assert add_automation_comment_once(client, 'task', code, note)
    comment = client.stories.create_comment.call_args.args[1]
    assert classify_task_comments(PKG, [DailyComment(comment)])['aggregation_state'] == 'success'
    client.stories.get_stories_for_task.return_value.append({'text': comment})
    assert not add_automation_comment_once(client, 'task', code, note)


@pytest.mark.parametrize('result',[{'ok':False,'code':'REPLAY_TIMEOUT'},
    {'ok':True,'interstitial':{'loaded':True,'displayed':False}}])
def test_failure_keeps_af_empty_and_preserves_backend_parameters(result):
    app=app_for(result)
    with patch('gui.clear_backend_adaptation_via_api',return_value={'ok':True}) as write:
        assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is False
    assert write.call_args.kwargs['preserve_parameters'] is True
    assert app._automation_comment_failure.call_args.args[0]=='AF_KEY_EMPTY'
    app._automation_comment_success.assert_not_called()
    assert app._automation_missing_af_key_trial_package==''


@pytest.mark.parametrize('code',['REPLAY_CANCELLED','ADMOB_MODULE_ISOLATION',
    'APP_RUNTIME_INJECTION_FAILED','ADMOB_COMPAT_VERIFIED_REVIEW'])
def test_environment_problem_is_not_misreported_as_business_failure(code):
    app=app_for({'ok':False,'code':code,'interstitial':{'displayed':True}})
    with patch('gui.clear_backend_adaptation_via_api') as write:
        assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is False
    write.assert_not_called();app._automation_comment_failure.assert_not_called()
    app._automation_comment_success.assert_not_called()


def test_submit_failure_never_starts_replay():
    app=app_for({'ok':True})
    app._automation_submit_backend_sync.return_value={'ok':False,'code':'BACKEND_READBACK_FAILED'}
    assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is False
    app._automation_replay_with_id_rotation_sync.assert_not_called()


def test_other_detection_failure_does_not_enter_trial():
    app=app_for({'ok':True})
    assert app._automation_try_missing_af_key_replay_sync({'code':'AD_IDS_EMPTY'}) is None
    app._automation_submit_backend_sync.assert_not_called()


def test_exception_revokes_single_package_exception():
    app=app_for({})
    app._automation_replay_with_id_rotation_sync.side_effect=RuntimeError('device query failed')
    assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is False
    app._automation_comment_review.assert_called_once()
    assert app._automation_missing_af_key_trial_package==''


def test_cancel_racing_with_success_does_not_write_success():
    app=app_for({})
    def replay():
        app._automation_stop_event.set()
        return {'ok':True,'interstitial':{'displayed':True}}
    app._automation_replay_with_id_rotation_sync.side_effect=replay
    assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is False
    app._automation_comment_success.assert_not_called()
    app._automation_fill_asana_sync.assert_not_called()
    assert app._automation_missing_af_key_trial_package==''


@pytest.mark.parametrize('bound,allowed',[(PKG,True),('com.other.game',False)])
def test_submission_exception_is_bound_to_one_running_package(bound,allowed):
    from gui import APKToolApp
    app=app_for({})
    app._automation_set_batch_stage=Mock()
    app._automation_missing_af_key_trial_package=bound
    with patch('gui.private_feature_enabled',return_value=True), \
         patch('gui.submit_backend_via_api',return_value={'ok':True}) as submit:
        assert APKToolApp._automation_submit_backend_sync(app)['ok']
    assert submit.call_args.kwargs.get('allow_missing_af_key',False) is allowed


@pytest.mark.parametrize('entry',['batch','resume'])
def test_automatic_and_resume_entry_reach_trial_instead_of_af_failure(entry):
    app=app_for({'ok':True,'interstitial':{'displayed':True}})
    app._automation_context_version=1
    app._automation_prepare_detection_sync=Mock(return_value=fields())
    app._automation_extract_logcat_fields=Mock()
    app._automation_render_fields=Mock()
    app._automation_apply_manifest_attribution_fallback_sync=lambda r:r
    app._automation_enrich_launch_failure_sync=lambda r:r
    app._automation_apply_suspected_white_package_rule_sync=lambda r:r
    with patch('gui.detect_aggregation_with_one_retry',return_value={
        'ok':False,'code':'AF_KEY_EMPTY','fields':fields(),'attempts':2}), \
         patch('gui.PackageRuntimeMonitor'):
        result=(app._automation_process_current_task_sync() if entry=='batch'
                else app._automation_execute_post_detection_sync())
    assert result is True
    app._automation_submit_backend_sync.assert_called_once()
    app._automation_comment_success.assert_called_once()
    app._automation_mark_failed.assert_not_called()


def test_af_trial_does_not_accept_compatibility_display_after_real_multi_id_merge():
    from gui import APKToolApp
    restricted={'ok':False,'code':'ADMOB_COMPAT_VERIFIED_REVIEW',
        'interstitial':{'required':True,'displayed':True},
        'rewarded':{'required':True,'displayed':True}}
    app=app_for(restricted)
    app._automation_context_version=1
    app._automation_replay_id_candidates={'interstitial':['inter-1','inter-2'],'rewarded':['reward-1']}
    app._automation_replay_sync=Mock(return_value=restricted)
    app._automation_replay_with_id_rotation_sync=lambda:APKToolApp._automation_replay_with_id_rotation_sync(app)
    assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is False
    assert app._automation_handle_replay_environment.call_args.args[0]['code']=='ADMOB_COMPAT_VERIFIED_REVIEW'
    app._automation_comment_success.assert_not_called()
    app._automation_comment_failure.assert_not_called()
    app._automation_fill_asana_sync.assert_not_called()


@pytest.mark.parametrize('code',['REPLAY_BUDGET_REVIEW','REPLAY_ROTATION_REVIEW'])
def test_budget_review_is_not_rewritten_as_af_key_failure(code):
    app=app_for({'ok':False,'code':code,'message':'预算已用尽'})
    app._automation_handle_unverified_replay=Mock(return_value=True)
    with patch('gui.clear_backend_adaptation_via_api') as write:
        assert app._automation_try_missing_af_key_replay_sync({'code':'AF_KEY_EMPTY'}) is False
    write.assert_not_called()
    app._automation_comment_failure.assert_not_called()
    app._automation_mark_failed.assert_not_called()
    app._automation_handle_unverified_replay.assert_called_once()
