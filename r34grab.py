"""
r34grab v4 — массовое скачивание изображений с rule34.xxx по тегам.

Что изменилось в v4:
  * Жёсткого потолка в 3 страницы больше нет: "Страниц" = 0 означает ВСЕ страницы тега.
  * Папку для скачивания можно выбрать кнопкой "Обзор..." — она запоминается.
  * Появилась кнопка "Настройки" с вкладкой возможностей: папка, страницы, лимит файлов,
    потоков, задержки, повторы, таймаут, скрытый браузер, пропуск уже скачанного,
    скачивание видео, отдельный профиль Chrome. Всё это хранится в settings.json.

Поле тегов:
    cat                                один тег
    cat dog                            пробел = И (как на сайте)
    cat -dog                           минус-тег, как на сайте
    cat; dog; fox                      точка с запятой = несколько отдельных
                                       поисков, каждый в свою папку

Схема:
  1. Листинг открывается в настоящем Chrome (постоянный профиль) — обход Cloudflare.
  2. Из div.image-list берутся id постов и пути превью.
  3. Полный файл выводится из превью:
        /thumbnails/<folder>/thumbnail_<hash>.jpg
     -> wimg.rule34.xxx/images/<folder>/<hash>.<ext>
  4. Файлы качаются requests с Referer: https://rule34.xxx/ (без него 403).
  5. Видео и прочее добираются со страницы поста.
  6. Страницы идут потоком: разобрали -> скачали -> следующая.
"""

import os
import re
import sys
import json
import queue
import threading
import traceback
import time
import random
import webbrowser
from concurrent.futures import ThreadPoolExecutor

import requests

BASE = 'https://rule34.xxx/index.php'
LIST_URL = BASE + '?page=post&s=list&tags={tags}&pid={pid}'
VIEW_URL = BASE + '?page=post&s=view&id={pid}'
SUGGEST_URL = 'https://rule34.xxx/autocomplete.php'
PAGE_STEP = 42

ITEM_RE = re.compile(
    r'<span id="s(\d+)" class="thumb">[\s\S]{0,800}?'
    r'src="(https://([^/"]+)/thumbnails/(\d+)/thumbnail_([0-9a-f]+)\.(\w+))',
    re.I)
LAST_RE = re.compile(r'pid=(\d+)"\s+alt="last page"', re.I)
IMG_EXTS = ('jpg', 'png', 'gif', 'webp', 'jpeg')
VID_EXTS = ('mp4', 'webm')

if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

APP_VERSION = '4.0'
APP_CREDITS = (
    ('Астра', 'помощник'),
    ('@Rondinkaiser', 'создатель'),
)
APP_LINKS = (
    ('telegram', 'Telegram', 'Anime feet 18+ | Ступни аниме девочек',
     'https://t.me/feetanimegirl'),
    ('telegram', 'Telegram', 'Feet anime girls',
     'https://t.me/feetanimegirls'),
    ('discord', 'Discord', 'Fans of Kaiser | Tignish SQUAD — идеи и проблемы '
                           'с приложением, пишите в канал',
     'https://discord.gg/rnMfeFJQ97'),
)
SETTINGS_PATH = os.path.join(APP_DIR, 'settings.json')

DEFAULT_PROFILE = os.path.join(
    os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
    'r34grab', 'chromeprofile')

DEFAULTS = {
    "folder": os.path.join(os.path.expanduser('~'), 'Pictures', 'r34grab'),
    "pages": 0,            # 0 = все страницы
    "limit": 0,            # 0 = без лимита файлов
    "threads": 6,
    "stealth": True,
    "hide_window": False,
    "min_delay_ms": 150,
    "max_delay_ms": 600,
    "skip_existing": True,
    "download_videos": True,
    "retries": 3,
    "timeout": 90,
    "profile_dir": "",
    "autocomplete": True,
    "suggest_min_chars": 2,
    "suggest_limit": 15,
    "wait_captcha_sec": 300,
    "keep_browser": True,
    "cdp_launch": True,
}

UA_DESKTOP = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')


def fetch_suggestions(token, limit=15):
    """Подсказки тегов как в поиске сайта: rule34/autocomplete.php -> JSON."""
    try:
        r = requests.get(
            SUGGEST_URL,
            params={'q': token},
            timeout=12,
            headers={
                'User-Agent': UA_DESKTOP,
                'Referer': 'https://rule34.xxx/',
                'X-Requested-With': 'XMLHttpRequest',
                'Accept': 'application/json, text/javascript, */*; q=0.01',
            },
        )
        if r.status_code != 200:
            return []
        data = r.json()
    except Exception:
        return []
    out = []
    if isinstance(data, list):
        for item in data[:limit]:
            if not isinstance(item, dict):
                continue
            value = str(item.get('value') or '').strip()
            if not value:
                continue
            label = str(item.get('label') or value)
            out.append((label, value, str(item.get('type') or '')))
    return out


