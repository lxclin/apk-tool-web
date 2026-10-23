from types import SimpleNamespace
from unittest.mock import Mock, patch
import threading

import pytest

from auto_asana.main import build_precheck_asana_comment, classify_precheck_workflow_status
from workflow_engine import needs_precheck_backend_submission, precheck_comment_result, precheck_task_status


@pytest.mark.parametrize('text', ['Log in\nGoogle\nTry another method', 'Sign in using Google',
                                'Google登录', 'Continue with Google'])
def test_google_review_handles_provider_and_heading_variations(text):
    from workflow_engine import google_login_screen
    assert google_login_screen(text)


@pytest.mark.parametrize('text', ['Google Play Services unavailable', 'Reward ads Google', 'Sign in to email'])
def test_google_provider_or_login_alone_is_not_a_login_gate(text):
    from workflow_engine import google_login_screen
    assert not google_login_screen(text)


@pytest.mark.parametrize('code', ['GOOGLE_LOGIN_REQUIRED', 'GOOGLE_LOGIN_REVIEW'])
def test_legacy_and_new_login_results_produce_real_asana_review_comments(code):
    result = {'package_name': 'com.meta.inno.sticker', 'launch_result': {
        'ok': False, 'code': code, 'message': 'Google sign-in', 'summary': 'Continue with Google',
    }}
    assert not needs_precheck_backend_submission({'code': code})
    comment = build_precheck_asana_comment(precheck_comment_result(result))
    assert '【APK Tool 页面预检：GOOGLE_LOGIN_REVIEW】' in comment
    assert '人工' in comment
    assert '加黑' not in comment
    assert precheck_task_status(result) == 'Google登录待人工确认'
    assert classify_precheck_workflow_status([{'text': comment}])[0] == 'Google登录待人工确认'


@pytest.mark.parametrize('via_launch', [False, True])
def test_web_login_result_writes_asana_without_backend_calls(monkeypatch, via_launch):
    import web_precheck
    code = 'HAS_ADS' if via_launch else 'GOOGLE_LOGIN_REQUIRED'
    monkeypatch.setattr(web_precheck, 'run_google_play_precheck', lambda *a, **k: {
        'code': code, 'package_name': 'com.example.game', 'continue_adaptation': via_launch,
    })
    monkeypatch.setattr(web_precheck, 'install_google_play_app', lambda *a, **k: {'ok': True, 'code': 'INSTALLED'})
    monkeypatch.setattr(web_precheck, 'run_app_launch_precheck', lambda *a, **k: {
        'ok': False, 'code': 'GOOGLE_LOGIN_REQUIRED', 'message': 'Google 登录页',
    })
    backend = Mock()
    monkeypatch.setattr(web_precheck, 'submit_precheck_blacklist_via_api', backend)
    monkeypatch.setattr(web_precheck, 'build_asana_client', lambda _: object())
    comments = []
    monkeypatch.setattr(web_precheck, 'add_precheck_comment_once',
                        lambda client, task, result: comments.append(build_precheck_asana_comment(result)) or True)
    result = web_precheck.run_web_precheck('com.example.game', auto_install=via_launch,
                                          launch_check=via_launch, task_gid='task', asana_pat='test')
    backend.assert_not_called()
    assert result['code'] == 'GOOGLE_LOGIN_REVIEW'
    assert result['asana_comment']['created']
    assert len(comments) == 1 and 'GOOGLE_LOGIN_REVIEW' in comments[0]


@pytest.mark.parametrize('source', ['UI nodes', 'OCR'])
def test_empty_parameter_dialog_probe_detects_login_without_requiring_guest_wording(tmp_path, source):
    from network_dialog import probe_network_dialog
    package = 'com.example.game'
    def run(args, **kwargs):
        if 'dumpsys' in args:
            output = f'mCurrentFocus=Window{{ab u0 {package}/.LoginActivity}}'.encode()
        elif 'uiautomator' in args:
            output = (f'<?xml version="1.0"?><hierarchy><node package="{package}" '
                      'text="Continue with Google"/><node package="'+package+'" '
                      'text="Start without account - unfamiliar wording"/></hierarchy>').encode() if source == 'UI nodes' else b'<empty/>'
        elif 'screencap' in args:
            output = b'png'
        elif '--list-langs' in args:
            output = b'eng\n'
        else:
            output = b'Continue with Google\nStart without account - unfamiliar wording'
        return SimpleNamespace(returncode=0, stdout=output)
    with patch('network_dialog.shutil.which', return_value='tesseract'):
        result = probe_network_dialog('adb', package, tmp_path, runner=run, sleep=lambda _: None)
    assert result['status'] == 'google_login_review'
    assert result['source'] == source
    assert not result['confirmed']


def test_empty_detection_login_review_stops_before_download_rules_or_backend_writes():
    from gui import APKToolApp
    from automation_adaptation import (is_suspected_white_package, empty_aggregation_download_note,
                                       non_game_empty_backend_note, validate_backend_fields)
    app = SimpleNamespace(_automation_stop_event=threading.Event(), _automation_report_path='test-report',
                          _automation_current_package_name=lambda: 'com.example.game',
                          _automation_report_event=Mock())
    detection = {'ok': False, 'code': 'AGGREGATION_TYPE_EMPTY', 'attempts': 2,
                 'fields': {'ok': True, '_google_play_installs': 10000}}
    with patch('gui.probe_foreground_state', return_value={'confirmed': True, 'status': 'target_foreground'}), \
         patch('gui.probe_network_dialog', return_value={'status': 'google_login_review', 'note': 'Google 登录待人工确认'}), \
         patch('gui.fetch_google_play_install_count') as downloads:
        result = APKToolApp._automation_apply_suspected_white_package_rule_sync(app, detection)
    downloads.assert_not_called()
    assert result['code'] == 'GOOGLE_LOGIN_REVIEW'
    fields = result['fields']
    assert not is_suspected_white_package(fields)
    assert not empty_aggregation_download_note(fields)
    assert not non_game_empty_backend_note(fields)
    # Even if later fields become complete, the unresolved review prevents submission.
    fields.update({'最终判断': 'admob聚合（自动化检测确认）', '初始Activity': 'com.example.game.MainActivity',
                   '归因平台': 'Adjust', '插屏聚合id': 'ca-app-pub-1710697774717409/2895043681'})
    assert validate_backend_fields(fields, 'com.example.game')
    app._automation_comment_review = Mock()
    APKToolApp._automation_complete_detection_review_sync(app, result)
    assert app._automation_comment_review.call_args.args[0] == 'GOOGLE_LOGIN_REVIEW'
    assert app._automation_comment_review.call_args.args[2] == 'Google登录待人工确认'


def test_new_automation_review_survives_asana_refresh_without_relabeling_as_blacklist():
    from auto_asana.main import RESETTABLE_PRECHECK_STATUSES
    status, _ = classify_precheck_workflow_status([{'text':
        '【APK Tool 自动化适配：GOOGLE_LOGIN_REVIEW】\nGoogle 登录待人工确认'}])
    assert status == 'Google登录待人工确认'
    assert status in RESETTABLE_PRECHECK_STATUSES
