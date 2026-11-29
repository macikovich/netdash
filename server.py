# -*- coding: utf-8 -*-
"""NetDash — локальный дашборд состояния сети. Сервер на stdlib, окно через pywebview."""

import concurrent.futures
import http.server
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime

if getattr(sys, 'frozen', False):
    # В exe конфиг лежит рядом с исполняемым файлом, а не во временной папке PyInstaller.
    BASE = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, 'config.json')
# В GUI-сборке (exe без консоли) дочерние консольные процессы не должны мигать окнами.
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# Значения по умолчанию можно переопределить в config.json (см. config.example.json).
# Пустые пути означают «не настроено»: лишние карточки и действия не показываются.
DEFAULTS = {
    'host': '127.0.0.1',
    'port': 8899,
    'launch_mode': 'native',          # native | browser | none
    'refresh_sec': 3,                 # как часто обновлять обзор
    'check_timeout_sec': 8,           # таймаут HTTP-проверок
    'history_points': 60,             # точек на графике задержки
    'window_width': 1280,
    'window_height': 860,
    'proxy': 'http://127.0.0.1:10809',
    'proxy_port': 10809,              # локальный прокси Happ/xray
    'telegram_url': 'https://api.telegram.org/',
    'telegram_exe': '',               # путь к Telegram Desktop (необязательно)
    'browser_exe': '',                # путь к браузеру (необязательно)
    'youtube_url': 'https://www.youtube.com/',
    'discord_url': 'https://discord.com/',
    'discord_media_url': 'https://discord.media/',
    'cloudflare_url': 'https://www.cloudflare.com/cdn-cgi/trace',
    'zapret_dir': '',
    'zapret_exe': 'Zapret.exe',       # имя или полный путь
    'zapret_dpi_exe': 'winws2.exe',
    'zapret_dpi_fallback_exe': 'winws.exe',
    'zapret_db': '',                  # если пусто — zapret_dir/user/settings.sqlite3
    'happ_log': '',
    'happ_exe': 'Happ.exe',
    'xray_exe': 'xray.exe',
    'tun_exe': 'tun2proxy-bin.exe',
    'mtproxy_port': 1353,
}

TEXT_KEYS = tuple(DEFAULTS)
INT_KEYS = {
    'port': (1, 65535, 8899),
    'refresh_sec': (1, 120, 3),
    'check_timeout_sec': (2, 60, 8),
    'history_points': (10, 600, 60),
    'window_width': (640, 3840, 1280),
    'window_height': (480, 2160, 860),
    'proxy_port': (1, 65535, 10809),
    'mtproxy_port': (1, 65535, 1353),
}
ENUM_KEYS = {'launch_mode': ('native', 'browser', 'none', 'native')}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding='utf-8') as f:
            user = json.load(f)
        if isinstance(user, dict):
            cfg.update({k: v for k, v in user.items() if v is not None})
    except FileNotFoundError:
        pass
    except Exception as e:
        print('[NetDash] config.json ignored: %s' % e, flush=True)
    return cfg


def safe_config_key(key):
    """В публичный конфиг не попадают секреты и ключи локального бота."""
    low = str(key).lower()
    return not any(x in low for x in ('bot', 'token', 'watchdog', 'secret', 'password'))


def save_config(body):
    try:
        with open(CONFIG_PATH, encoding='utf-8') as f:
            old = json.load(f)
        if not isinstance(old, dict):
            old = {}
    except Exception:
        old = {}

    cfg = {k: v for k, v in old.items() if safe_config_key(k)}
    for key in TEXT_KEYS:
        if key in INT_KEYS:
            lo, hi, default = INT_KEYS[key]
            try:
                value = int(str(body.get(key, default)).strip())
            except Exception:
                value = default
            cfg[key] = max(lo, min(hi, value))
        elif key in ENUM_KEYS:
            allowed = ENUM_KEYS[key]
            value = str(body.get(key, allowed[-1]) or '').strip().lower()
            cfg[key] = value if value in allowed else allowed[-1]
        else:
            cfg[key] = str(body.get(key, '') or '').strip()
    if not cfg['host']:
        cfg['host'] = '127.0.0.1'

    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return {'ok': True, 'message': 'Сохранено. Перезапустите NetDash, чтобы применить.'}
    except Exception as e:
        return {'ok': False, 'message': 'Не удалось сохранить: ' + str(e)[:160]}


CONFIG = load_config()


def cfg_int(key, default):
    lo, hi, fallback = INT_KEYS.get(key, (0, 10 ** 9, default))
    try:
        return max(lo, min(hi, int(CONFIG.get(key, fallback))))
    except Exception:
        return fallback


HOST = str(CONFIG.get('host') or '127.0.0.1')
PORT = cfg_int('port', 8899)
URL = 'http://%s:%d/' % (HOST, PORT)

LAUNCH_MODE = str(CONFIG.get('launch_mode') or 'native').lower()
REFRESH_SEC = cfg_int('refresh_sec', 3)
CHECK_TIMEOUT = cfg_int('check_timeout_sec', 8)
HISTORY_LEN = cfg_int('history_points', 60)
WINDOW_WIDTH = cfg_int('window_width', 1280)
WINDOW_HEIGHT = cfg_int('window_height', 860)

PROXY = str(CONFIG.get('proxy') or '')
PROXY_PORT = cfg_int('proxy_port', 10809)
MTPROXY_PORT = cfg_int('mtproxy_port', 1353)
TELEGRAM_URL = str(CONFIG.get('telegram_url') or DEFAULTS['telegram_url'])
TELEGRAM_EXE = str(CONFIG.get('telegram_exe') or '')
BROWSER_EXE = str(CONFIG.get('browser_exe') or '')
YOUTUBE_URL = str(CONFIG.get('youtube_url') or DEFAULTS['youtube_url'])
DISCORD_URL = str(CONFIG.get('discord_url') or DEFAULTS['discord_url'])
DISCORD_MEDIA_URL = str(CONFIG.get('discord_media_url') or DEFAULTS['discord_media_url'])
CLOUDFLARE_URL = str(CONFIG.get('cloudflare_url') or DEFAULTS['cloudflare_url'])

ZAPRET_DIR = str(CONFIG.get('zapret_dir') or '')
ZAPRET_EXE = str(CONFIG.get('zapret_exe') or DEFAULTS['zapret_exe'])
ZAPRET_DPI_EXE = str(CONFIG.get('zapret_dpi_exe') or DEFAULTS['zapret_dpi_exe'])
ZAPRET_DPI_FALLBACK = str(CONFIG.get('zapret_dpi_fallback_exe') or DEFAULTS['zapret_dpi_fallback_exe'])
ZAPRET_DB = str(CONFIG.get('zapret_db') or '')
if not ZAPRET_DB and ZAPRET_DIR:
    ZAPRET_DB = os.path.join(ZAPRET_DIR, 'user', 'settings.sqlite3')
HAPP_LOG = str(CONFIG.get('happ_log') or '')
HAPP_EXE = str(CONFIG.get('happ_exe') or DEFAULTS['happ_exe'])
XRAY_EXE = str(CONFIG.get('xray_exe') or DEFAULTS['xray_exe'])
TUN_EXE = str(CONFIG.get('tun_exe') or DEFAULTS['tun_exe'])
ZAPRET_LOG_DIR = os.path.join(ZAPRET_DIR, 'user', 'logs') if ZAPRET_DIR else ''
START_SLEEP = 3

