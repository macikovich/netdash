# -*- coding: utf-8 -*-
"""NetDash — локальный дашборд состояния сети. Сервер на stdlib, окно через pywebview."""

import concurrent.futures
import http.server
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from urllib.parse import urlparse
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
STATIC_CHECK_KEYS = (
    'youtube', 'discord', 'discord_media', 'cloudflare', 'tg_direct', 'tg_proxy',
    'zapret_dpi', 'zapret_mode', 'zapret_gui', 'mtproxy', 'orchestra',
    'happ_proxy', 'happ_tun', 'local_ip', 'gateway', 'win_proxy',
)

DEFAULTS = {
    'host': '127.0.0.1',
    'port': 8899,
    'launch_mode': 'native',          # native | browser | none
    'refresh_sec': 3,                 # как часто обновлять обзор
    'check_timeout_sec': 8,           # таймаут HTTP-проверок
    'history_points': 60,             # точек на графике задержки
    'proxy': 'http://127.0.0.1:10809',
    'proxy_port': 10809,              # локальный прокси Happ/xray
    'telegram_url': 'https://api.telegram.org/',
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
for _key in STATIC_CHECK_KEYS:
    DEFAULTS['show_' + _key] = True

TEXT_KEYS = tuple(DEFAULTS)
BOOL_KEYS = tuple('show_' + k for k in STATIC_CHECK_KEYS)
INT_KEYS = {
    'port': (1, 65535, 8899),
    'refresh_sec': (1, 120, 3),
    'check_timeout_sec': (2, 60, 8),
    'history_points': (10, 600, 60),
    'proxy_port': (1, 65535, 10809),
    'mtproxy_port': (1, 65535, 1353),
}
ENUM_KEYS = {'launch_mode': ('native', 'browser', 'none', 'native')}


def normalize_custom_services(raw, old_cfg=None):
    """Нормализует список своих сервисов и мигрирует старые custom_1..5 поля."""
    items = []
    if isinstance(raw, list):
        src = raw
    else:
        src = []
    for i, item in enumerate(src):
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()[:80]
        url = str(item.get('url') or '').strip()[:500]
        show = parse_bool(item.get('show', True), True)
        cid = str(item.get('id') or '').strip()
        if not re.match(r'^c[a-z0-9]{1,16}$', cid):
            cid = 'c%d%d' % (int(time.time() * 1000) % 1000000, i)
        if not url and not name:
            continue
        items.append({'id': cid, 'name': name, 'url': url, 'show': show})
    if not items and isinstance(old_cfg, dict):
        for i in range(1, 6):
            name = str(old_cfg.get('custom_%d_name' % i) or '').strip()[:80]
            url = str(old_cfg.get('custom_%d_url' % i) or '').strip()[:500]
            show = parse_bool(old_cfg.get('show_custom_%d' % i, True), True)
            if url or name:
                items.append({'id': 'clegacy%d' % i, 'name': name, 'url': url, 'show': show})
    # уникальные id
    seen = set()
    deduped = []
    for item in items[:20]:
        cid = item['id']
        while cid in seen:
            cid = cid + 'x'
        item['id'] = cid
        seen.add(cid)
        deduped.append(item)
    return deduped


# Страны по коду дата-центра Cloudflare (IATA), чтобы показывать флаг рядом с colo.
COLO_COUNTRY = {
    'WAW': 'PL', 'KRK': 'PL', 'GDN': 'PL', 'AMS': 'NL', 'FRA': 'DE', 'HAM': 'DE',
    'BER': 'DE', 'DUS': 'DE', 'LHR': 'GB', 'LTN': 'GB', 'MAN': 'GB', 'CDG': 'FR',
    'ORY': 'FR', 'MRS': 'FR', 'MAD': 'ES', 'BCN': 'ES', 'FCO': 'IT', 'MXP': 'IT',
    'VIE': 'AT', 'PRG': 'CZ', 'BUD': 'HU', 'ARN': 'SE', 'CPH': 'DK', 'OSL': 'NO',
    'HEL': 'FI', 'DUB': 'IE', 'LIS': 'PT', 'ATH': 'GR', 'IST': 'TR', 'SVO': 'RU',
    'LED': 'RU', 'ICN': 'KR', 'NRT': 'JP', 'HND': 'JP', 'SIN': 'SG', 'HKG': 'HK',
    'TPE': 'TW', 'BOM': 'IN', 'DEL': 'IN', 'SYD': 'AU', 'MEL': 'AU', 'YYZ': 'CA',
    'YVR': 'CA', 'IAD': 'US', 'EWR': 'US', 'LAX': 'US', 'SFO': 'US', 'ORD': 'US',
    'DFW': 'US', 'MIA': 'US', 'ATL': 'US', 'SEA': 'US', 'BOS': 'US', 'DEN': 'US',
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding='utf-8') as f:
            user = json.load(f)
        if isinstance(user, dict):
            cfg.update({k: v for k, v in user.items()
                        if k in DEFAULTS and k != 'custom_services' and safe_config_key(k) and v is not None})
            cfg['custom_services'] = normalize_custom_services(user.get('custom_services'), user)
        else:
            cfg['custom_services'] = []
    except FileNotFoundError:
        cfg['custom_services'] = []
    except Exception as e:
        print('[NetDash] config.json ignored: %s' % e, flush=True)
        cfg['custom_services'] = []
    return cfg


def safe_config_key(key):
    """В публичный конфиг не попадают секреты и ключи локального бота."""
    low = str(key).lower()
    return not any(x in low for x in ('bot', 'token', 'watchdog', 'secret', 'password'))


def parse_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    low = str(value).strip().lower()
    if low in ('false', '0', 'off', 'no', 'нет', ''):
        return False
    if low in ('true', '1', 'on', 'yes', 'да'):
        return True
    return default


def save_config(body):
    try:
        with open(CONFIG_PATH, encoding='utf-8') as f:
            old = json.load(f)
        if not isinstance(old, dict):
            old = {}
    except Exception:
        old = {}

    cfg = {k: v for k, v in old.items() if k in TEXT_KEYS and safe_config_key(k)}
    cfg.pop('custom_services', None)
    for key in TEXT_KEYS:
        if key in INT_KEYS:
            lo, hi, default = INT_KEYS[key]
            try:
                value = int(str(body.get(key, old.get(key, default))).strip())
            except Exception:
                value = default
            cfg[key] = max(lo, min(hi, value))
        elif key in ENUM_KEYS:
            allowed = ENUM_KEYS[key]
            value = str(body.get(key, old.get(key, allowed[-1])) or '').strip().lower()
            cfg[key] = value if value in allowed else allowed[-1]
        elif key in BOOL_KEYS:
            cfg[key] = parse_bool(body.get(key, old.get(key, True)), True)
        else:
            cfg[key] = str(body.get(key, old.get(key, '')) or '').strip()
    if not cfg['host']:
        cfg['host'] = '127.0.0.1'
    raw_custom = body['custom_services'] if 'custom_services' in body else old.get('custom_services', [])
    legacy_source = body if 'custom_services' in body else old
    cfg['custom_services'] = normalize_custom_services(raw_custom, legacy_source)

    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        restart_needed = [k for k in CORE_KEYS if str(old.get(k, DEFAULTS.get(k, ''))) != str(cfg.get(k, DEFAULTS.get(k, '')))]
        CONFIG.clear()
        CONFIG.update(cfg)
        apply_runtime_config(CONFIG)
        msg = 'Сохранено и применено.'
        if restart_needed:
            msg += ' Перезапустите NetDash только из-за: %s.' % ', '.join(sorted(restart_needed))
        return {'ok': True, 'message': msg, 'restart_needed': restart_needed}
    except Exception as e:
        return {'ok': False, 'message': 'Не удалось сохранить: ' + str(e)[:160]}


CONFIG = load_config()


def cfg_bool(key, default=True):
    return parse_bool(CONFIG.get(key, default), default)


# Настройки, требующие перезапуска процесса (bind/listen/окно).
CORE_KEYS = {'host', 'port', 'launch_mode'}

HOST = PORT = URL = LAUNCH_MODE = REFRESH_SEC = CHECK_TIMEOUT = HISTORY_LEN = None
WINDOW_WIDTH, WINDOW_HEIGHT = 1280, 860
PROXY = PROXY_PORT = MTPROXY_PORT = None
TELEGRAM_URL = YOUTUBE_URL = DISCORD_URL = DISCORD_MEDIA_URL = CLOUDFLARE_URL = None
ZAPRET_DIR = ZAPRET_EXE = ZAPRET_DPI_EXE = ZAPRET_DPI_FALLBACK = ZAPRET_DB = ZAPRET_LOG_DIR = None
HAPP_LOG = HAPP_EXE = XRAY_EXE = TUN_EXE = None


def cfg_int_from(cfg, key, default):
    lo, hi, fallback = INT_KEYS.get(key, (0, 10 ** 9, default))
    try:
        return max(lo, min(hi, int(cfg.get(key, fallback))))
    except Exception:
        return fallback


def apply_runtime_config(cfg=None):
    """Применяет настройки, которые можно менять без перезапуска сервера."""
    global HOST, PORT, URL, LAUNCH_MODE, REFRESH_SEC, CHECK_TIMEOUT, HISTORY_LEN
    global PROXY, PROXY_PORT, MTPROXY_PORT
    global TELEGRAM_URL, YOUTUBE_URL, DISCORD_URL, DISCORD_MEDIA_URL, CLOUDFLARE_URL
    global ZAPRET_DIR, ZAPRET_EXE, ZAPRET_DPI_EXE, ZAPRET_DPI_FALLBACK, ZAPRET_DB, ZAPRET_LOG_DIR
    global HAPP_LOG, HAPP_EXE, XRAY_EXE, TUN_EXE

    cfg = CONFIG if cfg is None else cfg
    HOST = str(cfg.get('host') or '127.0.0.1')
    PORT = cfg_int_from(cfg, 'port', 8899)
    URL = 'http://%s:%d/' % (HOST, PORT)
    LAUNCH_MODE = str(cfg.get('launch_mode') or 'native').lower()
    REFRESH_SEC = cfg_int_from(cfg, 'refresh_sec', 3)
    CHECK_TIMEOUT = cfg_int_from(cfg, 'check_timeout_sec', 8)
    new_hist = cfg_int_from(cfg, 'history_points', 60)
    if HISTORY_LEN != new_hist:
        HISTORY_LEN = new_hist
        with HISTORY_LOCK:
            for k, dq in list(HISTORY.items()):
                HISTORY[k] = deque(dq, maxlen=HISTORY_LEN)
    PROXY = str(cfg.get('proxy') or '')
    PROXY_PORT = cfg_int_from(cfg, 'proxy_port', 10809)
    MTPROXY_PORT = cfg_int_from(cfg, 'mtproxy_port', 1353)
    TELEGRAM_URL = str(cfg.get('telegram_url') or DEFAULTS['telegram_url'])
    YOUTUBE_URL = str(cfg.get('youtube_url') or DEFAULTS['youtube_url'])
    DISCORD_URL = str(cfg.get('discord_url') or DEFAULTS['discord_url'])
    DISCORD_MEDIA_URL = str(cfg.get('discord_media_url') or DEFAULTS['discord_media_url'])
    CLOUDFLARE_URL = str(cfg.get('cloudflare_url') or DEFAULTS['cloudflare_url'])

    ZAPRET_DIR = str(cfg.get('zapret_dir') or '')
    ZAPRET_EXE = str(cfg.get('zapret_exe') or DEFAULTS['zapret_exe'])
    ZAPRET_DPI_EXE = str(cfg.get('zapret_dpi_exe') or DEFAULTS['zapret_dpi_exe'])
    ZAPRET_DPI_FALLBACK = str(cfg.get('zapret_dpi_fallback_exe') or DEFAULTS['zapret_dpi_fallback_exe'])
    ZAPRET_DB = str(cfg.get('zapret_db') or '')
    if not ZAPRET_DB and ZAPRET_DIR:
        ZAPRET_DB = os.path.join(ZAPRET_DIR, 'user', 'settings.sqlite3')
    HAPP_LOG = str(cfg.get('happ_log') or '')
    HAPP_EXE = str(cfg.get('happ_exe') or DEFAULTS['happ_exe'])
    XRAY_EXE = str(cfg.get('xray_exe') or DEFAULTS['xray_exe'])
    TUN_EXE = str(cfg.get('tun_exe') or DEFAULTS['tun_exe'])
    ZAPRET_LOG_DIR = os.path.join(ZAPRET_DIR, 'user', 'logs') if ZAPRET_DIR else ''


START_TIME = time.time()
HISTORY = {}
HISTORY_LOCK = threading.Lock()

apply_runtime_config()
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
        ('tg_direct', 'Telegram — напрямую (API)', TELEGRAM_URL, None, 'telegram_direct'),
        ('tg_proxy', 'Telegram — через прокси', TELEGRAM_URL, PROXY, '2xx3xx'),
    ]


