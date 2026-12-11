import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from tradplus_config import parse_tradplus_database, supplement_tradplus_config
from automation_adaptation import build_aggregation_assessment, format_aggregation_fields

I, N = 'A'*32, 'B'*32

def bean(kind='interstitial', number=2, **kw):
    return json.dumps(dict(adType=kind, adTypeNumber=number, code='0', biddingwaterfall=[{'configMap':{'placementId':'network-only'}}], **kw))

def database(tmp_path, rows):
    p=tmp_path/'input.db'
    with sqlite3.connect(p) as db:
        db.execute('CREATE TABLE AdUnitConfig(id TEXT, bean TEXT)')
        db.executemany('INSERT INTO AdUnitConfig VALUES (?,?)',rows)
    return p.read_bytes()

def fields(**kw):return {'最终判断':'','_autodetector_report_complete':True,'_tradplus_sdk_candidate':True,'初始Activity':'com.demo.Main','归因平台':'Adjust',**kw}

def runner(data, *, wal=b'', shared=False, mode='direct', changing=False):
    seen=[];reads={}
    def run(args,**kw):
        seen.append(args)
        if 'packages' in args:
            return SimpleNamespace(returncode=0,stdout='package:com.demo uid:10001\n'+('package:com.other uid:10001\n' if shared else ''),stderr='')
        assert not any(v in args for v in ('push','install','start','force-stop','chmod'))
        wanted = ('run-as' in args) if mode=='run-as' else 'run-as' not in args and 'su' not in args
        if not wanted:return SimpleNamespace(returncode=1,stdout=b'',stderr=b'Permission denied')
        path=args[-1];reads[path]=reads.get(path,0)+1
        raw=wal if path.endswith('-wal') else b'' if path.endswith('-journal') else data
        if changing and reads[path]>1:raw+=b'x'
        return SimpleNamespace(returncode=0,stdout=raw,stderr=b'')
    return run,seen

def test_root_type_not_network_or_open_native_ids(tmp_path):
    raw=database(tmp_path,[(I,bean()),(N,bean('splash',3)),('C'*32,bean('native',1))])
    assert parse_tradplus_database(raw)['插屏聚合id']==[I]
    run,calls=runner(raw);f=supplement_tradplus_config(fields(**{'最终判断':'TradPlus聚合（自动化检测确认）'}), 'adb','10001',runner=run)
    assert f['插屏聚合id']==I and not f.get('激励视频聚合id')
    assert f['广告ID识别来源']=='tradplus_config_strategy'
    assert f['_tradplus_config_evidence']['package']=='com.demo'
    assert build_aggregation_assessment(f)['auto_submit']
    assert 'TradPlus数据库带类型广告位策略' in format_aggregation_fields(f)
    assert len(calls)==7


@pytest.mark.parametrize('stream', ['stdout', 'stderr'])
@pytest.mark.parametrize('exit_code', [0, 1])
def test_absent_sidecar_diagnostics_do_not_hide_valid_main_database(tmp_path, stream, exit_code):
    raw = database(tmp_path, [(I, bean())])
    def run(args, **kwargs):
        if '--uid' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.demo uid:10001\n')
        target = args[-1]
        if target.endswith(('-wal', '-journal')):
            error = ('head: '+target+': No such file or directory\n').encode()
            return SimpleNamespace(returncode=exit_code, stdout=error if stream == 'stdout' else b'',
                                   stderr=error if stream == 'stderr' else b'')
        return SimpleNamespace(returncode=0, stdout=raw, stderr=b'')
    f = fields(**{'最终判断': 'TradPlus聚合'})
    supplement_tradplus_config(f, 'adb', '10001', runner=run)
    assert f['插屏聚合id'] == I and not f.get('_tradplus_config_incomplete')