START_TIME = time.time()
HISTORY = {}
HISTORY_LOCK = threading.Lock()
LATEST = {'loading': True, 'ts': time.time(), 'checks': {}}
SHUTDOWN = threading.Event()
LAST_HEARTBEAT = [time.time()]
CLIENT_SEEN = [False]
SERVER = [None]
GUI_MODE = [False]
NATIVE_WINDOW = [None]
WINDOW_CLOSING = [False]

def http_targets():
    return [
        ('youtube', 'YouTube', YOUTUBE_URL, None, '2xx'),
        ('discord', 'Discord — сайт', DISCORD_URL, None, '2xx'),
        ('discord_media', 'Discord — медиа и звонки', DISCORD_MEDIA_URL, None, 'any'),
        ('tg_direct', 'Telegram — напрямую', TELEGRAM_URL, None, 'expected_fail'),
        ('tg_proxy', 'Telegram — через прокси', TELEGRAM_URL, PROXY, '2xx3xx'),
    ]


def log(msg):
    print('[%s] %s' % (datetime.now().strftime('%H:%M:%S'), msg), flush=True)


def http_check(url, proxy=None, timeout=None, head=True, capture=False):
    timeout = CHECK_TIMEOUT if timeout is None else timeout
    args = ['curl.exe', '-s', '--max-time', str(timeout)]
    if head:
        args.append('-I')
    args.append('-o')
    args.append('NUL' if not capture else os.devnull)
    args += ['-w', '%{http_code} %{time_total}']
    if proxy:
        args += ['--proxy', proxy]
    else:
        args += ['--noproxy', '*']
    args.append(url)
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout + 3,
                           creationflags=CREATE_NO_WINDOW)
        parts = p.stdout.strip().split()
        code = parts[0] if parts else '000'
        latency = float(parts[1]) * 1000 if len(parts) > 1 else None
        return code, latency, p.stderr.strip()[:180]
    except Exception as e:
        return '000', None, str(e)[:180]


def target_check(item):
    key, label, url, proxy, expect = item
    code, latency, err = http_check(url, proxy)
    if expect == 'expected_fail':
        # На другой машине Telegram может работать напрямую — это не ошибка.
        ok = code == '000'
        state = 'info'
        value = 'блокирован (ожидаемо)' if ok else 'доступен напрямую (%s)' % code
    elif expect == 'any':
        ok = code not in ('000',)
        state = 'ok' if code.startswith('2') else ('warn' if ok else 'error')
        value = code
    elif expect == '2xx3xx':
        ok = code.startswith('2') or code.startswith('3')
        state = 'ok' if ok else 'error'
        value = code
    else:
        ok = code.startswith('2')
        state = 'ok' if ok else 'error'
        value = code
    with HISTORY_LOCK:
        h = HISTORY.setdefault(key, deque(maxlen=HISTORY_LEN))
        h.append(round(latency, 1) if latency else None)
        history = list(h)
    return {
        'key': key, 'label': label, 'ok': ok, 'state': state,
        'value': value, 'latency_ms': round(latency, 1) if latency else None,
        'error': err, 'history': history,
    }


def proc_running(name):
    try:
        p = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq ' + name, '/NH'],
                           capture_output=True, text=True, timeout=5,
                           creationflags=CREATE_NO_WINDOW)
        return name.lower() in p.stdout.lower()
    except Exception:
        return False


def port_open(port, host='127.0.0.1', timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


PATH_DIR_KEYS = ('zapret_dir',)
PATH_FILE_KEYS = (
    'zapret_exe', 'zapret_dpi_exe', 'zapret_dpi_fallback_exe', 'zapret_db',
    'happ_log', 'happ_exe', 'xray_exe', 'tun_exe', 'telegram_exe', 'browser_exe',
)


def looks_like_process_name(value):
    return bool(value) and not os.path.dirname(value) and ':' not in value and '/' not in value and '\\' not in value


def resolve_path(key, value):
    value = str(value or '').strip()
    if not value:
        return ''
    if os.path.isabs(value):
        return value
    if key.startswith('zapret') and ZAPRET_DIR:
        candidate = os.path.join(ZAPRET_DIR, value)
        if os.path.exists(candidate):
            return candidate
    found = shutil.which(value)
    if found:
        return found
    return os.path.abspath(value)


def path_state(key, value):
    value = str(value or '').strip()
    if not value:
        return {'value': '', 'resolved': '', 'state': 'empty', 'exists': None}
    if key in PATH_DIR_KEYS:
        exists = os.path.isdir(value)
        return {'value': value, 'resolved': os.path.abspath(value),
                'state': 'ok' if exists else 'missing', 'exists': exists}
    resolved = resolve_path(key, value)
    if os.path.exists(resolved):
        return {'value': value, 'resolved': resolved, 'state': 'ok', 'exists': True}
    if looks_like_process_name(value):
        return {'value': value, 'resolved': resolved, 'state': 'process', 'exists': None}
    return {'value': value, 'resolved': resolved, 'state': 'missing', 'exists': False}


def config_status():
    paths = {}
    for key in PATH_DIR_KEYS + PATH_FILE_KEYS:
        paths[key] = path_state(key, CONFIG.get(key, ''))
    names = {
        'zapret_dir': 'Папка Zapret', 'zapret_exe': 'Панель Zapret',
        'zapret_dpi_exe': 'DPI (winws2)', 'zapret_dpi_fallback_exe': 'DPI (winws)',
        'zapret_db': 'База настроек Zapret', 'happ_log': 'Лог Happ',
        'happ_exe': 'Happ', 'xray_exe': 'xray', 'tun_exe': 'tun2proxy',
        'telegram_exe': 'Telegram Desktop', 'browser_exe': 'Браузер',
    }
    marks = {'ok': 'найдено', 'missing': 'НЕ НАЙДЕНО', 'process': 'по имени процесса',
             'empty': 'не задано'}
    lines = []
    for key, info in paths.items():
        lines.append('%s: %s%s' % (
            names.get(key, key), marks[info['state']],
            ' — ' + info['resolved'] if info['state'] == 'ok' else
            (' (' + info['value'] + ')' if info['state'] == 'process' else '')))
    lines += [
        'База Zapret (фактически): %s' % (ZAPRET_DB or 'не задана'),
        'Логи Zapret: %s' % (ZAPRET_LOG_DIR or 'не заданы'),
        'Прокси: %s (порт %s)' % (PROXY or 'не задан', PROXY_PORT),
        'MTProxy: порт %s' % MTPROXY_PORT,
        'Обновление: раз в %s сек, таймаут проверок %s сек' % (REFRESH_SEC, CHECK_TIMEOUT),
        'Запуск: %s, окно %sx%s' % (LAUNCH_MODE, WINDOW_WIDTH, WINDOW_HEIGHT),
    ]
    return {'paths': paths, 'lines': lines, 'effective': {
        'zapret_db': ZAPRET_DB, 'zapret_log_dir': ZAPRET_LOG_DIR,
        'proxy': PROXY, 'proxy_port': PROXY_PORT, 'mtproxy_port': MTPROXY_PORT,
        'refresh_sec': REFRESH_SEC, 'check_timeout_sec': CHECK_TIMEOUT,
        'launch_mode': LAUNCH_MODE,
    }}


def make_status(key, label, ok, state, value, latency=None, history_key=None, detail=''):
    hist = []
    if history_key:
        with HISTORY_LOCK:
            hist = list(HISTORY.get(history_key, []))
    return {
        'key': key, 'label': label, 'ok': bool(ok), 'state': state,
        'value': str(value), 'latency_ms': latency,
        'error': detail, 'history': hist,
    }


def cloudflare_check():
    args = ['curl.exe', '-s', '--noproxy', '*', '--max-time', str(CHECK_TIMEOUT),
            CLOUDFLARE_URL]
    t0 = time.time()
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=CHECK_TIMEOUT + 3,
                           creationflags=CREATE_NO_WINDOW)
        data = dict(line.split('=', 1) for line in p.stdout.splitlines() if '=' in line)
        ms = round((time.time() - t0) * 1000, 1)
        ok = bool(data.get('ip'))
        val = 'colo=%s loc=%s' % (data.get('colo', '?'), data.get('loc', '?'))
        with HISTORY_LOCK:
            h = HISTORY.setdefault('cloudflare', deque(maxlen=HISTORY_LEN))
            h.append(ms if ok else None)
            hist = list(h)
        return make_status('cloudflare', 'Cloudflare', ok, 'ok' if ok else 'error',
                           val, ms, detail='ip=' + data.get('ip', '?'))
    except Exception as e:
        return make_status('cloudflare', 'Cloudflare', False, 'error', 'недоступен', detail=str(e)[:150])


