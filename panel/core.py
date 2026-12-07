"""Панель управления папками Claude: данные, список мест запуска, запуск. Окно — tui.py.

c                 шаг 1: выбрать проект (fzf) → шаг 2: выбрать действие словами
c --list          таблица мест запуска текстом, без интерфейса
c --dry PATH [continue|new|resume] [имя]   показать команду запуска, не запуская
c --preview PATH  правая панель (служебное)

Шаг 1: проекты по сегментам, у каждого описание, число сессий, дата последней, статус живых.
Шаг 2: «Продолжить последнюю», «Новая сессия» (спросит имя), «Старые сессии», части проекта
(рабочие копии .claude/worktrees/* и подпапки со своим CLAUDE.md), «Назад».

Список строится из дерева ~/claude без конфига; описания из таблиц «| папка | что | где |»
в CLAUDE.md родителя. Внутри уже открытой сессии тот же переезд делает /cd <путь>.

Claude запускается внутри zellij (если есть ~/.local/bin/zellij): тогда в окно может печатать пульт агентов
с телефона. Снаружи всё как раньше. C_PLAIN=1 c — запуск без zellij.
"""
import dataclasses, glob, json, os, re, shutil, signal, subprocess, sys, threading, time

H = os.path.expanduser('~')
ROOT = os.environ.get('C_ROOT', H + '/claude')
PROJECTS = H + '/.claude/projects'
ZELLIJ = os.environ.get('C_ZELLIJ', H + '/.local/bin/zellij')
ZDIR = H + '/.cache/claude-panel'   # описания окон zellij на время запуска
ZSOCK = f'/tmp/zellij-{os.getuid()}'   # папка сокетов zellij: здесь окна открывают и ищут пульт, `cz` и панель
SKIP = {'archive', 'node_modules'}
AGENT_WT = re.compile(r'^agent-[0-9a-f]{12,}$')   # служебные копии субагентов

# цвета
DIM, BOLD, RST = '\033[2m', '\033[1m', '\033[0m'
SEG, OK, WAIT, RUN = '\033[36m', '\033[32m', '\033[33m', '\033[34m'


def encode(path):
    """Имя папки стенограмм в ~/.claude/projects для данного cwd."""
    return re.sub(r'[^A-Za-z0-9]', '-', path)


def _clean(cell):
    cell = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', cell)
    return cell.replace('`', '').replace('**', '').strip()


def parse_table(md):
    """{имя папки: (что это, где живёт)} из строк таблиц markdown."""
    out = {}
    for line in md.splitlines():
        if not line.startswith('|') or set(line.replace('|', '').strip()) <= set('-: '):
            continue
        cells = [_clean(x) for x in line.strip().strip('|').split('|')]
        if len(cells) < 2:
            continue
        name = cells[0].rstrip('/').split()[0] if cells[0].strip() else ''
        if not name or name in ('папка', 'бот', 'folder') or '/' in name:
            continue
        out[name] = (cells[1], cells[2] if len(cells) > 2 else '')
    return out


def _table_of(dirpath):
    try:
        with open(os.path.join(dirpath, 'CLAUDE.md'), encoding='utf-8') as fh:
            return parse_table(fh.read())
    except OSError:
        return {}


@dataclasses.dataclass
class Row:
    path: str
    depth: int          # 0 корень, 1 сегмент, 2 проект, 3 часть
    label: str
    what: str = ''
    where: str = ''
    project: str = ''   # имя проекта для имени сессии
    sessions: int = 0
    last: float = 0.0
    live: list = dataclasses.field(default_factory=list)
    active: float = 0.0  # когда здесь последний раз шла работа, см. add_activity
    visitors: list = dataclasses.field(default_factory=list)   # сессии корня и сегментов, работавшие здесь


def _subdirs(d):
    try:
        return sorted(e.name for e in os.scandir(d)
                      if e.is_dir(follow_symlinks=False) and not e.name.startswith('.')
                      and e.name not in SKIP)
    except OSError:
        return []


def _is_part(d):
    return os.path.exists(os.path.join(d, 'CLAUDE.md')) or os.path.exists(os.path.join(d, '.git'))


def discover(root=ROOT):
    rows = [Row(root, 0, os.path.basename(root.rstrip('/')), 'корень: разбор задач, разовое', '', 'root')]
    seg_desc = _table_of(root)
    for seg in _subdirs(root):
        sp = os.path.join(root, seg)
        what, where = seg_desc.get(seg, ('', ''))
        rows.append(Row(sp, 1, seg, what, where, seg))
        proj_desc = _table_of(sp)
        for proj in _subdirs(sp):
            pp = os.path.join(sp, proj)
            what, where = proj_desc.get(proj, ('', ''))
            rows.append(Row(pp, 2, proj, what, where, proj))
            part_desc = _table_of(pp)
            for wt in _subdirs(os.path.join(pp, '.claude', 'worktrees')):
                rows.append(Row(os.path.join(pp, '.claude', 'worktrees', wt), 3, wt,
                                'рабочая копия', '', proj))
            for sub in _subdirs(pp):
                d = os.path.join(pp, sub)
                if _is_part(d):
                    what, where = part_desc.get(sub, ('', ''))
                    rows.append(Row(d, 3, sub, what, where, proj))
    return rows