def load_settings():
    data = dict(DEFAULTS)
    candidates = (
        SETTINGS_PATH,
        os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
                     'r34grab', 'settings.json'),
    )
    for path in candidates:
        try:
            with open(path, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in DEFAULTS:
                    data[k] = v
            break
    return data


def save_settings(data):
    out = {k: data.get(k, DEFAULTS[k]) for k in DEFAULTS}
    for path in (SETTINGS_PATH, os.path.join(os.environ.get('LOCALAPPDATA')
                                             or os.path.expanduser('~'),
                                             'r34grab', 'settings.json')):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
            return True
        except OSError:
            continue
    return False


def as_int(value, fallback):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return fallback


_tls = threading.local()


def session_for(ua, cookies):
    s = getattr(_tls, 's', None)
    if s is None:
        s = requests.Session()
        s.headers.update({
            'User-Agent': ua,
            'Referer': 'https://rule34.xxx/',
            'Accept': 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        })
        s.cookies.update(cookies)
        _tls.s = s
    return s


def safe_tag_dir(tags):
    name = re.sub(r'[^\w\-\+]+', '_', tags.strip().lower()) or 'untagged'
    return name[:80]


def split_queries(text):
    parts = re.split(r'[;\n]+', str(text))
    return [p.strip() for p in parts if p.strip()]


class Grabber(threading.Thread):
    def __init__(self, q, queries, options):
        super().__init__(daemon=True)
        self.q = q
        self.queries = queries
        self.opt = options
        self.outroot = options['folder']
        self.pages = options['pages']        # 0 = все
        self.limit = options['limit']        # 0 = без лимита
        self.headless = options['hide_window']
        self.threads = max(1, options['threads'])
        self.retries = max(1, options['retries'])
        self.timeout = max(10, options['timeout'])
        self.skip_existing = options['skip_existing']
        self.want_videos = options['download_videos']
        self.delay = (max(0, options['min_delay_ms']),
                      max(0, options['max_delay_ms']))
        self.profile = options['profile_dir'] or DEFAULT_PROFILE
        self.stop_flag = threading.Event()
        self.closed = False
        self.stopped_by_browser = False
        self.stats = {'found': 0, 'ok': 0, 'skip': 0, 'fail': 0}

    def log(self, text):
        self.q.put(('log', text))

    def stop(self):
        self.stop_flag.set()

    def put_progress(self, text):
        self.q.put(('status', text))

    def _pause(self):
        lo, hi = self.delay
        if hi <= 0:
            return
        if hi < lo:
            lo, hi = hi, lo
        time.sleep(random.uniform(lo, hi) / 1000.0)

    # ---- браузер ---------------------------------------------------
    CHALLENGE_MARKS = ('CAPTCHA', 'Just a moment', 'challenge-platform',
                       'cf-challenge', 'challenges.cloudflare.com', 'Turnstile',
                       'Verify you are human', 'проверк')

    @classmethod
    def is_challenge(cls, html):
        return any(m in html for m in cls.CHALLENGE_MARKS)

    def _page_alive(self, page):
        try:
            page.title()
            return True
        except Exception:
            return False

    def _list_page(self, page, url):
        """Открывает листинг и терпеливо ждёт прохода проверки на робота.

        Ждёт столько, сколько задано в настройках (wait_captcha_sec), а не
        сорок секунд: галочку Cloudflare человек нажимает сам в окне Chrome.
        """
        self.closed = False
        try:
            page.goto(url, wait_until='domcontentloaded', timeout=90000)
        except Exception as e:
            if not self._page_alive(page):
                self.closed = True
                return ''
            self.log(f'Переход не удался: {type(e).__name__}')

        budget = max(30, int(self.opt.get('wait_captcha_sec', 300)))
        announced = False
        shown_pct = -1
        waited = 0
        while waited <= budget:
            if self.stop_flag.is_set():
                break
            if not self._page_alive(page):
                self.closed = True
                self.log('Окно Chrome закрыто — загрузка прекращена.')
                return ''
            try:
                html = page.content()
            except Exception:
                html = ''
            if 'image-list' in html:
                return html
            if self.is_challenge(html):
                if not announced:
                    announced = True
                    self.log('СТОП: Cloudflare просит проверку на робота. '
                             'Переключись в открытое окно Chrome и нажми галочку '
                             '"Verify you are human" — я жду.')
                pct = int(waited * 100 / budget)
                if pct >= shown_pct + 20:
                    shown_pct = pct
                    self.put_progress(f'Жду проход проверки Cloudflare: '
                                      f'{waited} из {budget} с')
            page.wait_for_timeout(1000)
            waited += 1
        if announced:
            self.log('Проверка не пройдена за отведённое время. Окно Chrome '
                     'оставлено открытым: пройди галочку и нажми "СКАЧАТЬ" снова — '
                     'профиль запомнит пропуск.')
        return html if 'html' in dir() else ''

    def _resolve_post(self, page, post_id):
        if not self._page_alive(page):
            self.closed = True
            self.stopped_by_browser = True
            return None, None
        try:
            page.goto(VIEW_URL.format(pid=post_id), wait_until='domcontentloaded', timeout=60000)
            page.wait_for_timeout(600)
            html = page.content()
        except Exception:
            if not self._page_alive(page):
                self.closed = True
                self.stopped_by_browser = True
            return None, None
        m = re.search(r'<img[^>]+id="image"[^>]+src="([^"]+)"', html) or \
            re.search(r'<img[^>]+src="([^"]+)"[^>]+id="image"', html)
        if m:
            return m.group(1), 'image'
        m = re.search(r'<source[^>]+src="([^"]+\.(?:mp4|webm))"', html) or \
            re.search(r'(https://[^"\'\s>]+\.(?:mp4|webm))', html)
        if m:
            return m.group(1), 'video'
        return None, None

    def _download_url(self, url, path, ua, cookies, referer='https://rule34.xxx/'):
        s = session_for(ua, cookies)
        for _ in range(self.retries):
            if self.stop_flag.is_set():
                return False
            try:
                r = s.get(url, timeout=self.timeout, stream=True,
                          headers={'Referer': referer})
                ct = r.headers.get('content-type') or ''
                if r.status_code == 200 and ('image' in ct or 'video' in ct):
                    with open(path, 'wb') as f:
                        for chunk in r.iter_content(65536):
                            f.write(chunk)
                    if os.path.getsize(path) > 1024:
                        return True
                    os.remove(path)
                    return False
                r.close()
                if r.status_code in (403, 404):
                    if r.status_code == 404:
                        return False
                self._pause()
            except Exception:
                self._pause()
        return False

    def _fetch_post_file(self, post_id, host, folder, thumb_hash, ua, cookies, outdir):
        for sub, pref in (('images', ''), ('samples', 'sample_')):
            for ext in IMG_EXTS:
                url = f'https://{host}/{sub}/{folder}/{pref}{thumb_hash}.{ext}'
                tmp = os.path.join(outdir, f'.tmp_{post_id}.{ext}')
                if self._download_url(url, tmp, ua, cookies):
                    final = os.path.join(outdir, f'{post_id}_{thumb_hash}.{ext}')
                    os.replace(tmp, final)
                    return final
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
        return None

    @staticmethod
    def _exists(outdir, post_id):
        try:
            pre = f'{post_id}_'
            for f in os.listdir(outdir):
                if f.startswith(pre) or f.startswith(f'{post_id}.'):
                    return os.path.join(outdir, f)
        except OSError:
            pass
        return None

    # ---- загрузка одной пачки записей ------------------------------
    def _download_batch(self, page, records, ua, cookies, outdir, tag_label):
        todo = []
        for post_id, thumb_url, host, folder, thumb_hash, ext in records:
            if self.skip_existing and self._exists(outdir, post_id):
                self.stats['skip'] += 1
                continue
            if self.limit and self.stats['ok'] + self.stats['fail'] + len(todo) >= self.limit:
                break
            todo.append((post_id, host, folder, thumb_hash))

        if not todo:
            return []

        failed = []
        with ThreadPoolExecutor(max_workers=self.threads) as pool:
            futs = {
                pool.submit(self._fetch_post_file, pid, host, folder, h, ua, cookies, outdir): pid
                for pid, host, folder, h in todo
            }
            for fut in futs:
                if self.stop_flag.is_set():
                    break
                pid = futs[fut]
                try:
                    path = fut.result()
                except Exception:
                    path = None
                if path:
                    self.stats['ok'] += 1
                    self.q.put(('preview', path))
                    self.log(f'[{self.stats["ok"]}] {os.path.basename(path)}')
                else:
                    failed.append(pid)
                self.put_progress(f'{tag_label}: скачано {self.stats["ok"]}, '
                                  f'ошибок {self.stats["fail"] + len(failed)}')
        return failed

    # ---- один поисковый запрос -------------------------------------
    def _grab_query(self, ctx, page, tags):
        outdir = os.path.join(self.outroot, safe_tag_dir(tags))
        os.makedirs(outdir, exist_ok=True)
        self.log(f'--- Тег: {tags} ---')
        self.log(f'    папка: {outdir}')
        label = safe_tag_dir(tags)

        slug = tags.replace(' ', '+')
        html = self._list_page(page, LIST_URL.format(tags=slug, pid=0))
        if self.closed:
            self.log('Работа остановлена: браузер закрыт.')
            self.stopped_by_browser = True
            return
        records = ITEM_RE.findall(html)
        if not records:
            if self.is_challenge(html) and 'Turnstile' in html or 'Verify you are human' in html:
                self.log('Проверка Cloudflare не пройдена. Тег не обработан.')
            else:
                self.log('Страница 1 пуста. Тег не существует.')
            return

        last = LAST_RE.findall(html)
        total_pages = (int(last[0]) // PAGE_STEP + 1) if last else 1
        self.log(f'Страниц у тега: {total_pages} (~{total_pages * PAGE_STEP} постов).')

        want = total_pages if not self.pages else min(self.pages, total_pages)
        if self.pages and self.pages > total_pages:
            self.log(f'Запрошено {self.pages}, у тега всего {total_pages} — беру все.')
        self.log(f'Буду обходить: {want} стр.')

        ua = page.evaluate('navigator.userAgent')
        cookies = {c['name']: c['value'] for c in ctx.cookies()}

        all_failed = []
        seen = set()
        page_no = 1
        while page_no <= want:
            if self.stop_flag.is_set():
                self.log('Остановлено пользователем.')
                break
            if self.limit and self.stats['ok'] + self.stats['fail'] >= self.limit:
                self.log('Лимит файлов достигнут.')
                break

            if page_no > 1:
                self.put_progress(f'{label}: страница {page_no}/{want}')
                html = self._list_page(
                    page, LIST_URL.format(tags=slug, pid=(page_no - 1) * PAGE_STEP))
                if self.closed:
                    self.log('Работа остановлена: браузер закрыт.')
                    self.stopped_by_browser = True
                    break
                records = ITEM_RE.findall(html)
                if not records:
                    self.log(f'Страница {page_no} пуста — конец.')
                    break

            fresh = [r for r in records if r[0] not in seen]
            for r in fresh:
                seen.add(r[0])
            self.stats['found'] += len(fresh)
            self.log(f'стр. {page_no}/{want}: +{len(fresh)} постов (всего {self.stats["found"]})')

            all_failed.extend(self._download_batch(page, fresh, ua, cookies, outdir, label))
            page_no += 1

        if all_failed and not self.stop_flag.is_set():
            self.log(f'Через страницу поста: {len(all_failed)} шт.')
            for pid in all_failed[:80]:
                if self.stop_flag.is_set():
                    break
                if self.limit and self.stats['ok'] + self.stats['fail'] >= self.limit:
                    break
                url, kind = self._resolve_post(page, pid)
                if not url:
                    self.stats['fail'] += 1
                    continue
                if kind == 'video' and not self.want_videos:
                    self.stats['skip'] += 1
                    continue
                ext = os.path.splitext(url.split('?')[0])[1] or '.jpg'
                final = os.path.join(outdir, f'{pid}{ext}')
                if self._download_url(url, final, ua, cookies):
                    self.stats['ok'] += 1
                    self.q.put(('preview', final))
                    self.log(f'[{self.stats["ok"]}] {os.path.basename(final)} ({kind})')
                else:
                    self.stats['fail'] += 1
                    self.log(f'Не удалось: пост {pid}')

    def run(self):
        try:
            self._run()
        except Exception:
            self.log('КРАХ:\n' + traceback.format_exc())
            self.q.put(('done', self.stats))

    def _chrome_path(self):
        import shutil
        cands = [
            shutil.which('chrome'),
            os.path.join(os.environ.get('PROGRAMFILES', ''),
                         'Google', 'Chrome', 'Application', 'chrome.exe'),
            os.path.join(os.environ.get('PROGRAMFILES(X86)', ''),
                         'Google', 'Chrome', 'Application', 'chrome.exe'),
            os.path.join(os.environ.get('LOCALAPPDATA', ''),
                         'Google', 'Chrome', 'Application', 'chrome.exe'),
        ]
        for c in cands:
            if c and os.path.isfile(c):
                return c
        return None

    def _close_stale_chrome(self):
        """Гасит зависший Chrome, который держит наш профиль.

        Без этого новый запуск получает занятый профиль и падает с
        TargetClosedError. Речь только о процессах с нашим --user-data-dir.
        """
        import subprocess
        prof = os.path.normcase(os.path.abspath(self.profile)).replace("'", "''")
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
            "Where-Object { $_.CommandLine -and "
            f"$_.CommandLine.ToLower().Contains('{prof.lower()}') }} | "
            "ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop;"
            " $_.ProcessId } catch { } }"
        )
        try:
            r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
                               capture_output=True, text=True, timeout=40)
            killed = [x for x in (r.stdout or '').split() if x.isdigit()]
            if killed:
                self.log(f'Закрыла зависший Chrome, державший профиль: {len(killed)} процесс(ов).')
                time.sleep(1.5)
            return len(killed)
        except Exception:
            return 0

    def _launch_plain_chrome(self):
        """Обычный Chrome без меток автоматизации + подключение по CDP.

        Так Cloudflare видит нормальный браузер, и галочку реально можно нажать,
        а выданный пропуск остаётся в профиле.
        """
        import subprocess
        import socket
        chrome = self._chrome_path()
        if not chrome:
            return None, None
        self._close_stale_chrome()
        port = 0
        for cand in range(9333, 9399):
            with socket.socket() as s:
                if s.connect_ex(('127.0.0.1', cand)) != 0:
                    port = cand
                    break
        if not port:
            return None, None
        os.makedirs(self.profile, exist_ok=True)
        args = [
            chrome,
            f'--remote-debugging-port={port}',
            f'--user-data-dir={self.profile}',
            '--remote-allow-origins=*',
            '--no-first-run',
            '--no-default-browser-check',
            '--disable-features=Translate',
            '--window-size=1280,940',
            '--lang=en-US',
        ]
        if self.headless:
            args.insert(1, '--headless=new')
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, close_fds=True)
        deadline = time.time() + 25
        while time.time() < deadline:
            if self.stop_flag.is_set():
                break
            with socket.socket() as s:
                if s.connect_ex(('127.0.0.1', port)) == 0:
                    return f'http://127.0.0.1:{port}', proc
            time.sleep(0.4)
        return None, proc

    def _run(self):
        from playwright.sync_api import sync_playwright

        os.makedirs(self.outroot, exist_ok=True)
        self.closed = False
        self.stopped_by_browser = False
        proc = None

        with sync_playwright() as p:
            browser = None
            ctx = None
            page = None
            endpoint = None
            if self.opt.get('cdp_launch', True):
                self.log('Запускаю обычный Chrome (без меток автоматизации)...')
                endpoint, proc = self._launch_plain_chrome()
            if endpoint:
                try:
                    browser = p.chromium.connect_over_cdp(endpoint)
                    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    for extra in ctx.pages[1:]:
                        try:
                            extra.close()
                        except Exception:
                            pass
                    self.log('Chrome подключён. Профиль помнит пропуск Cloudflare.')
                except Exception as e:
                    self.log(f'Подключение к Chrome не удалось ({type(e).__name__}), '
                             f'падаю на встроенный запуск.')
                    browser = None
            if browser is None:
                self.log('Запуск Chrome через Playwright...')
                self._close_stale_chrome()
                args = ['--no-first-run', '--no-default-browser-check',
                        '--disable-features=Translate']
                if self.opt.get('stealth', True):
                    args += ['--disable-blink-features=AutomationControlled',
                             '--disable-infobars']
                try:
                    ctx = p.chromium.launch_persistent_context(
                        user_data_dir=self.profile,
                        channel='chrome',
                        headless=self.headless,
                        viewport={'width': 1280, 'height': 900},
                        locale='en-US',
                        args=args,
                        ignore_default_args=['--enable-automation'],
                    )
                except Exception as e:
                    alt = self.profile.rstrip('\\/') + '_alt'
                    self.log(f'Профиль занят ({type(e).__name__}). '
                             f'Беру запасной профиль: {alt}')
                    ctx = p.chromium.launch_persistent_context(
                        user_data_dir=alt,
                        channel='chrome',
                        headless=self.headless,
                        viewport={'width': 1280, 'height': 900},
                        locale='en-US',
                        args=args,
                        ignore_default_args=['--enable-automation'],
                    )
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

            first = True
            for tags in self.queries:
                if self.stop_flag.is_set():
                    break
                if self.stopped_by_browser:
                    break
                if not first:
                    try:
                        page = ctx.new_page()
                    except Exception:
                        self.log('Не удалось открыть новую вкладку — браузер закрыт.')
                        break
                first = False
                self._grab_query(ctx, page, tags)

            self.log(f'ИТОГ: найдено {self.stats["found"]}, скачано {self.stats["ok"]}, '
                     f'уже было {self.stats["skip"]}, ошибок {self.stats["fail"]}.')
            if self.opt.get('keep_browser', True) and self.stopped_by_browser is False:
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass
                    self.log('Окно Chrome оставлено открытым: пропуск Cloudflare '
                             'сохранён в профиле.')
            else:
                try:
                    if browser is not None:
                        browser.close()
                    else:
                        ctx.close()
                except Exception:
                    pass
                if proc is not None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
        self.q.put(('done', self.stats))


