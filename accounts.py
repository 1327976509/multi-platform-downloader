"""Account state and the shared browser login used by the desktop page."""
import json
import os
import sys
import time
from datetime import datetime
from importlib import import_module
from pathlib import Path
from common import Cancelled, LoginCheckError, sleep


def cookie_values(cookie):
    return {part.partition('=')[0].strip(): part.partition('=')[2].strip()
            for part in cookie.split(';') if '=' in part and part.partition('=')[2].strip()}


def emit_status(result):
    print('@@LOGIN ' + json.dumps(result, ensure_ascii=False), flush=True)


def check_status(platform):
    module = import_module(f'engines.{platform}.auth')
    result = {'platform': platform, 'state': 'logged_out', 'account': '',
              'message': '尚未登录', 'checked_at': datetime.now().strftime('%H:%M')}
    try:
        path = Path(module.COOKIE_FILE)
        if not path.is_file():
            return result
        lines = path.read_text(encoding='utf-8-sig').splitlines()
        cookie = next((line.strip() for line in lines if line.strip() and not line.lstrip().startswith('#')), '')
        if platform == 'bilibili' and cookie and '=' not in cookie:
            cookie = 'SESSDATA=' + cookie
        if not any(name in module.LOGIN_KEYS for name in cookie_values(cookie)):
            return result
        account = module.verify_cookie(cookie)
        if account:
            result.update(state='logged_in', account=account, message='登录有效')
        else:
            result['message'] = '登录已失效'
    except (LoginCheckError, OSError, UnicodeError) as exc:
        result.update(state='unknown', message=str(exc))
    return result

def login(platform, force=False):
    module = import_module(f'engines.{platform}.auth')
    if not force:
        status = check_status(platform)
        emit_status(status)
        if status['state'] == 'logged_in':
            print(f"[校验] 登录有效（{status['account']}），无需打开浏览器。", flush=True)
            return 0
        if status['state'] == 'unknown':
            print('[校验未完成] ' + status['message'], flush=True)
            print('已保留登录信息。可稍后重试，或从登录按钮旁的菜单选择重新获取。', flush=True)
            return 2
    from engines.douyin.douyin_browser import find_browser, ensure_localhost_no_proxy
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options as ChromeOptions
    from selenium.webdriver.edge.options import Options as EdgeOptions
    browser, kind = find_browser()
    if not browser:
        print('[错误] 未找到 Chrome 或 Edge。', flush=True)
        return 1
    ensure_localhost_no_proxy()
    options = ChromeOptions() if kind == 'chrome' else EdgeOptions()
    options.binary_location = browser
    options.add_argument('--user-data-dir=' + str(Path(module.BASE) / '.chrome_profile'))
    options.add_argument('--no-first-run')
    options.add_experimental_option('excludeSwitches', ['enable-automation'])
    driver = webdriver.Chrome(options=options) if kind == 'chrome' else webdriver.Edge(options=options)
    try:
        driver.get('https://www.' + platform + '.com/')
        print('[登录] 请在浏览器完成登录；已有浏览器登录状态时会自动读取并关闭。', flush=True)
        deadline = time.monotonic() + 300
        last_error, last_report = '', 0
        while time.monotonic() < deadline:
            sleep(3)
            values = {item['name']: item['value'] for item in driver.get_cookies() if item.get('value')}
            if not any(key in values for key in module.LOGIN_KEYS):
                continue
            cookie = '; '.join(f'{key}={value}' for key, value in values.items())
            try:
                account = module.verify_cookie(cookie)
            except LoginCheckError as exc:
                try:
                    if platform != 'douyin':
                        raise exc
                    from engines.douyin.douyin_browser import fetch_logged_in_user
                    account = fetch_logged_in_user(driver)
                except LoginCheckError as error:
                    last_error = str(error)
                    if time.monotonic() - last_report > 30:
                        print('[等待校验] ' + last_error, flush=True)
                        last_report = time.monotonic()
                    sleep(8)
                    continue
            if not account:
                continue
            path = Path(module.COOKIE_FILE)
            temp = path.with_suffix('.tmp')
            temp.write_text(cookie + '\n', encoding='utf-8')
            os.replace(temp, path)
            status = {'platform': platform, 'state': 'logged_in', 'account': account,
                      'message': '登录有效', 'checked_at': datetime.now().strftime('%H:%M')}
            emit_status(status)
            print(f'[成功] 登录校验通过，已保存账号 {account} 的登录信息。', flush=True)
            return 0
        print('[超时] 五分钟内未确认登录成功，原有登录信息已保留。' + last_error, flush=True)
        return 1
    finally:
        driver.quit()


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ('bilibili', 'douyin'):
        raise SystemExit('请从下载器页面选择平台登录。')
    platform = sys.argv[1]
    try:
        if '--check' in sys.argv:
            emit_status(check_status(platform))
            return 0
        return login(platform, '--force' in sys.argv)
    except LoginCheckError as exc:
        print('[校验未完成] ' + str(exc), flush=True)
        print('已保留原有登录信息，请稍后重试。', flush=True)
        return 2
    except (Cancelled, KeyboardInterrupt):
        print('已停止登录。', flush=True)
        return 130
    except Exception as exc:
        print(f'[登录失败] {exc}', flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
