#!/usr/bin/env python3
"""SurAgil.pm: gestión de proyectos local. Solo usa la biblioteca estándar de Python 3.

Uso:
  python3 server.py                      inicia el servidor (puerto 8080 por defecto)
  python3 server.py --reset-password correo@dominio.cl nueva_clave
  python3 server.py --list-users
"""
import queue
import os, sys, json, sqlite3, hashlib, secrets, time, threading, smtplib, ssl, re, mimetypes, datetime, socket
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
from email.message import EmailMessage

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('RUMBO_DATA', os.path.join(BASE, 'data'))
STATIC = os.path.join(BASE, 'static')
DB_PATH = os.path.join(DATA, 'rumbo.db')
CFG_PATH = os.environ.get('RUMBO_CONFIG', os.path.join(BASE, 'config.json'))

DEFAULTS = {
    'host': '0.0.0.0', 'port': 8080, 'base_url': '',
    'open_registration': False, 'backup_keep': 14,
    'registration_domains': [], 'admin_emails': [], 'trust_proxy': False,
    'smtp': {'enabled': False, 'host': '', 'port': 587, 'user': '', 'password': '',
             'from': '', 'security': 'starttls'},
}

def load_cfg():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CFG_PATH, encoding='utf-8') as f:
            user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    except FileNotFoundError:
        pass
    return cfg

def env_overrides(cfg):
    """En la nube la configuración llega por variables de entorno (PORT, BASE_URL, OPEN_REGISTRATION...)."""
    e = os.environ
    truthy = lambda v: str(v).strip().lower() in ('1', 'true', 'si', 'sí', 'yes', 'on')
    if e.get('PORT'): cfg['port'] = int(e['PORT'])
    if e.get('HOST'): cfg['host'] = e['HOST']
    if e.get('BASE_URL'): cfg['base_url'] = e['BASE_URL'].strip()
    if e.get('OPEN_REGISTRATION'): cfg['open_registration'] = truthy(e['OPEN_REGISTRATION'])
    if e.get('REGISTRATION_DOMAINS'): cfg['registration_domains'] = [d.strip().lower().lstrip('@') for d in e['REGISTRATION_DOMAINS'].split(',') if d.strip()]
    if e.get('ADMIN_EMAILS'): cfg['admin_emails'] = [x.strip().lower() for x in e['ADMIN_EMAILS'].split(',') if x.strip()]
    if e.get('TRUST_PROXY'): cfg['trust_proxy'] = truthy(e['TRUST_PROXY'])
    for k in ('host', 'port', 'user', 'password', 'from', 'security'):
        v = e.get('SMTP_' + k.upper())
        if v: cfg['smtp'][k] = int(v) if k == 'port' else v
    if e.get('SMTP_HOST'): cfg['smtp']['enabled'] = True
    return cfg

CFG = env_overrides(load_cfg())
STATUSES = ('todo', 'doing', 'review', 'done')
PRIOS = ('alta', 'media', 'baja')
PROJECT_ROLES = ('gestor', 'colaborador', 'lector')
TASK_ROLES = ('colaborador', 'lector')
RANK = {'lector': 1, 'colaborador': 2, 'gestor': 3}
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  salt TEXT NOT NULL, pass_hash TEXT NOT NULL, is_admin INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created REAL);
CREATE TABLE IF NOT EXISTS projects(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, color TEXT, description TEXT DEFAULT '',
  owner_id INTEGER NOT NULL, created REAL);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, title TEXT NOT NULL, descr TEXT DEFAULT '',
  status TEXT DEFAULT 'todo', prio TEXT DEFAULT 'media', start TEXT DEFAULT '', due TEXT DEFAULT '',
  labels TEXT DEFAULT '[]', checklist TEXT DEFAULT '[]', time REAL DEFAULT 0,
  assignee TEXT DEFAULT '', created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS comments(
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL, text TEXT NOT NULL, created REAL);
CREATE TABLE IF NOT EXISTS members(
  id INTEGER PRIMARY KEY, scope TEXT NOT NULL, scope_id INTEGER NOT NULL, email TEXT NOT NULL,
  role TEXT NOT NULL, status TEXT DEFAULT 'pendiente', token TEXT UNIQUE, invited_by INTEGER, created REAL,
  UNIQUE(scope, scope_id, email));
CREATE TABLE IF NOT EXISTS activity(
  id INTEGER PRIMARY KEY, task_id INTEGER, project_id INTEGER, user_id INTEGER, text TEXT, created REAL);