def zapret_db():
    if not ZAPRET_DB or not os.path.exists(ZAPRET_DB):
        return {'configured': False}
    try:
        uri = 'file:' + ZAPRET_DB.replace('\\', '/') + '?mode=ro'
        con = sqlite3.connect(uri, uri=True, timeout=3)
        row = con.execute("select payload from settings_sections where section='program'").fetchone()
        con.close()
        obj = json.loads(row[0]) if row else {}
        return obj
    except Exception as e:
        return {'error': str(e)[:120]}


def system_state():
    import winreg
    vals = {}
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r'Software\Happ\OrganizationDefaults\Preferences\AdvancedSettings')
        for name in ('tun', 'systemProxy', 'tunProvider'):
            try:
                vals['happ_' + name] = winreg.QueryValueEx(k, name)[0]
            except FileNotFoundError:
                vals['happ_' + name] = None
        winreg.CloseKey(k)
    except Exception as e:
        vals['happ_error'] = str(e)[:120]
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r'Software\Microsoft\Windows\CurrentVersion\Internet Settings')
        vals['windows_proxy_enable'] = winreg.QueryValueEx(k, 'ProxyEnable')[0]
        vals['windows_proxy_server'] = winreg.QueryValueEx(k, 'ProxyServer')[0]
        winreg.CloseKey(k)
    except Exception:
        pass
    return vals


def build_snapshot():
    checks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        targets = [t for t in http_targets() if not (t[0] == 'tg_proxy' and not PROXY)]
        futures = [ex.submit(target_check, t) for t in targets]
        futures.append(ex.submit(cloudflare_check))
        for f in futures:
            try:
                checks.append(f.result())
            except Exception as e:
                checks.append(make_status('error', 'Ошибка проверки', False, 'error', str(e)[:100]))
    if not PROXY:
        checks.append(make_status('tg_proxy', 'Telegram API (через прокси)',
                                  False, 'info', 'прокси не настроен'))

    db = zapret_db()
    zapret_cfg = bool(ZAPRET_DB) and bool(db.get('configured', True))
    sysst = system_state()
    dpi = proc_running(ZAPRET_DPI_EXE) or proc_running(ZAPRET_DPI_FALLBACK)
    gui = proc_running(os.path.basename(ZAPRET_EXE))
    mt = port_open(MTPROXY_PORT)
    happ = proc_running(os.path.basename(HAPP_EXE))
    xray = proc_running(os.path.basename(XRAY_EXE))
    tun = proc_running(os.path.basename(TUN_EXE))
    proxy_up = port_open(PROXY_PORT)

    if zapret_cfg:
        checks += [
            make_status('zapret_dpi', 'Обход блокировок (DPI)', dpi, 'ok' if dpi else 'error',
                        'работает' if dpi else 'остановлен', history_key='zapret_dpi'),
            make_status('zapret_gui', 'Панель Zapret', gui, 'ok' if gui else 'error',
                        'работает' if gui else 'не запущен'),
            make_status('mtproxy', 'Локальный MTProxy :%s' % MTPROXY_PORT, mt, 'ok' if mt else 'error',
                        'слушает' if mt else 'не слушает'),
            make_status('zapret_mode', 'Режим обхода',
                        db.get('strategy_launch_method') == 'zapret2_mode' and dpi,
                        'ok' if db.get('strategy_launch_method') == 'zapret2_mode' and dpi else 'warn',
                        '%s / %s' % (db.get('strategy_launch_method', '?'),
                                     db.get('selected_source_preset_file_name_winws2', '?'))),
        ]
        orch_logs = 0
        try:
            orch_logs = len([f for f in os.listdir(ZAPRET_LOG_DIR)
                             if f.startswith('orchestra_') and f.endswith('.log')])
        except Exception:
            pass
        checks.append(make_status('orchestra', 'Дополнительные сервисы', orch_logs == 0,
                                  'ok' if orch_logs == 0 else 'warn',
                                  'логов 0' if orch_logs == 0 else 'логов %d' % orch_logs))
    else:
        checks += [
            make_status('zapret_dpi', 'Обход блокировок (DPI)', False, 'info', 'не настроен', history_key='zapret_dpi'),
            make_status('zapret_gui', 'Панель Zapret', False, 'info', 'не настроен'),
            make_status('mtproxy', 'Локальный MTProxy :%s' % MTPROXY_PORT, False, 'info', 'не настроен'),
            make_status('zapret_mode', 'Режим обхода', False, 'info', 'не настроен'),
            make_status('orchestra', 'Дополнительные сервисы', False, 'info', 'не настроен'),
        ]

    if happ or xray:
        checks += [
            make_status('happ_proxy', 'Локальный прокси :%s' % PROXY_PORT, xray and proxy_up,
                        'ok' if (xray and proxy_up) else 'error',
                        'прокси готов' if (xray and proxy_up) else 'не готов'),
            make_status('happ_tun', 'TUN-режим (должен быть выкл.)', not tun,
                        'ok' if not tun else 'warn',
                        'выключен' if not tun else 'ВКЛЮЧЁН — конфликт'),
        ]
    else:
        checks += [
            make_status('happ_proxy', 'Локальный прокси :%s' % PROXY_PORT, False, 'info', 'Прокси не найден'),
            make_status('happ_tun', 'TUN-режим (должен быть выкл.)', False, 'info', 'Прокси не найден'),
        ]

    zapret_path = path_state('zapret_exe', ZAPRET_EXE)
    if zapret_path['state'] in ('ok', 'missing'):
        checks.append(make_status(
            'zapret_path', 'Путь к Zapret', zapret_path['state'] == 'ok',
            'ok' if zapret_path['state'] == 'ok' else 'warn',
            zapret_path['resolved'] if zapret_path['state'] == 'ok' else 'не найден',
            detail=ZAPRET_EXE))
    for key, label, card_key in (
        ('telegram_exe', 'Telegram Desktop', 'telegram_app'),
        ('browser_exe', 'Браузер (своя кнопка)', 'browser_app'),
    ):
        value = str(CONFIG.get(key) or '')
        if not value:
            continue
        st = path_state(key, value)
        ok = st['state'] == 'ok'
        checks.append(make_status(card_key, label, ok, 'ok' if ok else 'error',
                                  st['resolved'] if ok else 'не найден', detail=value))

    order = ['zapret_dpi', 'zapret_mode', 'zapret_gui', 'mtproxy', 'zapret_path', 'youtube', 'discord',
             'discord_media', 'cloudflare', 'tg_direct', 'tg_proxy', 'telegram_app',
             'happ_proxy', 'happ_tun', 'orchestra', 'browser_app']
    bykey = {c['key']: c for c in checks}
    ordered = [bykey[k] for k in order if k in bykey] + [c for c in checks if c['key'] not in order]

    return {
        'ts': time.time(),
        'uptime': int(time.time() - START_TIME),
        'checks': ordered,
        'system': {
            'zapret_configured': zapret_cfg,
            'happ': happ, 'xray': xray, 'tun': tun,
            'windows_proxy_enable': sysst.get('windows_proxy_enable'),
            'happ_tun_setting': sysst.get('happ_tun'),
            'happ_system_proxy_setting': sysst.get('happ_systemProxy'),
            'dpi_autostart': db.get('dpi_autostart'),
            'refresh_sec': REFRESH_SEC,
            'launch_mode': LAUNCH_MODE,
        },
    }


