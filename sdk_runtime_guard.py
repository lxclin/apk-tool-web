"""Read-only, PID/round-scoped SDK evidence; never infer mediation from presence."""
import re
import subprocess
import time
from datetime import datetime

from mediation_events import parse_mediation_event
from replay_callbacks import parse_unified_callback

DETECTION_CODE = 'DETECTION_SDK_ENVIRONMENT_REVIEW'
DETECTION_MESSAGE = '聚合类型和广告ID未取得，检测期间存在广告SDK初始化或模块加载异常，需人工检查运行环境'
LINE = re.compile(r'^(\d\d-\d\d) (\d\d:\d\d:\d\d\.\d+)\s+(\d+)\s+\d+\s+([VDIWEF])\s+(\[[^\]\r\n]+\]|[^:\r\n]+?)\s*:\s*(.*)$')
INIT_CALLBACK = re.compile(r'^[\w.$<>]+:OnSdkInitializationCompleted\(LevelPlayConfiguration\)$')
MODULE_PATH = re.compile(r'^ClassLoader referenced unknown path: /data/user_de/\d+/com\.google\.android\.gms/app_chimera/m/[\w-]+/dl-Ads[\w.-]+\.apk$')
CHIMERA_MODULE_FAILED = re.compile(r'^Failed to load code for module FileApk\(/data/user_de/\d+/com\.google\.android\.gms/app_chimera/m/[\w-]+/dl-Ads[\w.-]+\.apk\)$')
MAX_NOT_READY = re.compile(r'^\[MaxUnityPlugin\] \[MaxUnityPlugin\] ERROR: Failed to execute (?:IsRewardedAdReady|IsInterstitialReady)\(\) - please ensure the AppLovin MAX Unity Plugin has been initialized by calling ')


def record(line):
    m = LINE.match(line)
    if not m: return None
    # Year-free ordering within one round, including fractional seconds.
    try:
        stamp = datetime.strptime('2000-' + m[1] + ' ' + m[2], '%Y-%m-%d %H:%M:%S.%f').timestamp()
    except ValueError:
        return None
    return stamp, m[3], m[4], m[5].strip(), m[6]


def detector_mediation_setup_failed(lines, pid):
    """Recognize an aborted scheduler invocation in one detector process."""
    started = shown = None
    failed = False
    for line in lines:
        if not any(tag in line for tag in ('ZGSDK.scheduledAds:', 'ZGSDK.mediationEvent:')):
            continue
        row = record(line)
        if not row or row[1] != str(pid) or not row[3].startswith('[ZG:'):
            continue
        at, _, level, _, body = row
        callback = parse_mediation_event(line) or parse_unified_callback(line)
        if callback and callback.get('status') in {
            'load_start', 'sdk_request_observed', 'load_failed', 'load_success',
            'display_start', 'display_success', 'display_failed', 'rewarded', 'revenue', 'closed',
        }:
            return False
        if body == 'ZGSDK.scheduledAds: startTask':
            started, shown, failed = at, None, False
        elif body == 'ZGSDK.scheduledAds: startShowAd' and started is not None:
            shown = at
        elif (body == 'ZGSDK.scheduledAds: start task failed: adMediation = null'
              and level == 'E' and shown is not None and started <= shown <= at <= started + 90):
            failed = True
    return failed