@pytest.mark.parametrize('suffix', ['-wal', '-journal'])
@pytest.mark.parametrize('problem', ['denied', 'hot_or_corrupt', 'other_path_missing'])
def test_optional_sidecar_read_failure_is_never_silently_ignored(tmp_path, suffix, problem):
    raw = database(tmp_path, [(I, bean())])
    def run(args, **kwargs):
        if '--uid' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.demo uid:10001\n')
        target = args[-1]
        content = raw
        if target.endswith(('-wal', '-journal')):
            content = b''
        if target.endswith(suffix):
            content = (('head: '+target+': Permission denied\n').encode() if problem == 'denied' else
                       b'corrupt-or-hot-sidecar' if problem == 'hot_or_corrupt' else
                       b'head: /data/user/0/com.other/other.db: No such file or directory\n')
        return SimpleNamespace(returncode=0, stdout=content, stderr=b'')
    f = fields(**{'最终判断': 'TradPlus聚合'})
    supplement_tradplus_config(f, 'adb', '10001', runner=run)
    assert not f.get('插屏聚合id') and f['_tradplus_config_incomplete']

@pytest.mark.parametrize('kind,number',[('splash',3),('native',1),('banner',4),('rewarded',5),('interstitial',3),('unknown',2)])
def test_unverified_formats_not_promoted(tmp_path,kind,number):
    assert not parse_tradplus_database(database(tmp_path,[(I,bean(kind,number))]))['插屏聚合id']

def test_empty_waterfall_and_invalid_root_are_not_units(tmp_path):
    bad=json.dumps({'adType':'interstitial','adTypeNumber':2,'biddingwaterfall':[]})
    assert not parse_tradplus_database(database(tmp_path,[(I,bad),('bad',bean())]))['插屏聚合id']

def test_conflicting_case_normalized_types_fail_closed(tmp_path):
    with pytest.raises(ValueError,match='冲突'):
        parse_tradplus_database(database(tmp_path,[(I,bean()),(I.lower(),bean('splash',3))]))

@pytest.mark.parametrize('change',[{'最终判断':'AdMob聚合'},{'_runtime_code':'X'},{'_aggregation_evidence_conflict':'X'},{'_autodetector_report_complete':False},{'_tradplus_sdk_candidate':False},{'插屏聚合id':'already'}])
def test_unrelated_or_finished_reads_are_skipped(change):
    run=Mock(side_effect=AssertionError('unnecessary read'))
    supplement_tradplus_config(fields(**change),'adb','10001',runner=run);run.assert_not_called()

@pytest.mark.parametrize('shared,changing',[(True,False),(False,True)])
def test_shared_uid_and_concurrent_writes_do_not_fill(tmp_path,shared,changing):
    run,_=runner(database(tmp_path,[(I,bean())]),shared=shared,changing=changing)
    f=supplement_tradplus_config(fields(),'adb','10001',runner=run)
    assert not f.get('插屏聚合id') and '未完成' in f['_tradplus_config_read']

def test_root_denied_uses_existing_run_as_without_permission_changes(tmp_path):
    run,calls=runner(database(tmp_path,[(I,bean())]),mode='run-as')
    f=supplement_tradplus_config(fields(),'adb','10001',runner=run)
    assert f['插屏聚合id']==I and len(calls)==8

def test_other_existing_platform_parameters_prevent_relabel():
    run=Mock(side_effect=AssertionError('other platform'))
    supplement_tradplus_config(fields(**{'激励视频聚合id':'other'}),'adb','10001',runner=run);run.assert_not_called()

def test_read_budget_and_no_permission_are_not_empty_terminal():
    run=Mock(side_effect=subprocess.TimeoutExpired('adb',2))
    f=supplement_tradplus_config(fields(),'adb','10001',runner=run)
    assert not f.get('插屏聚合id') and 'TimeoutExpired' in f['_tradplus_config_read']

