import io
import ssl
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from adb_pusher import _apkcombo_fetch_text, inspect_apkcombo_package
from apkpure_recovery import download_and_install_third_party, download_and_install_apkpure
from workflow_engine import resolve_download_outcome, precheck_task_status, precheck_comment_result

PKG='com.xyzyhydj.cooldrama'


def missing(code):
    return {'ok':False,'code':code,'message':'确认无包'}


@pytest.mark.parametrize('combo,mode,expected', [
    ('APKCOMBO_NOT_FOUND','fallback','THIRD_PARTY_NOT_FOUND'),
    ('APKCOMBO_CHECK_FAILED','fallback','THIRD_PARTY_CHECK_FAILED'),
    ('APKCOMBO_NOT_FOUND','apkcombo','THIRD_PARTY_CHECK_FAILED'),
])
def test_all_stores_must_explicitly_confirm_missing(combo,mode,expected):
    result=download_and_install_third_party(PKG,mode=mode,disabled_fallback_providers={},
        aptoide_installer=lambda *a,**k:missing('APTOIDE_NOT_FOUND'),
        apkpure_installer=lambda *a,**k:missing('APKPURE_NOT_FOUND'),
        apkcombo_installer=lambda *a,**k:missing(combo))
    assert result['code']==expected
    assert result['download_attempts'][-1]['code']==combo


def test_both_apkpure_formats_missing_is_distinct_from_network_failure():
    with patch('apkpure_recovery.urllib.request.urlopen',side_effect=[
        urllib.error.HTTPError('url',404,'missing',{},None),
        urllib.error.HTTPError('url',410,'gone',{},None)]):
        assert download_and_install_apkpure(PKG)['code']=='APKPURE_NOT_FOUND'
    with patch('apkpure_recovery.urllib.request.urlopen',side_effect=[
        urllib.error.HTTPError('url',404,'missing',{},None),
        urllib.error.URLError('timeout')]):
        assert download_and_install_apkpure(PKG)['code']=='APKPURE_CHECK_FAILED'


def test_aptoide_only_metadata_404_is_absence():
    import aptoide_recovery as module
    with patch.object(module,'_device_spec',return_value={'sdk':33,'abis':['arm64-v8a'],'density':420}), \
         patch.object(module,'_signature_tool'), \
         patch.object(module.urllib.request,'urlopen',side_effect=urllib.error.HTTPError('url',404,'missing',{},None)):
        assert module.download_and_install_aptoide(PKG)['code']=='APTOIDE_NOT_FOUND'
    with patch.object(module,'_device_spec',return_value={}),patch.object(module,'_signature_tool'), \
         patch.object(module,'_metadata',return_value=({'file':{'signature':{'sha1':'a'*40}},'store':{'name':'appupdater'}},[{}])), \
         patch.object(module,'_download',side_effect=urllib.error.HTTPError('artifact',404,'missing',{},None)):
        assert module.download_and_install_aptoide(PKG)['code']=='APTOIDE_CHECK_FAILED'


def test_tls_eof_uses_one_alternate_transport_but_http_403_does_not():
    with patch('adb_pusher.urllib.request.urlopen',side_effect=urllib.error.URLError(ssl.SSLEOFError('EOF'))), \
         patch('apkcombo_transport.fetch_with_curl',return_value=('page','https://apkcombo.com/')) as fallback:
        assert _apkcombo_fetch_text('https://apkcombo.com/',timeout_seconds=10)[0]=='page'
        assert 0<fallback.call_args.kwargs['timeout_seconds']<=10
        fallback.assert_called_once()
    with patch('adb_pusher.urllib.request.urlopen',side_effect=urllib.error.HTTPError('url',403,'blocked',{},None)), \
         patch('apkcombo_transport.fetch_with_curl') as fallback:
        with pytest.raises(urllib.error.HTTPError):_apkcombo_fetch_text('https://apkcombo.com/')
        fallback.assert_not_called()