def visible(r):
    """Третий уровень показываем, если он описан (CLAUDE.md), это рабочая копия или в нём были сессии."""
    if r.depth < 3:
        return True
    if AGENT_WT.match(r.label):
        return False
    return r.sessions > 0 or r.what == 'рабочая копия' or os.path.exists(os.path.join(r.path, 'CLAUDE.md'))


def session_name(row, query):
    base = row.project if row.depth < 3 else f'{row.project} · {row.label}'
    return f'{base} · {query}' if query else base


GENERIC_NAME = re.compile(r'^claude-\d+$')   # так claude agents зовёт сессию без имени


def group_live(agents, blocked=()):
    """{cwd: [живые сессии]} — по одной записи на сессию. Одна сессия бывает открыта в двух
    процессах (фоновая джоба и `claude --resume` в терминале), и claude agents отдаёт обе.
    Фоновая запись главнее в любом порядке: её короткий id нужен для `claude attach`."""
    out, by_id = {}, {}
    for s in agents:
        sid = s.get('sessionId')
        state = s.get('state') or s.get('status') or ''
        e = dict(s, state=state, blocked=sid in blocked or state == 'blocked')
        old = by_id.get(sid) if sid else None
        if old is None:
            if sid:
                by_id[sid] = e
            out.setdefault(s.get('cwd'), []).append(e)
            continue
        old['blocked'] = old['blocked'] or e['blocked']
        if state in ('busy', 'working'):
            old['state'] = state
        if e.get('kind') == 'background' and e.get('id'):
            old['kind'], old['id'] = 'background', e['id']
        if GENERIC_NAME.match(old.get('name') or '') and e.get('name'):
            old['name'] = e['name']
    return out