def custom_targets():
    targets = []
    for i, item in enumerate(CONFIG.get('custom_services', []), start=1):
        name = str(item.get('name') or '').strip()
        url = str(item.get('url') or '').strip()
        if not url:
            continue
        targets.append((item['id'], name or ('Свой сервис %d' % i), url, None, '2xx3xx'))
    return targets


def country_flag(code):
    code = str(code or '').upper()
    if len(code) != 2 or not code.isalpha():
        return '🏳️'
    return ''.join(chr(0x1F1E6 + ord(ch) - 65) for ch in code)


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
    args += ['--', url]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout + 3,
                           creationflags=CREATE_NO_WINDOW)
        parts = p.stdout.strip().split()
        code = parts[0] if parts else '000'
        latency = float(parts[1]) * 1000 if len(parts) > 1 else None
        return code, latency, p.stderr.strip()[:180]
    except Exception as e:
        return '000', None, str(e)[:180]


def decode_windows_output(data):
    """cmd/ping/tracert пишут в OEM-кодировке, а не в UTF-8."""
    if isinstance(data, str):
        return data
    for enc in ('cp866', 'cp1251', 'utf-8'):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode('utf-8', 'replace')


def target_check(item):
    key, label, url, proxy, expect = item
    code, latency, err = http_check(url, proxy)
    if expect == 'telegram_direct':
        # Ответ api.telegram.org ещё не значит, что приложение Telegram работает.
        blocked = code == '000'
        ok = blocked
        state = 'info' if blocked else 'warn'
        value = ('API недоступен напрямую' if blocked
                 else 'API отвечает (%s), но приложение может не работать' % code)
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


def running_processes():
    """Один tasklist на все проверки — быстрее, чем по процессу."""
    try:
        p = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'], capture_output=True, timeout=8,
                           creationflags=CREATE_NO_WINDOW)
        text = decode_windows_output(p.stdout)
        names = set()
        for line in text.splitlines():
            line = line.strip()
            if line.startswith('"'):
                name = line.split('","', 1)[0].strip('"').lower()
                if name:
                    names.add(name)
        return names
    except Exception:
        return set()


def proc_running(name):
    return os.path.basename(str(name)).lower() in running_processes()