def monitor_thread():
    while not SHUTDOWN.is_set():
        try:
            snap = build_snapshot()
            LATEST.clear()
            LATEST.update(snap)
            LATEST['loading'] = False
        except Exception as e:
            log('snapshot error: %s' % e)
        deadline = time.time() + REFRESH_SEC
        while not SHUTDOWN.is_set() and time.time() < deadline:
            time.sleep(0.2)
    while not SHUTDOWN.is_set():
        time.sleep(0.2)


def heartbeat_guard():
    while not SHUTDOWN.is_set():
        time.sleep(2)
        # В нативном окне вкладка не «закрывается», поэтому автостоп не нужен.
        if GUI_MODE[0]:
            continue
        if CLIENT_SEEN[0] and time.time() - LAST_HEARTBEAT[0] > 12:
            log('no heartbeat for 12s - stopping server')
            request_shutdown()
            return


def request_shutdown(delay=0.4):
    if SHUTDOWN.is_set():
        return

    def do():
        time.sleep(delay)
        SHUTDOWN.set()
        if not WINDOW_CLOSING[0] and NATIVE_WINDOW[0] is not None:
            try:
                NATIVE_WINDOW[0].destroy()
            except Exception:
                pass
        srv = SERVER[0]
        if srv:
            threading.Thread(target=srv.shutdown, daemon=True).start()
    threading.Thread(target=do, daemon=True).start()


