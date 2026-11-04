"""On-demand, bounded network-blocking UI detection; no taps or app launches."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from foreground_state import read_foreground_sample, command_text
from workflow_engine import google_login_screen

NOTE = '网络异常，暂不适配'
CODE = 'NETWORK_BLOCKING_DIALOG'
ERRORS = ('网络异常', '网络错误', '网络连接失败', '无法连接网络', '请检查网络',
          'network error', 'network unavailable', 'no internet connection',
          'check your internet connection', 'check your network', 'connection failed')
ACTIONS = ('重试', '重新连接', '确定')


def network_dialog_match(text):
    text = re.sub(r'\s+', ' ', str(text or '')).casefold()
    if any(s in text for s in ('广告加载失败', 'ad failed to load', 'no fill', 'purchase', 'subscription', '订阅', '支付')):
        return ''
    hit = next((s for s in ERRORS if s in text), '')
    action = any(s in text for s in ACTIONS) or re.search(r'\b(?:retry|try again|reconnect|ok)\b', text)
    return hit if hit and action else ''


def should_check_network_dialog(detection):
    fields = detection.get('fields') or {}
    return (not detection.get('ok') and detection.get('code') in {
        'AGGREGATION_TYPE_EMPTY', 'AGGREGATION_RESULT_INCOMPLETE', 'AD_IDS_EMPTY', 'SUSPECTED_WHITE_PACKAGE'
    } and (int(detection.get('attempts') or 0) >= 2 or fields.get('_detection_retry_exhausted'))
            and not fields.get('_runtime_code'))


def probe_network_dialog(adb, package, evidence_dir, *, runner=subprocess.run, sleep=time.sleep, stop_event=None):
    if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', package):
        return {'confirmed':False, 'status':'invalid_package'}
    deadline = time.monotonic() + 20
    def run(args, timeout=3, data=None):
        if stop_event is not None and stop_event.is_set():
            raise ValueError('已取消')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('检查时间已用尽')
        r = runner(args, capture_output=True, input=data, timeout=min(timeout, remaining))
        if r.returncode:
            raise ValueError('界面或 OCR 不可读')
        return r.stdout
    focus_samples = []
    def focused():
        sample = read_foreground_sample(lambda args: run([adb, *args], 2), package)
        focus_samples.append(sample)
        return sample['status'] == 'target_foreground'
    samples = []
    pngs = []
    try:
        for index in range(2):
            if not focused():
                status = 'target_not_focused' if focus_samples[-1]['status'] == 'other_foreground' else focus_samples[-1]['status']
                return {'confirmed':False, 'status':status, 'focus_samples':focus_samples}
            xml = b''
            try:
                xml = run([adb, 'exec-out', 'uiautomator', 'dump', '/dev/tty'], 3)
            except (ValueError, OSError, subprocess.SubprocessError):
                pass
            nodes = []
            xml = command_text(xml)
            if '<?xml' in xml:
                try:
                    body = xml[xml.index('<?xml'):xml.index('</hierarchy>')+len('</hierarchy>')]
                    nodes = [{'package':n.get('package'), 'text':n.get('text'), 'content_desc':n.get('content-desc')} for n in ET.fromstring(body).iter('node')]
                except Exception:
                    nodes = []
            labels = [str(n.get(k) or '') for n in nodes if n.get('package') == package for k in ('text', 'content_desc') if n.get(k)]
            text = '\n'.join(labels)
            match = network_dialog_match(text)
            source = 'UI nodes'
            png = b''
            # OCR only when hierarchy has no meaningful target text.
            if not match and not google_login_screen(text) and (not text.strip() or (len(labels) <= 2 and len(text.strip()) < 80)):
                engine = shutil.which('tesseract')
                if not engine:
                    return {'confirmed':False, 'status':'ocr_unavailable'}
                png = run([adb, 'exec-out', 'screencap', '-p'], 2)
                langs = command_text(run([engine, '--list-langs'], 1))
                language = 'eng+chi_sim' if 'chi_sim' in langs.splitlines() else 'eng'
                text = command_text(run([engine, 'stdin', 'stdout', '-l', language, '--psm', '6'], 3, png))
                match = network_dialog_match(text)
                source = 'OCR'
            if not focused():
                return {'confirmed':False, 'status':'focus_changed', 'focus_samples':focus_samples}
            if google_login_screen(text):
                return {'confirmed':False, 'status':'google_login_review', 'code':'GOOGLE_LOGIN_REVIEW',
                        'note':'Google 登录待人工确认：请人工确认游客、跳过或其他免登录入口后再继续适配',
                        'source':source, 'focus_samples':focus_samples}
            if not match:
                return {'confirmed':False, 'status':'no_blocking_network_dialog'}
            samples.append({'source':source, 'matched_phrase':match, 'text':text[:2000]})
            pngs.append(png)
            if index == 0:
                if stop_event is not None:
                    if stop_event.wait(2):
                        raise ValueError('已取消')
                else:
                    sleep(2)
        if samples[0]['matched_phrase'] != samples[1]['matched_phrase']:
            return {'confirmed':False, 'status':'dialog_changed'}
        root = Path(evidence_dir)
        root.mkdir(parents=True, exist_ok=True)
        result = {'confirmed':True, 'status':'persistent_network_dialog', 'code':CODE, 'note':NOTE,
                  'package':package, 'samples':samples, 'checked_at':datetime.now().astimezone().isoformat()}
        for i, png in enumerate(pngs):
            if png:
                (root/f'sample_{i+1}.png').write_bytes(png)
        (root/'evidence.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
        result['evidence_path'] = str(root/'evidence.json')
        return result
    except (ValueError, OSError, subprocess.SubprocessError):
        return {'confirmed':False, 'status':'inspection_unavailable_or_timed_out'}