def empty_detection_evidence(lines, pid, *, allow_incomplete=False):
    """Use only the latest detector round supplied by the caller, same PID."""
    if not pid: return {}
    module_path_at = module_failed_at = None
    module_pairs = 0
    failures = set()
    end = last_observed = None
    for line in lines:
        # Cheap prefilter for noisy SDKs; parse only meaningful fixed tags.
        if not any(s in line for s in ('AppLovinSdk', ' System ', 'ChimeraApkLoader', 'DynamiteLoaderV2Impl', 'ZGSDK.AutoDetector:', 'ZGSDK.mediationEvent:')):
            continue
        r = record(line)
        if not r or r[1] != str(pid): continue
        at, _, level, tag, body = r
        last_observed = at
        event = parse_mediation_event(line)
        if (event and str(event.get('platform', '')).upper() == 'ADMOB'
                and event.get('status') in {'load_success', 'display_success', 'rewarded'}):
            module_path_at = module_failed_at = None
            module_pairs = 0
        if tag == 'System' and MODULE_PATH.fullmatch(body): module_path_at = at
        elif allow_incomplete and tag == 'ChimeraApkLoader' and level == 'E' and CHIMERA_MODULE_FAILED.fullmatch(body):
            module_path_at = at
        elif tag == 'DynamiteLoaderV2Impl' and body == 'Failed to create module context.':
            if module_path_at is not None and 0 <= at - module_path_at <= 5:
                module_pairs += 1; module_failed_at = at
        elif tag == 'AppLovinSdk' and level == 'E' and MAX_NOT_READY.match(body):
            failures.add(at)
        elif body.startswith('ZGSDK.AutoDetector:') and ('最终判断:' in body or '最终判断：' in body):
            end = at
    result = {}
    if end is None and allow_incomplete: end = last_observed
    if end is None: return result
    if module_pairs and module_failed_at is not None and 0 <= end - module_failed_at <= 90:
        result['admob_module_load_failed'] = {'pid': str(pid), 'paired_errors': module_pairs}
    recent = sorted(at for at in failures if 0 <= end - at <= 30)
    if len(recent) >= 3 and recent[-1] - recent[0] >= 10 and end - recent[-1] <= 10:
        result['max_initialization_not_ready'] = {'pid': str(pid), 'sample_count': len(recent)}
    return result


class LevelPlayInitRecovery:
    """Observe one bounded same-process recovery after an authoritative 625."""
    def __init__(self, launched_at, *, clock=time.monotonic, seconds=45):
        self.launched_at = launched_at
        self.clock, self.seconds = clock, seconds
        self.started = None
        self.pid = self.session = ''
        self.failure_at = self.ready_at = None
        self.recovered = False
        self.notified = False

    def observe(self, line, evaluator):
        if (evaluator.expectation.platform_log_token not in {'level', 'iron'}
                or not any(s in line for s in ('ZGSDK.mediationEvent:', ':OnSdkInitializationCompleted(LevelPlayConfiguration)', 'unifiedAd = LevelPlayUnifiedAd{'))):
            return
        r = record(line)
        if not r: return
        at, pid, _, tag, body = r
        # Convert the current launch to the same year-free clock.
        wall = datetime.fromtimestamp(self.launched_at)
        launch = wall.replace(year=2000).timestamp()
        if at < launch: return
        failure = evaluator.invocation_failure or {}
        event = parse_mediation_event(line) or parse_unified_callback(line)
        if self.started is None and failure.get('code') == 'SDK_INITIALIZATION_NOT_READY' and event:
            if (str(event.get('errorCode')) != '625' or event.get('status') != 'load_failed'
                    or str(event.get('platform', '')).upper() not in {'LEVEL_PLAY', 'LEVELPLAY', 'IRON_SOURCE', 'IRONSOURCE'}
                    or event.get('adUnitId') != failure.get('ad_unit_id')): return
            self.started = self.clock(); self.pid = pid
            self.session = event.get('session_id', ''); self.failure_at = at
        if self.started is None or pid != self.pid or self.clock() - self.started > self.seconds: return
        if tag == 'Unity' and INIT_CALLBACK.fullmatch(body) and at >= self.failure_at:
            self.ready_at = at
        evaluator.initialization_recovery = {
            'pid': self.pid, 'window_seconds': self.seconds,
            'init_callback_observed': self.ready_at is not None,
            'fresh_request_observed': self.recovered,
        }
        if (not event or str(event.get('platform', '')).upper() not in {'LEVEL_PLAY', 'LEVELPLAY', 'IRON_SOURCE', 'IRONSOURCE'}): return
        kind = 'rewarded' if event.get('adType') in {'reward', 'rewarded'} else event.get('adType')
        if kind not in evaluator.expectation.required_types or event.get('adUnitId') not in evaluator.expectation.ids_for(kind): return
        fresh = bool(at > self.failure_at and (
            event.get('session_id') and event['session_id'] != self.session
            or event.get('source') == 'typed unified callback' and event.get('auction_id')
            and event.get('status') in {'load_success', 'display_success'}))
        recovered = (event.get('status') in {'load_success', 'display_success'} or
                     event.get('status') == 'load_start' and self.ready_at is not None and at >= self.ready_at)
        if fresh and recovered and failure.get('code') == 'SDK_INITIALIZATION_NOT_READY':
            evaluator.invocation_failure = None
            self.recovered = True
        evaluator.initialization_recovery = {
            'pid': self.pid, 'window_seconds': self.seconds,
            'init_callback_observed': self.ready_at is not None,
            'fresh_request_observed': self.recovered,
        }

    def waiting(self, evaluator):
        return bool(self.started is not None and self.clock() - self.started < self.seconds
                    and (evaluator.invocation_failure or {}).get('code') == 'SDK_INITIALIZATION_NOT_READY')


