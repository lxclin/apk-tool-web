"""Task-local scheduling of expensive reads; never caches extracted parameters."""
import re
import time
import hashlib
import json

from recognition_rules import AUTODETECTOR_ROUND_START

_DETECTOR = re.compile(
    r'^(?:\d{4}-)?\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\s+(\d+)\s+\d+\s+.*ZGSDK\.AutoDetector:')


class SupplementCadence:
    def __init__(self, interval=30, *, clock=time.monotonic):
        self.interval = max(1, float(interval))
        self.clock = clock
        self.last_scope = None
        self.last_read = None
        self.last_important = None
        self.last_complete = False

    def should_read(self, fields, lines, *, scope):
        # The caller supplies a healthy archive's report/serial/package/UID.
        # Without that identity, or a native round marker, retain full probing.
        starts = [(line.strip(), match.group(1)) for line in lines
                  if AUTODETECTOR_ROUND_START.search(line) and (match := _DETECTOR.match(line.strip()))]
        if not scope or not all(scope) or not starts:
            return True
        marker, pid = starts[-1]
        detector_pids = [match.group(1) for line in lines
                         if (match := _DETECTOR.match(line.strip()))]
        if detector_pids and detector_pids[-1] != pid:
            return True
        if fields.get('_detector_package') not in (None, '', scope[-2]):
            return True
        current = (*scope, pid, marker)
        verdict = str(fields.get('最终判断') or '').strip()
        positive = bool(verdict and '未检测到' not in verdict)
        important = positive or fields.get('插屏聚合id') or fields.get('激励视频聚合id')
        # Compare only a digest of the raw observations. Device-derived
        # parameters are never cached or reused. A newly completed or changed
        # report is checked immediately, then follows the normal read interval.
        signature = hashlib.sha256(json.dumps({key: fields.get(key) for key in (
            '最终判断', '插屏聚合id', '激励视频聚合id', 'SDK列表', '归因平台',
            'af_key', '初始Activity')},
            sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
        now = self.clock()
        complete = bool(fields.get('_autodetector_report_complete'))
        if (complete and (not self.last_complete or signature != self.last_important)
                or important and signature != self.last_important
                or current != self.last_scope or self.last_read is None
                or now < self.last_read or now - self.last_read >= self.interval):
            self.last_scope, self.last_read = current, now
            self.last_important = signature
            self.last_complete = complete
            return True
        return False