def port_open(port, host='127.0.0.1', timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


PATH_DIR_KEYS = ('zapret_dir',)
PATH_FILE_KEYS = (
    'zapret_exe', 'zapret_dpi_exe', 'zapret_dpi_fallback_exe', 'zapret_db',
    'happ_log', 'happ_exe', 'xray_exe', 'tun_exe',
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
        'zapret_db': 'База Zapret', 'happ_log': 'Лог Happ',
        'happ_exe': 'Happ', 'xray_exe': 'xray', 'tun_exe': 'tun2proxy',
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
        'Запуск: %s (стартовый размер окна задан в программе)' % LAUNCH_MODE,
    ]
    return {'paths': paths, 'lines': lines, 'effective': {
        'zapret_db': ZAPRET_DB, 'zapret_log_dir': ZAPRET_LOG_DIR,
        'proxy': PROXY, 'proxy_port': PROXY_PORT, 'mtproxy_port': MTPROXY_PORT,
        'refresh_sec': REFRESH_SEC, 'check_timeout_sec': CHECK_TIMEOUT,
        'launch_mode': LAUNCH_MODE,
    }}


def network_info():
    """Локальный IP и шлюз — полезнее, чем просто пути к программам."""
    result = {'ip': '', 'gateway': ''}
    candidates = []
    try:
        p = subprocess.run(['ipconfig'], capture_output=True, timeout=6,
                           creationflags=CREATE_NO_WINDOW)
        text = decode_windows_output(p.stdout)
        blocks = re.split(r'\n\s*\n', text)
        for block in blocks:
            low = block.lower()
            if 'loopback' in low or 'петлев' in low or 'ipv4' not in low:
                continue
            ip = ''
            gw = ''
            for line in block.splitlines():
                if 'IPv4' in line and ':' in line:
                    tail = line.split(':', 1)[-1].strip()
                    if tail and '.' in tail:
                        ip = tail.split()[0]
                if ('Default Gateway' in line or 'Основной шлюз' in line) and ':' in line:
                    tail = line.split(':', 1)[-1].strip(' .')
                    if tail and '.' in tail:
                        gw = tail.split()[0]
            if ip and not ip.startswith('127.'):
                candidates.append((ip, gw or '—'))
    except Exception:
        pass
    if candidates:
        chosen = next((c for c in candidates if c[1] != '—'), candidates[0])
        result['ip'], result['gateway'] = chosen
    return result


def is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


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
            '--', CLOUDFLARE_URL]
    t0 = time.time()
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=CHECK_TIMEOUT + 3,
                           creationflags=CREATE_NO_WINDOW)
        out = decode_windows_output(p.stdout)
        data = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        ms = round((time.time() - t0) * 1000, 1)
        ok = bool(data.get('ip'))
        colo = str(data.get('colo', '?')).upper()
        loc = str(data.get('loc', '?')).upper()
        country = COLO_COUNTRY.get(colo) or (loc if len(loc) == 2 and loc.isalpha() else '')
        flag = country_flag(country)
        val = 'colo=%s · %.0f ms' % (colo, ms) if ok else 'недоступен'
        with HISTORY_LOCK:
            h = HISTORY.setdefault('cloudflare', deque(maxlen=HISTORY_LEN))
            h.append(ms if ok else None)
        status = make_status('cloudflare', 'Cloudflare', ok, 'ok' if ok else 'error',
                             val, ms, history_key='cloudflare',
                             detail='ip=%s · дата-центр %s · страна %s' % (
                                 data.get('ip', '?'), colo, country or 'неизвестна'))
        status['country'] = country
        status['flag'] = flag
        return status
    except Exception as e:
        with HISTORY_LOCK:
            HISTORY.setdefault('cloudflare', deque(maxlen=HISTORY_LEN)).append(None)
        return make_status('cloudflare', 'Cloudflare', False, 'error', 'недоступен',
                           history_key='cloudflare', detail=str(e)[:150])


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
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=12)
    try:
        targets = [t for t in http_targets() if not (t[0] == 'tg_proxy' and not PROXY)]
        targets += custom_targets()
        futures = [ex.submit(target_check, t) for t in targets]
        futures.append(ex.submit(cloudflare_check))
        for f in concurrent.futures.as_completed(futures, timeout=CHECK_TIMEOUT + 2):
            try:
                checks.append(f.result(timeout=1))
            except Exception as e:
                checks.append(make_status('error', 'Ошибка проверки', False, 'error', str(e)[:100]))
    except concurrent.futures.TimeoutError:
        checks.append(make_status('snapshot_timeout', 'Проверки', False, 'warn',
                                  'часть проверок не успела за таймаут'))
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    if not PROXY:
        checks.append(make_status('tg_proxy', 'Telegram API (через прокси)',
                                  False, 'info', 'прокси не настроен'))

    db = zapret_db()
    zapret_cfg = bool(ZAPRET_DB) and bool(db.get('configured', True))
    sysst = system_state()
    procs = running_processes()
    def running(name):
        return os.path.basename(str(name)).lower() in procs
    dpi = running(ZAPRET_DPI_EXE) or running(ZAPRET_DPI_FALLBACK)
    gui = running(ZAPRET_EXE)
    mt = port_open(MTPROXY_PORT)
    happ = running(HAPP_EXE)
    xray = running(XRAY_EXE)
    tun = running(TUN_EXE)
    tun_setting = sysst.get('happ_tun')
    tun_active = tun or tun_setting in (1, True, '1')
    proxy_up = port_open(PROXY_PORT)

    if zapret_cfg:
        checks += [
            make_status('zapret_dpi', 'Обход блокировок (DPI)', dpi, 'ok' if dpi else 'error',
                        ('остановлен — конфликт с TUN' if tun_active and not dpi else
                         'работает (TUN включён — конфликт)' if tun_active and dpi else
                         'работает' if dpi else 'остановлен'),
                        history_key='zapret_dpi',
                        detail='TUN включён — конфликт с Zapret' if tun_active else ''),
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
            make_status('zapret_dpi', 'Обход блокировок (DPI)', False, 'info',
                        'не настроен' if not tun_active else 'не настроен — конфликт с TUN',
                        history_key='zapret_dpi'),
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
        ]
    else:
        checks += [
            make_status('happ_proxy', 'Локальный прокси :%s' % PROXY_PORT, False, 'info', 'Прокси не найден'),
        ]
    checks.append(make_status(
        'happ_tun', 'TUN-режим (должен быть выкл.)', not tun_active,
        'ok' if not tun_active else 'warn',
        'выключен' if not tun_active else 'ВКЛЮЧЁН — конфликт с Zapret',
        detail='TUN и Zapret не работают вместе' if tun_active else ''))

    net = network_info()
    checks += [
        make_status('local_ip', 'Локальный IP', bool(net['ip']),
                    'ok' if net['ip'] else 'error', net['ip'] or 'не определён'),
        make_status('gateway', 'Шлюз по умолчанию', bool(net['gateway'] and net['gateway'] != '—'),
                    'ok' if net['gateway'] and net['gateway'] != '—' else 'warn',
                    net['gateway'] or '—'),
        make_status('win_proxy', 'Прокси Windows',
                    sysst.get('windows_proxy_enable') in (0, False, None),
                    'warn' if sysst.get('windows_proxy_enable') in (1, True) else 'ok',
                    ('включён — %s' % sysst.get('windows_proxy_server', '?')
                     if sysst.get('windows_proxy_enable') in (1, True) else 'выключен')),
    ]

    order = ['zapret_dpi', 'zapret_mode', 'zapret_gui', 'mtproxy', 'youtube', 'discord',
             'discord_media', 'cloudflare', 'tg_direct', 'tg_proxy',
             'happ_proxy', 'happ_tun', 'orchestra', 'local_ip', 'gateway', 'win_proxy']
    bykey = {c['key']: c for c in checks}
    ordered = [bykey[k] for k in order if k in bykey] + [c for c in checks if c['key'] not in order]

    visible = {k: cfg_bool('show_' + k) for k in STATIC_CHECK_KEYS}
    for item in CONFIG.get('custom_services', []):
        visible[item['id']] = bool(item.get('show', True))
    return {
        'ts': time.time(),
        'uptime': int(time.time() - START_TIME),
        'checks': ordered,
        'system': {
            'zapret_configured': zapret_cfg,
            'zapret_launcher': bool(zapret_launcher()),
            'happ': happ, 'xray': xray, 'tun': tun, 'tun_active': tun_active,
            'dpi': dpi, 'gui': gui,
            'windows_proxy_enable': sysst.get('windows_proxy_enable'),
            'happ_tun_setting': sysst.get('happ_tun'),
            'happ_system_proxy_setting': sysst.get('happ_systemProxy'),
            'dpi_autostart': db.get('dpi_autostart'),
            'refresh_sec': REFRESH_SEC,
            'launch_mode': LAUNCH_MODE,
            'admin': is_admin(),
        },
        'visible': visible,
    }


def monitor_thread():
    while not SHUTDOWN.is_set():
        started = time.time()
        try:
            snap = build_snapshot()
            LATEST.clear()
            LATEST.update(snap)
            LATEST['loading'] = False
        except Exception as e:
            log('snapshot error: %s' % e)
        wait = max(0.2, REFRESH_SEC - (time.time() - started))
        deadline = time.time() + wait
        while not SHUTDOWN.is_set() and time.time() < deadline:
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
<link rel="icon" href="data:,">
<title>NetDash — состояние сети</title>
<style>
:root{
  --bg:#0a0a0a; --bg2:#111; --panel:#141414; --panel2:#191919; --line:#252525; --line2:#333;
  --text:#f2f2f2; --muted:#9a9a9a; --muted2:#6f6f6f;
  --ok:#52d273; --warn:#ffcc66; --err:#ff6b6b; --info:#9cb7ff; --accent:#f2f2f2;
  --shadow:0 1px 0 rgba(255,255,255,.03) inset;
}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;color:var(--text);font:14px/1.45 Inter,"Segoe UI",system-ui,sans-serif;background:
  radial-gradient(1200px 500px at 20% -10%, rgba(255,255,255,.06), transparent 60%),
  radial-gradient(900px 420px at 80% 0%, rgba(255,255,255,.03), transparent 55%),
  var(--bg);}