def test_committed_wal_is_required_and_corruption_not_ignored(tmp_path):
    p=tmp_path/'live.db';db=sqlite3.connect(p)
    try:
        db.execute('PRAGMA journal_mode=WAL');db.execute('CREATE TABLE AdUnitConfig(id TEXT,bean TEXT)');db.execute('INSERT INTO AdUnitConfig VALUES (?,?)',(I,bean()));db.commit();db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db.execute('INSERT INTO AdUnitConfig VALUES (?,?)',(N,bean()));db.commit()
        main=p.read_bytes();wal=Path(str(p)+'-wal').read_bytes()
        assert parse_tradplus_database(main)['插屏聚合id']==[I]
        assert parse_tradplus_database(main,wal)['插屏聚合id']==[I,N]
        for bad in (wal[:-1],wal[:28]+b'xxxx'+wal[32:],wal[:55]+bytes([wal[55]^1])+wal[56:]):
            with pytest.raises(ValueError):parse_tradplus_database(main,bad)
    finally:db.close()

def test_unreadable_cache_prevents_white_or_empty_id_terminal():
    from automation_adaptation import detection_field_issue,is_suspected_white_package
    run=Mock(side_effect=subprocess.TimeoutExpired('adb',2))
    f=fields(**{'最终判断':'TradPlus聚合（日志与配置综合分析确认）','_google_play_install_count':50000})
    supplement_tradplus_config(f,'adb','10001',runner=run)
    assert not is_suspected_white_package(f)
    assert detection_field_issue(f)[0]=='AGGREGATION_RESULT_INCOMPLETE'


@pytest.mark.parametrize('problem', [None, 'configured', 'denied', 'wal_present'])
def test_sdk_only_missing_database_is_distinct_from_incomplete_config(problem):
    def run(args, **kwargs):
        if '--uid' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.demo uid:10001\n')
        path = args[-1]
        if problem == 'wal_present' and path.endswith('-wal'):
            return SimpleNamespace(returncode=0, stdout=b'wal', stderr=b'')
        reason = 'Permission denied' if problem == 'denied' else 'No such file or directory'
        return SimpleNamespace(returncode=1, stdout=b'', stderr=f'head: {path}: {reason}'.encode())

    result = supplement_tradplus_config(
        fields(_tradplus_config_candidate=problem == 'configured'), 'adb', '10001', runner=run)
    assert bool(result.get('_tradplus_config_incomplete')) == (problem is not None)
    if problem is None:
        assert result['_tradplus_config_read'].startswith('已确认目标包无 TradPlus')


def test_hot_rollback_journal_never_uses_in_progress_database(tmp_path):
    original,_=runner(database(tmp_path,[(I,bean())]))
    def run(args,**kw):
        if args[-1].endswith('-journal'):
            return SimpleNamespace(returncode=0,stdout=b'\xd9\xd5\x05\xf9\x20\xa1\x63\xd7'+bytes(20),stderr=b'')
        return original(args,**kw)
    f=supplement_tradplus_config(fields(),'adb','10001',runner=run)
    assert not f.get('插屏聚合id') and f['_tradplus_config_incomplete']


def test_unknown_platform_database_is_candidate_until_runtime_confirmation(tmp_path):
    from automation_adaptation import detection_field_issue
    run,_=runner(database(tmp_path,[(I,bean())]))
    f=supplement_tradplus_config(fields(),'adb','10001',runner=run)
    assert f['插屏聚合id']==I and f['_tradplus_config_pending_validation']
    assert not build_aggregation_assessment(f)['auto_submit']
    assert detection_field_issue(f)[0]=='AGGREGATION_RESULT_INCOMPLETE'

def test_multiple_cache_units_select_one_backend_id_and_keep_other_candidates(tmp_path):
    from gui import APKToolApp
    from automation_adaptation import build_backend_submission_payload
    run,_=runner(database(tmp_path,[(I,bean()),(N,bean())]))
    f=supplement_tradplus_config(fields(**{'最终判断':'TradPlus聚合（自动化检测确认）'}),'adb','10001',runner=run)
    app=SimpleNamespace(_automation_fields=f,_safe_after=Mock(),_automation_render_fields=Mock(),_automation_context_version=0)
    APKToolApp._automation_prepare_replay_id_candidates(app)
    payload=build_backend_submission_payload(f,'com.demo')
    assert payload['aggr_chaping_id']==I
    assert app._automation_replay_id_candidates['interstitial']==(I,N)
    assert ',' not in payload['aggr_chaping_id']