HTML = r'''<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NetDash — состояние сети</title>
<style>
:root{--bg:#0b1017;--card:#141b26;--card2:#1a2331;--line:#263244;--text:#e6edf7;--muted:#8b9bb0;--ok:#3fd47a;--warn:#ffc857;--err:#ff5c6c;--info:#6ea8fe;--accent:#7c5cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 "Segoe UI",system-ui,sans-serif}
header{display:flex;align-items:center;gap:16px;padding:16px 22px;border-bottom:1px solid var(--line);background:#0e141d;position:sticky;top:0;z-index:5;flex-wrap:wrap}
h1{font-size:19px;margin:0;letter-spacing:.3px}.logo{color:var(--accent);font-weight:800}
.clock{color:var(--muted);font-variant-numeric:tabular-nums;margin-left:auto}
.server-pill{padding:6px 11px;border-radius:20px;background:#13251b;border:1px solid #245237;color:var(--ok);font-size:12px;cursor:pointer}
.server-pill:hover{border-color:var(--ok)}
main{padding:18px 22px 60px;max-width:1500px;margin:0 auto}
.summary{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;min-width:130px}
.stat b{display:block;font-size:21px;font-variant-numeric:tabular-nums}.stat span{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.6px}
.tabs{display:flex;gap:6px;margin-bottom:16px;border-bottom:1px solid var(--line)}
.tab{padding:9px 15px;background:none;border:0;color:var(--muted);cursor:pointer;border-bottom:2px solid transparent;font-size:14px}
.tab.active{color:var(--text);border-color:var(--accent)}
.panel{display:none}.panel.active{display:block}
.columns{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;align-items:start}
.column{background:rgba(255,255,255,.025);border:1px solid var(--line);border-radius:14px;padding:12px}
.column>h2{margin:0 0 10px;font-size:13px;color:var(--muted);text-transform:uppercase;letter-spacing:.8px}
.grid{display:grid;grid-template-columns:1fr;gap:8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;position:relative;overflow:hidden}
.card:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--muted)}
.card.ok:before{background:var(--ok)}.card.warn:before{background:var(--warn)}.card.error:before{background:var(--err)}.card.info:before{background:var(--info)}
.card h3{margin:0 0 6px;font-size:13px;color:var(--muted);font-weight:600}
.card .value{font-size:17px;font-weight:700;word-break:break-word}
.card .lat{color:var(--muted);font-size:12px;margin-top:3px;font-variant-numeric:tabular-nums}
.spark{height:26px;margin-top:8px;width:100%;display:block}
.box{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}
.box h2{margin:0 0 12px;font-size:15px}
label{display:block;color:var(--muted);font-size:12px;margin:8px 0 4px}
input,select,button,textarea{font:inherit}
input,select{width:100%;background:#0d141e;border:1px solid var(--line);color:var(--text);border-radius:7px;padding:8px 10px}
button{background:var(--accent);border:0;color:#fff;border-radius:7px;padding:8px 14px;cursor:pointer;font-weight:600}
button:hover{filter:brightness(1.15)}button.ghost{background:#223047;color:var(--text)}button.danger{background:#3a1c22;color:#ff8e9b;border:1px solid #6e2b36}
.row{display:flex;gap:10px;align-items:end;flex-wrap:wrap}.row>div{flex:1;min-width:180px}
pre{background:#090e15;border:1px solid var(--line);border-radius:8px;padding:12px;overflow:auto;max-height:460px;white-space:pre-wrap;word-break:break-word;font:12px/1.5 Consolas,monospace;color:#c9d6e8}
.hint{color:var(--muted);font-size:12px;margin-top:8px}
.setting-group{border:1px solid var(--line);border-radius:10px;padding:12px;margin-top:12px;background:rgba(255,255,255,.02)}
.setting-group>h3{margin:0 0 8px;font-size:13px;color:var(--accent)}
.settings-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 14px}
.settings-grid .field label{margin-top:4px}
.settings-grid .wide{grid-column:1/-1}
#configStatus{font-size:12px;max-height:260px}
@media(max-width:760px){.settings-grid{grid-template-columns:1fr}}
.quick{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}.quick button{background:#223047;font-weight:500;padding:5px 9px;font-size:12px}
.actions{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px}
.action{background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:13px;display:flex;flex-direction:column;gap:8px}
.action span{font-size:12px;color:var(--muted)}
#toast{position:fixed;right:20px;bottom:20px;background:#1d2a3b;border:1px solid var(--line);padding:11px 15px;border-radius:9px;max-width:380px;display:none;z-index:20}
.loading{color:var(--muted);padding:30px;text-align:center}
@media(max-width:1100px){.columns{grid-template-columns:1fr 1fr}}
@media(max-width:760px){.columns{grid-template-columns:1fr}}
</style></head><body>
<header><h1><span class="logo">NetDash</span> · контроль сети</h1>
<div class="server-pill" id="serverPill" title="Остановить NetDash и закрыть окно">сервер жив · stop</div>
<div class="clock" id="clock"></div></header>
<main>
<div class="summary" id="summary"></div>
<div class="tabs">
<button class="tab active" data-tab="overview">Обзор</button>
<button class="tab" data-tab="tools">Инструменты</button>
<button class="tab" data-tab="logs">Логи</button>
<button class="tab" data-tab="actions">Действия</button>
<button class="tab" data-tab="settings">Настройки</button>
</div>

<section class="panel active" id="overview">
<div class="columns" id="columns">
  <div class="column"><h2>Пинг</h2><div class="grid" data-group="ping"><div class="loading">загрузка…</div></div></div>
  <div class="column"><h2>Режимы</h2><div class="grid" data-group="mode"><div class="loading">загрузка…</div></div></div>
  <div class="column"><h2>Прочее</h2><div class="grid" data-group="other"><div class="loading">загрузка…</div></div></div>
</div>
</section>

<section class="panel" id="tools">
<div class="box"><h2>Ping / Traceroute / DNS / HTTP / TCP-порт</h2>
<label>Хост или URL</label><input id="toolTarget" value="api.telegram.org" placeholder="example.com или https://...">
<div class="quick"><button data-quick="api.telegram.org">api.telegram.org</button><button data-quick="www.youtube.com">youtube</button><button data-quick="discord.com">discord</button><button data-quick="1.1.1.1">1.1.1.1</button><button data-quick="cloudflare.com">cloudflare</button></div>
<div class="row" style="margin-top:12px">
<div><label>Ping (кол-во)</label><input id="pingCount" type="number" value="4" min="1" max="10"></div>
<div><label>HTTP через</label><select id="httpProxy"><option value="">напрямую</option><option value="proxy">локальный прокси из config.json</option></select></div>
<div><label>TCP-порт</label><input id="tcpPort" type="number" value="443" min="1" max="65535"></div>
</div>
<div class="quick" style="margin-top:14px"><button id="btnPing">Ping</button><button class="ghost" id="btnTrace">Traceroute</button><button class="ghost" id="btnDns">DNS</button><button class="ghost" id="btnHttp">HTTP HEAD</button><button class="ghost" id="btnPort">TCP port</button></div>
<h2 style="margin-top:18px">Результат</h2><pre id="toolOut">—</pre></div>
</section>

<section class="panel" id="logs">
<div class="box"><div class="row"><div><label>Лог</label><select id="logName"><option value="zapret">Zapret — последний</option><option value="happ">Happ — daemon</option></select></div><div style="flex:0"><label>&nbsp;</label><button id="btnLog">Обновить</button></div></div>
<pre id="logOut" style="margin-top:12px">—</pre></div></section>

<section class="panel" id="actions">
<div class="box"><h2>Быстрые действия</h2><div class="actions">
<div class="action"><b>Перезапустить обход блокировок</b><span>остановить и поднять DPI заново</span><button data-action="restart_zapret">Перезапустить</button></div>
<div class="action"><b>Аварийно выключить DPI</b><span>если сайты стали открываться хуже</span><button class="danger" data-action="stop_dpi">Стоп DPI</button></div>
<div class="action"><b>Включить DPI</b><span>через перезапуск панели Zapret</span><button data-action="start_dpi">Включить</button></div>
<div class="action"><b>Переподключить прокси</b><span>только локальный прокси, без TUN</span><button data-action="happ_reconnect">Переподключить</button></div>
<div class="action"><b>Открыть панель Zapret</b><span>пресеты и автозапуск</span><button class="ghost" data-action="open_zapret">Открыть</button></div>
<div class="action"><b>Открыть панель Happ</b><span>проверить сервер и транспорт</span><button class="ghost" data-action="open_happ">Открыть</button></div>
<div class="action"><b>Открыть Telegram Desktop</b><span>если указан путь в настройках</span><button class="ghost" data-action="open_telegram">Открыть</button></div>
<div class="action"><b>Открыть браузер</b><span>если указан путь в настройках</span><button class="ghost" data-action="open_browser_app">Открыть</button></div>
</div><p class="hint">Действия локальные и обратимые. Кнопки работают, только если путь к программе указан в настройках.</p></div>
</section>

<section class="panel" id="settings">
<div class="box"><h2>Настройки</h2>
<p class="hint">Всё можно менять здесь, без редактирования файлов. Пустые пути = проверка не включается. После сохранения перезапустите NetDash — exe или cmd, что вы используете.</p>
<div id="settingsFields"><div class="loading">загрузка настроек…</div></div>
<div class="quick" style="margin-top:14px"><button id="btnSaveConfig">Сохранить</button><button class="ghost" id="btnLoadConfig">Перечитать файл</button><button class="ghost" id="btnCheckPaths">Проверить пути</button></div>
<pre id="configOut" style="margin-top:12px">—</pre>
<h3 style="margin:16px 0 6px;font-size:13px">Что реально найдено на этом ПК</h3>
<pre id="configStatus">—</pre>
</div>
<div class="box"><h2>Что к чему, простыми словами</h2>
<p class="hint">• <b>Зелёная карточка</b> — сервис отвечает нормально.<br>
• <b>Красная</b> — не отвечает или отвечает с ошибкой.<br>
• <b>Жёлтая</b> — работает, но есть нюанс.<br>
• <b>Синяя</b> — просто информация: «не настроено» или «ожидаемо заблокировано».</p>
<p class="hint">Кнопки «Стоп DPI» и «Включить DPI» нужны, если после изменений сайты стали открываться хуже. Прокси нужен только для Telegram, если напрямую он не работает.</p>
</div>
</section>
</main>
<div id="toast"></div>
<script>
const $ = s => document.querySelector(s);
const fmt = n => n===null||n===undefined ? '—' : (n>=1000 ? (n/1000).toFixed(2)+' s' : Math.round(n)+' ms');
function toast(t){const e=$('#toast');e.textContent=t;e.style.display='block';clearTimeout(e._t);e._t=setTimeout(()=>e.style.display='none',4000)}
function spark(arr){
  const pts=(arr||[]).filter(x=>x!==null&&x!==undefined);
  if(pts.length<2) return '<svg class="spark"></svg>';
  const mx=Math.max(...pts,1), mn=Math.min(...pts,0), rng=mx-mn||1;
  const d=pts.map((v,i)=>`${(i/(pts.length-1)*100).toFixed(1)},${(24-(v-mn)/rng*20).toFixed(1)}`).join(' ');
  return `<svg class="spark" viewBox="0 0 100 26" preserveAspectRatio="none"><polyline points="${d}" fill="none" stroke="#6ea8fe" stroke-width="1.6" vector-effect="non-scaling-stroke"/></svg>`;
}
const GROUPS={
  ping:['youtube','discord','discord_media','cloudflare','tg_direct','tg_proxy'],
  mode:['zapret_dpi','zapret_mode','mtproxy','zapret_path','happ_proxy','happ_tun'],
  other:['zapret_gui','orchestra']
};
const GROUP_KEYS=new Set(Object.values(GROUPS).flat());
const cardHtml=c=>`<div class="card ${c.state}">
    <h3>${c.label}</h3><div class="value">${c.value}</div>
    <div class="lat">${c.latency_ms!==null&&c.latency_ms!==undefined?fmt(c.latency_ms):(c.error?String(c.error).slice(0,60):'')}</div>
    ${spark(c.history)}</div>`;
function render(s){
  if(s.loading) return;
  const ok=s.checks.filter(c=>c.state==='ok').length;
  const err=s.checks.filter(c=>c.state==='error').length;
  const warn=s.checks.filter(c=>c.state==='warn').length;
  $('#summary').innerHTML=`
   <div class="stat"><b>${ok}/${s.checks.length}</b><span>в норме</span></div>
   <div class="stat"><b style="color:var(--err)">${err}</b><span>проблемы</span></div>
   <div class="stat"><b style="color:var(--warn)">${warn}</b><span>внимание</span></div>
   <div class="stat"><b>${Math.floor(s.uptime/60)}м ${s.uptime%60}с</b><span>аптайм панели</span></div>
   <div class="stat"><b>${new Date(s.ts*1000).toLocaleTimeString('ru-RU')}</b><span>обновлено</span></div>`;
  const byKey=new Map(s.checks.map(c=>[c.key,c]));
  for(const [group,keys] of Object.entries(GROUPS)){
    const cards=keys.map(k=>byKey.get(k)).filter(Boolean);
    if(group==='other'){
      cards.push(...s.checks.filter(c=>!GROUP_KEYS.has(c.key)));
    }
    document.querySelector(`[data-group="${group}"]`).innerHTML=
      cards.length?cards.map(cardHtml).join(''):'<div class="hint">нет данных</div>';
  }
}
function heartbeat(){fetch('/api/heartbeat',{method:'POST'}).catch(()=>{});}
setInterval(heartbeat,2000);heartbeat();
setInterval(()=>$('#clock').textContent=new Date().toLocaleString('ru-RU'),1000);
document.querySelectorAll('.tab').forEach(t=>t.onclick=()=>{
  document.querySelectorAll('.tab').forEach(x=>x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(x=>x.classList.remove('active'));
  t.classList.add('active');$('#'+t.dataset.tab).classList.add('active');});
document.querySelectorAll('[data-quick]').forEach(b=>b.onclick=()=>$('#toolTarget').value=b.dataset.quick);
$('#serverPill').onclick=async()=>{if(!confirm('Остановить NetDash? Окно или вкладка закроется.'))return;await fetch('/api/shutdown',{method:'POST'});toast('NetDash останавливается…')};
async function tool(name,body){
  $('#toolOut').textContent='выполняется…';
  try{const r=await fetch('/api/tool/'+name,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});const j=await r.json();$('#toolOut').textContent=j.output||JSON.stringify(j,null,2);}
  catch(e){$('#toolOut').textContent='Ошибка: '+e}
}
const tgt=()=>$('#toolTarget').value.trim();
$('#btnPing').onclick=()=>tool('ping',{host:tgt(),count:+$('#pingCount').value||4});
$('#btnTrace').onclick=()=>tool('trace',{host:tgt()});
$('#btnDns').onclick=()=>tool('dns',{host:tgt()});
$('#btnHttp').onclick=()=>tool('http',{url:tgt(),proxy:$('#httpProxy').value==='proxy'});
$('#btnPort').onclick=()=>tool('port',{host:tgt(),port:+$('#tcpPort').value||443});
async function loadLog(){
  $('#logOut').textContent='загрузка…';
  const r=await fetch('/api/logs?name='+encodeURIComponent($('#logName').value));
  const j=await r.json();$('#logOut').textContent=j.output||j.error||'пусто';
}
$('#btnLog').onclick=loadLog;
const SETTINGS_GROUPS=[
 {title:'Запуск и обновление',fields:[
  {k:'launch_mode',l:'Как открывать NetDash',t:'select',o:[['native','своё окно (рекомендуется)'],['browser','обычный браузер'],['none','только сервер, без окна']]},
  {k:'refresh_sec',l:'Обновлять обзор, сек',t:'number'},
  {k:'check_timeout_sec',l:'Таймаут проверок, сек',t:'number'},
  {k:'history_points',l:'Точек на графике',t:'number'},
  {k:'window_width',l:'Ширина окна',t:'number'},
  {k:'window_height',l:'Высота окна',t:'number'}
 ]},
 {title:'Сеть и порты',fields:[
  {k:'host',l:'Адрес сервера',p:'127.0.0.1'},
  {k:'port',l:'Порт NetDash',t:'number'},
  {k:'proxy',l:'HTTP-прокси для Telegram',p:'http://127.0.0.1:10809',w:true},
  {k:'proxy_port',l:'Порт локального прокси (Happ)',t:'number'},
  {k:'mtproxy_port',l:'Порт MTProxy',t:'number'}
 ]},
 {title:'Адреса проверок',fields:[
  {k:'telegram_url',l:'Telegram API',p:'https://api.telegram.org/',w:true},
  {k:'youtube_url',l:'YouTube',p:'https://www.youtube.com/',w:true},
  {k:'discord_url',l:'Discord — сайт',p:'https://discord.com/',w:true},
  {k:'discord_media_url',l:'Discord — медиа',p:'https://discord.media/',w:true},
  {k:'cloudflare_url',l:'Cloudflare trace',p:'https://www.cloudflare.com/cdn-cgi/trace',w:true}
 ]},
 {title:'Пути к программам и файлам',fields:[
  {k:'zapret_dir',l:'Папка Zapret',p:'E:\\Programs\\Zapret\\Dev',w:true},
  {k:'zapret_exe',l:'Панель Zapret (exe или имя)',p:'Zapret.exe'},
  {k:'zapret_dpi_exe',l:'DPI — основной процесс',p:'winws2.exe'},
  {k:'zapret_dpi_fallback_exe',l:'DPI — запасной процесс',p:'winws.exe'},
  {k:'zapret_db',l:'База Zapret (только если лежит нестандартно)',p:'обычно пусто — берётся из папки Zapret',w:true},
  {k:'happ_exe',l:'Happ (exe или имя)',p:'Happ.exe'},
  {k:'xray_exe',l:'xray (exe или имя)',p:'xray.exe'},
  {k:'tun_exe',l:'tun2proxy (exe или имя)',p:'tun2proxy-bin.exe'},
  {k:'happ_log',l:'Лог Happ',p:'C:\\ProgramData\\Happ\\logs\\happd.log',w:true},
  {k:'telegram_exe',l:'Telegram Desktop (путь к exe)',p:'C:\\Users\\...\\Telegram.exe',w:true},
  {k:'browser_exe',l:'Браузер (путь к exe)',p:'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',w:true}
 ]}
];
const SETTING_FIELDS=SETTINGS_GROUPS.flatMap(g=>g.fields);
function renderSettings(j){
  $('#settingsFields').innerHTML=SETTINGS_GROUPS.map(g=>'<div class="setting-group"><h3>'+g.title+'</h3><div class="settings-grid">'+g.fields.map(f=>{
    const id='cfg_'+f.k,cls='field'+(f.w?' wide':'');
    let input;
    if(f.t==='select'){
      input='<select data-cfg="'+f.k+'" id="'+id+'">'+f.o.map(o=>'<option value="'+o[0]+'">'+o[1]+'</option>').join('')+'</select>';
    }else{
      input='<input data-cfg="'+f.k+'" id="'+id+'" type="'+(f.t||'text')+'" placeholder="'+(f.p||'')+'"'+(f.t==='number'?' min="0"':'')+'>';
    }
    return '<div class="'+cls+'"><label for="'+id+'">'+f.l+'</label>'+input+'</div>';
  }).join('')+'</div></div>').join('');
  for(const f of SETTING_FIELDS){
    const el=document.querySelector('[data-cfg="'+f.k+'"]');
    if(el && j[f.k]!==undefined && j[f.k]!==null) el.value=j[f.k];
  }
}
async function checkConfig(){
  try{
    const r=await fetch('/api/config/status');const j=await r.json();
    $('#configStatus').textContent=(j.lines||[]).join('\n');
  }catch(e){$('#configStatus').textContent='Ошибка проверки: '+e}
}
async function loadConfig(){
  try{
    const r=await fetch('/api/config');const j=await r.json();
    renderSettings(j);
    await checkConfig();
    $('#configOut').textContent='Текущие настройки загружены. '+SETTING_FIELDS.length+' полей.';
  }catch(e){$('#configOut').textContent='Ошибка чтения: '+e}
}
async function saveConfig(){
  const body={};
  for(const f of SETTING_FIELDS){
    const el=document.querySelector('[data-cfg="'+f.k+'"]');
    if(!el) continue;
    body[f.k]=f.t==='number' ? (el.value===''?'':Number(el.value)) : el.value.trim();
  }
  try{
    const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json();$('#configOut').textContent=j.message||'Сохранено';toast(j.message||'Настройки сохранены');
    await checkConfig();
  }catch(e){$('#configOut').textContent='Ошибка сохранения: '+e}
}
$('#btnLoadConfig').onclick=loadConfig;
$('#btnSaveConfig').onclick=saveConfig;
$('#btnCheckPaths').onclick=checkConfig;
loadConfig();
document.querySelectorAll('[data-action]').forEach(b=>b.onclick=async()=>{
  const a=b.dataset.action;
  if(!confirm('Выполнить: '+b.parentElement.querySelector('b').textContent+'?'))return;
  b.disabled=true;const old=b.textContent;b.textContent='…';
  try{const r=await fetch('/api/action/'+a,{method:'POST'});const j=await r.json();toast(j.message||'готово');}
  catch(e){toast('Ошибка: '+e)}finally{b.disabled=false;b.textContent=old;}}
);
const es=new EventSource('/api/stream');
es.onmessage=e=>{try{render(JSON.parse(e.data))}catch(_){}};
es.onerror=()=>{$('#summary').innerHTML='<div class="stat"><b>нет связи</b><span>с сервером</span></div>'};
</script></body></html>'''


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def send_text(self, text, content_type='text/html; charset=utf-8', code=200):
        data = text.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def body_json(self):
        try:
            n = int(self.headers.get('Content-Length', '0'))
            return json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/':
            self.send_text(HTML)
        elif path == '/api/snapshot':
            self.send_json(LATEST)
        elif path == '/api/stream':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self.end_headers()
            CLIENT_SEEN[0] = True
            LAST_HEARTBEAT[0] = time.time()
            try:
                last = None
                while not SHUTDOWN.is_set():
                    payload = json.dumps(LATEST, ensure_ascii=False)
                    if payload != last:
                        self.wfile.write(('data: ' + payload + '\n\n').encode('utf-8'))
                        self.wfile.flush()
                        last = payload
                    time.sleep(1)
            except Exception:
                pass
        elif path == '/api/logs':
            self.send_json({'output': read_log(self.path.split('name=', 1)[-1] if 'name=' in self.path else 'zapret')})
        elif path == '/api/config':
            self.send_json(load_config())
        elif path == '/api/config/status':
            self.send_json(config_status())
        elif path == '/api/health':
            self.send_json({'ok': True, 'uptime': int(time.time() - START_TIME)})
        else:
            self.send_json({'error': 'not found'}, 404)

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if path == '/api/heartbeat':
            CLIENT_SEEN[0] = True
            LAST_HEARTBEAT[0] = time.time()
            self.send_json({'ok': True})
        elif path == '/api/shutdown':
            self.send_json({'ok': True, 'message': 'stopping'})
            request_shutdown()
        elif path == '/api/config':
            self.send_json(save_config(self.body_json()))
        elif path.startswith('/api/tool/'):
            name = path.rsplit('/', 1)[-1]
            self.send_json(tool_run(name, self.body_json()))
        elif path.startswith('/api/action/'):
            name = path.rsplit('/', 1)[-1]
            self.send_json(action_run(name))
        else:
            self.send_json({'error': 'not found'}, 404)