# ---------------- GUI ------------------------------------------------
def build_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    from PIL import Image, ImageTk

    settings = load_settings()

    root = tk.Tk()
    root.title(f'r34grab v{APP_VERSION} — массовое скачивание по тегам с rule34.xxx')
    root.geometry('1060x760')
    root.configure(bg='#15161a')

    q = queue.Queue()
    worker_ref = {'w': None}
    preview_ref = {'img': None}

    BG, FG = '#15161a', '#d8dbe2'
    style = ttk.Style()
    try:
        style.theme_use('clam')
    except tk.TclError:
        pass
    style.configure('.', background=BG, foreground=FG, fieldbackground='#0d0e11',
                    bordercolor='#2a2d35', lightcolor=BG, darkcolor=BG)
    style.configure('TFrame', background=BG)
    style.configure('TLabel', background=BG, foreground=FG)
    style.configure('Hint.TLabel', background=BG, foreground='#6f7686')
    style.configure('TCheckbutton', background=BG, foreground=FG,
                    indicatorbackground='#0d0e11', indicatorforeground='#8ce99a')
    style.map('TCheckbutton', background=[('active', BG)])
    style.configure('TButton', background='#23262e', foreground=FG, borderwidth=0,
                    focusthickness=0, padding=(12, 6))
    style.map('TButton',
              background=[('active', '#31353f'), ('disabled', '#1a1c21')],
              foreground=[('disabled', '#555a66')])
    style.configure('Accent.TButton', background='#2f6b45', foreground='#ffffff')
    style.map('Accent.TButton', background=[('active', '#3f8f5a'), ('disabled', '#1a1c21')])
    style.configure('TEntry', fieldbackground='#0d0e11', foreground=FG,
                    insertcolor=FG, bordercolor='#2a2d35')
    style.configure('TNotebook', background=BG, bordercolor='#2a2d35')
    style.configure('TNotebook.Tab', background='#23262e', foreground=FG, padding=(14, 6))
    style.map('TNotebook.Tab', background=[('selected', '#2f6b45')])
    style.configure('TProgressbar', background='#3f8f5a', troughcolor='#0d0e11',
                    bordercolor=BG, lightcolor='#3f8f5a', darkcolor='#3f8f5a')
    style.configure('AboutTitle.TLabel', background=BG, foreground='#8ce99a',
                    font=('Segoe UI', 15, 'bold'))
    style.configure('AboutHead.TLabel', background=BG, foreground='#8ce99a',
                    font=('Segoe UI', 10, 'bold'))
    style.configure('AboutName.TLabel', background=BG, foreground='#8ce99a',
                    font=('Segoe UI', 10, 'bold'))
    style.configure('Link.TLabel', background=BG, foreground='#e6e8ee',
                    font=('Segoe UI', 10, 'bold'))
    style.configure('Url.TLabel', background=BG, foreground='#7fb2ff',
                    font=('Consolas', 9, 'underline'))

    top = ttk.Frame(root, padding=10)
    top.pack(fill='x')

    ttk.Label(top, text='Теги (любые, как в поиске сайта):').grid(row=0, column=0, sticky='w')
    tags_var = tk.StringVar(value='')
    tags_entry = ttk.Entry(top, textvariable=tags_var, font=('Consolas', 11))
    tags_entry.grid(row=0, column=1, columnspan=5, sticky='we', padx=6, pady=2)
    ttk.Label(top, style='Hint.TLabel',
              text='один тег:  cat        два тега:  cat dog        '
                   'исключить:  cat -dog        несколько поисков:  cat; dog'
              ).grid(row=1, column=1, columnspan=5, sticky='w', padx=6)

    ttk.Label(top, text='Страниц (0 = ВСЕ):').grid(row=2, column=0, sticky='w', pady=(8, 0))
    pages_var = tk.StringVar(value=str(settings['pages']))
    ttk.Entry(top, textvariable=pages_var, width=6).grid(row=2, column=1, sticky='w',
                                                         padx=6, pady=(8, 0))

    ttk.Label(top, text='Лимит файлов (0 = без лимита):').grid(row=2, column=2, sticky='e', pady=(8, 0))
    limit_var = tk.StringVar(value=str(settings['limit']))
    ttk.Entry(top, textvariable=limit_var, width=8).grid(row=2, column=3, sticky='w',
                                                         padx=6, pady=(8, 0))

    headless_var = tk.BooleanVar(value=bool(settings['hide_window']))
    ttk.Checkbutton(top, text='невидимый браузер', variable=headless_var).grid(
        row=2, column=4, columnspan=2, sticky='w', padx=6, pady=(8, 0))

    ttk.Label(top, text='Папка для скачивания:').grid(row=3, column=0, sticky='w', pady=(10, 0))
    out_var = tk.StringVar(value=settings['folder'])
    out_entry = ttk.Entry(top, textvariable=out_var)
    out_entry.grid(row=3, column=1, columnspan=4, sticky='we', padx=6, pady=(10, 0), ipady=3)

    def pick_dir():
        d = filedialog.askdirectory(title='Куда скачивать',
                                    initialdir=out_var.get() if os.path.isdir(out_var.get())
                                    else os.path.expanduser('~'))
        if d:
            out_var.set(os.path.normpath(d))

    ttk.Button(top, text='Обзор...', command=pick_dir).grid(row=3, column=5, sticky='we',
                                                            pady=(10, 0))

    def open_settings():
        win = tk.Toplevel(root)
        win.title('Настройки r34grab')
        win.geometry('560x600')
        win.configure(bg=BG)
        win.transient(root)

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill='both', expand=True)

        vars_ = {}
        row = 0

        def add_path(key, label, kind='dir'):
            nonlocal row
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky='w', pady=4)
            v = tk.StringVar(value=str(settings.get(key, DEFAULTS[key])))
            vars_[key] = v
            ttk.Entry(frame, textvariable=v, width=40).grid(row=row, column=1, sticky='we',
                                                            padx=6, pady=4)

            def browse():
                if kind == 'dir':
                    d = filedialog.askdirectory(title=label,
                                                initialdir=v.get() if os.path.isdir(v.get())
                                                else os.path.expanduser('~'))
                else:
                    d = filedialog.askopenfilename(title=label)
                if d:
                    v.set(os.path.normpath(d))
            ttk.Button(frame, text='...', width=3, command=browse).grid(row=row, column=2,
                                                                        pady=4)
            row += 1

        def add_int(key, label, width=8):
            nonlocal row
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky='w', pady=4)
            v = tk.StringVar(value=str(settings.get(key, DEFAULTS[key])))
            vars_[key] = v
            ttk.Entry(frame, textvariable=v, width=width).grid(row=row, column=1, sticky='w',
                                                               padx=6, pady=4)
            row += 1

        def add_bool(key, label):
            nonlocal row
            v = tk.BooleanVar(value=bool(settings.get(key, DEFAULTS[key])))
            vars_[key] = v
            ttk.Checkbutton(frame, text=label, variable=v).grid(row=row, column=0,
                                                                columnspan=3, sticky='w', pady=4)
            row += 1

        ttk.Label(frame, text='ВОЗМОЖНОСТИ', style='Hint.TLabel').grid(row=row, column=0,
                                                                        columnspan=3, sticky='w',
                                                                        pady=(0, 6))
        row += 1
        add_path('folder', 'Папка для скачивания')
        add_int('pages', 'Страниц (0 = все)')
        add_int('limit', 'Лимит файлов (0 = нет)')
        add_int('threads', 'Потоков загрузки')
        add_int('retries', 'Повторов на файл')
        add_int('timeout', 'Таймаут, сек')
        add_int('min_delay_ms', 'Мин. задержка, мс')
        add_int('max_delay_ms', 'Макс. задержка, мс')
        add_bool('skip_existing', 'Пропускать уже скачанное')
        add_bool('download_videos', 'Скачивать видео')
        add_bool('autocomplete', 'Подсказки тегов при вводе (как на сайте)')
        add_int('suggest_min_chars', 'Символов до подсказки')
        add_int('suggest_limit', 'Сколько подсказок')
        add_bool('hide_window', 'Невидимый браузер')
        add_bool('stealth', 'Маскировать автоматизацию (stealth)')
        add_bool('cdp_launch', 'Запускать обычный Chrome (лучше проходит проверку)')
        add_bool('keep_browser', 'Оставлять Chrome открытым после работы')
        add_int('wait_captcha_sec', 'Ждать проверку Cloudflare, сек')
        add_path('profile_dir', 'Профиль Chrome (пусто = стандартный)', 'dir')

        frame.columnconfigure(1, weight=1)

        def apply_and_close():
            for k, v in vars_.items():
                if isinstance(v, tk.BooleanVar):
                    settings[k] = bool(v.get())
                elif k in ('folder', 'profile_dir'):
                    settings[k] = v.get().strip()
                else:
                    settings[k] = as_int(v.get(), DEFAULTS[k])
            save_settings(settings)
            pages_var.set(str(settings['pages']))
            limit_var.set(str(settings['limit']))
            headless_var.set(bool(settings['hide_window']))
            if settings['folder']:
                out_var.set(settings['folder'])
            do_log('Настройки сохранены в settings.json.')
            win.destroy()

        btns = ttk.Frame(win, padding=(12, 0, 12, 12))
        btns.pack(fill='x')
        ttk.Button(btns, text='Сохранить', style='Accent.TButton',
                   command=apply_and_close).pack(side='left')
        ttk.Button(btns, text='Отмена', command=win.destroy).pack(side='left', padx=8)

        def reset_defaults():
            for k, v in vars_.items():
                if isinstance(v, tk.BooleanVar):
                    v.set(bool(DEFAULTS[k]))
                else:
                    v.set(str(DEFAULTS[k]))
        ttk.Button(btns, text='Сброс', command=reset_defaults).pack(side='right')

    ttk.Button(top, text='Настройки', command=open_settings).grid(row=3, column=6, sticky='we',
                                                                 padx=(6, 0), pady=(10, 0))
    top.columnconfigure(1, weight=1)

    # ---- живые подсказки тегов, как в поиске на сайте --------------
    # Встроенный список под полем тегов: фокус не уходит из поля,
    # поэтому подсказки не гаснут сами по себе.
    sug_q = queue.Queue()
    sug = {'frame': None, 'list': None, 'items': [], 'job': None, 'seq': 0,
           'visible': False}

    sug_holder = ttk.Frame(top)
    sug_holder.grid(row=4, column=0, columnspan=7, sticky='we', pady=(4, 0))
    sug_holder.columnconfigure(0, weight=1)

    sug_frame = tk.Frame(sug_holder, bg='#2a2d35')
    sug_list = tk.Listbox(sug_frame, bg='#0d0e11', fg='#c9ffd5', relief='flat',
                          selectbackground='#2f6b45', selectforeground='#ffffff',
                          font=('Consolas', 10), activestyle='none', height=8,
                          highlightthickness=0, borderwidth=0, exportselection=False)
    sug_list.pack(fill='both', expand=True, padx=1, pady=1)
    sug_hint = ttk.Label(sug_holder, style='Hint.TLabel',
                         text='клик или Enter — подставить тег, стрелки — выбор, Esc — скрыть')
    sug['frame'] = sug_frame
    sug['list'] = sug_list

    def sug_hide():
        if sug['job'] is not None:
            try:
                root.after_cancel(sug['job'])
            except Exception:
                pass
            sug['job'] = None
        if sug['visible']:
            sug_frame.grid_remove()
            sug_hint.grid_remove()
            sug['visible'] = False
        sug['items'] = []
        sug_list.delete(0, 'end')

    def sug_show(items):
        if not items:
            sug_hide()
            return
        sug['items'] = items
        sug_list.delete(0, 'end')
        for label, value, kind in items:
            sug_list.insert('end', '  ' + label)
        rows = min(len(items), 8)
        sug_list.configure(height=rows)
        sug_frame.grid(row=0, column=0, sticky='we')
        sug_hint.grid(row=1, column=0, sticky='w', pady=(2, 0))
        sug['visible'] = True
        sug_list.selection_clear(0, 'end')
        sug_list.selection_set(0)
        sug_list.activate(0)

    def sug_pick(index):
        if not sug['items']:
            return
        index = max(0, min(index, len(sug['items']) - 1))
        value = sug['items'][index][1]
        text = tags_var.get()
        cut = max(text.rfind(' '), text.rfind(';'), text.rfind('\n')) + 1
        head = text[:cut]
        sep = '' if (not head or head.endswith((' ', ';', '\n'))) else ' '
        tags_var.set(head + sep + value + ' ')
        tags_entry.icursor('end')
        tags_entry.focus_set()
        sug_hide()

    def sug_move(delta):
        if not sug['visible'] or not sug['items']:
            return False
        cur = sug_list.curselection()
        nxt = 0 if not cur else cur[0] + delta
        nxt = max(0, min(nxt, len(sug['items']) - 1))
        sug_list.selection_clear(0, 'end')
        sug_list.selection_set(nxt)
        sug_list.activate(nxt)
        sug_list.see(nxt)
        return True

    def sug_launch():
        sug['job'] = None
        if not settings.get('autocomplete', True):
            return
        text = tags_var.get()
        cut = max(text.rfind(' '), text.rfind(';'), text.rfind('\n')) + 1
        token = text[cut:].strip()
        if len(token) < max(1, int(settings.get('suggest_min_chars', 2))):
            sug_hide()
            return
        sug['seq'] += 1
        seq = sug['seq']
        limit = max(1, int(settings.get('suggest_limit', 15)))

        def work():
            sug_q.put((seq, fetch_suggestions(token, limit)))

        threading.Thread(target=work, daemon=True).start()

    def sug_on_key(event=None):
        sug['seq'] += 1
        if sug['job'] is not None:
            try:
                root.after_cancel(sug['job'])
            except Exception:
                pass
        sug['job'] = root.after(300, sug_launch)

    def sug_enter():
        if sug['visible'] and sug['items']:
            cur = sug_list.curselection()
            sug_pick(cur[0] if cur else 0)
            return 'break'
        return None

    def sug_click(event=None):
        idx = sug_list.nearest(event.y) if event is not None else None
        sug_pick(idx if idx is not None else 0)
        return 'break'

    mid = ttk.Frame(root, padding=(10, 6))
    mid.pack(fill='both', expand=True)
    left = ttk.Frame(mid)
    left.pack(side='left', fill='both', expand=True)
    log = tk.Text(left, bg='#0d0e11', fg='#c9ffd5', insertbackground='#c9ffd5',
                  relief='flat', font=('Consolas', 9), wrap='none')
    log.pack(side='left', fill='both', expand=True)
    sb = tk.Scrollbar(left, command=log.yview)
    sb.pack(side='right', fill='y')
    log.configure(yscrollcommand=sb.set)

    right = ttk.Frame(mid, width=250)
    right.pack(side='right', fill='y', padx=(8, 0))
    right.pack_propagate(False)
    prev = tk.Label(right, bg='#0d0e11', text='превью', fg='#555a66')
    prev.pack(fill='both', expand=True)

    bottom = ttk.Frame(root, padding=10)
    bottom.pack(fill='x')
    bar = ttk.Progressbar(bottom, mode='determinate', maximum=100)
    bar.pack(fill='x', pady=(0, 6))
    status_var = tk.StringVar(value='Ожидание.')
    ttk.Label(bottom, textvariable=status_var).pack(anchor='w')

    btns = ttk.Frame(root, padding=(10, 0, 10, 10))
    btns.pack(fill='x')

    def do_log(text):
        log.insert('end', text + '\n')
        log.see('end')

    def do_preview(path):
        try:
            im = Image.open(path)
            im.thumbnail((240, 240))
            photo = ImageTk.PhotoImage(im)
            preview_ref['img'] = photo
            prev.configure(image=photo, text='')
        except Exception:
            pass

    def poll():
        try:
            while True:
                kind, payload = q.get_nowait()
                if kind == 'log':
                    do_log(payload)
                elif kind == 'status':
                    status_var.set(payload)
                elif kind == 'preview':
                    do_preview(payload)
                elif kind == 'done':
                    st = payload
                    status_var.set(f'Готово. Найдено {st["found"]}, скачано {st["ok"]}, '
                                   f'уже было {st["skip"]}, ошибок {st["fail"]}.')
                    start_btn.configure(state='normal')
                    stop_btn.configure(state='disabled')
                    bar.stop()
                    bar.configure(mode='determinate', value=100)
        except queue.Empty:
            pass
        try:
            while True:
                seq, items = sug_q.get_nowait()
                if seq == sug['seq']:
                    sug_show(items)
        except queue.Empty:
            pass
        root.after(250, poll)

    def collect_options():
        opt = dict(settings)
        opt['folder'] = out_var.get().strip()
        opt['pages'] = max(0, as_int(pages_var.get(), 0))
        opt['limit'] = max(0, as_int(limit_var.get(), 0))
        opt['hide_window'] = bool(headless_var.get())
        return opt

    def start():
        queries = split_queries(tags_var.get())
        if not queries:
            do_log('Теги пустые.')
            return
        opt = collect_options()
        if not opt['folder']:
            do_log('Папка не указана.')
            return
        try:
            os.makedirs(opt['folder'], exist_ok=True)
        except OSError as e:
            do_log(f'Папка недоступна: {e}')
            return
        settings.update(opt)
        save_settings(settings)
        worker = Grabber(q, queries, opt)
        worker_ref['w'] = worker
        start_btn.configure(state='disabled')
        stop_btn.configure(state='normal')
        bar.configure(mode='indeterminate')
        bar.start(12)
        do_log(f'=== Поисков: {len(queries)} | страниц: {opt["pages"] or "все"} | '
               f'лимит: {opt["limit"] or "нет"} | папка: {opt["folder"]} ===')
        for qu in queries:
            do_log(f'    {qu}')
        worker.start()

    def stop():
        if worker_ref['w']:
            worker_ref['w'].stop()
            do_log('Остановка...')

    def open_folder():
        p = out_var.get()
        if os.path.isdir(p):
            os.startfile(p)
        else:
            do_log('Папка ещё не создана.')

    def open_settings_file():
        if not os.path.exists(SETTINGS_PATH):
            save_settings(settings)
        os.startfile(SETTINGS_PATH)

    start_btn = ttk.Button(btns, text='СКАЧАТЬ ПО ТЕГАМ', style='Accent.TButton', command=start)
    start_btn.pack(side='left')
    stop_btn = ttk.Button(btns, text='Стоп', command=stop, state='disabled')
    stop_btn.pack(side='left', padx=8)
    ttk.Button(btns, text='Открыть папку', command=open_folder).pack(side='left')

    def draw_icon(parent, kind, size=22):
        """Маленький значок соцсети, нарисованный кодом — без файлов и лишних байт."""
        c = tk.Canvas(parent, width=size, height=size, bg=BG, highlightthickness=0,
                      borderwidth=0)
        if kind == 'telegram':
            c.create_oval(1, 1, size - 1, size - 1, fill='#229ED9', outline='')
            k = size / 100.0
            c.create_polygon([(19 * k, 52 * k), (82 * k, 21 * k), (60 * k, 80 * k),
                              (46 * k, 63 * k)], fill='#ffffff', outline='')
            c.create_polygon([(46 * k, 63 * k), (60 * k, 80 * k), (49 * k, 78 * k)],
                             fill='#b8dcf0', outline='')
            c.create_polygon([(40 * k, 70 * k), (46 * k, 63 * k), (41 * k, 57 * k)],
                             fill='#ffffff', outline='')
        else:
            r = int(size * 0.26)
            c.create_polygon([0, r, r, 0, size - r, 0, size, r, size, size - r,
                              size - r, size, r, size, 0, size - r],
                             fill='#5865F2', outline='', smooth=True)
            k = size / 100.0
            # «маска» Discord: белый овал с двумя прорезями-глазами
            c.create_oval(24 * k, 34 * k, 76 * k, 68 * k, fill='#ffffff', outline='')
            c.create_polygon([(26 * k, 66 * k), (32 * k, 74 * k), (38 * k, 68 * k)],
                             fill='#ffffff', outline='')
            c.create_polygon([(74 * k, 66 * k), (68 * k, 74 * k), (62 * k, 68 * k)],
                             fill='#ffffff', outline='')
            c.create_oval(35 * k, 44 * k, 46 * k, 57 * k, fill='#5865F2', outline='')
            c.create_oval(54 * k, 44 * k, 65 * k, 57 * k, fill='#5865F2', outline='')
        return c

    def open_about():
        win = tk.Toplevel(root)
        win.title('О программе')
        win.geometry('600x500')
        win.configure(bg=BG)
        win.transient(root)
        win.resizable(False, False)

        wrap = ttk.Frame(win, padding=(18, 16, 18, 0))
        wrap.pack(fill='both', expand=True)

        ttk.Label(wrap, text=f'r34grab v{APP_VERSION}', style='AboutTitle.TLabel'
                  ).pack(anchor='w')
        ttk.Label(wrap, wraplength=540, justify='left', style='Hint.TLabel',
                  text='Массовое скачивание изображений с rule34.xxx по тегам.'
                  ).pack(anchor='w', pady=(2, 12))

        ttk.Label(wrap, text='Создали', style='AboutHead.TLabel').pack(anchor='w')
        for name, role in APP_CREDITS:
            line = ttk.Frame(wrap)
            line.pack(anchor='w', pady=1)
            ttk.Label(line, text=name, style='AboutName.TLabel').pack(side='left')
            ttk.Label(line, text=f' — {role}', style='Hint.TLabel').pack(side='left')

        ttk.Label(wrap, text='Ссылки и соцсети', style='AboutHead.TLabel'
                  ).pack(anchor='w', pady=(14, 4))

        links_box = ttk.Frame(wrap)
        links_box.pack(fill='x')

        def make_link(kind, label, note, url):
            row = ttk.Frame(links_box)
            row.pack(fill='x', pady=3)
            draw_icon(row, kind).pack(side='left', padx=(0, 8))
            txt = ttk.Frame(row)
            txt.pack(side='left', fill='x', expand=True)
            top_line = ttk.Frame(txt)
            top_line.pack(fill='x', anchor='w')
            ttk.Label(top_line, text=label, style='Link.TLabel').pack(side='left')
            ttk.Label(top_line, text=f'  ·  {kind}', style='Hint.TLabel').pack(side='left')
            link = ttk.Label(txt, text=url, style='Url.TLabel', cursor='hand2')
            link.pack(anchor='w')
            ttk.Label(txt, text=note, style='Hint.TLabel', wraplength=470,
                      justify='left').pack(anchor='w')
            for w in (link, top_line.winfo_children()[0]):
                w.bind('<Button-1>', lambda e, u=url: webbrowser.open(u))

        for kind, label, note, url in APP_LINKS:
            make_link(kind, label, note, url)

        ttk.Label(wrap, style='Hint.TLabel', wraplength=540, justify='left',
                  text='\nЛицензия MIT. Код открыт. Сайт и контент не наши — '
                       'приложение только качает то, что вы сами выбрали.'
                  ).pack(anchor='w', pady=(12, 0))

        bar_btns = ttk.Frame(win, padding=(18, 0, 18, 14))
        bar_btns.pack(fill='x', side='bottom')
        ttk.Button(bar_btns, text='Закрыть', style='Accent.TButton',
                   command=win.destroy).pack(side='right')

    ttk.Button(btns, text='О программе', command=open_about).pack(side='right')
    ttk.Button(btns, text='settings.json', command=open_settings_file).pack(side='right', padx=8)

    credit_var = tk.StringVar(
        value=f'r34grab v{APP_VERSION}   ·   создали Астра (помощник) и @Rondinkaiser')
    ttk.Label(root, textvariable=credit_var, style='Hint.TLabel', anchor='center'
              ).pack(fill='x', padx=10, pady=(0, 8))

    def on_return():
        picked = sug_enter()
        if picked:
            return 'break'
        start()
        return 'break'

    def on_down():
        return 'break' if sug_move(1) else None

    def on_up():
        return 'break' if sug_move(-1) else None

    tags_entry.bind('<Return>', lambda e: on_return())
    tags_entry.bind('<KP_Enter>', lambda e: on_return())
    tags_entry.bind('<Down>', lambda e: on_down())
    tags_entry.bind('<Up>', lambda e: on_up())
    tags_entry.bind('<Escape>', lambda e: sug_hide())
    tags_entry.bind('<Tab>', lambda e: sug_enter() or None)
    tags_entry.bind('<KeyRelease>', sug_on_key)
    sug_list.bind('<ButtonRelease-1>', sug_click)
    sug_list.bind('<Double-Button-1>', sug_click)
    sug_list.bind('<Return>', lambda e: sug_click())
    if not os.path.exists(SETTINGS_PATH):
        save_settings(settings)
    root.after(250, poll)
    if '--settings' in sys.argv:
        root.after(300, open_settings)
    root.mainloop()


if __name__ == '__main__':
    build_gui()
