import copy
import pytest
from adb_pusher import parse_autodetector_fields
from host_admob_evidence import extract_host_admob_callbacks, supplement_host_admob_callbacks
from automation_adaptation import build_aggregation_assessment,detection_field_issue,is_suspected_white_package

I='ca-app-pub-1234567890123456/1234567890'
R='ca-app-pub-1234567890123456/9876543210'
APP='ca-app-pub-9876543210987654~1111111111'

def line(sec,body,pid=100,tag='ExampleAds'):
    return f'10-27 12:00:{sec:06.3f} {pid} {pid+1} D {tag}: {body}'

def callbacks(unit=I,kind='inter'):
    return [line(2,f'{kind} {unit} onAdLoading'),line(4,f'{kind} {unit} onAdLoaded')]

def report(verdict='未检测到主要聚合平台',package='com.example.app',pid=100):
    return [line(0,'ZGSDK.AutoDetector: 开始聚合平台检测...',pid, '[ZG:I]'),
            *callbacks(),line(5,'ZGSDK.AutoDetector: 最终判断: '+verdict,pid,'[ZG:I]'),
            line(6,'ZGSDK.AutoDetector: 包名: '+package,pid,'[ZG:I]'),
            line(7,'ZGSDK.AutoDetector: 初始页面Activity: com.example.app.Main',pid,'[ZG:I]'),
            line(8,'ZGSDK.AutoDetector: 归因平台: Adjust',pid,'[ZG:I]'),
            line(9,'ZGSDK.AutoDetector: 额外信息: {AdMob应用ID='+APP+'}',pid,'[ZG:I]'),
            line(10,'ZGSDK.AutoDetector: 日志分析:',pid,'[ZG:I]')]

@pytest.mark.parametrize('kind,expected',[('inter','interstitial'),('interstitial','interstitial'),('reward','rewarded'),('rewarded','rewarded')])
def test_paired_own_callbacks_record_loading_not_display(kind,expected):
    found=extract_host_admob_callbacks(callbacks(kind=kind),'100')
    assert found['matches']==[{'id':I,'type':expected,'pid':'100','stage':'loaded','source':'host_admob_load_callbacks'}]
    assert not any(x.get('stage')=='displayed' for x in found['matches'])

@pytest.mark.parametrize('logs',[
    [line(3,f'inter {I} onAdLoaded')],
    [line(1,f'inter {I} onAdLoading'),line(3,f'inter {I} onAdFailedToLoad')],
    [line(1,f'inter {I} onAdLoading'),line(3,f'inter {I} onAdLoaded',pid=101)],
    [line(1,f'inter {I} onAdLoading'),line(3,f'inter {R} onAdLoaded')],
    [line(1,f'"inter {I} onAdLoading"'),line(3,f'"inter {I} onAdLoaded"')],
    [line(1,f'inter {I} onAdLoading',tag='ZGSDK.AutoMediaDetect'),line(3,f'inter {I} onAdLoaded',tag='ZGSDK.AutoMediaDetect')],
    callbacks(kind='banner'),callbacks(unit='ca-app-pub-3940256099942544/1234567890'),
    [line(1,f'inter {I} onAdLoading'),line(2,f'inter {I} onAdFailedToLoad'),line(3,f'inter {I} onAdLoaded')],
    [line(4,f'inter {I} onAdLoading'),line(2,f'inter {I} onAdLoaded')],
])
def test_unpaired_wrong_owner_quoted_failed_or_non_target_never_confirm(logs):
    assert extract_host_admob_callbacks(logs,'100')['matches']==[]


def test_conflicting_formats_and_long_gaps_are_rejected():
    logs=callbacks()+callbacks(kind='reward')
    assert extract_host_admob_callbacks(logs,'100')['matches']==[]
    logs=[line(1,f'inter {I} onAdLoading'),'10-27 12:03:04.000 100 101 D ExampleAds: inter '+I+' onAdLoaded']
    assert extract_host_admob_callbacks(logs,'100')['matches']==[]


def test_unknown_platform_can_retain_fields_but_not_submit_or_mark_white():
    fields=parse_autodetector_fields(report());fields['_google_play_installs']=10000
    assert fields['插屏聚合id']==I and '候选' in fields['最终判断']
    assert fields['_host_admob_callbacks']['package']=='com.example.app'
    assert fields['_host_admob_pending_validation']
    assert detection_field_issue(fields)[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert not build_aggregation_assessment(fields)['auto_submit']
    assert not is_suspected_white_package(fields)


def test_completed_footer_missing_app_id_or_other_pid_cannot_promote():
    for logs in [report()[:-1],report(package='invalid'),[x for x in report() if 'AdMob应用ID' not in x],report(pid=101)]:
        fields=parse_autodetector_fields(logs)
        assert not fields.get('插屏聚合id')
    foreign=report()+[line(11,'ZGSDK.AutoDetector: 包名: com.other.app',tag='[ZG:I]')]
    assert not parse_autodetector_fields(foreign).get('插屏聚合id')


def test_old_round_is_not_reused_and_other_platform_keeps_own_fields():
    assert not parse_autodetector_fields(callbacks()+report()[0:1]+report()[3:]).get('插屏聚合id')
    fields=parse_autodetector_fields(report('TopOn聚合'))
    assert 'TopOn' in fields['最终判断'] and not fields['插屏聚合id']
    assert fields['_host_admob_callbacks']['matches']
    fields={'_autodetector_report_complete':True,'最终判断':'AdMob聚合','插屏聚合id':R}
    result=supplement_host_admob_callbacks(copy.deepcopy(fields),report(),'100')
    assert result['插屏聚合id']==R and not result.get('_host_admob_pending_validation')