def read_log(name):
    if name == 'zapret' and not ZAPRET_LOG_DIR:
        return 'путь к логам Zapret не настроен в настройках'
    if name == 'happ' and not HAPP_LOG:
        return 'путь к логу Happ не настроен в настройках'
    paths = {
        'zapret': lambda: max([os.path.join(ZAPRET_LOG_DIR, f) for f in os.listdir(ZAPRET_LOG_DIR)
                               if (f.startswith('final_scheme') or f.startswith('zapret_tg_test')) and f.endswith('.log')],
                              key=os.path.getmtime, default=None),
        'happ': lambda: HAPP_LOG,
    }
    try:
        p = paths.get(name, paths['zapret'])()
        if not p or not os.path.exists(p):
            return 'лог не найден'
        with open(p, encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        return ''.join(lines[-120:])
    except Exception as e:
        return 'ошибка чтения: ' + str(e)[:200]


def tool_run(name, body):
    host = str(body.get('host') or body.get('url') or '').strip()
    if not host:
        return {'output': 'пустой запрос'}
    if name == 'ping':
        count = max(1, min(10, int(body.get('count', 4))))
        try:
            p = subprocess.run(['ping', '-n', str(count), '-w', '1200', host],
                               capture_output=True, text=True, timeout=count * 2 + 8,
                               creationflags=CREATE_NO_WINDOW)
            return {'output': (p.stdout or '') + (p.stderr or '')}
        except Exception as e:
            return {'output': 'ошибка: ' + str(e)[:200]}
    if name == 'trace':
        try:
            p = subprocess.run(['tracert', '-d', '-h', '20', '-w', '600', host],
                               capture_output=True, text=True, timeout=55,
                               creationflags=CREATE_NO_WINDOW)
            return {'output': (p.stdout or '') + (p.stderr or '')}
        except Exception as e:
            return {'output': 'ошибка или таймаут: ' + str(e)[:200]}
    if name == 'dns':
        try:
            infos = socket.getaddrinfo(host, None)
            ips = sorted(set(i[4][0] for i in infos))
            return {'output': '\n'.join(ips)}
        except Exception as e:
            return {'output': 'ошибка DNS: ' + str(e)[:200]}
    if name == 'http':
        url = host if host.startswith('http') else 'https://' + host
        proxy = PROXY if body.get('proxy') else None
        code, ms, err = http_check(url, proxy, timeout=12, head=True)
        return {'output': 'URL: %s\nКод: %s\nВремя: %s\nОшибка: %s' % (
            url, code, fmt_ms(ms), err or '—')}
    if name == 'port':
        try:
            port = int(body.get('port', 443))
        except Exception:
            port = 443
        t0 = time.time()
        ok = port_open(port, host, timeout=3)
        return {'output': '%s:%s — %s (%.0f ms)' % (host, port, 'открыт' if ok else 'закрыт/таймаут',
                                                    (time.time() - t0) * 1000)}
    return {'output': 'неизвестный инструмент'}


def fmt_ms(ms):
    return '—' if ms is None else ('%.1f ms' % ms)


def taskkill(names):
    out = []
    for n in names:
        p = subprocess.run(['taskkill', '/F', '/IM', n], capture_output=True, text=True, timeout=15,
                           creationflags=CREATE_NO_WINDOW)
        out.append('%s: rc=%d' % (n, p.returncode))
    return '; '.join(out)


def zapret_launcher():
    st = path_state('zapret_exe', ZAPRET_EXE)
    if st['state'] == 'ok' and os.path.isfile(st['resolved']):
        return st['resolved']
    lnk = os.path.join(ZAPRET_DIR, 'Zapret.lnk') if ZAPRET_DIR else ''
    return lnk if lnk and os.path.exists(lnk) else ''


def action_run(name):
    try:
        if name in ('restart_zapret', 'start_dpi', 'open_zapret'):
            launcher = zapret_launcher()
            if not launcher:
                return {'message': 'Укажите путь к Zapret или папку Zapret в настройках'}
            if name == 'open_zapret':
                os.startfile(launcher)
                return {'message': 'GUI Zapret открыт: ' + launcher}
            dpi_names = [os.path.basename(ZAPRET_DPI_EXE), os.path.basename(ZAPRET_DPI_FALLBACK),
                         os.path.basename(ZAPRET_EXE)]
            taskkill(sorted(set(dpi_names)))
            time.sleep(2)
            os.startfile(launcher)
            time.sleep(12)
            dpi = proc_running(os.path.basename(ZAPRET_DPI_EXE)) or proc_running(
                os.path.basename(ZAPRET_DPI_FALLBACK))
            return {'message': 'Zapret GUI перезапущен, DPI %s' % ('работает' if dpi else 'НЕ запустился')}
        if name == 'stop_dpi':
            names = [os.path.basename(ZAPRET_DPI_EXE), os.path.basename(ZAPRET_DPI_FALLBACK)]
            return {'message': taskkill(sorted(set(names)))}
        if name == 'happ_reconnect':
            if not (proc_running(os.path.basename(HAPP_EXE)) or proc_running(os.path.basename(XRAY_EXE))):
                return {'message': 'Happ не найден на этом ПК'}
            os.startfile('happ://disconnect')
            time.sleep(5)
            os.startfile('happ://connect')
            time.sleep(10)
            return {'message': 'Happ переподключён: прокси %s, tun2proxy %s' % (
                'готов' if port_open(PROXY_PORT) else 'не готов',
                'ЕСТЬ' if proc_running(os.path.basename(TUN_EXE)) else 'нет')}
        if name == 'open_happ':
            os.startfile('happ://open')
            return {'message': 'GUI Happ открыт'}
        if name in ('open_telegram', 'open_browser_app'):
            key = 'telegram_exe' if name == 'open_telegram' else 'browser_exe'
            st = path_state(key, CONFIG.get(key, ''))
            if st['state'] != 'ok':
                label = 'Telegram' if key == 'telegram_exe' else 'браузер'
                return {'message': '%s не найден. Укажите полный путь в настройках.' % label}
            os.startfile(st['resolved'])
            return {'message': 'Открыто: ' + st['resolved']}
        return {'message': 'неизвестное действие'}
    except Exception as e:
        return {'message': 'ошибка: ' + str(e)[:200]}


def show_error(message):
    log('ERROR: %s' % message)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(message), 'NetDash — ошибка', 0x10)
    except Exception:
        pass