CREATE TABLE IF NOT EXISTS invite_links(
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, role TEXT NOT NULL, token TEXT UNIQUE NOT NULL,
  created_by INTEGER, created REAL, expires REAL, max_uses INTEGER DEFAULT 0, uses INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS pw_resets(
  email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires REAL, attempts INTEGER DEFAULT 0, sent REAL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS ix_tasks_p ON tasks(project_id);
CREATE INDEX IF NOT EXISTS ix_mem_e ON members(email);
"""

class ApiError(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg

def db():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA journal_mode=WAL')
    return c

def init_db():
    os.makedirs(DATA, exist_ok=True)
    c = db(); c.executescript(SCHEMA)
    for tbl, col, ddl in (('tasks', 'est', 'INTEGER DEFAULT 0'), ('tasks', 'milestone', "TEXT DEFAULT ''"),
                          ('users', 'username', "TEXT DEFAULT ''"), ('users', 'job', "TEXT DEFAULT ''"),
                          ('users', 'company', "TEXT DEFAULT ''"), ('users', 'bio', "TEXT DEFAULT ''"),
                          ('users', 'avatar', "TEXT DEFAULT ''"), ('users', 'prefs', "TEXT DEFAULT '{}'"),
                          ('projects', 'method', "TEXT DEFAULT 'kanban'"), ('projects', 'stages', "TEXT DEFAULT ''"),
                          ('projects', 'wip', 'INTEGER DEFAULT 0'),
                          ('tasks', 'imp', 'INTEGER DEFAULT 0'), ('tasks', 'urg', 'INTEGER DEFAULT 0')):
        try: c.execute('ALTER TABLE %s ADD COLUMN %s %s' % (tbl, col, ddl))
        except sqlite3.OperationalError: pass
    c.commit(); c.close()
    try: os.chmod(DB_PATH, 0o600)
    except OSError: pass

# ---------- contraseñas y sesiones ----------
def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), bytes.fromhex(salt), 200_000).hex()

PREF_DEFAULTS = {'time12': False, 'week_start': 1, 'name_display': 'full', 'dark': False,
                 'n_assign': True, 'n_comment': True, 'n_mention': True}

def get_prefs(u):
    try: d = json.loads(u['prefs'] or '{}')
    except Exception: d = {}
    out = dict(PREF_DEFAULTS); out.update({k: v for k, v in d.items() if k in PREF_DEFAULTS})
    return out

def notify(c, h, email, kind, subject, body):
    """Correo de aviso si la persona tiene cuenta y esa notificación activada (n_assign, n_comment, n_mention)."""
    try:
        if not smtp_cfg().get('enabled'): return
        r = c.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
        if r and get_prefs(r).get(kind, True):
            queue_mail(email, subject, body)
    except Exception as e:
        sys.stderr.write('Aviso no enviado: %r\n' % (e,))

def make_user(c, email, name, pw, admin=False):
    salt = secrets.token_hex(16)
    cur = c.execute('INSERT INTO users(email,name,salt,pass_hash,is_admin,created) VALUES(?,?,?,?,?,?)',
                    (email, name, salt, hash_pw(pw, salt), 1 if admin else 0, time.time()))
    return cur.lastrowid

def new_session(c, uid):
    tok = secrets.token_urlsafe(32)
    c.execute('INSERT INTO sessions VALUES(?,?,?)', (tok, uid, time.time()))
    return tok

# ---------- permisos ----------
def project_role(c, u, pid):
    if u['is_admin']:
        return 'gestor'
    p = c.execute('SELECT owner_id FROM projects WHERE id=?', (pid,)).fetchone()
    if not p:
        return None
    if p['owner_id'] == u['id']:
        return 'gestor'
    m = c.execute("SELECT role FROM members WHERE scope='project' AND scope_id=? AND status='activo' AND email=?",
                  (pid, u['email'])).fetchone()
    return m['role'] if m else None

def task_role(c, u, t):
    r = project_role(c, u, t['project_id'])
    if r:
        return r
    m = c.execute("SELECT role FROM members WHERE scope='task' AND scope_id=? AND status='activo' AND email=?",
                  (t['id'], u['email'])).fetchone()
    return m['role'] if m else None

def need(role, minimum):
    if not role or RANK[role] < RANK[minimum]:
        raise ApiError(403, 'No tienes permiso para esta acción.')

def get_task(c, tid):
    t = c.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
    if not t:
        raise ApiError(404, 'La tarjeta no existe.')
    return t

# ---------- serialización ----------
def jl(s):
    try:
        return json.loads(s or '[]')
    except Exception:
        return []

def task_dict(t, role, comments):
    return {'id': t['id'], 'project_id': t['project_id'], 'title': t['title'], 'desc': t['descr'],
            'status': t['status'], 'prio': t['prio'], 'start': t['start'], 'due': t['due'],
            'labels': jl(t['labels']), 'check': jl(t['checklist']), 'time': t['time'] or 0,
            'assignee': t['assignee'], 'created': t['created'], 'role': role, 'comments': comments,
            'est': t['est'] or 0, 'milestone': t['milestone'] or '', 'num': 0,
            'imp': t['imp'] or 0, 'urg': t['urg'] or 0}

METHODS = ('kanban', 'scrum', 'gtd', 'eisenhower', 'design', 'lean')

def proj_extra(p):
    return {'method': p['method'] or 'kanban', 'stages': jl(p['stages']) if p['stages'] else [], 'wip': p['wip'] or 0}

def clean_project_fields(b):
    f = {}
    if 'name' in b:
        n = str(b['name'] or '').strip()
        if not n: raise ApiError(400, 'Escribe un nombre para el proyecto.')
        f['name'] = n[:120]
    if 'color' in b: f['color'] = str(b['color'] or '#0357DD')[:20]
    if 'description' in b: f['description'] = str(b['description'] or '')[:2000]
    if 'method' in b:
        if b['method'] not in METHODS: raise ApiError(400, 'Forma de gestión no válida.')
        f['method'] = b['method']
    if 'stages' in b:
        st = b['stages'] or []
        if st and (not isinstance(st, list) or len(st) != 4): raise ApiError(400, 'Las etapas deben ser cuatro.')
        f['stages'] = json.dumps([str(x).strip()[:30] or d for x, d in zip(st, ('Por hacer', 'En curso', 'En revisión', 'Hecho'))], ensure_ascii=False) if st else ''
    if 'wip' in b:
        try: f['wip'] = max(0, min(int(b['wip'] or 0), 50))
        except (TypeError, ValueError): raise ApiError(400, 'El límite debe ser un número.')
    return f

def bootstrap(c, u, base=''):
    projects, pids, proles = [], set(), {}
    if u['is_admin']:
        mine = [(p, 'gestor') for p in c.execute('SELECT * FROM projects ORDER BY created')]
    else:
        mine = [(p, p['r']) for p in c.execute(
            '''SELECT p.*, CASE WHEN p.owner_id=? THEN 'gestor' ELSE m.role END AS r FROM projects p
               LEFT JOIN members m ON m.scope='project' AND m.scope_id=p.id AND m.status='activo' AND m.email=?
               WHERE p.owner_id=? OR m.id IS NOT NULL ORDER BY p.created''', (u['id'], u['email'], u['id']))]
    for p, r in mine:
        if r:
            pids.add(p['id']); proles[p['id']] = r
            projects.append({'id': p['id'], 'name': p['name'], 'color': p['color'],
                             'description': p['description'], 'owner_id': p['owner_id'], 'role': r, **proj_extra(p)})
    rows = {}
    if pids:
        q = ','.join('?' * len(pids))
        for t in c.execute(f'SELECT * FROM tasks WHERE project_id IN ({q})', tuple(pids)):
            rows[t['id']] = (t, proles[t['project_id']])
    for t in c.execute("""SELECT t.* FROM tasks t JOIN members m ON m.scope='task' AND m.scope_id=t.id
                          AND m.status='activo' AND m.email=?""", (u['email'],)):
        if t['id'] not in rows:
            rows[t['id']] = (t, None)
            tr = c.execute("SELECT role FROM members WHERE scope='task' AND scope_id=? AND email=?",
                           (t['id'], u['email'])).fetchone()
            rows[t['id']] = (t, tr['role'])
            if t['project_id'] not in pids and not any(p['id'] == t['project_id'] for p in projects):
                p = c.execute('SELECT * FROM projects WHERE id=?', (t['project_id'],)).fetchone()
                projects.append({'id': p['id'], 'name': p['name'], 'color': p['color'],
                                 'description': '', 'owner_id': p['owner_id'], 'role': 'tarjeta', **proj_extra(p)})
    tids = list(rows)
    comments = {}
    if tids:
        q = ','.join('?' * len(tids))
        for cm in c.execute(f"""SELECT c.*, u.name FROM comments c JOIN users u ON u.id=c.user_id
                                WHERE task_id IN ({q}) ORDER BY c.created""", tids):
            comments.setdefault(cm['task_id'], []).append(
                {'id': cm['id'], 'name': cm['name'], 'text': cm['text'], 'at': cm['created']})
    tasks = [task_dict(t, r, comments.get(t['id'], [])) for t, r in rows.values()]
    nums, cnt = {}, {}
    for r in c.execute('SELECT id, project_id FROM tasks ORDER BY id'):
        cnt[r['project_id']] = cnt.get(r['project_id'], 0) + 1
        nums[r['id']] = cnt[r['project_id']]
    for t in tasks:
        t['num'] = nums.get(t['id'], 0)
    activity = []
    if tasks:
        q = ','.join('?' * len(tasks))
        for a in c.execute(f'''SELECT a.*, u.name FROM activity a LEFT JOIN users u ON u.id=a.user_id
                               WHERE a.task_id IN ({q}) ORDER BY a.created DESC LIMIT 80''', tuple(t['id'] for t in tasks)):
            activity.append({'task_id': a['task_id'], 'name': a['name'] or '', 'text': a['text'], 'at': a['created']})
    members = []
    allp = [p['id'] for p in projects]
    if allp or tids:
        for m in c.execute('SELECT * FROM members'):
            if m['scope'] == 'project' and m['scope_id'] in pids:
                pid = m['scope_id']
            elif m['scope'] == 'task' and m['scope_id'] in rows:
                pid = rows[m['scope_id']][0]['project_id']
            else:
                continue
            mine = proles.get(pid)
            if mine != 'gestor' and m['status'] != 'activo':
                continue
            d = {'id': m['id'], 'scope': m['scope'], 'scope_id': m['scope_id'], 'email': m['email'],
                 'role': m['role'], 'status': m['status'], 'project_id': pid}
            if mine == 'gestor':
                d['token'] = m['token']
            members.append(d)
    emails = {m['email'] for m in members} | {t['assignee'] for t in tasks if t['assignee']} | {u['email']}
    names = {}
    if emails:
        q = ','.join('?' * len(emails))
        for r in c.execute(f'SELECT email,name FROM users WHERE email IN ({q})', tuple(emails)):
            names[r['email']] = r['name']
    invites = []
    for m in c.execute("SELECT * FROM members WHERE email=? AND status='pendiente'", (u['email'],)):
        if m['scope'] == 'project':
            tgt = c.execute('SELECT name FROM projects WHERE id=?', (m['scope_id'],)).fetchone()
            label = 'Proyecto: ' + tgt['name'] if tgt else None
        else:
            tgt = c.execute('SELECT title FROM tasks WHERE id=?', (m['scope_id'],)).fetchone()
            label = 'Tarjeta: ' + tgt['title'] if tgt else None
        if label:
            inv = c.execute('SELECT name FROM users WHERE id=?', (m['invited_by'],)).fetchone()
            invites.append({'id': m['id'], 'label': label, 'role': m['role'], 'by': inv['name'] if inv else ''})
    avatars = {}
    if emails:
        q2 = ','.join('?' * len(emails))
        for r in c.execute(f"SELECT email,avatar FROM users WHERE avatar!='' AND email IN ({q2})", tuple(emails)):
            avatars[r['email']] = r['avatar']
    links = []
    for p in projects:
        if p['role'] == 'gestor':
            for l in c.execute('SELECT * FROM invite_links WHERE project_id=? ORDER BY created DESC', (p['id'],)):
                links.append({'id': l['id'], 'project_id': l['project_id'], 'role': l['role'], 'token': l['token'],
                              'expires': l['expires'], 'uses': l['uses'], 'max_uses': l['max_uses']})
    me = {'id': u['id'], 'email': u['email'], 'name': u['name'], 'is_admin': bool(u['is_admin']),
          'username': u['username'] or '', 'job': u['job'] or '', 'company': u['company'] or '',
          'bio': u['bio'] or '', 'avatar': u['avatar'] or '', 'prefs': get_prefs(u)}
    return {'me': me, 'avatars': avatars, 'links': links,
            'projects': projects, 'tasks': tasks, 'members': members, 'names': names, 'invites': invites,
            'smtp': bool(smtp_cfg()['enabled']), 'base': base, 'activity': activity}

# ---------- correo ----------
def smtp_cfg():
    """Correo guardado desde la aplicación (base de datos) o, si no hay, el de config.json."""
    try:
        c = db()
        r = c.execute("SELECT value FROM settings WHERE key='smtp'").fetchone()
        c.close()
        if r:
            d = dict(CFG['smtp']); d.update(json.loads(r['value'])); return d
    except Exception:
        pass
    return CFG['smtp']

def save_smtp(c, d):
    c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('smtp',?)", (json.dumps(d, ensure_ascii=False),))

def clean_pw(host, pw):
    """Las claves de aplicación de Google se muestran como «abcd efgh ijkl mnop»: se quitan los espacios."""
    pw = pw or ''
    if re.fullmatch(r'\s*([A-Za-z]{4}\s+){3}[A-Za-z]{4}\s*', pw):
        return re.sub(r'\s+', '', pw)
    return pw.strip() if (host or '').endswith(('gmail.com', 'office365.com')) else pw

def smtp_login(srv, host, user, pw):
    """Un solo método de autenticación. smtplib.login() prueba PLAIN y luego LOGIN; Gmail cierra la
    conexión tras rechazar el primero y el segundo intento solo muestra «Connection unexpectedly closed»."""
    srv.ehlo_or_helo_if_needed()
    feats = (srv.esmtp_features.get('auth') or '').upper().split()
    srv.user, srv.password = user, clean_pw(host, pw)
    for meth in ('PLAIN', 'LOGIN'):
        if meth in feats:
            return srv.auth(meth, getattr(srv, 'auth_' + meth.lower()))
    return srv.login(user, srv.password)

def smtp_open(s):
    ctx = ssl.create_default_context()
    if s.get('security') == 'ssl':
        srv = smtplib.SMTP_SSL(s['host'], int(s['port']), timeout=15, context=ctx)
    else:
        srv = smtplib.SMTP(s['host'], int(s['port']), timeout=15)
        if s.get('security') == 'starttls':
            srv.starttls(context=ctx)
    if s.get('user'):
        smtp_login(srv, s['host'], s['user'], s.get('password', ''))
    return srv

def smtp_diag(s):
    """Prueba paso a paso la conexión SMTP. Devuelve [(paso, ok, detalle)] y se detiene en el primer fallo."""
    out = []
    def step(name, fn):
        try:
            d = fn(); out.append((name, True, str(d or ''))); return True
        except Exception as e:
            out.append((name, False, '%s: %s' % (type(e).__name__, e))); return False
    host, port, sec = s.get('host', ''), int(s.get('port') or 587), s.get('security', 'starttls')
    st = {}
    if not step('1. Resolver el nombre «%s»' % host, lambda: socket.gethostbyname(host)): return out
    def tcp():
        st['sock'] = socket.create_connection((host, port), timeout=10); return 'puerto %d abierto' % port
    if not step('2. Conectar al puerto %d' % port, tcp): return out
    st['sock'].close()
    srv = None
    def hello():
        nonlocal srv
        if sec == 'ssl':
            srv = smtplib.SMTP_SSL(host, port, timeout=10, context=ssl.create_default_context())
            return 'saludo seguro recibido'
        srv = smtplib.SMTP(host, port, timeout=10); code, msg = srv.ehlo(); return '%s %s' % (code, msg.decode(errors='replace').split('\n')[0])
    if not step('3. Saludo del servidor (banner y EHLO)', hello): return out
    if sec == 'starttls':
        def tls():
            srv.starttls(context=ssl.create_default_context()); srv.ehlo(); return 'cifrado activado'
        if not step('4. Activar cifrado STARTTLS', tls): return out
    if s.get('user'):
        def login():
            smtp_login(srv, host, s['user'], s.get('password', '')); return 'usuario y clave aceptados'
        if not step('5. Autenticar con usuario y clave', login): return out
    try: srv.quit()
    except Exception: pass
    return out

def mail_error_text(e):
    if isinstance(e, smtplib.SMTPServerDisconnected):
        return ('El servidor cortó la conexión (%s). Casi siempre es la red: un cortafuegos, el proveedor de internet o un antivirus que bloquea el puerto. '
                'Mira el diagnóstico paso a paso e intenta con el puerto 465 y seguridad SSL.' % e)
    if isinstance(e, smtplib.SMTPAuthenticationError) and getattr(e, 'smtp_code', 0) == 534:
        return 'Google exige una clave de aplicación: crea una en myaccount.google.com/apppasswords y úsala en lugar de tu clave normal.'
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return 'El servidor rechazó el usuario o la clave. En Gmail usa una clave de aplicación; en Microsoft 365 el administrador debe permitir SMTP autenticado.'
    if isinstance(e, (socket.timeout, TimeoutError, ConnectionError, smtplib.SMTPServerDisconnected, socket.gaierror)):
        return 'No hubo conexión con el servidor de correo (%s). Revisa servidor, puerto y seguridad, o si la red bloquea ese puerto.' % e
    if isinstance(e, ssl.SSLError):
        return 'Falló la conexión segura (%s). Prueba cambiando la seguridad entre STARTTLS y SSL, según el puerto.' % e
    return 'No se pudo enviar: %s' % e

MAILQ = queue.Queue()

def mail_ready():
    s = smtp_cfg()
    return bool(s.get('enabled') and s.get('host'))

def queue_mail(to, subject, body):
    """Encola el correo y vuelve al instante; un hilo lo envía. Devuelve True si el correo está activo."""
    if not mail_ready():
        return False
    MAILQ.put((to, subject, body))
    return True

def mail_worker():
    while True:
        to, subject, body = MAILQ.get()
        try:
            send_mail(to, subject, body, strict=True)
        except Exception as e:
            try:
                c = db()
                st = {'ok': False, 'at': time.time(), 'msg': 'Falló un envío a %s: %s' % (to, mail_error_text(e))}
                c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('smtp_status',?)", (json.dumps(st, ensure_ascii=False),))
                c.commit(); c.close()
            except Exception:
                pass
        finally:
            MAILQ.task_done()

def send_mail(to, subject, body, strict=False, cfg=None):
    s = cfg or smtp_cfg()
    if not s.get('enabled') or not s.get('host'):
        if strict:
            raise RuntimeError('El correo no está activado en la configuración.')
        return False
    try:
        msg = EmailMessage()
        msg['From'] = s.get('from') or s.get('user')
        msg['To'] = to
        msg['Subject'] = subject
        msg.set_content(body)
        srv = smtp_open(s)
        srv.send_message(msg)
        srv.quit()
        return True
    except Exception as e:
        sys.stderr.write('Error enviando correo a %s: %s\n' % (to, e))
        if strict:
            raise
        return False

def public_base(handler):
    """Dirección que otros equipos pueden usar. 'localhost' solo sirve en este equipo,
    así que se reemplaza por la IP de la red local."""
    base = CFG['base_url'].rstrip('/')
    if base:
        return base
    host = (handler.headers.get('Host') if handler else '') or 'localhost:%s' % CFG['port']
    if handler and is_https(handler):
        return 'https://' + host
    if host.count(':') == 1:
        name, port = host.rsplit(':', 1)
    else:
        name, port = host, str(CFG['port'])
    if name in ('localhost', '127.0.0.1', '[::1]', '::1'):
        name = lan_ip()
    return 'http://%s:%s' % (name, port)

def is_https(handler):
    if CFG['base_url'].startswith('https://'): return True
    return bool(CFG['trust_proxy'] and (handler.headers.get('X-Forwarded-Proto') or '').lower() == 'https')

def client_ip(handler):
    if CFG['trust_proxy']:
        ip = handler.headers.get('Fly-Client-IP') or (handler.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
        if ip: return ip
    return handler.client_address[0]

# límite de intentos por IP (memoria): acción -> (máximo, segundos)
LIMITS = {'login': (10, 300), 'register': (5, 3600), 'forgot': (5, 3600), 'reset': (10, 900), 'join': (20, 3600)}
_hits = {}
_hits_lock = threading.Lock()

def rate_limit(handler, action):
    mx, win = LIMITS[action]
    key = (action, client_ip(handler)); now = time.time()
    with _hits_lock:
        q = [t for t in _hits.get(key, []) if now - t < win]
        if len(q) >= mx:
            _hits[key] = q
            raise ApiError(429, 'Demasiados intentos desde esta conexión. Espera unos minutos y vuelve a intentar.')
        q.append(now); _hits[key] = q
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 3600]: _hits.pop(k, None)

def invite_link(handler, token):
    return '%s/?invite=%s' % (public_base(handler), token)

def invite_member(c, handler, u, scope, scope_id, email, role):
    email = (email or '').strip().lower()
    if not EMAIL_RE.match(email):
        raise ApiError(400, 'Correo electrónico no válido.')
    if email == u['email']:
        raise ApiError(400, 'Ya tienes acceso con tu propia cuenta.')
    ex = c.execute('SELECT * FROM members WHERE scope=? AND scope_id=? AND email=?', (scope, scope_id, email)).fetchone()
    if ex:
        c.execute('UPDATE members SET role=? WHERE id=?', (role, ex['id']))
        return ex['id'], False
    tok = secrets.token_urlsafe(24)
    cur = c.execute('INSERT INTO members(scope,scope_id,email,role,status,token,invited_by,created) VALUES(?,?,?,?,?,?,?,?)',
                    (scope, scope_id, email, role, 'pendiente', tok, u['id'], time.time()))
    mid = cur.lastrowid
    if scope == 'project':
        what = 'el proyecto "%s"' % c.execute('SELECT name FROM projects WHERE id=?', (scope_id,)).fetchone()['name']
    else:
        what = 'la tarjeta "%s"' % c.execute('SELECT title FROM tasks WHERE id=?', (scope_id,)).fetchone()['title']
    body = ('Hola,\n\n%s te invitó a participar en %s como %s.\n\n'
            'Para confirmar tu acceso abre este enlace e ingresa con este mismo correo (%s):\n%s\n\n'
            'SurAgil.pm · LBPLCM' % (u['name'], what, role, email, invite_link(handler, tok)))
    return mid, queue_mail(email, 'Invitación a colaborar en ' + what + ' (SurAgil.pm)', body)

# ---------- manejadores de la API ----------
VERSION = '1.9.0'

def api_status(h, c, u, m, b):
    n = c.execute('SELECT COUNT(*) n FROM users').fetchone()['n']
    return {'needs_setup': n == 0 and not CFG['admin_emails'], 'open_registration': bool(CFG['open_registration']), 'version': VERSION,
            'registration_domains': CFG['registration_domains'], 'admin_locked': bool(CFG['admin_emails'])}

def api_register(h, c, u, m, b):
    email = (b.get('email') or '').strip().lower()
    name = (b.get('name') or '').strip()
    pw = b.get('password') or ''
    if not EMAIL_RE.match(email) or not name or len(pw) < 8:
        raise ApiError(400, 'Completa nombre, un correo válido y una clave de al menos 8 caracteres.')
    if c.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone():
        raise ApiError(409, 'Ya existe una cuenta con ese correo. Ingresa con tu clave.')
    rate_limit(h, 'register')
    n = c.execute('SELECT COUNT(*) n FROM users').fetchone()['n']
    admins = CFG['admin_emails']
    doms = CFG['registration_domains']
    open_ok = CFG['open_registration'] and (not doms or email.split('@')[1] in doms)
    ok = (n == 0 and not admins) or email in admins or open_ok
    if not ok:
        tok = b.get('invite') or ''
        inv = c.execute('SELECT 1 FROM members WHERE token=? AND email=?', (tok, email)).fetchone()
        if not inv and b.get('join'):
            inv = link_valid(c, b['join'])
        if not inv:
            if CFG['open_registration'] and doms:
                raise ApiError(403, 'El registro está abierto solo para correos ' + ', '.join('@' + d for d in doms) + ', o con una invitación.')
            raise ApiError(403, 'Solo puedes crear una cuenta con el correo al que llegó una invitación.')
    uid = make_user(c, email, name, pw, admin=(email in admins) if admins else (n == 0))
    accepted = accept_token(c, email, b.get('invite'))
    return {'ok': True, 'accepted': accepted}, new_session(c, uid)

def accept_token(c, email, tok):
    """Confirma la invitación si el token corresponde a este correo (un solo paso al ingresar)."""
    if not tok: return False
    mem = c.execute('SELECT * FROM members WHERE token=?', (tok,)).fetchone()
    if mem and mem['email'] == email:
        c.execute("UPDATE members SET status='activo' WHERE id=?", (mem['id'],))
        return True
    return False

def api_login(h, c, u, m, b):
    rate_limit(h, 'login')
    email = (b.get('email') or '').strip().lower()
    r = c.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
    if not r or not secrets.compare_digest(hash_pw(b.get('password') or '', r['salt']), r['pass_hash']):
        time.sleep(1)
        raise ApiError(401, 'Correo o clave incorrectos.')
    if email in CFG['admin_emails'] and not r['is_admin']:
        c.execute('UPDATE users SET is_admin=1 WHERE id=?', (r['id'],))
    accepted = accept_token(c, email, b.get('invite'))
    return {'ok': True, 'accepted': accepted}, new_session(c, r['id'])

def api_logout(h, c, u, m, b):
    tok = h.cookie()
    if tok:
        c.execute('DELETE FROM sessions WHERE token=?', (tok,))
    return {'ok': True}, 'CLEAR'

def api_boot(h, c, u, m, b):
    return bootstrap(c, u, public_base(h))

def api_export(h, c, u, m, b):
    out = bootstrap(c, u, public_base(h))
    out['exported'] = datetime.datetime.now().isoformat(timespec='seconds')
    if u['is_admin']:
        out['users'] = [dict(x) for x in c.execute('SELECT id,email,name,is_admin,created FROM users')]
    return out

def api_project_create(h, c, u, m, b):
    f = clean_project_fields(dict(b, name=b.get('name') or ''))
    cur = c.execute('INSERT INTO projects(name,color,description,owner_id,created,method,stages,wip) VALUES(?,?,?,?,?,?,?,?)',
                    (f['name'], f.get('color', '#0357DD'), f.get('description', ''), u['id'], time.time(),
                     f.get('method', 'kanban'), f.get('stages', ''), f.get('wip', 0)))
    return {'id': cur.lastrowid}

def api_project_patch(h, c, u, m, b):
    pid = int(m.group(1)); need(project_role(c, u, pid), 'gestor')
    f = clean_project_fields(b)
    if f:
        c.execute('UPDATE projects SET ' + ','.join(k + '=?' for k in f) + ' WHERE id=?', (*f.values(), pid))
    return {'ok': True}

def api_project_delete(h, c, u, m, b):
    pid = int(m.group(1)); need(project_role(c, u, pid), 'gestor')
    ids = [r['id'] for r in c.execute('SELECT id FROM tasks WHERE project_id=?', (pid,))]
    for t in ids:
        c.execute('DELETE FROM comments WHERE task_id=?', (t,))
        c.execute("DELETE FROM members WHERE scope='task' AND scope_id=?", (t,))
    c.execute('DELETE FROM tasks WHERE project_id=?', (pid,))
    c.execute("DELETE FROM members WHERE scope='project' AND scope_id=?", (pid,))
    c.execute('DELETE FROM projects WHERE id=?', (pid,))
    return {'ok': True}

def log_act(c, u, task_id, project_id, text):
    c.execute('INSERT INTO activity(task_id,project_id,user_id,text,created) VALUES(?,?,?,?,?)',
              (task_id, project_id, u['id'], text[:300], time.time()))

def clean_task_fields(b):
    f = {}
    if 'est' in b:
        try: f['est'] = max(0, min(int(float(b['est'] or 0)), 600000))
        except (TypeError, ValueError): raise ApiError(400, 'La estimación debe ser un número de minutos.')
    if 'milestone' in b: f['milestone'] = str(b['milestone'] or '').strip()[:80]
    for k in ('imp', 'urg'):
        if k in b: f[k] = 1 if b[k] else 0
    if 'title' in b:
        t = str(b['title']).strip()
        f['title'] = (t or 'Tarea sin título')[:200]
    if 'desc' in b: f['descr'] = str(b['desc'])[:10000]
    if 'status' in b:
        if b['status'] not in STATUSES: raise ApiError(400, 'Estado no válido.')
        f['status'] = b['status']
    if 'prio' in b:
        if b['prio'] not in PRIOS: raise ApiError(400, 'Prioridad no válida.')
        f['prio'] = b['prio']
    for k in ('start', 'due'):
        if k in b:
            v = str(b[k] or '')
            if v and not DATE_RE.match(v): raise ApiError(400, 'Fecha no válida.')
            f[k] = v
    if f.get('start') and f.get('due') and f['start'] > f['due']:
        f['start'], f['due'] = f['due'], f['start']
    if 'labels' in b:
        f['labels'] = json.dumps([str(x)[:40] for x in (b['labels'] or [])][:20], ensure_ascii=False)
    if 'check' in b:
        f['checklist'] = json.dumps([{'t': str(x.get('t', ''))[:200], 'd': 1 if x.get('d') else 0}
                                     for x in (b['check'] or [])][:100], ensure_ascii=False)
    return f

def ensure_assignee_access(c, h, u, t_project, tid, email, role_actor):
    """El responsable debe tener (o recibir) acceso. Si no, el gestor lo invita a la tarjeta."""
    if not email:
        return None
    if not EMAIL_RE.match(email):
        raise ApiError(400, 'Correo del responsable no válido.')
    if email == u['email']:
        return None
    pr = c.execute('SELECT owner_id FROM projects WHERE id=?', (t_project,)).fetchone()
    ow = c.execute('SELECT email FROM users WHERE id=?', (pr['owner_id'],)).fetchone()
    if ow and ow['email'] == email:
        return None
    adm = c.execute('SELECT 1 FROM users WHERE email=? AND is_admin=1', (email,)).fetchone()
    if adm:
        return None
    if c.execute("""SELECT 1 FROM members WHERE email=? AND ((scope='project' AND scope_id=?) OR (scope='task' AND scope_id=?))""",
                 (email, t_project, tid)).fetchone():
        return None
    if role_actor != 'gestor':
        raise ApiError(403, 'El responsable debe tener acceso al proyecto. Pide a un gestor que lo invite.')
    return invite_member(c, h, u, 'task', tid, email, 'colaborador')

def api_task_create(h, c, u, m, b):
    pid = int(b.get('project_id') or 0)
    role = project_role(c, u, pid); need(role, 'colaborador')
    f = clean_task_fields(b)
    f.setdefault('title', 'Tarea sin título')
    assignee = (b.get('assignee') or '').strip().lower()
    cur = c.execute('INSERT INTO tasks(project_id,title,descr,status,prio,start,due,labels,checklist,assignee,created,updated) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (pid, f['title'], f.get('descr', ''), f.get('status', 'todo'), f.get('prio', 'media'),
                     f.get('start', ''), f.get('due', ''), f.get('labels', '[]'), f.get('checklist', '[]'),
                     '', time.time(), time.time()))
    tid = cur.lastrowid
    extra = {k: f[k] for k in ('est', 'milestone', 'imp', 'urg') if k in f}
    if extra:
        c.execute('UPDATE tasks SET ' + ','.join(k + '=?' for k in extra) + ' WHERE id=?', (*extra.values(), tid))
    log_act(c, u, tid, pid, 'creó «%s»' % f['title'])
    info = None
    if assignee:
        info = ensure_assignee_access(c, h, u, pid, tid, assignee, role)
        c.execute('UPDATE tasks SET assignee=? WHERE id=?', (assignee, tid))
    return {'id': tid, 'invited': bool(info)}

def api_task_patch(h, c, u, m, b):
    t = get_task(c, int(m.group(1)))
    role = task_role(c, u, t); need(role, 'colaborador')
    f = clean_task_fields(b)
    if 'project_id' in b and int(b['project_id']) != t['project_id']:
        need(project_role(c, u, int(b['project_id'])), 'colaborador')
        need(project_role(c, u, t['project_id']), 'colaborador')
        f['project_id'] = int(b['project_id'])
    info = None
    if 'assignee' in b:
        a = (b['assignee'] or '').strip().lower()
        if a != t['assignee']:
            info = ensure_assignee_access(c, h, u, f.get('project_id', t['project_id']), t['id'], a, role)
            if a and a != u['email'] and not info:
                notify(c, h, a, 'n_assign', 'Te asignaron «%s» (SurAgil.pm)' % t['title'],
                       '%s te asignó la tarea «%s».\n\n%s' % (u['name'], t['title'], public_base(h) + '/'))
        f['assignee'] = a
    if 'status' in f and f['status'] != t['status']:
        lab = {'todo': 'Por hacer', 'doing': 'En curso', 'review': 'En revisión', 'done': 'Hecho'}
        log_act(c, u, t['id'], t['project_id'], 'movió «%s» a %s' % (t['title'], lab.get(f['status'], f['status'])))
    if f.get('assignee') and f['assignee'] != t['assignee']:
        log_act(c, u, t['id'], t['project_id'], 'asignó «%s» a %s' % (t['title'], f['assignee']))
    if f:
        f['updated'] = time.time()
        sets = ','.join(f'{k}=?' for k in f)
        c.execute(f'UPDATE tasks SET {sets} WHERE id=?', (*f.values(), t['id']))
    return {'ok': True, 'invited': bool(info)}

def api_task_delete(h, c, u, m, b):
    t = get_task(c, int(m.group(1)))
    need(project_role(c, u, t['project_id']), 'gestor')
    c.execute('DELETE FROM comments WHERE task_id=?', (t['id'],))
    c.execute("DELETE FROM members WHERE scope='task' AND scope_id=?", (t['id'],))
    c.execute('DELETE FROM tasks WHERE id=?', (t['id'],))
    return {'ok': True}

def r_user(c, email):
    return c.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()

def api_comment(h, c, u, m, b):
    t = get_task(c, int(m.group(1)))
    need(task_role(c, u, t), 'colaborador')
    text = (b.get('text') or '').strip()
    if not text:
        raise ApiError(400, 'El comentario está vacío.')
    c.execute('INSERT INTO comments(task_id,user_id,text,created) VALUES(?,?,?,?)', (t['id'], u['id'], text[:4000], time.time()))
    log_act(c, u, t['id'], t['project_id'], 'comentó en «%s»' % t['title'])
    link = public_base(h) + '/'
    if t['assignee'] and t['assignee'] != u['email']:
        notify(c, h, t['assignee'], 'n_comment', 'Nuevo comentario en «%s» (SurAgil.pm)' % t['title'],
               '%s comentó en «%s»:\n\n%s\n\n%s' % (u['name'], t['title'], text[:500], link))
    for un in set(re.findall(r'@([A-Za-z0-9_.-]{3,30})', text)):
        r = c.execute('SELECT email FROM users WHERE lower(username)=lower(?)', (un,)).fetchone()
        if r and r['email'] != u['email'] and task_role(c, r_user(c, r['email']), t):
            notify(c, h, r['email'], 'n_mention', '%s te mencionó en «%s» (SurAgil.pm)' % (u['name'], t['title']),
                   '%s te mencionó:\n\n%s\n\n%s' % (u['name'], text[:500], link))
    return {'ok': True}

def api_time(h, c, u, m, b):
    t = get_task(c, int(m.group(1)))
    need(task_role(c, u, t), 'colaborador')
    s = float(b.get('seconds') or 0)
    if s <= 0 or s > 86400 * 2:
        raise ApiError(400, 'Tiempo no válido.')
    c.execute('UPDATE tasks SET time=COALESCE(time,0)+? WHERE id=?', (s, t['id']))
    return {'ok': True}

def need_admin(u):
    if not u['is_admin']:
        raise ApiError(403, 'Solo la administración puede configurar el correo.')

PROVIDERS = {'gmail': ('smtp.gmail.com', [(587, 'starttls'), (465, 'ssl')]),
             'm365': ('smtp.office365.com', [(587, 'starttls')]),
             'outlook': ('smtp-mail.outlook.com', [(587, 'starttls')])}

def diag_advice(steps, prov):
    bad = next((x for x in steps if not x[1]), None)
    if not bad: return ''
    n, d = bad[0], bad[2]
    if n.startswith('1.'): return 'No se encontró el servidor: revisa la conexión a internet o el nombre del servidor.'
    if n.startswith(('2.', '3.')): return 'La red bloquea la salida de correo (puerto). Prueba otra red, por ejemplo el internet del celular, o pide al encargado de la red abrir los puertos 587 y 465.'
    if n.startswith('4.'): return 'Falló el cifrado. Cambia la seguridad o el puerto (587 con STARTTLS, 465 con SSL).'
    if '534' in d or 'Application-specific' in d:
        return 'Google exige una clave de aplicación. Créala en myaccount.google.com/apppasswords (requiere verificación en dos pasos).'
    if prov == 'gmail':
        return ('Gmail rechazó el correo o la clave. Usa una clave de aplicación de 16 letras, no tu clave normal: '
                'actívala en myaccount.google.com/apppasswords (requiere verificación en dos pasos).')
    if prov in ('m365', 'outlook'):
        return 'Microsoft rechazó el acceso. Revisa la clave y pide al administrador habilitar «SMTP autenticado» para esta cuenta.'
    return 'El servidor rechazó el usuario o la clave.'

def mail_status(c):
    r = c.execute("SELECT value FROM settings WHERE key='smtp_status'").fetchone()
    try: return json.loads(r['value']) if r else {}
    except Exception: return {}

def api_mail_connect(h, c, u, m, b):
    need_admin(u)
    prov = b.get('provider') or 'gmail'
    cur = smtp_cfg()
    user = str(b.get('user') or '').strip().lower()[:200]
    if not EMAIL_RE.match(user): raise ApiError(400, 'Escribe el correo de la cuenta que enviará los mensajes.')
    pw = b.get('password') or ''
    if not pw and cur.get('user') == user: pw = cur.get('password', '')
    if not pw: raise ApiError(400, 'Escribe la clave (en Gmail, la clave de aplicación).')
    if prov in PROVIDERS:
        host, tries = PROVIDERS[prov]
    else:
        host = str(b.get('host') or '').strip()[:200]
        if not host: raise ApiError(400, 'Escribe el servidor SMTP.')
        try: port = int(b.get('port') or 587)
        except (TypeError, ValueError): raise ApiError(400, 'El puerto debe ser un número.')
        sec = b.get('security') if b.get('security') in ('starttls', 'ssl', 'none') else 'starttls'
        tries = [(port, sec)]
    name = (str(b.get('from_name') or '').strip() or 'SurAgil.pm LBPLCM')[:80].replace('<', '').replace('>', '')
    cfg = {'enabled': True, 'host': host, 'user': user, 'password': clean_pw(host, pw), 'from': '%s <%s>' % (name, user)}
    attempts = []
    for port, sec in tries:
        cfg.update(port=port, security=sec)
        steps = smtp_diag(cfg)
        attempts.append({'port': port, 'security': sec,
                         'steps': [{'name': n, 'ok': ok, 'detail': d} for n, ok, d in steps]})
        bad = next((x for x in steps if not x[1]), None)
        # solo vale la pena probar otro puerto si el problema es la red, no la clave
        if not bad or not bad[0].startswith(('2.', '3.', '4.')):
            break
    ok = not bad
    sent = False; err = ''
    to = (b.get('to') or u['email']).strip()
    if ok:
        try:
            send_mail(to, 'SurAgil.pm ya puede enviar correos',
                      'Hola,\n\nEl correo de SurAgil.pm quedó conectado con %s.\nDesde ahora las invitaciones y avisos llegan solos.\n\nSurAgil.pm · LBPLCM' % user,
                      strict=True, cfg=cfg)
            sent = True
        except Exception as e:
            ok = False; err = mail_error_text(e)
    advice = '' if ok else (err or diag_advice(steps, prov))
    cfg['enabled'] = ok or bool(b.get('keep_enabled'))
    cfg['provider'] = prov
    save_smtp(c, cfg)
    st = {'ok': ok, 'at': time.time(), 'msg': 'Conectado con %s' % user if ok else advice, 'provider': prov}
    c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('smtp_status',?)", (json.dumps(st, ensure_ascii=False),))
    pending = c.execute("SELECT COUNT(*) n FROM members WHERE status='pendiente'").fetchone()['n']
    return {'ok': ok, 'sent': sent, 'to': to, 'advice': advice, 'attempts': attempts,
            'port': cfg['port'], 'security': cfg['security'], 'pending': pending}

def api_mail_resend_pending(h, c, u, m, b):
    need_admin(u)
    if not smtp_cfg().get('enabled'): raise ApiError(400, 'Primero conecta el correo.')
    sent = failed = 0
    for mem in c.execute("SELECT * FROM members WHERE status='pendiente'").fetchall():
        if mem['scope'] == 'project':
            r = c.execute('SELECT name FROM projects WHERE id=?', (mem['scope_id'],)).fetchone(); what = 'el proyecto «%s»' % (r['name'] if r else '')
        else:
            r = c.execute('SELECT title FROM tasks WHERE id=?', (mem['scope_id'],)).fetchone(); what = 'la tarjeta «%s»' % (r['title'] if r else '')
        inv = c.execute('SELECT name FROM users WHERE id=?', (mem['invited_by'],)).fetchone()
        body = ('Hola,\n\n%s te invitó a participar en %s como %s.\n\nPara confirmar tu acceso abre este enlace e ingresa con este mismo correo (%s):\n%s\n\nSurAgil.pm · LBPLCM'
                % (inv['name'] if inv else 'La dirección', what, mem['role'], mem['email'], invite_link(h, mem['token'])))
        if queue_mail(mem['email'], 'Invitación a colaborar en %s (SurAgil.pm)' % what, body): sent += 1
        else: failed += 1
    return {'sent': sent, 'failed': failed}

def api_mail_get(h, c, u, m, b):
    need_admin(u)
    s = smtp_cfg()
    saved = bool(c.execute("SELECT 1 FROM settings WHERE key='smtp'").fetchone())
    return {'enabled': bool(s.get('enabled')), 'host': s.get('host', ''), 'port': s.get('port', 587),
            'security': s.get('security', 'starttls'), 'user': s.get('user', ''), 'from': s.get('from', ''),
            'has_password': bool(s.get('password')), 'saved_in_app': saved,
            'provider': s.get('provider') or ('gmail' if 'gmail' in (s.get('host') or '') else 'm365' if 'office365' in (s.get('host') or '') else ('otro' if s.get('host') else 'gmail')),
            'status': mail_status(c),
            'pending': c.execute("SELECT COUNT(*) n FROM members WHERE status='pendiente'").fetchone()['n']}

def api_mail_set(h, c, u, m, b):
    need_admin(u)
    cur = smtp_cfg()
    host = str(b.get('host') or '').strip()[:200]
    try:
        port = int(b.get('port') or 587)
    except (TypeError, ValueError):
        raise ApiError(400, 'El puerto debe ser un número.')
    sec = b.get('security') or 'starttls'
    enabled = bool(b.get('enabled'))
    if not 1 <= port <= 65535 or sec not in ('starttls', 'ssl', 'none'):
        raise ApiError(400, 'Puerto o seguridad no válidos.')
    if enabled and not host:
        raise ApiError(400, 'Escribe el servidor SMTP para activar el correo.')
    user = str(b.get('user') or '').strip()[:200]
    pw = b.get('password')
    pw = cur.get('password', '') if (pw is None or pw == '') else str(pw)
    if b.get('clear_password'):
        pw = ''
    frm = str(b.get('from') or '').strip()[:300] or user
    save_smtp(c, {'enabled': enabled, 'host': host, 'port': port, 'security': sec, 'user': user, 'password': pw, 'from': frm})
    return {'ok': True}

def api_mail_diag(h, c, u, m, b):
    need_admin(u)
    s = smtp_cfg()
    if not s.get('host'): raise ApiError(400, 'Escribe primero el servidor SMTP y guarda.')
    return {'steps': [{'name': n, 'ok': ok, 'detail': d} for n, ok, d in smtp_diag(s)]}

def api_mail_test(h, c, u, m, b):
    need_admin(u)
    to = (b.get('to') or u['email']).strip()
    if not EMAIL_RE.match(to):
        raise ApiError(400, 'Correo de destino no válido.')
    c.commit()
    try:
        send_mail(to, 'Prueba de correo (SurAgil.pm)', 'Si lees esto, SurAgil.pm ya puede enviar invitaciones por correo.', strict=True)
    except Exception as e:
        raise ApiError(400, mail_error_text(e))

    return {'ok': True, 'to': to}

def api_member_add(h, c, u, m, b):
    scope, sid = b.get('scope'), int(b.get('scope_id') or 0)
    role = b.get('role')
    if scope == 'project':
        need(project_role(c, u, sid), 'gestor')
        if role not in PROJECT_ROLES: raise ApiError(400, 'Rol no válido.')
    elif scope == 'task':
        t = get_task(c, sid)
        need(project_role(c, u, t['project_id']), 'gestor')
        if role not in TASK_ROLES: raise ApiError(400, 'Rol no válido.')
    else:
        raise ApiError(400, 'Ámbito no válido.')
    mid, emailed = invite_member(c, h, u, scope, sid, b.get('email'), role)
    tok = c.execute('SELECT token FROM members WHERE id=?', (mid,)).fetchone()['token']
    return {'id': mid, 'emailed': emailed, 'link': invite_link(h, tok), 'smtp': bool(smtp_cfg()['enabled'])}

def member_manager_check(c, u, mem):
    pid = mem['scope_id'] if mem['scope'] == 'project' else get_task(c, mem['scope_id'])['project_id']
    need(project_role(c, u, pid), 'gestor')

def api_member_patch(h, c, u, m, b):
    mem = c.execute('SELECT * FROM members WHERE id=?', (int(m.group(1)),)).fetchone()
    if not mem: raise ApiError(404, 'No existe.')
    member_manager_check(c, u, mem)
    allowed = PROJECT_ROLES if mem['scope'] == 'project' else TASK_ROLES
    if b.get('role') not in allowed: raise ApiError(400, 'Rol no válido.')
    c.execute('UPDATE members SET role=? WHERE id=?', (b['role'], mem['id']))
    return {'ok': True}

def api_member_delete(h, c, u, m, b):
    mem = c.execute('SELECT * FROM members WHERE id=?', (int(m.group(1)),)).fetchone()
    if not mem: raise ApiError(404, 'No existe.')
    if mem['email'] != u['email']:
        member_manager_check(c, u, mem)
    c.execute('DELETE FROM members WHERE id=?', (mem['id'],))
    if mem['scope'] == 'task':
        c.execute("UPDATE tasks SET assignee='' WHERE id=? AND assignee=?", (mem['scope_id'], mem['email']))
    return {'ok': True}

def api_member_resend(h, c, u, m, b):
    mem = c.execute('SELECT * FROM members WHERE id=?', (int(m.group(1)),)).fetchone()
    if not mem: raise ApiError(404, 'No existe.')
    member_manager_check(c, u, mem)
    body = 'Hola,\n\nTe recordamos tu invitación a SurAgil.pm. Confirma tu acceso aquí:\n%s\n' % invite_link(h, mem['token'])
    return {'emailed': queue_mail(mem['email'], 'Recordatorio de invitación (SurAgil.pm)', body), 'link': invite_link(h, mem['token'])}

def accept(c, u, mem):
    if mem['email'] != u['email']:
        raise ApiError(403, 'Esta invitación es para %s. Ingresa con ese correo.' % mem['email'])
    c.execute("UPDATE members SET status='activo' WHERE id=?", (mem['id'],))
    return {'ok': True}

def api_member_accept(h, c, u, m, b):
    mem = c.execute('SELECT * FROM members WHERE id=?', (int(m.group(1)),)).fetchone()
    if not mem: raise ApiError(404, 'No existe.')
    return accept(c, u, mem)

def api_invite_info(h, c, u, m, b):
    mem = c.execute('SELECT * FROM members WHERE token=?', (m.group(1),)).fetchone()
    if not mem: raise ApiError(404, 'La invitación no existe o fue anulada.')
    if mem['scope'] == 'project':
        r = c.execute('SELECT name FROM projects WHERE id=?', (mem['scope_id'],)).fetchone(); what = 'Proyecto: ' + r['name']
    else:
        r = c.execute('SELECT title FROM tasks WHERE id=?', (mem['scope_id'],)).fetchone(); what = 'Tarjeta: ' + r['title']
    inv = c.execute('SELECT name FROM users WHERE id=?', (mem['invited_by'],)).fetchone()
    return {'what': what, 'role': mem['role'], 'email': mem['email'], 'status': mem['status'],
            'by': inv['name'] if inv else '', 'has_account': bool(c.execute('SELECT 1 FROM users WHERE email=?', (mem['email'],)).fetchone())}

def api_invite_accept(h, c, u, m, b):
    mem = c.execute('SELECT * FROM members WHERE token=?', (m.group(1),)).fetchone()
    if not mem: raise ApiError(404, 'La invitación no existe o fue anulada.')
    return accept(c, u, mem)

# ---------- perfil ----------
USER_RE = re.compile(r'^[A-Za-z0-9_.-]{3,30}$')
AVATAR_RE = re.compile(r'^data:image/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$')

def api_profile_patch(h, c, u, m, b):
    f = {}
    if 'name' in b:
        n = str(b['name']).strip()[:80]
        if not n: raise ApiError(400, 'El nombre no puede estar vacío.')
        f['name'] = n
    if 'username' in b:
        un = str(b['username'] or '').strip().lstrip('@')
        if un:
            if not USER_RE.match(un): raise ApiError(400, 'El usuario admite letras, números, punto, guion y guion bajo (3 a 30).')
            if c.execute('SELECT 1 FROM users WHERE lower(username)=lower(?) AND id!=?', (un, u['id'])).fetchone():
                raise ApiError(409, 'Ese nombre de usuario ya está en uso.')
        f['username'] = un
    for k, n in (('job', 80), ('company', 80), ('bio', 300)):
        if k in b: f[k] = str(b[k] or '').strip()[:n]
    if 'avatar' in b:
        a = b['avatar'] or ''
        if a and (len(a) > 150_000 or not AVATAR_RE.match(a)): raise ApiError(400, 'Imagen no válida o demasiado grande.')
        f['avatar'] = a
    if 'prefs' in b and isinstance(b['prefs'], dict):
        cur = get_prefs(u); new = b['prefs']
        for k in ('time12', 'dark', 'n_assign', 'n_comment', 'n_mention'):
            if k in new: cur[k] = bool(new[k])
        if new.get('week_start') in (0, 1, 6): cur['week_start'] = new['week_start']
        if new.get('name_display') in ('full', 'first'): cur['name_display'] = new['name_display']
        f['prefs'] = json.dumps(cur)
    if f:
        c.execute('UPDATE users SET ' + ','.join(k + '=?' for k in f) + ' WHERE id=?', (*f.values(), u['id']))
    return {'ok': True}

def api_password(h, c, u, m, b):
    if not secrets.compare_digest(hash_pw(b.get('current') or '', u['salt']), u['pass_hash']):
        time.sleep(1); raise ApiError(403, 'La clave actual no coincide.')
    new = b.get('new') or ''
    if len(new) < 8: raise ApiError(400, 'La clave nueva debe tener al menos 8 caracteres.')
    salt = secrets.token_hex(16)
    c.execute('UPDATE users SET salt=?, pass_hash=? WHERE id=?', (salt, hash_pw(new, salt), u['id']))
    c.execute('DELETE FROM sessions WHERE user_id=? AND token!=?', (u['id'], h.cookie()))
    return {'ok': True}

def api_user_search(h, c, u, m, b):
    q = (b.get('q') or '').strip().lower()
    if len(q) < 2: return {'users': []}
    if u['is_admin']:
        rows = c.execute('SELECT email,name,username,avatar FROM users').fetchall()
    else:
        mine = [p['id'] for p in c.execute('SELECT id FROM projects').fetchall() if project_role(c, u, p['id'])]
        emails = {u['email']}
        for pid in mine:
            o = c.execute('SELECT email FROM users WHERE id=(SELECT owner_id FROM projects WHERE id=?)', (pid,)).fetchone()
            if o: emails.add(o['email'])
            for r in c.execute("SELECT email FROM members WHERE scope='project' AND scope_id=? AND status='activo'", (pid,)):
                emails.add(r['email'])
        rows = [r for r in c.execute('SELECT email,name,username,avatar FROM users') if r['email'] in emails]
    out = [{'email': r['email'], 'name': r['name'], 'username': r['username'] or ''} for r in rows
           if q in (r['email'] + ' ' + r['name'] + ' ' + (r['username'] or '')).lower() and r['email'] != u['email']]
    return {'users': out[:8]}

# ---------- enlaces de invitación ----------
def link_valid(c, tok):
    l = c.execute('SELECT * FROM invite_links WHERE token=?', (tok or '',)).fetchone()
    if not l: return None
    if l['expires'] and l['expires'] < time.time(): return None
    if l['max_uses'] and l['uses'] >= l['max_uses']: return None
    return l

def api_link_create(h, c, u, m, b):
    pid = int(m.group(1)); need(project_role(c, u, pid), 'gestor')
    role = b.get('role')
    if role not in ('colaborador', 'lector'): raise ApiError(400, 'El enlace solo puede dar rol de colaborador o lector.')
    days = max(1, min(int(b.get('days') or 7), 90)); mx = max(0, min(int(b.get('max_uses') or 0), 500))
    tok = secrets.token_urlsafe(24)
    c.execute('INSERT INTO invite_links(project_id,role,token,created_by,created,expires,max_uses) VALUES(?,?,?,?,?,?,?)',
              (pid, role, tok, u['id'], time.time(), time.time() + days * 86400, mx))
    return {'token': tok, 'url': public_base(h) + '/?join=' + tok}

def api_link_delete(h, c, u, m, b):
    l = c.execute('SELECT * FROM invite_links WHERE id=?', (int(m.group(1)),)).fetchone()
    if not l: raise ApiError(404, 'No existe.')
    need(project_role(c, u, l['project_id']), 'gestor')
    c.execute('DELETE FROM invite_links WHERE id=?', (l['id'],))
    return {'ok': True}

def api_join_info(h, c, u, m, b):
    l = link_valid(c, m.group(1))
    if not l: raise ApiError(404, 'El enlace venció, se agotó o fue anulado.')
    p = c.execute('SELECT name FROM projects WHERE id=?', (l['project_id'],)).fetchone()
    by = c.execute('SELECT name FROM users WHERE id=?', (l['created_by'],)).fetchone()
    return {'what': 'Proyecto: ' + p['name'], 'role': l['role'], 'by': by['name'] if by else ''}

def api_join(h, c, u, m, b):
    rate_limit(h, 'join')
    l = link_valid(c, m.group(1))
    if not l: raise ApiError(404, 'El enlace venció, se agotó o fue anulado.')
    if project_role(c, u, l['project_id']) in ('gestor', 'colaborador') or \
       (project_role(c, u, l['project_id']) == 'lector' and l['role'] == 'lector'):
        return {'ok': True, 'project_id': l['project_id']}
    ex = c.execute("SELECT id FROM members WHERE scope='project' AND scope_id=? AND email=?", (l['project_id'], u['email'])).fetchone()
    if ex:
        c.execute("UPDATE members SET role=?, status='activo' WHERE id=?", (l['role'], ex['id']))
    else:
        c.execute("INSERT INTO members(scope,scope_id,email,role,status,token,invited_by,created) VALUES('project',?,?,?,'activo',?,?,?)",
                  (l['project_id'], u['email'], l['role'], secrets.token_urlsafe(24), l['created_by'], time.time()))
    c.execute('UPDATE invite_links SET uses=uses+1 WHERE id=?', (l['id'],))
    log_act(c, u, 0, l['project_id'], 'se unió al proyecto por enlace de invitación')
    return {'ok': True, 'project_id': l['project_id']}

# ---------- exportar / duplicar proyecto ----------
def api_project_export(h, c, u, m, b):
    pid = int(m.group(1)); need(project_role(c, u, pid), 'gestor')
    p = c.execute('SELECT name,color,description,method,stages,wip FROM projects WHERE id=?', (pid,)).fetchone()
    tasks = []
    for t in c.execute('SELECT * FROM tasks WHERE project_id=? ORDER BY id', (pid,)):
        d = task_dict(t, 'gestor', [{'name': x['name'], 'text': x['text'], 'at': x['created']} for x in c.execute(
            'SELECT c.text,c.created,u.name FROM comments c JOIN users u ON u.id=c.user_id WHERE task_id=? ORDER BY c.created', (t['id'],))])
        tasks.append(d)
    return {'project': dict(p), 'tasks': tasks, 'exported': datetime.datetime.now().isoformat(timespec='seconds')}

def api_project_duplicate(h, c, u, m, b):
    pid = int(m.group(1)); need(project_role(c, u, pid), 'gestor')
    p = c.execute('SELECT * FROM projects WHERE id=?', (pid,)).fetchone()
    cur = c.execute('INSERT INTO projects(name,color,description,owner_id,created,method,stages,wip) VALUES(?,?,?,?,?,?,?,?)',
                    ((p['name'] + ' (copia)')[:120], p['color'], p['description'], u['id'], time.time(), p['method'], p['stages'], p['wip']))
    for t in c.execute('SELECT * FROM tasks WHERE project_id=? ORDER BY id', (pid,)).fetchall():
        c.execute('INSERT INTO tasks(project_id,title,descr,status,prio,start,due,labels,checklist,created,updated,est,milestone,imp,urg) '
                  'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                  (cur.lastrowid, t['title'], t['descr'], 'todo' if b.get('reset', True) else t['status'], t['prio'], t['start'], t['due'],
                   t['labels'], json.dumps([dict(x, d=0) for x in jl(t['checklist'])]), time.time(), time.time(), t['est'], t['milestone'], t['imp'], t['urg']))
    return {'id': cur.lastrowid}

# ---------- restablecer clave ----------
def get_secret():
    """Secreto local del servidor (para firmar códigos), creado una vez en la carpeta de datos."""
    path = os.path.join(DATA, 'secreto.key')
    try:
        with open(path) as f:
            v = f.read().strip()
            if v: return v
    except OSError:
        pass
    v = secrets.token_hex(32)
    with open(path, 'w') as f: f.write(v)
    try: os.chmod(path, 0o600)
    except OSError: pass
    return v

def code_hash(email, code):
    return hashlib.sha256(('%s|%s|%s' % (get_secret(), email, code)).encode()).hexdigest()

def api_forgot(h, c, u, m, b):
    rate_limit(h, 'forgot')
    email = (b.get('email') or '').strip().lower()
    if not EMAIL_RE.match(email): raise ApiError(400, 'Escribe un correo válido.')
    if not mail_ready():
        return {'ok': False, 'smtp': False}
    r = c.execute('SELECT name FROM users WHERE email=?', (email,)).fetchone()
    prev = c.execute('SELECT sent FROM pw_resets WHERE email=?', (email,)).fetchone()
    if r and not (prev and prev['sent'] and time.time() - prev['sent'] < 60):
        code = '%06d' % secrets.randbelow(1000000)
        c.execute('INSERT OR REPLACE INTO pw_resets(email,code_hash,expires,attempts,sent) VALUES(?,?,?,?,?)',
                  (email, code_hash(email, code), time.time() + 15 * 60, 0, time.time()))
        link = public_base(h) + '/?reset=1&email=' + email
        queue_mail(email, 'Código para restablecer tu clave: %s (SurAgil.pm)' % code,
                   'Hola %s,\n\nTu código para crear una clave nueva en SurAgil.pm es:\n\n    %s\n\n'
                   'Vence en 15 minutos. Escríbelo en la pantalla de ingreso, o abre:\n%s\n\n'
                   'Si no lo pediste, ignora este mensaje: tu clave actual sigue igual.\n\nSurAgil.pm · LBPLCM' % (r['name'], code, link))
    # misma respuesta exista o no la cuenta, para no revelar qué correos están registrados
    return {'ok': True, 'smtp': True}

def api_reset(h, c, u, m, b):
    rate_limit(h, 'reset')
    email = (b.get('email') or '').strip().lower()
    code = re.sub(r'\D', '', str(b.get('code') or ''))
    pw = b.get('password') or ''
    if len(pw) < 8: raise ApiError(400, 'La clave nueva debe tener al menos 8 caracteres.')
    r = c.execute('SELECT * FROM pw_resets WHERE email=?', (email,)).fetchone()
    if not r or r['expires'] < time.time():
        raise ApiError(400, 'El código venció o no existe. Pide uno nuevo.')
    if r['attempts'] >= 5:
        raise ApiError(429, 'Demasiados intentos. Pide un código nuevo.')
    if not secrets.compare_digest(r['code_hash'], code_hash(email, code)):
        c.execute('UPDATE pw_resets SET attempts=attempts+1 WHERE email=?', (email,)); c.commit()
        time.sleep(0.5)
        raise ApiError(400, 'Código incorrecto. Te quedan %d intento(s).' % (4 - r['attempts']))
    usr = c.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
    if not usr: raise ApiError(400, 'El código venció o no existe. Pide uno nuevo.')
    salt = secrets.token_hex(16)
    c.execute('UPDATE users SET salt=?, pass_hash=? WHERE id=?', (salt, hash_pw(pw, salt), usr['id']))
    c.execute('DELETE FROM sessions WHERE user_id=?', (usr['id'],))
    c.execute('DELETE FROM pw_resets WHERE email=?', (email,))
    return {'ok': True}, new_session(c, usr['id'])

# método, patrón, función, requiere sesión
ROUTES = [
    ('GET', r'/api/status', api_status, False),
    ('POST', r'/api/register', api_register, False),
    ('POST', r'/api/login', api_login, False),
    ('POST', r'/api/password/forgot', api_forgot, False),
    ('POST', r'/api/password/reset', api_reset, False),
    ('POST', r'/api/logout', api_logout, True),
    ('GET', r'/api/bootstrap', api_boot, True),
    ('GET', r'/api/export', api_export, True),
    ('POST', r'/api/projects', api_project_create, True),
    ('PATCH', r'/api/projects/(\d+)', api_project_patch, True),
    ('DELETE', r'/api/projects/(\d+)', api_project_delete, True),
    ('POST', r'/api/tasks', api_task_create, True),
    ('PATCH', r'/api/tasks/(\d+)', api_task_patch, True),
    ('DELETE', r'/api/tasks/(\d+)', api_task_delete, True),
    ('POST', r'/api/tasks/(\d+)/comments', api_comment, True),
    ('POST', r'/api/tasks/(\d+)/time', api_time, True),
    ('GET', r'/api/settings/mail', api_mail_get, True),
    ('POST', r'/api/settings/mail', api_mail_set, True),
    ('POST', r'/api/settings/mail/test', api_mail_test, True),
    ('POST', r'/api/settings/mail/diag', api_mail_diag, True),
    ('POST', r'/api/settings/mail/connect', api_mail_connect, True),
    ('POST', r'/api/settings/mail/resend-pending', api_mail_resend_pending, True),
    ('POST', r'/api/members', api_member_add, True),
    ('PATCH', r'/api/members/(\d+)', api_member_patch, True),
    ('DELETE', r'/api/members/(\d+)', api_member_delete, True),
    ('POST', r'/api/members/(\d+)/resend', api_member_resend, True),
    ('POST', r'/api/members/(\d+)/accept', api_member_accept, True),
    ('PATCH', r'/api/profile', api_profile_patch, True),
    ('POST', r'/api/profile/password', api_password, True),
    ('POST', r'/api/users/search', api_user_search, True),
    ('POST', r'/api/projects/(\d+)/links', api_link_create, True),
    ('DELETE', r'/api/links/(\d+)', api_link_delete, True),
    ('GET', r'/api/join/([\w-]+)', api_join_info, False),
    ('POST', r'/api/join/([\w-]+)', api_join, True),
    ('GET', r'/api/projects/(\d+)/export', api_project_export, True),
    ('POST', r'/api/projects/(\d+)/duplicate', api_project_duplicate, True),
    ('GET', r'/api/invite/([\w-]+)', api_invite_info, False),
    ('POST', r'/api/invite/([\w-]+)/accept', api_invite_accept, True),
]
ROUTES = [(m, re.compile('^' + p + '$'), f, a) for m, p, f, a in ROUTES]

class Handler(BaseHTTPRequestHandler):
    server_version = 'SurAgil/1.1'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *a):
        sys.stderr.write('%s %s\n' % (self.log_date_time_string(), fmt % a))

    def cookie(self):
        for part in (self.headers.get('Cookie') or '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == 'rumbo_sid':
                return v
        return ''

    def send_json(self, code, obj, cookie=None):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        sec = '; Secure' if is_https(self) else ''
        if cookie == 'CLEAR':
            self.send_header('Set-Cookie', 'rumbo_sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax' + sec)
        elif cookie:
            self.send_header('Set-Cookie', 'rumbo_sid=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s' % (cookie, 30 * 86400, sec))
        self.security_headers()
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        path = urlparse(self.path).path
        if not path.startswith('/api/'):
            if method != 'GET':
                return self.send_json(405, {'error': 'Método no permitido.'})
            return self.static(path)
        length = int(self.headers.get('Content-Length') or 0)
        body = {}
        if length:
            raw = self.rfile.read(min(length, 2_000_000))
            try:
                body = json.loads(raw.decode('utf-8'))
                if not isinstance(body, dict): raise ValueError
            except Exception:
                return self.send_json(400, {'error': 'Datos no válidos.'})
        if method != 'GET' and 'json' not in (self.headers.get('Content-Type') or '') and length:
            return self.send_json(415, {'error': 'Se esperaba JSON.'})
        for meth, rx, fn, auth in ROUTES:
            mt = rx.match(path)
            if meth == method and mt:
                c = db()
                try:
                    u = None
                    tok = self.cookie()
                    if tok:
                        u = c.execute('SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=?', (tok,)).fetchone()
                    if auth and not u:
                        raise ApiError(401, 'Inicia sesión.')
                    res = fn(self, c, u, mt, body)
                    ck = None
                    if isinstance(res, tuple):
                        res, ck = res
                    c.commit()
                    return self.send_json(200, res, ck)
                except ApiError as e:
                    c.rollback()
                    return self.send_json(e.code, {'error': e.msg})
                except (ValueError, TypeError, KeyError) as e:
                    c.rollback()
                    return self.send_json(400, {'error': 'Solicitud no válida.'})
                except Exception as e:
                    c.rollback()
                    sys.stderr.write('Error interno: %r\n' % (e,))
                    return self.send_json(500, {'error': 'Error interno del servidor.'})
                finally:
                    c.close()
        self.send_json(404, {'error': 'No encontrado.'})

    def static(self, path):
        if path == '/':
            path = '/index.html'
        full = os.path.normpath(os.path.join(STATIC, path.lstrip('/')))
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            full = os.path.join(STATIC, 'index.html')
        with open(full, 'rb') as f:
            data = f.read()
        ct = mimetypes.guess_type(full)[0] or 'application/octet-stream'
        self.send_response(200)
        self.send_header('Content-Type', ct + ('; charset=utf-8' if ct.startswith('text/') or 'javascript' in ct else ''))
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-cache')
        self.security_headers()
        self.end_headers()
        self.wfile.write(data)

    CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
           "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; "
           "base-uri 'none'; form-action 'self'; object-src 'none'")

    def security_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        self.send_header('Content-Security-Policy', self.CSP)
        if is_https(self):
            self.send_header('Strict-Transport-Security', 'max-age=31536000')

    def do_GET(self): self.handle_any('GET')
    def do_POST(self): self.handle_any('POST')
    def do_PATCH(self): self.handle_any('PATCH')
    def do_DELETE(self): self.handle_any('DELETE')

# ---------- respaldos automáticos ----------
def backup_once():
    d = os.path.join(DATA, 'respaldos')
    os.makedirs(d, exist_ok=True)
    name = os.path.join(d, 'rumbo-%s.db' % datetime.date.today().isoformat())
    if not os.path.exists(name):
        src = db(); dst = sqlite3.connect(name)
        src.backup(dst); dst.close(); src.close()
        try: os.chmod(name, 0o600)
        except OSError: pass
        sys.stderr.write('Respaldo creado: %s\n' % name)
    files = sorted(f for f in os.listdir(d) if f.startswith('rumbo-') and f.endswith('.db'))
    for f in files[:-int(CFG['backup_keep'])]:
        os.remove(os.path.join(d, f))

def backup_loop():
    while True:
        try: backup_once()
        except Exception as e: sys.stderr.write('Error de respaldo: %r\n' % (e,))
        time.sleep(3 * 3600)

def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]; s.close(); return ip
    except Exception:
        return '127.0.0.1'

def main():
    init_db()
    if '--reset-password' in sys.argv:
        i = sys.argv.index('--reset-password'); email, pw = sys.argv[i + 1].lower(), sys.argv[i + 2]
        c = db(); r = c.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone()
        if not r: sys.exit('No existe ese usuario.')
        salt = secrets.token_hex(16)
        c.execute('UPDATE users SET salt=?, pass_hash=? WHERE id=?', (salt, hash_pw(pw, salt), r['id']))
        c.execute('DELETE FROM sessions WHERE user_id=?', (r['id'],)); c.commit(); print('Clave actualizada.'); return
    if '--set-mail' in sys.argv:
        i = sys.argv.index('--set-mail'); host, port, sec, user, frm = sys.argv[i + 1:i + 6]
        pw = sys.stdin.read()
        c = db(); save_smtp(c, {'enabled': True, 'host': host, 'port': int(port), 'security': sec,
                                'user': user, 'password': pw, 'from': frm}); c.commit(); c.close()
        print('Correo configurado.'); return
    if '--diag-mail' in sys.argv:
        for n, ok, d in smtp_diag(smtp_cfg()):
            print(('  OK    ' if ok else '  FALLA ') + n + (' → ' + d if d else ''))
        return
    if '--test-mail' in sys.argv:
        dest = sys.argv[sys.argv.index('--test-mail') + 1]
        try:
            send_mail(dest, 'Prueba de correo (SurAgil.pm)', 'Si lees esto, SurAgil.pm ya puede enviar invitaciones por correo.', strict=True)
            print('Correo de prueba enviado a %s.' % dest)
        except Exception as e:
            sys.exit(mail_error_text(e))
        return
    if '--info' in sys.argv:
        c = db()
        print('Versión del programa : ' + VERSION)
        print('Carpeta de datos     : ' + DATA)
        print('Base de datos        : %s (%d bytes)' % (DB_PATH, os.path.getsize(DB_PATH)))
        for t in ('users', 'projects', 'tasks'):
            print('%-21s: %d' % (t, c.execute('SELECT COUNT(*) n FROM ' + t).fetchone()['n']))
        return
    if '--list-users' in sys.argv:
        for r in db().execute('SELECT email,name,is_admin FROM users'):
            print(('[admin] ' if r['is_admin'] else '        ') + r['email'] + '  ' + r['name'])
        return
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=mail_worker, daemon=True).start()
    srv = ThreadingHTTPServer((CFG['host'], int(CFG['port'])), Handler)
    srv.daemon_threads = True
    if CFG['base_url']:
        print('SurAgil.pm %s listo en %s (puerto interno %s)' % (VERSION, CFG['base_url'], CFG['port']))
    else:
        print('SurAgil.pm listo.\n  En este equipo:  http://localhost:%s\n  En la red local: http://%s:%s' % (CFG['port'], lan_ip(), CFG['port']))
    if CFG['open_registration'] and not CFG['admin_emails']:
        print('  AVISO: registro abierto sin ADMIN_EMAILS; la primera cuenta creada será administradora.')
    print('  Datos: %s' % DATA)
    try: srv.serve_forever()
    except KeyboardInterrupt: print('\nCerrado.')

if __name__ == '__main__':
    main()