LOAD_MODE_CODE = 'SDK_AD_LOAD_MODE_INCOMPATIBLE'
_AUTO_LOAD_REJECTION = re.compile(r'^PlacementId\(([A-Za-z0-9_-]{1,128})\) the load api calls are not allowed in Auto-load mode\.?$')
_MANUAL_LOAD = re.compile(r'^ZGSDK\.TopOn: load (interstitial|rewarded|reward), adUnitId\s*=\s*([A-Za-z0-9_-]{1,128})$')


class TopOnLoadModeEvidence:
    """Match a fresh request, rejected call, and same-session SDK timeout.

    The caller must additionally verify the current main process. This does
    not infer mediation ownership from an SDK found inside another platform.
    """
    def __init__(self, expectation):
        self.expectation = expectation
        self.requests = {}
        self.failed_requests = {}

    def observe(self, line):
        if self.expectation.platform_log_token != 'topon':
            return None
        if not any(s in line for s in ('ZGSDK.mediationEvent:', 'ZGSDK.TopOn:', 'tpn_thinkup')):
            return None
        r = record(line)
        if not r:
            return None
        at, pid, level, tag, body = r
        event = parse_mediation_event(line)
        if event and str(event.get('platform') or '').upper() == 'TOPON':
            kind = {'interstitial':'interstitial', 'reward':'rewarded', 'rewarded':'rewarded'}.get(event.get('adType'))
            unit = event.get('adUnitId')
            if kind not in self.expectation.required_types or unit not in self.expectation.ids_for(kind):
                return None
            key = (pid, unit, kind)
            if event.get('status') == 'load_start' and event.get('session_id'):
                self.failed_requests.pop(key, None)
                self.requests[key] = {'started_at':at,'session_id':event['session_id'],'called_at':None,'rejection':None}
                self.requests = dict(list(self.requests.items())[-16:])
            elif event.get('status') in {'load_failed','mediation_call_failed'}:
                state = self.requests.pop(key, None)
                if (state and state['rejection'] and event.get('session_id') == state['session_id']
                        and 0 <= at - state['started_at'] <= 90
                        and str(event.get('errorCode')) == '-1'
                        and 'load timed out' in str(event.get('errorMessage') or '').casefold()):
                    finding = {'pid':pid,'platform':'topon','ad_type':kind,
                            'session_id':state['session_id'],'ad_unit_id':unit,
                            'summary':state['rejection']+'\n'+line,
                            'reason':'native_auto_load_rejected_manual_load_then_request_failed'}
                    self.failed_requests[key] = finding
                    self.failed_requests = dict(list(self.failed_requests.items())[-16:])
                    return finding
            elif event.get('status') in {'load_success','display_success','closed'}:
                self.requests.pop(key, None)
                self.failed_requests.pop(key, None)
            return None
        if tag not in {'[ZG:D]', '[ZG:I]', '[ZG:E]', 'tpn_thinkup'}:
            return None
        manual = _MANUAL_LOAD.fullmatch(body) if tag != 'tpn_thinkup' else None
        if manual:
            kind = 'interstitial' if manual[1] == 'interstitial' else 'rewarded'
            state = self.requests.get((pid, manual[2], kind))
            if state and 0 <= at - state['started_at'] <= 3:
                state['called_at'] = at
            return None
        rejected = _AUTO_LOAD_REJECTION.fullmatch(body) if tag == 'tpn_thinkup' and level == 'E' else None
        if not rejected:
            return None
        for (request_pid, unit, kind), state in self.requests.items():
            called_at = state['called_at']
            if (request_pid == pid and unit == rejected[1] and called_at is not None
                    and 0 <= at - state['started_at'] <= 3 and 0 <= at - called_at <= 3):
                state['rejection'] = line
        return None

    def snapshot(self, pid):
        """Keep rejected calls and confirmed failures separate; never guess capabilities."""
        rows = []
        for (process, unit, kind), state in self.requests.items():
            if process == str(pid) and state['rejection']:
                rows.append({'pid':process, 'ad_unit_id':unit, 'ad_type':kind,
                             'session_id':state['session_id'], 'source':'current_runtime_sdk_rejection',
                             'observed_mode':'auto_load', 'plugin_call_api':'manual_load',
                             'plugin_version':'unknown', 'status':'rejected_call_pending_result'})
        for (process, _, _), finding in self.failed_requests.items():
            if process == str(pid):
                rows.append({k:finding[k] for k in ('pid','ad_unit_id','ad_type','session_id')}
                            | {'source':'current_runtime_rejection_and_session_failure',
                               'observed_mode':'auto_load', 'plugin_call_api':'manual_load',
                               'plugin_version':'unknown', 'status':'confirmed_failed_call'})
        return rows