def webview2_ready():
    """Без WebView2 pywebview упадёт на старый IE — лучше сразу открыть браузер."""
    try:
        from webview.platforms.winforms import _is_chromium
        return bool(_is_chromium())
    except Exception:
        return False


def open_browser():
    opener = os.startfile if hasattr(os, 'startfile') else webbrowser.open
    threading.Timer(0.8, lambda: opener(URL)).start()


def start_native_window():
    if not webview2_ready():
        log('WebView2 not found - falling back to browser')
        return False
    try:
        import webview
        window = webview.create_window(
            'NetDash — состояние сети', URL,
            width=WINDOW_WIDTH, height=WINDOW_HEIGHT,
            min_size=(min(900, WINDOW_WIDTH), min(600, WINDOW_HEIGHT)),
            background_color='#0b1017', resizable=True,
        )
        if window is None:
            return False

        def on_closing():
            WINDOW_CLOSING[0] = True
            log('native window closed - stopping server')
            request_shutdown(delay=0)

        window.events.closing += on_closing
        NATIVE_WINDOW[0] = window
        GUI_MODE[0] = True
        CLIENT_SEEN[0] = True
        webview.start(debug=False)
        return True
    except Exception as e:
        log('native window error: %s' % e)
        GUI_MODE[0] = False
        NATIVE_WINDOW[0] = None
        return False