def procs():
    """{pid: (ppid, команда)} всех процессов — по нему ищем окно zellij живой сессии."""
    try:
        # -ww: строка команды целиком при любой ширине (в канал macOS и так не режет, замер 30.11)
        out = subprocess.run(['ps', '-axwwo', 'pid=,ppid=,command='], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return {}
    table = {}
    for line in out.splitlines():
        p = line.split(None, 2)
        if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
            table[int(p[0])] = (int(p[1]), p[2])
    return table


def _server(cmd):
    """(сервер ли zellij, имя окна) по командной строке процесса. Имя '' — окно с другой папкой сокетов:
    `zellij attach` с нашей папкой его не найдёт."""
    m = re.search(r'zellij --server (/\S*)/([^/]+)$', cmd)
    if not m:
        return False, ''
    return True, m.group(2) if (m.group(1) + '/').startswith(ZSOCK + '/') else ''


def zellij_of(pid, table=None):
    """Имя окна zellij, в котором работает процесс pid, или ''. Claude в окне — потомок
    `zellij --server <ZSOCK>/<версия>/<имя>`: так окна открывают пульт («+ Окно»), `cz` и сама панель."""
    if not pid:
        return ''
    table = procs() if table is None else table
    cur = int(pid)
    for _ in range(4):   # claude бывает запущен через оболочку внутри окна
        cur = table.get(cur, (0, ''))[0]
        if cur <= 1:
            return ''
        found, name = _server(table.get(cur, (0, ''))[1])
        if found:
            return name
    return ''


def window_alive(name, table=None):
    """Работает ли сервер окна. Закрытое окно zellij хранит для воскрешения (EXITED в списке),
    и `zellij attach` подняло бы его с прежней командой — то есть запустило бы второго Claude."""
    table = procs() if table is None else table
    return any(_server(cmd)[1] == name for _, cmd in table.values()) if name else False


def open_action(sid, live, kind='session'):
    """Как открыть сессию: живую фоновую — `claude attach <id>`; идущую в окне zellij (пульт, `cz`, панель) —
    подключиться к окну (`zj:`); открытую в другом терминале — никак (`busy:`): `claude -r` запустил бы
    второй процесс той же сессии; остальные — `claude -r`."""
    s = next((s for s in live if s.get('sessionId') == sid), None)
    if s and s.get('kind') == 'background' and s.get('id'):
        return f'bg:{s["id"]}'
    if s and s.get('kind') == 'interactive':
        z = s['zellij'] if 'zellij' in s else zellij_of(s.get('pid'))
        return f'zj:{z}' if z else f'busy:{sid}'
    return f'{kind}:{sid}'


def mark_windows(live, table=None):
    """Каждой живой интерактивной сессии — имя её окна zellij в поле zellij ('' — обычный терминал).
    Один ps на всё окно панели: карточка сессии перерисовывается на каждое движение по списку."""
    table = procs() if table is None else table
    for ss in live.values():
        for s in ss:
            if s.get('kind') == 'interactive':
                s['zellij'] = zellij_of(s.get('pid'), table)


AGENTS_TIMEOUT = 20   # claude agents --json отвечает за 5–8 с (07.12); на 8 с живые пропадали без ошибки


def add_stats(rows):
    agents = []
    try:
        out = subprocess.run(['claude', 'agents', '--json'], capture_output=True, text=True,
                             timeout=AGENTS_TIMEOUT).stdout
        agents = json.loads(out or '[]')
    except Exception:
        pass
    blocked = set()
    for f in glob.glob(H + '/.claude/jobs/*/state.json'):
        try:
            with open(f) as fh:
                s = json.load(fh)
            if s.get('state') == 'blocked':
                blocked.add(s.get('sessionId'))
        except Exception:
            pass
    live = group_live(agents, blocked)
    mark_windows(live)
    for r in rows:
        stamps = [m for m in map(_mtime, glob.glob(os.path.join(PROJECTS, encode(r.path), '*.jsonl'))) if m]
        r.sessions = len(stamps)
        r.last = max(stamps, default=0.0)
        r.live = live.get(r.path, [])
    return rows


def title_of(dirpath, fallback=''):
    """Заголовок `# …` из CLAUDE.md папки, иначе fallback или имя папки (имена разделов в пульте агентов)."""
    try:
        with open(os.path.join(dirpath, 'CLAUDE.md'), encoding='utf-8', errors='ignore') as fh:
            for line in fh:
                if line.startswith('# '):
                    return line[2:].strip()
    except OSError:
        pass
    return fallback or os.path.basename(dirpath.rstrip('/'))


def session_info(path, n=6, projects=None):
    """[(id, подпись, когда)] последних n сессий папки для пульта агентов: имя сессии, иначе первый запрос
    (у продолжения после предела контекста — последний), иначе «без имени»."""
    out = []
    for f in folder_sessions(path, n, projects):
        try:
            b = session_brief(f)
        except OSError:
            continue
        first = b['last_user'] if b['first'] == CONTINUED else b['first']
        out.append((b['id'], b['title'] or _cut(_line1(first), 90) or 'без имени', _ago(b['last'])))
    return out


def session_names(path, n=6):
    """Имена последних сессий папки, свежие первыми; у безымянной — начало первого запроса."""
    names = []
    for f in folder_sessions(path, n):
        try:
            b = session_brief(f)
        except OSError:
            continue
        names.append(b['title'] or _cut(b['first'].split('\n')[0], 50) or 'без имени')
    return names


# ---------- что внутри сессии ----------
# Стенограммы бывают по 90 МБ: название и первый запрос берём из начала и хвоста файла,
# последний обмен — из хвоста, «где работала» — проходом по сырым байтам кусками. Кэш — по mtime.

HEAD, TAIL, HEAD_MAX, TAIL_MAX, CHUNK = 256 * 1024, 64 * 1024, 2 * 1024 * 1024, 8 * 1024 * 1024, 4 * 1024 * 1024
FIRST_MAX = 8 * 1024 * 1024   # третье окно: сводка продолжения бывает на ~4 МБ (1 файл из 1000)
CONTINUED = 'продолжение прошлой сессии: та упёрлась в предел контекста'
CONTINUATION = 'This session is being continued'
SKIP_PROMPT = ('<command-', '<local-command', '<task-notification', '<system-reminder', '<bash-',
               '<user-prompt-submit-hook', 'Caveat:', '[Request interrupted', CONTINUATION)
_TITLE = re.compile(rb'"customTitle":\s*"((?:[^"\\]|\\.)*)"')
_AGENT = re.compile(rb'"agentName":\s*"((?:[^"\\]|\\.)*)"')
_TS = re.compile(rb'"timestamp":\s*"([^"]+)"')
_CWD = re.compile(rb'"cwd":\s*"((?:[^"\\]|\\.)*)"')
_USER = re.compile(rb'"type":\s*"user"')
_cache, _locks, _guard = {}, {}, threading.Lock()


def _user_body(d):
    if d.get('type') != 'user' or d.get('isMeta') or d.get('isSidechain'):
        return ''
    body = (d.get('message') or {}).get('content')
    if isinstance(body, list):
        body = '\n'.join(p.get('text', '') for p in body if isinstance(p, dict) and p.get('type') == 'text')
    return re.sub(r'</?pasted_content[^>]*>', '', body).strip() if isinstance(body, str) else ''


def user_text(d):
    """Реплика человека из строки стенограммы; служебное (команды, уведомления, сводки) — ''."""
    t = _user_body(d)
    return '' if not t or t.startswith(SKIP_PROMPT) else t


def _answer_text(d):
    if d.get('type') != 'assistant' or d.get('isSidechain'):
        return ''
    body = (d.get('message') or {}).get('content') or []
    return '\n'.join(p.get('text', '') for p in body if isinstance(p, dict) and p.get('type') == 'text').strip()


def _failure(d, text):
    """Вид обрыва, если запись — сообщение об ошибке API; иначе ''. Старые стенограммы без флага — по тексту."""
    if d.get('type') != 'assistant' or not (d.get('isApiErrorMessage') or text.startswith(('API Error', 'Please run /login'))):
        return ''
    code = str(d.get('error') or '')
    if code == 'rate_limit':
        return 'лимит'
    if code.startswith(('authentication', 'oauth')) or (not code and any(k in text for k in ('/login', '401', '403', 'OAuth'))):
        return 'ошибка входа'
    return 'ошибка API'


def _read(f, start, size):
    with open(f, 'rb') as fh:
        fh.seek(start)
        return fh.read(size)


def _records(blob, cut_first, only=None):
    """Строки-объекты JSONL из окна файла; обрезанные края окна пропускаются. only — сырой фильтр до разбора."""
    lines = blob.split(b'\n')
    if cut_first:
        lines = lines[1:]
    for line in lines:
        if not line.strip() or (only is not None and not only.search(line)):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            yield d


def _unq(raw):
    try:
        return json.loads(b'"' + raw + b'"')
    except ValueError:
        return raw.decode('utf-8', 'ignore')


def _epoch(iso):
    import datetime
    try:
        return datetime.datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0.0


def _mtime(f):
    try:
        return os.path.getmtime(f)
    except OSError:              # стенограмму удалили между glob и stat
        return 0.0


def _cached(kind, f, build):
    """Один результат на файл и вид, пересчёт при изменении файла. Параллельные запросы одного
    файла (список и выбранная сессия) ждут один расчёт, а не читают файл дважды."""
    with _guard:
        lock = _locks.setdefault((kind, f), threading.Lock())
    with lock:
        st = os.stat(f)
        hit = _cache.get((kind, f))
        if hit is None or hit[0] != (st.st_mtime, st.st_size):
            hit = ((st.st_mtime, st.st_size), build(st))
            _cache[(kind, f)] = hit
        return hit[1]


def folder_sessions(path, limit=None, projects=None):
    """Файлы стенограмм сессий, запущенных из этой папки, свежие первыми."""
    stamped = [(m, f) for f in glob.glob(os.path.join(projects or PROJECTS, encode(path), '*.jsonl'))
               for m in [_mtime(f)] if m]
    files = [f for _, f in sorted(stamped, reverse=True)]
    return files[:limit] if limit else files


def _first_prompt(blob):
    """Первый запрос человека; если раньше него идёт сводка продолжения — CONTINUED."""
    for d in _records(blob, False, _USER):
        if user_text(d):
            return user_text(d)
        if _user_body(d).startswith(CONTINUATION):
            return CONTINUED
    return ''


def _last_prompt(blob, cut_first):
    texts = [t for t in map(user_text, _records(blob, cut_first, _USER)) if t]
    return texts[-1] if texts else ''


def session_brief(f):
    """{id, file, title, first, last_user, auto, started, last}: название, первый и последний запрос (последний —
    из уже прочитанного хвоста, нет его там — ''), запущена ли без человека, начало и последняя запись."""
    def build(st):
        head = _read(f, 0, HEAD)
        tail = _read(f, max(0, st.st_size - TAIL), TAIL) if st.st_size > HEAD else b''
        titles = _TITLE.findall(tail) or _TITLE.findall(head) or _AGENT.findall(tail) or _AGENT.findall(head)
        first, seen = _first_prompt(head), HEAD
        for span in (HEAD_MAX, FIRST_MAX):     # дальше читаем, только если предыдущее окно не накрыло файл
            if first or st.st_size <= seen:
                break
            first, seen = _first_prompt(_read(f, 0, span)), span
        ts = _TS.search(head)
        return {'id': os.path.basename(f)[:-6], 'file': f, 'title': _unq(titles[-1]) if titles else '',
                'first': first, 'last_user': _last_prompt(tail or head, bool(tail)), 'auto': bool(_AUTO.search(head)),
                'started': _epoch(ts.group(1).decode()) if ts else 0.0, 'last': st.st_mtime}
    return _cached('brief', f, build)


def _place(cwd, root):
    if cwd == root:
        return '~/claude'
    if cwd.startswith(root + '/'):
        return '/'.join(cwd[len(root) + 1:].split('/')[:2])
    return cwd.replace(H, '~')


def _count_cwd(fh, root, counts, tail=False):
    """Добавляет в counts {место: число записей} по полям cwd от текущей позиции до конца файла, кусками
    по CHUNK. Возвращает позицию после последней целой строки; tail — посчитать и недописанную последнюю."""
    pos, carry = fh.tell(), b''
    while True:
        chunk = fh.read(CHUNK)
        blob = carry + chunk
        cut = len(blob) if not chunk else blob.rfind(b'\n') + 1   # недописанная строка — в следующий кусок
        carry, blob = blob[cut:], blob[:cut]
        if chunk or tail:
            for raw in _CWD.findall(blob):
                p = _place(_unq(raw), root)
                counts[p] = counts.get(p, 0) + 1
        if not chunk:
            return pos
        pos += len(blob)


def _share(counts):
    """[(место, доля %)] от 3%, крупные первыми."""
    total = sum(counts.values()) or 1
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    return [(p, round(100 * n / total)) for p, n in ranked if 100 * n / total >= 3]


def _places(f, root):
    """[(проект, доля %)] по полям cwd, не больше трёх."""
    counts = {}
    with open(f, 'rb') as fh:
        _count_cwd(fh, root, counts, tail=True)
    return _share(counts)[:3]


# ---------- где недавно шла работа ----------

FRESH_DAYS = 14                          # папка наверху дерева, если работа в ней шла за столько дней
PLACES_CACHE = ZDIR + '/places.json'
VISIT_SHARE = 10                         # с какой доли cwd сессия из корня считается работой над папкой
_AUTO = re.compile(rb'"entrypoint":\s*"sdk-')    # claude -p: ежедневный прогон или задача пульта


def _grown(f, root, old):
    """{pos, counts, auto}: места сессии и запущена ли она без человека. Стенограммы только дописываются,
    поэтому из прошлого прохода old берём счётчики и дочитываем новый хвост; файл стал короче или кэш
    испорчен — считаем с нуля."""
    with open(f, 'rb') as fh:
        size = os.fstat(fh.fileno()).st_size
        try:
            pos, counts, auto = int(old['pos']), {str(k): int(v) for k, v in old['counts'].items()}, bool(old['auto'])
            if not 0 <= pos <= size:
                raise ValueError
        except Exception:
            pos, counts, auto = 0, {}, bool(_AUTO.search(fh.read(HEAD)))
        fh.seek(pos)
        return {'pos': _count_cwd(fh, root, counts), 'counts': counts, 'auto': auto}


def _load_places(cache, root):
    try:
        with open(cache, encoding='utf-8') as fh:
            d = json.load(fh)
        return d['files'] if d.get('root') == root and isinstance(d.get('files'), dict) else {}
    except Exception:
        return {}


def _save_places(cache, root, files):
    try:
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        tmp = f'{cache}.{os.getpid()}'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump({'root': root, 'files': files}, fh, ensure_ascii=False)
        os.replace(tmp, cache)
    except OSError:
        pass


def add_activity(rows, now=None, projects=None, cache=PLACES_CACHE):
    """Row.active — когда в папке последний раз шла работа: её сессии и сессии её частей, живая сессия
    (значит, сейчас), а ещё сессии из корня и сегментов, которые уходили в неё работать (поля cwd,
    доля от 3%). Дата такой работы — последняя запись сессии, а не момент захода в папку. Сессии без
    человека (claude -p) в чужие папки не засчитываются: иначе ежедневная проверка сайтов поднимала бы
    наверх всё, что проверила. Из корня и сегментов смотрим только сессии моложе FRESH_DAYS, их
    счётчики мест держит кэш в ~/.cache. Попутно Row.visitors — такие сессии с долей от VISIT_SHARE%,
    свежие первыми: их окно показывает в работе над папкой."""
    now = now or time.time()
    root = rows[0].path
    by_path = {r.path: r for r in rows}
    for r in rows:
        r.active, r.visitors = max(r.last, now if r.live else 0.0), []
    for r in rows:
        up = by_path.get(os.path.dirname(r.path.replace('/.claude/worktrees', ''))) if r.depth == 3 else None
        if up is not None:
            up.active = max(up.active, r.active)
    memo, seen = _load_places(cache, root), {}
    for r in rows:
        if r.depth > 1:
            continue
        for f in folder_sessions(r.path, projects=projects):
            m = _mtime(f)
            if now - m > FRESH_DAYS * 86400:
                break                                       # дальше только старее
            try:
                seen[f] = _grown(f, root, memo.get(f))
            except OSError:
                continue
            if seen[f]['auto']:
                continue
            for p, share in _share(seen[f]['counts']):
                to = by_path.get(root if p == '~/claude' else os.path.join(root, p))
                if to is not None:
                    to.active = max(to.active, m)
                    if share >= VISIT_SHARE and to is not r:
                        to.visitors.append(f)
    _save_places(cache, root, seen)
    for r in rows:
        r.visitors.sort(key=_mtime, reverse=True)
    return rows


def is_fresh(r, now=None):
    return (now or time.time()) - r.active < FRESH_DAYS * 86400


# ---------- общий список сессий и поиск ----------

def _line1(s):
    return ' '.join(s.split('\n')[0].split())


def display_name(b, row):
    """Подпись сессии в общем списке. Название без приписки «<проект> · »; пустое или повторяющее имя
    папки («nicky», «nicky (2)») — первая строка первого запроса; у продолжения после предела контекста
    первый запрос служебный — тогда последний запрос."""
    t = ' '.join(b['title'].split())
    names = list(dict.fromkeys(x for x in (row.project, row.label) if x))   # проект, потом часть — как в session_name
    for p in names:
        if t.startswith(p + ' · '):
            t = t[len(p) + 3:]
    if t and not re.fullmatch('(%s)( \\(\\d+\\))?' % '|'.join(map(re.escape, names)), t):
        return t
    if b['first'] == CONTINUED:
        return _line1(b['last_user']) or 'продолжение прошлой сессии'
    return _line1(b['first']) or _line1(b['last_user']) or 'без имени'


def all_sessions(rows, projects=None):
    """[{brief, row, name, live}] — сессии всех папок rows, row — папка запуска (из неё их и открывать).
    Без служебных копий субагентов и без прогонов без человека, кроме ждущих ответа. Ждущие ответа
    первыми, дальше свежие выше."""
    out = []
    # живые сгруппированы по cwd из claude agents; совпадает ли он всегда с папкой запуска, не проверено
    # (на замере 11.11 совпал) — ищем по всем папкам, так «открыта в другом терминале» не потеряется
    live = {s.get('sessionId'): s for r in rows for s in r.live if s.get('sessionId')}
    for r in rows:
        if not visible(r):
            continue
        for f in folder_sessions(r.path, projects=projects):
            try:
                b = session_brief(f)
            except OSError:
                continue
            s = live.get(b['id'])
            if b['auto'] and not (s and s.get('blocked')):
                continue
            out.append({'brief': b, 'row': r, 'name': display_name(b, r), 'live': s})
    out.sort(key=lambda i: (not (i['live'] or {}).get('blocked'), -i['brief']['last']))
    return out


def _words(q):
    return q.lower().replace('ё', 'е').split()


def _has(words, *texts):
    hay = ' '.join(texts).lower().replace('ё', 'е')
    return all(w in hay for w in words)


SEG_NAMES = {'kvant-lab': 'KVANT LAB', 'clients': 'Клиенты', 'infra': 'Инфра', 'personal': 'Личное',
             'work': 'Разовые задачи', 'claude-settings': 'Настройки Claude'}   # так разделы подписаны в окне


def find_sessions(items, query):
    """Сессии, где все слова запроса (регистр и ё не важны) есть в имени, названии, первом или последнем
    запросе либо в имени папки запуска; описание папки — только у проектов и частей: описание раздела
    перечисляет все его проекты, и «лид» находил бы всё, что запущено из раздела. Пустой запрос — все."""
    words = _words(query)
    return [i for i in items if _has(words, i['name'], i['brief']['title'], i['brief']['first'], i['brief']['last_user'],
                                     i['row'].label, SEG_NAMES.get(i['row'].label, ''),
                                     i['row'].what if i['row'].depth >= 2 else '')]


def find_folders(rows, query, limit=5):
    """Папки (разделы, проекты, части без копий субагентов), где все слова запроса есть в имени или
    описании (у раздела — только в имени, см. find_sessions); свежие первыми. Пустой запрос — ничего."""
    words = _words(query)
    if not words:
        return []
    hit = [r for r in rows if r.depth >= 1 and visible(r)
           and _has(words, r.label, SEG_NAMES.get(r.label, ''), r.what if r.depth >= 2 else '')]
    return sorted(hit, key=lambda r: -r.active)[:limit]


def session_detail(f, root=ROOT):
    """{last_user, last_answer, error, branch, places}: чем сессия закончилась и в каких проектах шла работа."""
    def build(st):
        size, span = st.st_size, 256 * 1024
        while True:
            recs = list(_records(_read(f, max(0, size - span), span), size > span))
            last_user = last_answer = branch = failure = ''
            iu = ib = ie = -1          # ib — последнее действие Claude: текст или вызов инструмента
            for i, d in enumerate(recs):
                t = user_text(d)
                if t:
                    iu, last_user = i, t
                a = _answer_text(d)
                kind = _failure(d, a)
                if kind:
                    ie, failure = i, kind
                elif d.get('type') == 'assistant' and not d.get('isSidechain'):
                    ib, last_answer = i, a or last_answer
                branch = d.get('gitBranch') or branch
            if last_user or span >= size or span >= TAIL_MAX:
                break
            span = min(span * 4, TAIL_MAX)
        error = failure if ie > max(ib, iu) else 'без ответа' if iu > ib else ''
        return {'last_user': last_user, 'last_answer': last_answer, 'error': error, 'branch': branch,
                'places': _places(f, root)}
    return _cached('detail', f, build)

def when(ts, now=None):
    """«сегодня 09:05», «вчера 21:26», «03.10 16:18»."""
    if not ts:
        return ''
    now = now or time.time()
    lt = time.localtime(ts)
    if lt[:3] == time.localtime(now)[:3]:
        day = 'сегодня'
    elif lt[:3] == time.localtime(now - 86400)[:3]:
        day = 'вчера'
    else:
        day = time.strftime('%d.%m', lt)
    return f'{day} {time.strftime("%H:%M", lt)}'


def _ago(ts):
    if not ts:
        return ''
    d = (time.time() - ts) / 86400
    if d < 1:
        return 'сегодня'
    if d < 2:
        return 'вчера'
    return time.strftime('%d.%m', time.localtime(ts))


def _cut(s, n):
    return s if len(s) <= n else s[:n - 1] + '…'


def _status(r):
    if not r.live:
        return ''
    if any(s['blocked'] for s in r.live):
        return 'ЖДЁТ'
    if any(s.get('state') in ('busy', 'working') for s in r.live):
        return 'работает'
    return 'живая'


def _status_c(r):
    s = _status(r)
    return {'ЖДЁТ': WAIT + BOLD, 'работает': RUN, 'живая': OK}.get(s, '') + s + (RST if s else '')


def _sess(r):
    if not r.sessions:
        return ''
    return f'{r.sessions} сесс. · {_ago(r.last)}'


# ---------- шаг 1: проекты ----------

def place_lines(rows):
    """Строки шага 1: путь \\t видимая строка. Сегменты как заголовки, проекты под ними."""
    lines = []
    for r in rows:
        if r.depth == 3:
            continue
        if r.depth == 0:
            vis = f'{BOLD}{_cut("~/claude", 26):<26}{RST} {DIM}{_cut(r.what, 40):<40}{RST} {_sess(r):<20} {_status_c(r)}'
        elif r.depth == 1:
            vis = f'{SEG}{BOLD}{_cut(r.label + "/", 26):<26}{RST} {DIM}{_cut(r.what, 40):<40}{RST} {_sess(r):<20} {_status_c(r)}'
        else:
            dim = DIM if not (r.what or r.sessions) else ''
            vis = f'  {dim}{_cut(r.label, 24):<24}{RST} {_cut(r.what, 40):<40} {_sess(r):<20} {_status_c(r)}'
        lines.append(f'{r.path}\t{vis}')
    return lines


def plain(lines):
    return [re.sub(r'\033\[[0-9;]*m', '', l.split('\t', 1)[1]) for l in lines]


# ---------- шаг 2: действия ----------

def menu_items(row, rows):
    """[(код, видимая строка)] для выбранного места."""
    items = []
    if row.sessions:
        last = session_names(row.path, 1)
        items.append(('continue', f'▶  Продолжить последнюю сессию  {DIM}«{last[0] if last else ""}», {_ago(row.last)}{RST}'))
    items.append(('new', '✚  Новая сессия  ' + DIM + '(спрошу имя)' + RST))
    if row.sessions:
        items.append(('resume', f'↺  Старые сессии этой папки  {DIM}({row.sessions}){RST}'))
    for s in row.live:
        tag = 'ждёт ответа' if s['blocked'] else (s.get('state') or '')
        items.append((open_action(s.get('sessionId'), row.live, 'attach'), f'⟲  Подключиться к живой: {s.get("name")}  {DIM}{tag}{RST}'))
    parts = [p for p in rows if p.depth == row.depth + 1 and p.path.startswith(row.path + '/') and visible(p)]
    if parts:
        items.append(('sep', DIM + '── ' + ('части' if row.depth >= 2 else 'внутри') + ' ──' + RST))
        for p in parts:
            items.append((f'go:{p.path}', f'   {_cut(p.label, 24):<24} {DIM}{_cut(p.what, 36):<36}{RST} {_sess(p):<20} {_status_c(p)}'))
    items.append(('back', DIM + '←  Назад' + RST))
    return items


def preview(path):
    rows = {r.path: r for r in add_stats([r for r in discover() if r.path == path])}
    r = rows.get(path)
    print(BOLD + path.replace(H, '~') + RST)
    if r and r.what:
        print(r.what)
    if r and r.where:
        print('где живёт:', r.where)
    print(f'сессий: {r.sessions if r else 0}' + (f', последняя {_ago(r.last)}' if r and r.last else ''))
    for s in (r.live if r else []):
        print(f'  живая: {s.get("name")} [{"ждёт ответа" if s["blocked"] else s.get("state")}]')
    names = session_names(path)
    if names:
        print('\nпоследние сессии:')
        for n in names:
            print('  ', n)
    print(f'\n{DIM}в открытой сессии: /cd {path}{RST}')
    md = os.path.join(path, 'CLAUDE.md')
    if os.path.exists(md):
        print('\n--- CLAUDE.md ---')
        with open(md, encoding='utf-8', errors='ignore') as fh:
            for i, line in enumerate(fh):
                if i >= 20:
                    break
                print(line.rstrip()[:110])


def fzf(lines, prompt, header, query='', preview=True, height='80%'):
    """Возвращает путь/код первой колонки выбранной строки или ''."""
    me = os.path.abspath(__file__)
    args = ['fzf', '--delimiter=\t', '--with-nth=2', '--ansi', '--no-sort', '--layout=reverse',
            f'--height={height}', '--border=rounded', '--info=hidden', '--cycle',
            f'--prompt={prompt}', f'--header={header}', '--color=header:italic:dim,prompt:bold']
    if preview:
        args += ['--preview', f'python3 {me} --preview {{1}}', '--preview-window=right,42%,wrap,border-left']
    if query:
        args += ['--select-1', '--query', query]
    r = subprocess.run(args, input='\n'.join(lines), text=True, capture_output=True)
    return r.stdout.strip().split('\t', 1)[0] if r.returncode == 0 and r.stdout.strip() else ''


def launch(row, action, name=''):
    os.chdir(row.path)
    if action == 'resume':
        args = ['claude', '-r']
    elif action.startswith('busy:'):
        print('Эта сессия уже открыта в другом терминале — переключитесь туда.', file=sys.stderr)
        return
    elif action.startswith('zj:'):
        return attach_window(action[3:])
    elif action.startswith('bg:'):
        args = ['claude', 'attach', action[3:]]
    elif action.startswith(('attach:', 'session:')):
        args = ['claude', '-r', action.split(':', 1)[1]]
    elif action == 'new':
        args = ['claude', '-n', name or session_name(row, '')]
    else:
        args = ['claude', '-c'] if row.sessions else ['claude', '-n', session_name(row, '')]
    print(f'{DIM}→ {row.path.replace(H, "~")}  claude {" ".join(args[1:])}{RST}', file=sys.stderr)
    if os.environ.get('C_DRY'):
        return
    if os.access(ZELLIJ, os.X_OK) and not os.environ.get('C_PLAIN') and not os.environ.get('ZELLIJ'):
        return in_zellij(row, args)
    os.execvp('claude', args)


def attach_window(name):
    """Подключиться к окну zellij, где эта сессия уже идёт. Окно чужое (его мог открыть пульт), поэтому
    при выходе его не закрываем: Ctrl+G, Ctrl+O, d или закрытый Terminal — Claude работает дальше.
    Исключение — окно, открытое панелью в другом терминале: закрытие того терминала закрывает окно (in_zellij)."""
    if not os.access(ZELLIJ, os.X_OK):
        print(f'Эта сессия идёт в окне zellij «{name}», а zellij не найден в {ZELLIJ}.', file=sys.stderr)
        return
    if os.environ.get('ZELLIJ'):
        print(f'Эта сессия идёт в окне zellij «{name}», а вы уже внутри zellij. '
              f'Отсоединитесь (Ctrl+G, Ctrl+O, d) и наберите: cz "{name}"', file=sys.stderr)
        return
    if not window_alive(name):
        print(f'Окно zellij «{name}» уже закрыто: сессия в нём завершилась. Запустите c заново.', file=sys.stderr)
        return
    print(f'{DIM}→ окно «{name}»: zellij attach. Выйти, не останавливая Claude: Ctrl+G, затем Ctrl+O, d{RST}',
          file=sys.stderr)
    if os.environ.get('C_DRY'):
        return
    os.execve(ZELLIJ, [ZELLIJ, 'attach', name], dict(os.environ, ZELLIJ_SOCKET_DIR=ZSOCK))


def in_zellij(row, args):
    """Claude в окне zellij: в такое окно может печатать пульт агентов с телефона (agentic-os, вкладка «Окна»).
    Снаружи всё как раньше: /exit закрывает окно, закрытый Terminal завершает Claude. Сам zellij на закрытие
    окна (SIGHUP) оставляет сессию в фоне — её закрываем здесь. C_PLAIN=1 c — запуск без zellij."""
    env = dict(os.environ, ZELLIJ_SOCKET_DIR=ZSOCK)   # там окна ищет пульт
    base = re.sub(r'[\x00-\x1f/\\"|]', ' ', session_name(row, '')).strip()[:24] or 'claude'  # сокет macOS ≤ 104 байт
    try:
        have = set(subprocess.run([ZELLIJ, 'list-sessions', '-s', '-n'], env=env, capture_output=True,
                                  text=True, timeout=5).stdout.split('\n'))
    except Exception:
        have = set()
    name, n = base, 1
    while name in have:
        n += 1
        name = f'{base} {n}'
    os.makedirs(ZDIR, exist_ok=True)
    lay = os.path.join(ZDIR, f'{os.getpid()}.kdl')
    q = lambda v: json.dumps(v, ensure_ascii=False)
    with open(lay, 'w') as f:   # zellij 0.45: при закрытии по /exit окно исчезает только с close_on_exit из описания
        f.write('layout {\n    cwd %s\n    pane command=%s close_on_exit=true {\n        args %s\n    }\n}\n'
                % (q(row.path), q(shutil.which('claude') or 'claude'), ' '.join(q(a) for a in args[1:])))

    def close(*_):
        subprocess.run([ZELLIJ, 'kill-session', name], env=env, capture_output=True, timeout=10)
        done()
        os._exit(0)

    def done():
        try:
            os.remove(lay)
        except OSError:
            pass
    signal.signal(signal.SIGHUP, close)
    r = subprocess.run([ZELLIJ, '-s', name, '-n', lay], env=env)
    done()
    if r.returncode < 0:   # окно убито сигналом: сессию в фоне не оставляем
        close()


def ask_name(row):
    base = session_name(row, '')
    try:
        extra = input(f'Имя сессии: {base} · ').strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return f'{base} · {extra}' if extra else base


def main(argv):
    if '--preview' in argv:
        return preview(argv[argv.index('--preview') + 1])
    rows = add_stats(discover())
    if '--list' in argv:
        print('\n'.join(plain(place_lines(rows))))
        return
    if '--dry' in argv:
        i = argv.index('--dry')
        row = next(r for r in rows if r.path == os.path.abspath(argv[i + 1]))
        os.environ['C_DRY'] = '1'
        return launch(row, argv[i + 2] if len(argv) > i + 2 else 'continue', argv[i + 3] if len(argv) > i + 3 else '')

    q1, q2 = os.environ.get('C_QUERY', ''), os.environ.get('C_QUERY2', '')
    path = fzf(place_lines(rows), 'Куда? › ', '↑↓ выбрать · набери часть названия · Enter · Esc выход', q1)
    while path:
        row = next(r for r in rows if r.path == path)
        items = menu_items(row, rows)
        title = row.path.replace(H, '~') + (f'  —  {row.what}' if row.what else '')
        code = fzf([f'{c}\t{v}' for c, v in items], f'{row.label} › ', title, q2, preview=False,
                   height=str(min(len(items) + 4, 20)))
        if not code or code == 'back':
            path = '' if (not code and q1) else fzf(place_lines(rows), 'Куда? › ', '↑↓ выбрать · Enter · Esc выход')
            continue
        if code == 'sep':
            continue
        if code.startswith('go:'):
            path = code[3:]
            continue
        name = ''
        if code == 'new':
            name = ask_name(row) if not os.environ.get('C_DRY') else ''
            if name is None:
                continue
        return launch(row, code, name)


if __name__ == '__main__':
    main(sys.argv[1:])