def annotate_topon_load_mode(fields, lines, pid):
    """Read only the caller's current detector process/round; APK presence is insufficient."""
    for key in ('_topon_load_mode','TopOn加载方式','_topon_load_mode_current_verified','_topon_load_mode_owner_check'):
        fields.pop(key, None)
    if (not pid or not re.match(r'^(?:TopOn|ThinkUp|AnyThink)\s*聚合', str(fields.get('最终判断') or ''), re.I)
            or any(word in str(fields.get('最终判断') or '') for word in ('疑似','候选','推断','待确认'))
            or fields.get('_aggregation_evidence_conflict')):
        return fields
    from ad_replay import ReplayExpectation
    try:
        expectation = ReplayExpectation.from_values(fields.get('插屏聚合id',''), fields.get('激励视频聚合id',''),
                                                     fields['最终判断'])
    except ValueError:
        return fields
    evidence = TopOnLoadModeEvidence(expectation)
    for line in lines:
        evidence.observe(line)
    rows = evidence.snapshot(pid)
    if rows:
        fields['_topon_load_mode'] = rows
        failed = any(r['status'] == 'confirmed_failed_call' for r in rows)
        fields['TopOn加载方式'] = ('Auto-load；已确认当前插件手动load被SDK拒绝且同会话失败，需检查插件接口'
                                  if failed else 'Auto-load；SDK已拒绝当前插件手动load，请求结果仍待确认')
    return fields


def verify_topon_load_mode_owner(fields, uid, run):
    """Gate only a confirmed failure belonging to the still-current unique main process."""
    fields.pop('_topon_load_mode_current_verified', None)
    failed = [r for r in fields.get('_topon_load_mode', []) if r.get('status') == 'confirmed_failed_call']
    if not failed:
        return fields
    package = fields.get('_detector_package', '')
    if not str(uid or '').isdigit() or not re.fullmatch(r'[\w]+(?:\.[\w]+)+', package):
        return fields
    try:
        def read(args):
            result = run(args)
            if result.returncode:
                raise ValueError('device query failed')
            out = result.stdout
            return out.decode('utf-8',errors='replace') if isinstance(out,bytes) else out
        owners = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?\s*$',
                            read(['shell','pm','list','packages','--uid',str(uid)]), re.M)
        if owners not in [[(package,str(uid))],[(package,'')]]:
            return fields
        pids = read(['shell','pidof',package]).split()
        if len(pids) == 1 and all(r['pid'] == pids[0] for r in failed):
            fields['_topon_load_mode_current_verified'] = {'package':package,'uid':str(uid),'pid':pids[0]}
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        # Verification failures never promote a historical warning into a blocker.
        fields['_topon_load_mode_owner_check'] = 'unavailable'
    return fields


def has_verified_topon_mode_failure(fields):
    """Invalidate the preflight result if the package/platform/IDs have changed."""
    owner = fields.get('_topon_load_mode_current_verified') or {}
    if not owner or owner.get('package') != fields.get('_detector_package'):
        return False
    if not re.match(r'^(?:TopOn|ThinkUp|AnyThink)\s*聚合', str(fields.get('最终判断') or ''), re.I):
        return False
    if fields.get('_aggregation_evidence_conflict'):
        return False
    from ad_replay import ReplayExpectation
    expectation = ReplayExpectation.from_values(fields.get('插屏聚合id',''), fields.get('激励视频聚合id',''), fields['最终判断'])
    return any(row.get('status') == 'confirmed_failed_call' and row.get('pid') == owner.get('pid')
               and row.get('ad_type') in expectation.required_types
               and row.get('ad_unit_id') in expectation.ids_for(row['ad_type'])
               for row in fields.get('_topon_load_mode', []))