def test_alternate_transport_keeps_tls_checks_and_body_limit():
    import apkcombo_transport as module
    def execute(cmd,**kwargs):
        assert cmd[1]=='-q'
        assert '--insecure' not in cmd and '-k' not in cmd
        assert cmd[cmd.index('--proto-redir')+1]=='=https'
        assert '--max-filesize' in cmd and kwargs['timeout']<=5.5
        Path(cmd[cmd.index('--output')+1]).write_bytes(b"Sorry, the application was not found")
        return SimpleNamespace(returncode=0,stdout='404\nhttps://apkcombo.com/search/'+PKG)
    with patch.object(module.shutil,'which',return_value='/usr/bin/curl'),patch.object(module.subprocess,'run',side_effect=execute):
        assert 'not found' in module.fetch_with_curl('https://apkcombo.com/',{},timeout_seconds=5)[0]


@pytest.mark.parametrize('html',['','<title>Just a moment...</title>','<div>verify you are human</div>'])
def test_empty_or_challenge_page_is_not_absence(html):
    with patch('adb_pusher._apkcombo_fetch_text',return_value=(html,'https://apkcombo.com/search/'+PKG)):
        assert inspect_apkcombo_package(PKG,attempts=1)['available'] is None


def test_no_package_requires_local_unavailability_and_survives_status_mapping():
    original={'code':'THIRD_PARTY_DOWNLOAD','package_name':PKG,'install_result':missing('THIRD_PARTY_NOT_FOUND')}
    assert resolve_download_outcome(original)==original
    result=resolve_download_outcome(original,play_unavailable=True)
    assert result['code']=='ALL_NETWORK_NO_PACKAGE'
    assert precheck_task_status(result)=='全网无包'
    assert precheck_comment_result(result)['code']=='ALL_NETWORK_NO_PACKAGE'


def test_manual_install_routes_confirmed_absence_to_existing_terminal_handler():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._precheck_cancel_requested=False
    app._safe_after=Mock()
    app._download_third_party_package=Mock(return_value=missing('THIRD_PARTY_NOT_FOUND'))
    app._submit_precheck_blacklist=Mock(side_effect=lambda r:r)
    result=app._install_after_precheck({'code':'THIRD_PARTY_DOWNLOAD','package_name':PKG,'play_download_unavailable':True})
    assert result['code']=='ALL_NETWORK_NO_PACKAGE'
    app._submit_precheck_blacklist.assert_called_once()


def test_batch_routes_confirmed_absence_and_keeps_network_failure_reviewable():
    from gui import APKToolApp
    for code,expected in [('THIRD_PARTY_NOT_FOUND','ALL_NETWORK_NO_PACKAGE'),('THIRD_PARTY_CHECK_FAILED','THIRD_PARTY_CHECK_FAILED')]:
        app=object.__new__(APKToolApp)
        app._precheck_task_is_blacklisted=Mock(return_value=False)
        app.precheck_task_tree=Mock()
        app.precheck_task_tree.item.return_value=('1',PKG,'url','第三方下载待确认')
        app._automation_stop_event=threading.Event()
        app._automation_set_batch_stage=Mock();app._automation_log=Mock()
        app._safe_after=Mock()
        app._automation_comment_review=Mock()
        app._automation_comment_business_outcome=Mock()
        app._download_third_party_package=Mock(return_value=missing(code))
        app._submit_precheck_blacklist=Mock(side_effect=lambda r:r)
        with patch('gui.is_package_installed',return_value=False):
            assert app._automation_prepare_g99_task_sync('row',SimpleNamespace(package_name=PKG),{'is_g99':True}) is False
        if expected=='ALL_NETWORK_NO_PACKAGE':
            assert app._automation_comment_business_outcome.call_args.args[0]==expected
            app._automation_comment_review.assert_not_called()
        else:
            assert app._automation_comment_review.call_args.args[0]==expected
        assert app._submit_precheck_blacklist.call_count==(1 if expected=='ALL_NETWORK_NO_PACKAGE' else 0)