def main():
    # На Windows SO_REUSEADDR позволяет двум копиями слушать один порт — проверяем заранее.
    if port_open(PORT, HOST, timeout=0.5):
        show_error('Порт %s уже занят. Похоже, NetDash уже запущен.\n\n'
                   'Закройте прежнюю копию через «сервер жив · stop» или '
                   'поменяйте порт в config.json / на вкладке «Настройки».' % PORT)
        return
    try:
        srv = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    except Exception as e:
        show_error('Не удалось запустить сервер на %s:%s.\n\n'
                   'Возможно, порт занят другой копией NetDash. Закройте её '
                   'или поменяйте порт в настройках / config.json.\n\n%s' % (HOST, PORT, e))
        return
    srv.daemon_threads = True
    SERVER[0] = srv
    threading.Thread(target=monitor_thread, daemon=True).start()
    threading.Thread(target=heartbeat_guard, daemon=True).start()

    def serve():
        try:
            srv.serve_forever(poll_interval=0.3)
        except OSError:
            # Сервер уже закрыт после shutdown — это нормально.
            pass

    threading.Thread(target=serve, daemon=True).start()
    log('NetDash started at %s' % URL)

    mode = LAUNCH_MODE
    if '--browser' in sys.argv:
        mode = 'browser'
    if '--no-open' in sys.argv:
        mode = 'none'

    native = False
    if mode == 'native':
        native = start_native_window()
    if not native:
        if mode == 'browser':
            open_browser()
        else:
            log('running without a window (launch_mode=%s)' % mode)
        SHUTDOWN.wait()

    srv.server_close()
    log('NetDash stopped')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        show_error('Неожиданная ошибка: %s' % e)
