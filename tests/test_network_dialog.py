import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
from network_dialog import network_dialog_match, should_check_network_dialog, probe_network_dialog

PACKAGE = 'com.Lucinda.MagicMahjong'
XML = ('<?xml version="1.0"?><hierarchy><node package="'+PACKAGE+'" text="网络异常"/><node package="'+PACKAGE+'" text="重试"/></hierarchy>').encode()


@pytest.mark.parametrize('text', ['网络异常 重试', '网络连接失败 确定', 'Network error Retry', 'No internet connection Try again', 'Connection failed OK'])
def test_explicit_network_error_and_action(text):
    assert network_dialog_match(text)


@pytest.mark.parametrize('text', ['Network error', 'Retry', 'Interstitial ad load timed out', 'No Fill Network error Retry', '广告加载失败 网络异常 重试', 'Network error book', '网络异常 支付 确定'])
def test_weak_or_ad_error_not_network_blocker(text):
    assert not network_dialog_match(text)


def fake_runner(*, xml=XML, ocr='Network error\nRetry', focused=True, changing=False):
    count = {'focus':0}
    def run(args, **kwargs):
        assert 0 < kwargs['timeout'] <= 3
        if 'dumpsys' in args:
            count['focus'] += 1
            pkg = PACKAGE if focused and (not changing or count['focus'] < 2) else 'com.other'
            out = f'mCurrentFocus=Window{{ab u0 {pkg}/.WelcomeActivity}}'.encode()
        elif 'uiautomator' in args:
            out = xml
        elif 'screencap' in args:
            out = b'png'
        elif '--list-langs' in args:
            out = b'List of available languages:\neng\nchi_sim\n'
        else:
            assert kwargs['input'] == b'png'
            out = ocr.encode()
        return SimpleNamespace(returncode=0, stdout=out)
    return run


def test_two_ui_snapshots_confirm_and_save_evidence_without_ocr(tmp_path):
    with patch('network_dialog.shutil.which') as engine:
        result = probe_network_dialog('adb', PACKAGE, tmp_path, runner=fake_runner(), sleep=lambda n:None)
    assert result['confirmed']
    assert len(result['samples']) == 2
    assert all(s['source']=='UI nodes' for s in result['samples'])
    assert json.loads((tmp_path/'evidence.json').read_text())['package'] == PACKAGE
    engine.assert_not_called()


def test_custom_drawn_dialog_uses_ocr_as_fallback(tmp_path):
    with patch('network_dialog.shutil.which', return_value='tesseract'):
        result = probe_network_dialog('adb', PACKAGE, tmp_path, runner=fake_runner(xml=b'<empty/>'), sleep=lambda n:None)
    assert result['confirmed']
    assert all(s['source']=='OCR' for s in result['samples'])
    assert (tmp_path/'sample_1.png').read_bytes() == b'png'


@pytest.mark.parametrize('focused,changing', [(False,False),(True,True)])
def test_other_package_or_changed_focus_cannot_confirm(tmp_path, focused, changing):
    result = probe_network_dialog('adb', PACKAGE, tmp_path, runner=fake_runner(focused=focused, changing=changing), sleep=lambda n:None)
    assert not result['confirmed']
    assert not (tmp_path/'evidence.json').exists()


def test_single_transient_dialog_cannot_confirm(tmp_path):
    runner = fake_runner()
    calls = {'ui':0}
    def run(args, **kwargs):
        if 'uiautomator' in args:
            calls['ui'] += 1
            if calls['ui'] == 2:
                return SimpleNamespace(returncode=0, stdout=XML.replace('网络异常'.encode(), '欢迎进入游戏，选择关卡即可开始'.encode()))
        return runner(args, **kwargs)
    with patch('network_dialog.shutil.which', return_value=None):
        result = probe_network_dialog('adb', PACKAGE, tmp_path, runner=run, sleep=lambda n:None)
    assert not result['confirmed']


def test_normal_success_or_first_progress_snapshot_does_not_trigger():
    assert not should_check_network_dialog({'ok':True,'code':'AGGREGATION_REPLAY_SUCCESS','attempts':2})
    assert not should_check_network_dialog({'ok':False,'code':'AGGREGATION_RESULT_INCOMPLETE','attempts':1})
    assert should_check_network_dialog({'ok':False,'code':'AGGREGATION_RESULT_INCOMPLETE','attempts':2})
    assert not should_check_network_dialog({'ok':False,'code':'AGGREGATION_RESULT_INCOMPLETE','attempts':2,'fields':{'_runtime_code':'APP_CRASHED'}})


def test_timeout_unavailable_ocr_or_cancellation_preserves_detection(tmp_path):
    with patch('network_dialog.shutil.which', return_value=None):
        result = probe_network_dialog('adb', PACKAGE, tmp_path, runner=fake_runner(xml=b''), sleep=lambda n:None)
    assert result['status'] == 'ocr_unavailable'
    stop = Mock()
    stop.is_set.return_value = True
    result = probe_network_dialog('adb', PACKAGE, tmp_path, runner=fake_runner(), stop_event=stop)
    assert not result['confirmed']


