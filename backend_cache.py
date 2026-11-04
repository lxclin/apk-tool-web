"""Bounded retries for the package-scoped cache refresh, never a backend write."""
import requests


def refresh_cache(get, *, url, headers, package, timeout, sleep, stop_event=None, on_progress=None):
    last = ''
    for attempt in range(1, 4):
        if stop_event is not None and stop_event.is_set():
            return {'ok':False,'cancelled':True,'attempts':attempt-1,'message':'用户已停止自动化'}
        retry = False
        try:
            response = get(url, headers=headers, params={'package_name':package},
                           timeout=(min(5, max(1, timeout)), min(10, max(1, timeout))))
            response.raise_for_status()
            body = response.json()
            if (isinstance(body, dict) and body.get('code') == 200
                    and str(body.get('message') or '').casefold() == 'success'):
                return {'ok':True,'attempts':attempt,'message':'A2 包缓存刷新成功'}
            last = '清缓存接口未确认成功'
        except requests.exceptions.SSLError:
            last = '缓存服务TLS证书校验失败'
        except (requests.Timeout, requests.ConnectionError) as exc:
            last = f'{type(exc).__name__}: {exc}'
            retry = True
        except requests.HTTPError as exc:
            last = f'HTTP {exc.response.status_code}' if exc.response is not None else 'HTTP请求失败'
            retry = exc.response is not None and exc.response.status_code in {429,500,502,503,504}
        except (requests.RequestException, ValueError) as exc:
            last = f'{type(exc).__name__}: {exc}'
        if not retry or attempt == 3:
            break
        if on_progress:
            on_progress(f'A2缓存刷新连接异常，{attempt}秒后重试（第{attempt+1}/3次）；不重复提交参数')
        if stop_event is not None:
            if stop_event.wait(attempt):
                return {'ok':False,'cancelled':True,'attempts':attempt,'message':'用户已停止自动化'}
        else:
            sleep(attempt)
    return {'ok':False,'attempts':attempt,'message':last}
