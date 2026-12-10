"""Сервер игры «Мандарин»: отдаёт игру, хранит таблицу рекордов и отвечает в боте.

Только стандартная библиотека Python. Пользователь Telegram определяется по
initData мини-приложения, подпись проверяется токеном бота (TG_BOT_TOKEN).
Бот получает сообщения вебхуком /tg/webhook; включить: python server.py --set-webhook
"""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request
from urllib.parse import parse_qsl

TOKEN = os.environ.get('TG_BOT_TOKEN', '').strip()
DB = os.environ.get('DB') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'scores.db')
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.environ.get('STATIC') or (os.path.join(HERE, 'static') if os.path.isdir(os.path.join(HERE, 'static')) else HERE)
PORT = int(os.environ.get('PORT', '8080'))
APP_URL = os.environ.get('APP_URL', 'https://mandarin.podarix.tech/')

MAX_CLIMB_SPEED = 60  # м/с: быстрее мандарин не поднимается даже с ракетой и подарками
FLAKES_PER_METER = 1 / 8  # снежинок на уровне заметно меньше одной на 8 метров
RUN_TTL = 6 * 3600
INIT_MAX_AGE = 24 * 3600
TOP_N = 10

SECRET = hmac.new(b'WebAppData', TOKEN.encode(), hashlib.sha256).digest() if TOKEN else None
# Секрет вебхука выводим из токена: Telegram присылает его в заголовке, чужие запросы отбрасываем
HOOK_SECRET = hmac.new(TOKEN.encode(), b'webhook', hashlib.sha256).hexdigest()[:48] if TOKEN else None

GREETING = ('🍊 Привет! Это «Мандарин» — новогодняя прыгалка.\n\n'
            'Наклоняй телефон, и мандарин запрыгает по веткам ёлки всё выше. '
            'Собирай снежинки, кидайся дольками в снеговиков, лови ракету и обгоняй друзей в таблице рекордов. '
            'Чем выше заберёшься, тем больше новых шапок откроешь.\n\n'
            'Жми «Играть»!')
lock = threading.Lock()
runs = {}  # run_id -> (user_id, started_at)


@contextmanager
def conn():
    con = db()
    try:
        with con:
            yield con
    finally:
        con.close()


def db():
    os.makedirs(os.path.dirname(DB) or '.', exist_ok=True)
    con = sqlite3.connect(DB)
    con.execute("""create table if not exists scores(
        user_id integer primary key, name text, username text,
        best integer not null default 0, won integer not null default 0,
        plays integer not null default 0, updated_at integer)""")
    cols = [r[1] for r in con.execute('pragma table_info(scores)')]
    if 'best_m' not in cols:                     # лучшая высота в метрах — для отметок на ёлке
        con.execute('alter table scores add column best_m integer not null default 0')
    return con


def tg_user(init_data):
    """Возвращает пользователя из initData или None, если подпись не сошлась."""
    if not SECRET or not init_data:
        return None
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    got = fields.pop('hash', '')
    check = '\n'.join(f'{k}={v}' for k, v in sorted(fields.items()))
    want = hmac.new(SECRET, check.encode(), hashlib.sha256).hexdigest()
    if not got or not hmac.compare_digest(want, got):
        return None
    if time.time() - int(fields.get('auth_date', '0') or 0) > INIT_MAX_AGE:
        return None
    try:
        user = json.loads(fields.get('user', '{}'))
    except ValueError:
        return None
    return user if user.get('id') else None


def display_name(u):
    name = ' '.join(x for x in (u.get('first_name'), u.get('last_name')) if x).strip()
    return (name or u.get('username') or 'Игрок')[:40]


def board(con, uid=None):
    top = [{'rank': i + 1, 'name': n, 'score': s, 'won': bool(w), 'me': u == uid}
           for i, (u, n, s, w) in enumerate(con.execute(
               'select user_id, name, best, won from scores where best > 0 '
               'order by best desc, updated_at asc limit ?', (TOP_N,)))]
    total = con.execute('select count(*) from scores where best > 0').fetchone()[0]
    me = None
    if uid is not None:
        row = con.execute('select best, won, updated_at from scores where user_id = ?', (uid,)).fetchone()
        if row and row[0] > 0:
            rank = con.execute('select count(*) from scores where best > ? or (best = ? and updated_at < ?)',
                               (row[0], row[0], row[2])).fetchone()[0] + 1
            me = {'rank': rank, 'score': row[0], 'won': bool(row[1])}
    marks = [{'name': n, 'meters': m, 'me': u == uid} for u, n, m in con.execute(
        'select user_id, name, best_m from scores where best_m > 0 order by best_m desc limit ?', (TOP_N,))]
    if uid is not None and not any(m['me'] for m in marks):
        row = con.execute('select name, best_m from scores where user_id = ? and best_m > 0', (uid,)).fetchone()
        if row:
            marks.append({'name': row[0], 'meters': row[1], 'me': True})
    return {'top': top, 'total': total, 'me': me, 'marks': marks}