def test_background_note_preserves_existing_parameters_and_manual_notes():
    from automation_adaptation import prepare_protected_backend_write
    before = {'package_name':PACKAGE,'aggr_platform':'max','aggr_chaping_id':'old-inter','aggr_jilishipin_id':'old-reward','af_key':'old-key','ps':'人工备注','block_ps':None}
    proposed = {k:None for k in before}
    proposed.update(package_name=PACKAGE, ps='网络异常，暂不适配')
    journal = Mock()
    journal.owned_note.return_value = ''
    with patch('automation_adaptation._find_backend_package_record', return_value=before):
        payload,_ = prepare_protected_backend_write(Mock(), api_url='http://example.com/admin/gd_web/overseas/cp_adapt/list', headers={}, payload=proposed, timeout_seconds=10, journal=journal, terminal_note='网络异常，暂不适配', preserve_parameters=True)
    assert payload['aggr_chaping_id'] == 'old-inter'
    assert payload['af_key'] == 'old-key'
    assert '人工备注' in payload['ps']
    assert '网络异常，暂不适配' in payload['ps']


def test_network_terminal_restores_asana_status():
    from auto_asana.main import classify_precheck_workflow_stages
    result = classify_precheck_workflow_stages([{'text':'【APK Tool 自动化适配：NETWORK_BLOCKING_DIALOG】\n网络异常，暂不适配','resource_subtype':'comment_added'}])
    assert result.workflow_status == '网络异常，暂不适配'
    assert result.final_business_status == '网络异常，暂不适配'


def terminal_app():
    stop = Mock()
    stop.is_set.return_value = False
    app = SimpleNamespace(_automation_stop_event=stop,
        _automation_fields={'_network_blocking_dialog':{'confirmed':True,'package':PACKAGE,'evidence_path':'/tmp/evidence.json'}},
        _automation_current_package_name=lambda:PACKAGE,
        _automation_mark_failed=Mock(), _automation_comment_failure=Mock(),
        _automation_fill_asana_sync=Mock(), _automation_comment_business_outcome=Mock(),
        _automation_write_sheet_outcome_sync=Mock(), _safe_after=Mock(),
        _automation_set_status=Mock(), _automation_precheck_item_id='')
    for key in ['cp_adapt_api_url_var','cp_adapt_x_token_var','cp_adapt_token_var','cp_adapt_assign_var']:
        setattr(app,key,Mock())
        getattr(app,key).get.return_value = 'configured'
    return app


def test_backend_failure_never_records_network_terminal_success():
    from gui import APKToolApp
    app = terminal_app()
    with patch('gui.clear_backend_adaptation_via_api', return_value={'ok':False,'code':'BACKEND_PROTECTION_FAILED','message':'not found'}):
        APKToolApp._automation_complete_network_dialog_sync(app)
    app._automation_comment_business_outcome.assert_not_called()
    app._automation_write_sheet_outcome_sync.assert_not_called()
    app._automation_mark_failed.assert_called_once()


def test_backend_verified_note_then_records_business_terminal():
    from gui import APKToolApp
    app = terminal_app()
    with patch('gui.clear_backend_adaptation_via_api', return_value={'ok':True}) as submit:
        APKToolApp._automation_complete_network_dialog_sync(app)
    assert submit.call_args.kwargs['preserve_parameters'] is True
    assert submit.call_args.kwargs['note'] == '网络异常，暂不适配'
    assert app._automation_comment_business_outcome.call_args.args[0] == 'NETWORK_BLOCKING_DIALOG'
    app._automation_fill_asana_sync.assert_called_once()
    assert app._automation_task_outcome == 'not_adapted'


def test_confirmed_blocker_prevents_other_terminal_or_auto_submit():
    from automation_adaptation import detection_field_issue,is_suspected_white_package,empty_aggregation_download_note,build_aggregation_assessment
    fields={'_network_blocking_dialog':{'confirmed':True},'_google_play_installs':10000}
    assert detection_field_issue(fields)[0] == 'NETWORK_BLOCKING_DIALOG'
    assert not is_suspected_white_package(fields)
    assert build_aggregation_assessment(fields)['auto_submit'] is False
    fields['_google_play_installs']=1000000
    assert empty_aggregation_download_note(fields) == ''


def test_single_task_ui_check_is_not_repeated_and_success_has_no_probe():
    from gui import APKToolApp
    app = SimpleNamespace(_automation_report_path='run.json',_network_dialog_checked_for='run.json')
    # Runtime exit and successful extraction return before download/UI work.
    with patch('gui.probe_network_dialog') as probe:
        result=APKToolApp._automation_apply_suspected_white_package_rule_sync(app, {'ok':True,'fields':{'ok':False}})
    probe.assert_not_called()
