"""Observe a fresh, package-owned scheduler setup failure, not an SDK verdict."""
import re
import time
from datetime import datetime
from sdk_runtime_guard import record
from mediation_events import parse_mediation_event

CODE = 'REPLAY_MEDIATION_UNAVAILABLE'
MESSAGE = '插件未创建聚合调用对象（adMediation=null），本轮未进入广告请求；保留参数并停止ID轮换，需人工检查插件初始化及SDK兼容性'


class MediationSetupEvidence:
    def __init__(self, package, launched_at, *, clock=None, settle_seconds=5):
        self.package, self.clock, self.settle = package, clock or time.monotonic, settle_seconds
        self.launch = datetime.fromtimestamp(launched_at).replace(year=2000).timestamp()
        self.owners, self.started, self.show, self.failures = {}, {}, {}, {}
        self.requested_pids = set()

    def observe(self, line):
        if not any(s in line for s in ('AppConfig{', 'ZGSDK.scheduledAds:', 'ZGSDK.mediationEvent:')): return
        r = record(line)
        if not r or r[0] < self.launch: return
        at, pid, level, tag, body = r
        event = parse_mediation_event(line)
        if event and event.get('status') in {'load_start', 'load_success', 'display_start', 'display_success', 'rewarded'} and pid in self.owners:
            self.requested_pids.add(pid)
        if 'AppConfig{' in body and tag == 'ZygoteHoleImpl' and body.startswith(('onContextCreated:', 'Test1 onApplicationPreCreate:', 'Test2 onApplicationCreated:')):
            name = re.search(r"\bpackageName='([\w.]+)'", body)
            task = re.search(r"\btaskUUID='([^']+)'", body)
            if name and task and name[1] == self.package and task[1] == 'mediation_test_snow':
                self.owners[pid] = at
                self.owners = dict(list(self.owners.items())[-8:])
            elif name and task:
                for states in (self.owners, self.started, self.show, self.failures): states.pop(pid, None)
        elif body == 'ZGSDK.scheduledAds: startTask' and pid in self.owners:
            self.started[pid] = at
            self.show.pop(pid, None)
            self.failures.pop(pid, None)
        elif body == 'ZGSDK.scheduledAds: startShowAd' and pid in self.started:
            self.show[pid] = at
        elif (body == 'ZGSDK.scheduledAds: start task failed: adMediation = null' and level in {'E', 'F'}
                and pid in self.owners and pid in self.started and pid in self.show
                and self.owners[pid] <= self.started[pid] <= self.show[pid] <= at
                and at - self.started[pid] <= 90):
            if pid not in self.failures:
                self.failures[pid] = dict(pid=pid, observed_at=self.clock(), summary=line[:1200])

    def candidates(self, result):
        if (result.get('ok') or any(result.get(k, {}).get('displayed') or result.get(k, {}).get('request_observed')
                for k in ('interstitial', 'rewarded'))): return {}
        return {p: f for p, f in self.failures.items() if p not in self.requested_pids and self.clock()-f['observed_at'] >= self.settle}