def bot_api(method, payload):
    """Вызов Bot API. Токен в логи не попадает."""
    req = urllib.request.Request(f'https://api.telegram.org/bot{TOKEN}/{method}',
                                 data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001 — сеть или ответ Telegram; игре это не мешает
        return {'ok': False, 'error': type(e).__name__}


def on_update(update):
    """Отвечает на сообщения в личке: приветствие с кнопкой запуска игры."""
    msg = update.get('message') or {}
    chat = msg.get('chat') or {}
    if chat.get('type') != 'private':
        return
    text = msg.get('text') or ''
    reply = GREETING if text.startswith('/start') or text.startswith('/help') else 'Жми «Играть», чтобы начать 🍊'
    bot_api('sendMessage', {'chat_id': chat['id'], 'text': reply,
                            'reply_markup': {'inline_keyboard': [[{'text': 'Играть 🍊', 'web_app': {'url': APP_URL}}]]}})


def compute_score(body, elapsed):
    """Очки считает сервер: высота в метрах + 10 за снежинку. None, если результат невозможен."""
    meters = int(body.get('meters', 0))
    flakes = int(body.get('collected', 0))
    if meters < 0 or flakes < 0:
        return None
    if meters > MAX_CLIMB_SPEED * elapsed + 30 or flakes > meters * FLAKES_PER_METER + 3:
        return None
    return meters + flakes * 10


class Handler(BaseHTTPRequestHandler):
    server_version = 'mandarin'

    def log_message(self, fmt, *args):
        pass

    def send(self, code, data, ctype='application/json; charset=utf-8'):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path in ('/', '/index.html'):
            with open(os.path.join(STATIC, 'index.html'), 'rb') as f:
                return self.send(200, f.read(), 'text/html; charset=utf-8')
        if path == '/health':
            return self.send(200, {'ok': True, 'auth': bool(SECRET)})
        self.send(404, {'error': 'not found'})

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        n = int(self.headers.get('Content-Length') or 0)
        if n > (65536 if path == '/tg/webhook' else 8192):
            return self.send(413, {'error': 'too large'})
        try:
            body = json.loads(self.rfile.read(n) or b'{}')
        except ValueError:
            return self.send(400, {'error': 'bad json'})
        if not isinstance(body, dict):
            return self.send(400, {'error': 'bad json'})

        if path == '/tg/webhook':
            got = self.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
            if not HOOK_SECRET or not hmac.compare_digest(got, HOOK_SECRET):
                return self.send(403, {'error': 'forbidden'})
            threading.Thread(target=on_update, args=(body,), daemon=True).start()  # отвечаем Telegram сразу
            return self.send(200, {'ok': True})

        user = tg_user(body.get('initData', ''))
        uid = user['id'] if user else None

        if path == '/api/top':
            with lock, conn() as con:
                return self.send(200, board(con, uid))

        if not user:
            return self.send(401, {'error': 'open in telegram'})

        if path == '/api/start':
            run = secrets.token_hex(8)
            now = time.time()
            with lock:
                for k in [k for k, (_, t0) in runs.items() if now - t0 > RUN_TTL]:
                    del runs[k]
                runs[run] = (uid, now)
            return self.send(200, {'run': run})

        if path == '/api/score':
            with lock:
                started = runs.pop(str(body.get('run', '')), None)
            if not started or started[0] != uid:
                return self.send(409, {'error': 'unknown run'})
            try:
                score = compute_score(body, time.time() - started[1])
            except (TypeError, ValueError):
                return self.send(400, {'error': 'bad score'})
            if score is None:
                return self.send(422, {'error': 'implausible'})
            now = int(time.time())
            with lock, conn() as con:
                con.execute('insert into scores(user_id, name, username, plays) values(?, ?, ?, 0) '
                            'on conflict(user_id) do nothing', (uid, display_name(user), user.get('username')))
                prev = con.execute('select best from scores where user_id = ?', (uid,)).fetchone()[0]
                con.execute('update scores set name = ?, username = ?, plays = plays + 1 where user_id = ?',
                            (display_name(user), user.get('username'), uid))
                con.execute('update scores set best_m = max(best_m, ?) where user_id = ?',
                            (int(body.get('meters', 0)), uid))
                if score > prev:
                    con.execute('update scores set best = ?, updated_at = ? where user_id = ?',
                                (score, now, uid))
                res = board(con, uid)
            res.update(score=score, record=score > prev)
            return self.send(200, res)

        self.send(404, {'error': 'not found'})


if __name__ == '__main__':
    import sys
    if '--set-webhook' in sys.argv:
        if not TOKEN:
            sys.exit('нет TG_BOT_TOKEN')
        res = bot_api('setWebhook', {'url': APP_URL.rstrip('/') + '/tg/webhook', 'secret_token': HOOK_SECRET,
                                     'allowed_updates': ['message'], 'drop_pending_updates': True})
        print('setWebhook:', res.get('ok'), res.get('description', ''))
        sys.exit(0 if res.get('ok') else 1)
    os.makedirs(os.path.dirname(DB) or '.', exist_ok=True)
    db().close()
    print(f'mandarin on :{PORT}, auth={"on" if SECRET else "off (no TG_BOT_TOKEN)"}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