body:before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.35;background-image:linear-gradient(rgba(255,255,255,.03) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.03) 1px,transparent 1px);background-size:40px 40px;mask-image:linear-gradient(to bottom,black,transparent 75%)}
header{position:sticky;top:0;z-index:10;border-bottom:1px solid var(--line);background:rgba(10,10,10,.78);backdrop-filter:blur(14px)}
.header-inner{max-width:1560px;margin:0 auto;padding:18px 24px;display:flex;align-items:flex-end;gap:16px;flex-wrap:wrap}
.brand{display:flex;flex-direction:column;gap:2px}
.brand h1{margin:0;font-size:28px;line-height:1;font-weight:600;letter-spacing:-.03em}
.brand h1 .logo{color:var(--text)}
.brand p{margin:0;color:var(--muted);font-size:13px}
.head-right{margin-left:auto;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.clock{color:var(--muted);font-variant-numeric:tabular-nums;font-size:12px;padding:6px 10px;border:1px solid var(--line);border-radius:999px;background:rgba(255,255,255,.02)}
.server-pill{padding:6px 11px;border-radius:999px;background:rgba(82,210,115,.08);border:1px solid rgba(82,210,115,.25);color:#bfeccb;font-size:12px;cursor:pointer;display:flex;align-items:center;gap:8px;transition:.2s}
.server-pill:hover{border-color:rgba(82,210,115,.45);background:rgba(82,210,115,.12)}
.live-dot{width:7px;height:7px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 rgba(82,210,115,.7);animation:pulse 1.8s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(82,210,115,.65)}70%{box-shadow:0 0 0 7px rgba(82,210,115,0)}100%{box-shadow:0 0 0 0 rgba(82,210,115,0)}}
main{padding:24px;max-width:1560px;margin:0 auto;position:relative}
.page-head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin:8px 0 20px;flex-wrap:wrap}
.page-head h2{margin:0;font-size:40px;line-height:1;letter-spacing:-.04em;font-weight:600}
.page-head p{margin:8px 0 0;color:var(--muted);max-width:720px}
.summary{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin:0 0 18px}
.stat{background:linear-gradient(180deg,rgba(255,255,255,.03),rgba(255,255,255,.01));border:1px solid var(--line);border-radius:14px;padding:14px 16px;min-width:0;box-shadow:var(--shadow)}
.stat b{display:block;font-size:24px;line-height:1.1;font-variant-numeric:tabular-nums;letter-spacing:-.03em;font-weight:600}
.stat span{display:block;margin-top:6px;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
.tabs{display:flex;gap:2px;margin-bottom:18px;border-bottom:1px solid var(--line);overflow:auto}
.tab{padding:10px 14px;background:none;border:0;color:var(--muted);cursor:pointer;border-bottom:1px solid transparent;font-size:13px;white-space:nowrap;transition:.2s}
.tab:hover{color:var(--text)}
.tab.active{color:var(--text);border-color:var(--text)}
.panel{display:none}.panel.active{display:block;animation:fade .18s ease}
@keyframes fade{from{opacity:.6;transform:translateY(2px)}to{opacity:1;transform:none}}
.columns{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;align-items:start}
.column{background:rgba(255,255,255,.015);border:1px solid var(--line);border-radius:16px;padding:14px;min-width:0}
.column>h2{margin:0 0 12px;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.1em;font-weight:600;display:flex;align-items:center;gap:8px}
.column>h2:before{content:"";width:18px;height:1px;background:var(--line2)}
.grid{display:grid;grid-template-columns:1fr;gap:10px}
.card{background:linear-gradient(180deg,rgba(255,255,255,.025),rgba(255,255,255,.01));border:1px solid var(--line);border-radius:14px;padding:14px;position:relative;overflow:hidden;transition:border-color .25s ease, background-color .25s ease, transform .25s ease}
.card:hover{border-color:#343434;background:rgba(255,255,255,.03)}
.card:before{content:"";position:absolute;left:14px;top:14px;width:8px;height:8px;border-radius:50%;background:var(--muted2);box-shadow:0 0 0 4px rgba(255,255,255,.02)}
.card.ok:before{background:var(--ok);box-shadow:0 0 0 4px rgba(82,210,115,.1)}
.card.warn:before{background:var(--warn);box-shadow:0 0 0 4px rgba(255,204,102,.1)}
.card.error:before{background:var(--err);box-shadow:0 0 0 4px rgba(255,107,107,.1)}
.card.info:before{background:var(--info);box-shadow:0 0 0 4px rgba(156,183,255,.1)}
.card h3{margin:0 0 10px;padding-left:18px;font-size:12px;color:var(--muted);font-weight:500;letter-spacing:.01em}
.card .value{font-size:20px;line-height:1.2;font-weight:550;word-break:break-word;letter-spacing:-.02em;min-height:24px}
.country-flag{display:inline-block;width:21px;height:14px;margin-right:6px;vertical-align:-2px;border:1px solid rgba(255,255,255,.25);border-radius:2px}
.country-code{display:inline-block;margin-right:6px;color:var(--muted);font-size:11px;letter-spacing:.04em;vertical-align:2px}
.card .lat{color:var(--muted2);font-size:11px;margin-top:6px;font-variant-numeric:tabular-nums;min-height:15px}
.spark{height:34px;margin-top:12px;width:100%;display:block}
.spark-meta{display:flex;justify-content:space-between;gap:10px;font-size:10px;color:var(--muted2);margin-top:4px;font-variant-numeric:tabular-nums}
.spark-meta span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.box{background:linear-gradient(180deg,rgba(255,255,255,.025),rgba(255,255,255,.01));border:1px solid var(--line);border-radius:16px;padding:18px;margin-bottom:14px}
.box h2{margin:0 0 12px;font-size:16px;font-weight:550;letter-spacing:-.02em}
label{display:block;color:var(--muted);font-size:12px;margin:8px 0 5px}
input,select,button,textarea{font:inherit}
input,select{width:100%;background:#101010;border:1px solid var(--line);color:var(--text);border-radius:10px;padding:9px 11px;transition:.2s}
input:focus,select:focus{outline:none;border-color:#444;background:#141414}
button{background:#f2f2f2;border:0;color:#111;border-radius:10px;padding:9px 14px;cursor:pointer;font-weight:550;transition:.2s}
button:not(:disabled):hover{background:#fff;color:#111}button.ghost{background:#1a1a1a;color:var(--text);border:1px solid var(--line)}button.ghost:not(:disabled):hover{background:#f2f2f2;color:#111;border-color:#f2f2f2}
button.danger{background:rgba(255,107,107,.12);color:#ffb3b3;border:1px solid rgba(255,107,107,.25)}button.danger:not(:disabled):hover{background:rgba(255,107,107,.18);color:#ffb3b3}
button.tab:not(:disabled):hover{background:transparent;color:var(--text);border-color:transparent}
button:disabled{opacity:.35;cursor:not-allowed;filter:none}
.row{display:flex;gap:10px;align-items:end;flex-wrap:wrap}.row>div{flex:1;min-width:180px}
pre{background:#0d0d0d;border:1px solid var(--line);border-radius:12px;padding:12px;overflow:auto;max-height:460px;white-space:pre-wrap;word-break:break-word;font:12px/1.55 ui-monospace,SFMono-Regular,Consolas,monospace;color:#d8d8d8}
.hint{color:var(--muted);font-size:12px;margin-top:8px}
.setting-group{border:1px solid var(--line);border-radius:12px;padding:14px;margin-top:12px;background:rgba(255,255,255,.015)}
.setting-group>h3{margin:0 0 8px;font-size:13px;color:var(--text);font-weight:550}
.settings-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 14px}
.settings-grid .field label{margin-top:4px}
.settings-grid .wide{grid-column:1/-1}
#configStatus{font-size:12px;max-height:260px}
@media(max-width:760px){.settings-grid{grid-template-columns:1fr}}
.quick{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}.quick button{background:#1a1a1a;color:var(--text);border:1px solid var(--line);font-weight:500;padding:5px 10px;font-size:12px;border-radius:999px}.quick button:not(:disabled):hover{background:#f2f2f2;color:#111;border-color:#f2f2f2}
.actions{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px}
.action{background:rgba(255,255,255,.015);border:1px solid var(--line);border-radius:12px;padding:13px;display:flex;flex-direction:column;gap:8px}
.action b{font-size:13px;font-weight:550}.action span{font-size:12px;color:var(--muted)}
.action .result{font-size:11px;color:var(--muted);min-height:14px;word-break:break-word}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.68);display:none;align-items:center;justify-content:center;z-index:30;padding:20px}
.modal.show{display:flex}
.modal .dialog{background:#141414;border:1px solid var(--line);border-radius:16px;padding:20px;max-width:820px;width:100%;max-height:82vh;display:flex;flex-direction:column;gap:12px}
.modal h3{margin:0;font-size:16px}.modal p{margin:0;color:var(--muted)}
.modal .buttons{display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap}
.modal pre{margin:0;flex:1}
.checkfield{display:flex;align-items:center;gap:7px;font-size:12px;margin:3px 0;color:#d2d2d2}
.checkfield input{width:auto;accent-color:#fff}
.custom-row{display:grid;grid-template-columns:minmax(140px,1fr) minmax(220px,2fr) 88px 74px;gap:8px;align-items:end;margin-top:8px}
.custom-row .del{padding:8px 10px}
@media(max-width:760px){.custom-row{grid-template-columns:1fr 1fr}.custom-row .del{grid-column:2}}

.settings-bar{position:sticky;top:var(--header-height,73px);z-index:6;display:flex;gap:10px;align-items:center;justify-content:space-between;padding:12px 0;margin:0 0 12px;background:linear-gradient(180deg,rgba(10,10,10,.96),rgba(10,10,10,.82));backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
.settings-bar .actions-left{display:flex;gap:8px;flex-wrap:wrap}
.settings-bar .status{flex:1;min-width:180px;text-align:right;color:var(--muted);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.settings-bar .status.ok{color:#bfeccb}.settings-bar .status.err{color:#ffb3b3}
@media(max-width:760px){.settings-bar{flex-direction:column;align-items:stretch}.settings-bar .status{text-align:left;white-space:normal}}

.loading{color:var(--muted);padding:30px;text-align:center}
@media(max-width:1200px){.summary{grid-template-columns:repeat(3,minmax(0,1fr))}.columns{grid-template-columns:1fr 1fr}}
@media(max-width:760px){.summary{grid-template-columns:repeat(2,minmax(0,1fr))}.columns{grid-template-columns:1fr}.page-head h2{font-size:32px}.header-inner,main{padding-left:16px;padding-right:16px}}
</style></head><body>
<header><div class="header-inner">
  <div class="brand"><h1><span class="logo">NetDash</span></h1><p>Состояние сети, сервисов и локальных инструментов</p></div>
  <div class="head-right">
    <div class="server-pill" id="serverPill" title="Остановить NetDash и закрыть окно"><span class="live-dot"></span><span id="liveText">сервер жив · stop</span></div>
    <div class="clock" id="clock"></div>
  </div>
</div></header>
<main>
<div class="page-head">
  <div>
    <h2>Обзор</h2>
    <p>Живые проверки, задержки и состояние локальных сервисов. Обновление работает в фоне — индикатор показывает, когда пришёл последний снимок.</p>
  </div>
</div>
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
<div class="box"><h2>Действия для отладки сети</h2><div class="actions">
<div class="action"><b>Перезапустить Zapret / DPI</b><span>остановить и поднять обход заново</span><button class="danger" data-action="restart_zapret" data-danger="1">Перезапустить</button><div class="result"></div></div>
<div class="action"><b>Выключить DPI</b><span>если сайты стали открываться хуже</span><button data-action="stop_dpi">Стоп DPI</button><div class="result"></div></div>
<div class="action"><b>Включить DPI</b><span>через перезапуск панели Zapret</span><button data-action="start_dpi">Включить</button><div class="result"></div></div>
<div class="action"><b>Переподключить Happ</b><span>только локальный прокси, без TUN</span><button data-action="happ_reconnect">Переподключить</button><div class="result"></div></div>
<div class="action"><b>Панель Zapret</b><span>пресеты и автозапуск</span><button class="ghost" data-action="open_zapret">Открыть</button><div class="result"></div></div>
<div class="action"><b>Панель Happ</b><span>сервер и транспорт</span><button class="ghost" data-action="open_happ">Открыть</button><div class="result"></div></div>
<div class="action"><b>Показать ipconfig</b><span>все сетевые адаптеры и адреса</span><button class="ghost" data-action="open_ipconfig">Показать</button><div class="result"></div></div>
<div class="action"><b>Очистить DNS-кэш</b><span>если сайт открывается по старому IP</span><button class="ghost" data-action="flush_dns">Очистить</button><div class="result"></div></div>
<div class="action"><b>Перезапустить сеть</b><span>отключить и заново поднять адаптеры</span><button class="danger" data-action="restart_network" data-danger="1">Перезапустить</button><div class="result"></div></div>
<div class="action"><b>Очистить кэш Discord</b><span>закрыть Discord и убрать кэш в корзину</span><button class="danger" data-action="clear_discord_cache" data-danger="1">Очистить</button><div class="result"></div></div>
<div class="action"><b>Сбросить сетевой стек</b><span>winsock + IP + DNS, нужны права администратора</span><button class="danger" data-action="reset_net_stack" data-danger="1">Сбросить</button><div class="result"></div></div>
</div><p class="hint">Кнопки неактивны, если их действие сейчас недоступно. Для опасных действий («перезапуск», «сброс», «очистка») появляется окно с «Да / Нет». Результат пишется прямо под кнопкой, без всплывающих плашек.</p></div>
</section>

<section class="panel" id="settings">
<div class="box"><div class="settings-bar">
  <div>
    <h2 style="margin:0;font-size:16px;font-weight:550;letter-spacing:-.02em">Настройки</h2>
    <p class="hint" style="margin:4px 0 0">Почти всё применяется сразу после сохранения. Перезапуск нужен только при смене адреса/порта сервера или режима запуска окна.</p>
  </div>
  <div class="actions-left">
    <button id="btnSaveConfig">Сохранить</button>
    <button class="ghost" id="btnLoadConfig">Перечитать файл</button>
    <button class="ghost" id="btnCheckPaths">Проверить пути</button>
  </div>
  <div class="status" id="configOut">—</div>
</div>
<div id="settingsFields"><div class="loading">загрузка настроек…</div></div>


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
<div class="modal" id="confirmModal"><div class="dialog">
<h3 id="confirmTitle">Подтверждение</h3><p id="confirmText"></p>
<div class="buttons"><button class="ghost" id="confirmNo">Нет</button><button class="danger" id="confirmYes">Да, выполнить</button></div>
</div></div>
<div class="modal" id="outputModal"><div class="dialog">
<h3 id="outputTitle">Результат</h3><pre id="outputText">—</pre>
<div class="buttons"><button class="ghost" id="outputCopy">Скопировать</button><button id="outputClose">Закрыть</button></div>
</div></div>
<script>
const $ = s => document.querySelector(s);
const fmt = n => n===null||n===undefined ? '—' : (n>=1000 ? (n/1000).toFixed(2)+' s' : Math.round(n)+' ms');
function spark(arr){
  const raw=(arr||[]).map(x=>x===null||x===undefined?null:Number(x));
  const pts=raw.filter(x=>x!==null&&!Number.isNaN(x));
  if(pts.length<2) return '<div class="spark-meta"><span>нет истории</span><span></span></div>';
  const dataMin=Math.min(...pts), dataMax=Math.max(...pts);
  let mn=dataMin, mx=dataMax;
  if(mx===mn){ mn=Math.max(0,mn-1); mx=mx+1; }
  const pad=(mx-mn)*0.12;
  const yMin=Math.max(0,mn-pad), yMax=mx+pad, rng=yMax-yMin||1;
  const w=100, h=32, padT=4, padB=4, inner=h-padT-padB;
  const xFor=i=>(i/(raw.length-1))*w;
  const yFor=v=>padT+(1-((v-yMin)/rng))*inner;
  let d='', segOpen=false, lastIdx=raw.length-1;
  raw.forEach((v,i)=>{
    if(v===null||Number.isNaN(v)){segOpen=false;return;}
    d+=(segOpen?'L':'M')+xFor(i).toFixed(1)+','+yFor(v).toFixed(1)+' ';
    segOpen=true;
  });
  while(lastIdx>0&&(raw[lastIdx]===null||Number.isNaN(raw[lastIdx]))) lastIdx--;
  const last=raw[lastIdx], avg=pts.reduce((a,b)=>a+b,0)/pts.length;
  const grid=[yMin,yMin+rng/2,yMax].map(v=>{
    const y=yFor(v).toFixed(1);
    return `<line x1="0" y1="${y}" x2="100" y2="${y}" stroke="#263244" stroke-width="0.7" vector-effect="non-scaling-stroke"/>`;
  }).join('');
  const lastY=yFor(last).toFixed(1), lastX=xFor(lastIdx).toFixed(1);
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">${grid}<path d="${d.trim()}" fill="none" stroke="#6ea8fe" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/><circle cx="${lastX}" cy="${lastY}" r="1.8" fill="#6ea8fe"/></svg><div class="spark-meta"><span>min ${fmt(dataMin)} · avg ${fmt(avg)} · max ${fmt(dataMax)}</span><span>сейчас ${fmt(last)}</span></div>`;
}
const GROUPS={
  ping:['youtube','discord','discord_media','cloudflare','tg_direct','tg_proxy'],
  mode:['zapret_dpi','zapret_mode','mtproxy','happ_proxy','happ_tun'],
  other:['zapret_gui','orchestra','local_ip','gateway','win_proxy']
};
const GROUP_KEYS=new Set(Object.values(GROUPS).flat());
// Windows не рисует флаги из regional-indicator emoji (показывает только NL/DE).
// Небольшие inline SVG не требуют сети, шрифтов и внешних картинок.
const FLAG_H={NL:['#ae1c28','#fff','#21468b'],DE:['#111','#dd0000','#ffce00'],AT:['#ed2939','#fff','#ed2939'],HU:['#ce2939','#fff','#477050'],RU:['#fff','#0039a6','#d52b1e']};
const FLAG_V={FR:['#0055a4','#fff','#ef4135'],IT:['#009246','#fff','#ce2b37'],IE:['#169b62','#fff','#ff883e']};
function flagIcon(code){
  code=String(code||'').toUpperCase();
  if(code==='PL'||code==='SG'){
    const c=code==='PL'?['#fff','#dc143c']:['#ef3340','#fff'];
    return `<svg class="country-flag" viewBox="0 0 21 14" aria-label="${code}"><path fill="${c[0]}" d="M0 0h21v7H0z"/><path fill="${c[1]}" d="M0 7h21v7H0z"/></svg>`;
  }
  if(FLAG_H[code]){
    const c=FLAG_H[code];
    return `<svg class="country-flag" viewBox="0 0 21 14" aria-label="${code}"><path fill="${c[0]}" d="M0 0h21v4.67H0z"/><path fill="${c[1]}" d="M0 4.67h21v4.66H0z"/><path fill="${c[2]}" d="M0 9.33h21V14H0z"/></svg>`;
  }
  if(FLAG_V[code]){
    const c=FLAG_V[code];
    return `<svg class="country-flag" viewBox="0 0 21 14" aria-label="${code}"><path fill="${c[0]}" d="M0 0h7v14H0z"/><path fill="${c[1]}" d="M7 0h7v14H7z"/><path fill="${c[2]}" d="M14 0h7v14h-7z"/></svg>`;
  }
  if(code==='JP') return '<svg class="country-flag" viewBox="0 0 21 14" aria-label="JP"><rect width="21" height="14" fill="#fff"/><circle cx="10.5" cy="7" r="4" fill="#bc002d"/></svg>';
  return code?`<span class="country-code">${escHtml(code)}</span>`:'';
}
const cardHtml=c=>{
  const state=['ok','warn','error','info'].includes(c.state)?c.state:'info';
  const flag=c.key==='cloudflare'?flagIcon(c.country):'';
  return `<div class="card ${state}">
    <h3>${escHtml(c.label)}</h3><div class="value">${flag}${escHtml(c.value)}</div>
    <div class="lat">${c.latency_ms!==null&&c.latency_ms!==undefined?fmt(c.latency_ms):(c.error?escHtml(String(c.error).slice(0,60)):'')}</div>
    ${spark(c.history)}</div>`;
};
let LAST_SNAPSHOT_AT=Date.now();
function render(s){
  if(s.loading) return;
  LAST_SNAPSHOT_AT=Date.now();
  $('#liveText').textContent='обновлено '+new Date(s.ts*1000).toLocaleTimeString('ru-RU');
  const checks=(s.checks||[]).filter(c=>!s.visible||s.visible[c.key]!==false);
  const ok=checks.filter(c=>c.state==='ok').length;
  const err=checks.filter(c=>c.state==='error').length;
  const warn=checks.filter(c=>c.state==='warn').length;
  $('#summary').innerHTML=`
   <div class="stat"><b>${ok}/${checks.length}</b><span>в норме</span></div>
   <div class="stat"><b style="color:var(--err)">${err}</b><span>проблемы</span></div>
   <div class="stat"><b style="color:var(--warn)">${warn}</b><span>внимание</span></div>
   <div class="stat"><b>${Math.floor(s.uptime/60)}м ${s.uptime%60}с</b><span>аптайм панели</span></div>
   <div class="stat"><b id="lastUpdateAge">только что</b><span>обновлено <span id="lastUpdateClock">${new Date(s.ts*1000).toLocaleTimeString('ru-RU')}</span></span></div>`;
  const byKey=new Map(checks.map(c=>[c.key,c]));
  for(const [group,keys] of Object.entries(GROUPS)){
    const cards=keys.map(k=>byKey.get(k)).filter(Boolean);
    if(group==='other'){
      cards.push(...checks.filter(c=>!GROUP_KEYS.has(c.key)));
    }
    document.querySelector(`[data-group="${group}"]`).innerHTML=
      cards.length?cards.map(cardHtml).join(''):'<div class="hint">нет данных</div>';
  }
  updateActions(s.system||{});
}
function heartbeat(){fetch('/api/heartbeat',{method:'POST'}).catch(()=>{});}
setInterval(heartbeat,2000);heartbeat();
setInterval(()=>{
  $('#clock').textContent=new Date().toLocaleString('ru-RU');
  const sec=Math.max(0,Math.floor((Date.now()-LAST_SNAPSHOT_AT)/1000));
  const age=$('#lastUpdateAge'); if(age) age.textContent=sec<2?'только что':sec+' с назад';
},1000);
function syncLayout(){
  const header=document.querySelector('header');
  if(header) document.documentElement.style.setProperty('--header-height',header.getBoundingClientRect().height+'px');
}
window.addEventListener('resize',syncLayout);
if(window.ResizeObserver) new ResizeObserver(syncLayout).observe(document.querySelector('header'));
syncLayout();
document.querySelectorAll('.tab').forEach(t=>t.onclick=()=>{
  document.querySelectorAll('.tab').forEach(x=>x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(x=>x.classList.remove('active'));
  t.classList.add('active');$('#'+t.dataset.tab).classList.add('active');});
document.querySelectorAll('[data-quick]').forEach(b=>b.onclick=()=>$('#toolTarget').value=b.dataset.quick);
function askConfirm(title,text){return new Promise(resolve=>{
  $('#confirmTitle').textContent=title;$('#confirmText').textContent=text;
  $('#confirmModal').classList.add('show');
  const done=v=>{$('#confirmModal').classList.remove('show');$('#confirmYes').onclick=null;$('#confirmNo').onclick=null;resolve(v)};
  $('#confirmYes').onclick=()=>done(true);$('#confirmNo').onclick=()=>done(false);
});}
function showOutput(title,text){$('#outputTitle').textContent=title;$('#outputText').textContent=text||'(пусто)';$('#outputModal').classList.add('show')}
$('#outputClose').onclick=()=>$('#outputModal').classList.remove('show');
$('#outputCopy').onclick=async()=>{try{await navigator.clipboard.writeText($('#outputText').textContent);$('#outputCopy').textContent='Скопировано';setTimeout(()=>$('#outputCopy').textContent='Скопировать',1500)}catch(e){}};
$('#serverPill').onclick=async()=>{if(!await askConfirm('Остановить NetDash?','Окно или вкладка закроется, сервер перестанет отвечать.'))return;await fetch('/api/shutdown',{method:'POST'});$('#summary').innerHTML='<div class="stat"><b>остановка…</b><span>NetDash</span></div>'};
async function tool(name,body,label){
  $('#toolOut').textContent='выполняется: '+(label||name)+'…';
  try{const r=await fetch('/api/tool/'+name,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});const j=await r.json();$('#toolOut').textContent=j.output||JSON.stringify(j,null,2);}
  catch(e){$('#toolOut').textContent='Ошибка: '+e}
}
const tgt=()=>$('#toolTarget').value.trim();
$('#btnPing').onclick=()=>tool('ping',{host:tgt(),count:+$('#pingCount').value||4},'ping '+tgt());
$('#btnTrace').onclick=()=>tool('trace',{host:tgt()},'tracert '+tgt());
$('#btnDns').onclick=()=>tool('dns',{host:tgt()},'DNS '+tgt());
$('#btnHttp').onclick=()=>tool('http',{url:tgt(),proxy:$('#httpProxy').value==='proxy'},'HTTP HEAD '+tgt());
$('#btnPort').onclick=()=>tool('port',{host:tgt(),port:+$('#tcpPort').value||443},'TCP-порт '+tgt());
async function loadLog(){
  $('#logOut').textContent='загрузка…';
  const r=await fetch('/api/logs?name='+encodeURIComponent($('#logName').value));
  const j=await r.json();$('#logOut').textContent=j.output||j.error||'пусто';
}
$('#btnLog').onclick=loadLog;
const CHECK_LABELS={
 youtube:'YouTube',discord:'Discord — сайт',discord_media:'Discord — медиа',
 cloudflare:'Cloudflare',tg_direct:'Telegram напрямую (API)',tg_proxy:'Telegram через прокси',
 zapret_dpi:'Обход блокировок (DPI)',zapret_mode:'Режим обхода',zapret_gui:'Панель Zapret',
 mtproxy:'MTProxy',orchestra:'Дополнительные сервисы',happ_proxy:'Локальный прокси',
 happ_tun:'TUN-режим',local_ip:'Локальный IP',gateway:'Шлюз',win_proxy:'Прокси Windows'
};
let CUSTOM_SERVICES=[];
function escHtml(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;','\'':'&#39;'}[c]));}
function customId(){return 'c'+Date.now().toString(36)+Math.random().toString(36).slice(2,7);}
function renderCustomServices(){
  const box=$('#customServices'); if(!box) return;
  box.innerHTML=CUSTOM_SERVICES.map((s,i)=>`
    <div class="custom-row" data-cid="${escHtml(s.id)}">
      <div><label>Имя сервиса</label><input data-custom="name" value="${escHtml(s.name||'')}" placeholder="Имя сервиса"></div>
      <div><label>Домен или IP</label><input data-custom="url" value="${escHtml(s.url||'')}" placeholder="Домен или IP (например, 1.1.1.1 или https://example.com)"></div>
      <label class="checkfield"><input type="checkbox" data-custom="show"${s.show===false?'':' checked'}>Показывать</label>
      <button class="danger del" type="button" data-del-custom="${escHtml(s.id)}">Удалить</button>
    </div>`).join('') || '<p class="hint" style="margin-top:10px">Свои сервисы ещё не добавлены.</p>';
  box.querySelectorAll('[data-del-custom]').forEach(b=>b.onclick=()=>{
    CUSTOM_SERVICES=CUSTOM_SERVICES.filter(s=>s.id!==b.dataset.delCustom);renderCustomServices();renderVisibility();
  });
  box.querySelectorAll('input').forEach(el=>el.onchange=renderVisibility);
}
function readCustomServices(){
  return [...document.querySelectorAll('#customServices .custom-row')].map(row=>({
    id:row.dataset.cid||customId(),
    name:(row.querySelector('[data-custom="name"]').value||'').trim(),
    url:(row.querySelector('[data-custom="url"]').value||'').trim(),
    show:!!row.querySelector('[data-custom="show"]').checked,
  })).filter(s=>s.name||s.url);
}
const STATIC_VISIBLE_FIELDS=Object.entries(CHECK_LABELS).map(([k,l])=>({k:'show_'+k,lbl:l}));
function renderVisibility(){
  const box=$('#visibilityChecks'); if(!box) return;
  const saved={};
  box.querySelectorAll('input[data-cfg]').forEach(el=>saved[el.dataset.cfg]=el.checked);
  const customs=readCustomServices();
  const fields=STATIC_VISIBLE_FIELDS.concat(customs.map((s,i)=>({k:'show_'+s.id,lbl:s.name||('Свой сервис '+(i+1))})));
  box.innerHTML=fields.map(f=>{
    const checked=saved[f.k]!==undefined ? saved[f.k] : true;
    return `<label class="checkfield" for="cfg_${escHtml(f.k)}"><input type="checkbox" data-cfg="${escHtml(f.k)}" id="cfg_${escHtml(f.k)}"${checked?' checked':''}>${escHtml(f.lbl)}</label>`;
  }).join('');
}
const SETTINGS_GROUPS=[
 {title:'Запуск и визуал',fields:[
  {k:'launch_mode',l:'Как открывать NetDash',t:'select',o:[['native','своё окно (рекомендуется)'],['browser','обычный браузер'],['none','только сервер, без окна']]},
  {k:'refresh_sec',l:'Обновлять обзор, сек',t:'number'},
  {k:'check_timeout_sec',l:'Таймаут проверок, сек',t:'number'},
  {k:'history_points',l:'Точек на графике',t:'number'}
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
  {k:'happ_log',l:'Лог Happ',p:'C:\\ProgramData\\Happ\\logs\\happd.log',w:true}
 ]}
];
const SETTING_FIELDS=SETTINGS_GROUPS.flatMap(g=>g.fields);
function renderSettings(j){
  CUSTOM_SERVICES=Array.isArray(j.custom_services)?j.custom_services.map(s=>({id:s.id||customId(),name:s.name||'',url:s.url||'',show:s.show!==false})):[];
  $('#settingsFields').innerHTML=SETTINGS_GROUPS.map(g=>'<div class="setting-group"><h3>'+g.title+'</h3><div class="settings-grid">'+g.fields.map(f=>{
    const id='cfg_'+f.k,cls='field'+(f.w?' wide':'');
    let input;
    if(f.t==='select'){
      input='<select data-cfg="'+f.k+'" id="'+id+'">'+f.o.map(o=>'<option value="'+o[0]+'">'+o[1]+'</option>').join('')+'</select>';
    }else{
      input='<input data-cfg="'+f.k+'" id="'+id+'" type="'+(f.t||'text')+'" placeholder="'+(f.p||'')+'"'+(f.t==='number'?' min="0"':'')+'>';
    }
    return '<div class="'+cls+'"><label for="'+id+'">'+f.l+'</label>'+input+'</div>';
  }).join('')+'</div></div>').join('') + `
    <div class="setting-group"><h3>Свои сервисы</h3>
      <p class="hint">Добавьте сайт, домен или IP. Впишите название и адрес — карточка появится в «Прочем» на главной.</p>
      <div id="customServices"></div>
      <div class="quick" style="margin-top:10px"><button class="ghost" type="button" id="btnAddCustom">Добавить свой сервис</button></div>
    </div>
    <div class="setting-group"><h3>Показывать на экране</h3>
      <p class="hint">Снимите галочку, чтобы скрыть карточку с главной.</p>
      <div id="visibilityChecks" class="settings-grid"></div>
    </div>`;
  for(const f of SETTING_FIELDS){
    const el=document.querySelector('[data-cfg="'+f.k+'"]');
    if(!el || j[f.k]===undefined || j[f.k]===null) continue;
    if(el.type==='checkbox') el.checked=!!j[f.k]; else el.value=j[f.k];
  }
  renderCustomServices();renderVisibility();
  for(const k of Object.keys(CHECK_LABELS)){
    const el=document.querySelector('[data-cfg="show_'+k+'"]');
    if(el && j['show_'+k]!==undefined) el.checked=!!j['show_'+k];
  }
  for(const s of CUSTOM_SERVICES){
    const el=document.querySelector('[data-cfg="show_'+s.id+'"]');
    if(el) el.checked=s.show!==false;
  }
  $('#btnAddCustom').onclick=()=>{CUSTOM_SERVICES.push({id:customId(),name:'',url:'',show:true});renderCustomServices();renderVisibility();};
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
  for(const k of Object.keys(CHECK_LABELS)){
    const el=document.querySelector('[data-cfg="show_'+k+'"]');
    if(el) body['show_'+k]=!!el.checked;
  }
  body.custom_services=readCustomServices().map(s=>{
    const el=document.querySelector('[data-cfg="show_'+s.id+'"]');
    return {...s, show:el?!!el.checked:s.show};
  });
  const out=$('#configOut'); out.className='status'; out.textContent='Сохраняю…';
  try{
    const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json(); out.textContent=j.message||'Сохранено'; out.classList.add(j.ok===false?'err':'ok');
    await checkConfig();
  }catch(e){out.textContent='Ошибка сохранения: '+e; out.classList.add('err')}
}
$('#btnLoadConfig').onclick=loadConfig;
$('#btnSaveConfig').onclick=saveConfig;
$('#btnCheckPaths').onclick=checkConfig;
loadConfig();
const ACTION_STATE={
  restart_zapret:s=>!!s.zapret_launcher,
  stop_dpi:s=>!!s.dpi,
  start_dpi:s=>!s.dpi&&!!s.zapret_configured&&!!s.zapret_launcher,
  happ_reconnect:s=>!!(s.happ||s.xray),
  open_zapret:s=>!!s.zapret_launcher,
  open_happ:s=>!!(s.happ||s.xray),
  open_ipconfig:()=>true,
  flush_dns:()=>true,
  restart_network:s=>!!s.admin,
  clear_discord_cache:()=>true,
  reset_net_stack:s=>!!s.admin
};
const PENDING_ACTIONS=new Set();
function updateActions(s){
  window.__netdashSys=s;
  document.querySelectorAll('[data-action]').forEach(b=>{
    const fn=ACTION_STATE[b.dataset.action];
    const enabled=!PENDING_ACTIONS.has(b.dataset.action)&&(fn?!!fn(s||{}):true);
    b.disabled=!enabled;
    b.title=enabled?'':(b.dataset.action==='restart_network'||b.dataset.action==='reset_net_stack'
      ? 'Нужны права администратора' : 'Сейчас недоступно — проверьте настройки и состояние');
  });
}
document.querySelectorAll('[data-action]').forEach(b=>b.onclick=async()=>{
  const a=b.dataset.action,title=b.parentElement.querySelector('b').textContent;
  if(b.dataset.danger==='1' && !await askConfirm(title,'Действие изменит состояние системы. Продолжить?'))return;
  PENDING_ACTIONS.add(a);b.disabled=true;const old=b.textContent;b.textContent='выполняется…';
  const res=b.parentElement.querySelector('.result');res.textContent='';
  try{
    const r=await fetch('/api/action/'+a,{method:'POST'});const j=await r.json();
    res.textContent=j.message||'готово';
    if(j.output) showOutput(title,j.output);
  }catch(e){res.textContent='Ошибка: '+e}
  finally{PENDING_ACTIONS.delete(a);b.textContent=old;updateActions(window.__netdashSys||{});}
});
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
            if n < 0 or n > 1024 * 1024:
                return {}
            value = json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
            return value if isinstance(value, dict) else {}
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


def host_only(value):
    """Для ping/tracert/DNS/TCP принять и домен, и полный URL."""
    value = str(value or '').strip()
    if '://' in value:
        try:
            return urlparse(value).hostname or value
        except Exception:
            pass
    return value.split('/', 1)[0]


def tool_run(name, body):
    host = str(body.get('host') or body.get('url') or '').strip()
    if not host:
        return {'output': 'пустой запрос'}
    target = host_only(host)
    if not target:
        return {'output': 'не удалось определить хост'}
    if name == 'ping':
        try:
            count = max(1, min(10, int(body.get('count', 4))))
        except (TypeError, ValueError):
            count = 4
        try:
            p = subprocess.run(['ping', '-n', str(count), '-w', '1200', target],
                               capture_output=True, timeout=count * 2 + 8,
                               creationflags=CREATE_NO_WINDOW)
            return {'output': decode_windows_output(p.stdout) + decode_windows_output(p.stderr)}
        except Exception as e:
            return {'output': 'ошибка: ' + str(e)[:200]}
    if name == 'trace':
        try:
            p = subprocess.run(['tracert', '-d', '-h', '20', '-w', '600', target],
                               capture_output=True, timeout=55,
                               creationflags=CREATE_NO_WINDOW)
            return {'output': decode_windows_output(p.stdout) + decode_windows_output(p.stderr)}
        except Exception as e:
            return {'output': 'ошибка или таймаут: ' + str(e)[:200]}
    if name == 'dns':
        try:
            infos = socket.getaddrinfo(target, None)
            ips = sorted(set(i[4][0] for i in infos))
            return {'output': '\n'.join(ips)}
        except Exception as e:
            return {'output': 'ошибка DNS: ' + str(e)[:200]}
    if name == 'http':
        url = host if host.startswith(('http://', 'https://')) else 'https://' + host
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
        ok = port_open(port, target, timeout=3)
        return {'output': '%s:%s — %s (%.0f ms)' % (target, port, 'открыт' if ok else 'закрыт/таймаут',
                                                    (time.time() - t0) * 1000)}
    return {'output': 'неизвестный инструмент'}


def fmt_ms(ms):
    return '—' if ms is None else ('%.1f ms' % ms)


def taskkill(names):
    out = []
    for n in names:
        p = subprocess.run(['taskkill', '/F', '/IM', n], capture_output=True, timeout=15,
                           creationflags=CREATE_NO_WINDOW)
        text = decode_windows_output(p.stdout or p.stderr).strip().splitlines()
        out.append('%s: %s' % (n, (text[-1] if text else 'rc=%d' % p.returncode)))
    return '; '.join(out)


def run_cmd(args, timeout=30):
    """Выполнить команду и вернуть человекочитаемый вывод в нужной кодировке."""
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
        text = decode_windows_output(p.stdout).strip()
        if p.stderr:
            text += ('\n' if text else '') + decode_windows_output(p.stderr).strip()
        return text or '(пусто)'
    except Exception as e:
        return 'ошибка: ' + str(e)[:200]


def recycle_path(path):
    """Удалить в корзину, а не навсегда (правило пользователя)."""
    if not os.path.exists(path):
        return 'не найдено: ' + path
    ps = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
          "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("
          "'%s','OnlyErrorDialogs','SendToRecycleBin')" % path.replace("'", "''"))
    p = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
                       capture_output=True, timeout=90, creationflags=CREATE_NO_WINDOW)
    return '%s → корзина%s' % (os.path.basename(path),
                              (': ' + decode_windows_output(p.stderr).strip()[:120]) if p.returncode else '')


def zapret_launcher():
    st = path_state('zapret_exe', ZAPRET_EXE)
    if st['state'] == 'ok' and os.path.isfile(st['resolved']):
        return st['resolved']
    lnk = os.path.join(ZAPRET_DIR, 'Zapret.lnk') if ZAPRET_DIR else ''
    return lnk if lnk and os.path.exists(lnk) else ''


def active_interfaces():
    text = run_cmd(['netsh', 'interface', 'show', 'interface'], timeout=20)
    names = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        if parts[0].lower() not in ('enabled', 'включен', 'включено'):
            continue
        name = ' '.join(parts[3:])
        if 'loopback' in name.lower() or 'петлев' in name.lower():
            continue
        names.append(name)
    return names


def clear_discord_cache():
    killed = taskkill(['Discord.exe', 'DiscordCanary.exe', 'DiscordPTB.exe', 'Discord Development.exe'])
    time.sleep(2)
    roots = [os.path.join(os.environ.get('APPDATA', ''), n)
             for n in ('discord', 'discordcanary', 'discordptb')]
    roots.append(os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Discord'))
    removed = []
    for root in roots:
        for sub in ('Cache', 'Code Cache', 'GPUCache', 'Service Worker', 'DawnCache', 'ShaderCache'):
            path = os.path.join(root, sub)
            if os.path.isdir(path):
                removed.append(recycle_path(path))
    if not removed:
        return {'message': 'Кэш Discord не найден. ' + killed}
    return {'message': 'Discord закрыт; удалено в корзину: %d папок кэша' % len(removed),
            'output': killed + '\n' + '\n'.join(removed)}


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
        if name == 'open_ipconfig':
            return {'message': 'ipconfig /all выполнен', 'output': run_cmd(['ipconfig', '/all'], timeout=25)}
        if name == 'restart_network':
            if not is_admin():
                return {'message': 'Нужны права администратора — запустите NetDash от имени администратора'}
            names = active_interfaces()
            if not names:
                return {'message': 'Не нашёл активных сетевых адаптеров'}
            log = []
            for iface in names:
                log.append(run_cmd(['netsh', 'interface', 'set', 'interface',
                                    'name="%s"' % iface, 'admin=disabled'], timeout=25))
                time.sleep(1.5)
                log.append(run_cmd(['netsh', 'interface', 'set', 'interface',
                                    'name="%s"' % iface, 'admin=enabled'], timeout=25))
                time.sleep(2)
            log.append(run_cmd(['ipconfig', '/flushdns'], timeout=20))
            return {'message': 'Сеть перезапущена: %s' % ', '.join(names), 'output': '\n'.join(log)}
        if name == 'flush_dns':
            return {'message': 'DNS-кэш очищен', 'output': run_cmd(['ipconfig', '/flushdns'], timeout=20)}
        if name == 'reset_net_stack':
            if not is_admin():
                return {'message': 'Нужны права администратора — запустите NetDash от имени администратора'}
            log = [run_cmd(['netsh', 'winsock', 'reset'], timeout=30),
                   run_cmd(['netsh', 'int', 'ip', 'reset'], timeout=40),
                   run_cmd(['ipconfig', '/flushdns'], timeout=20)]
            return {'message': 'Сетевой стек сброшен. Перезагрузка ПК может потребоваться.',
                    'output': '\n'.join(log)}
        if name == 'clear_discord_cache':
            return clear_discord_cache()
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
            background_color='#0a0a0a', resizable=True,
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
