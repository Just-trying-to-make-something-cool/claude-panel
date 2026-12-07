"""Тесты ядра: python3 -m unittest discover tests"""
import os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from panel import core as c  # noqa: E402

ZS = f'/tmp/zellij-{os.getuid()}/contract_version_1/'
PROCS = {   # {pid: (ppid, команда)} как из ps: окна zellij, обычный терминал, zellij с чужой папкой сокетов
    10: (1, '/Users/x/.local/bin/zellij --server ' + ZS + 'autovoronka · prod'),
    11: (10, '/opt/homebrew/bin/claude --session-id 43db --settings /x.json'),
    20: (1, '/Users/x/.local/bin/zellij --server ' + ZS + 'kvant-lab 19'),
    21: (20, '/bin/zsh -l'),
    22: (21, 'claude -n kvant-lab'),
    30: (1, '/Applications/cmux.app/Contents/MacOS/cmux'),
    31: (30, '/opt/homebrew/bin/claude'),
    40: (1, 'zellij --server /var/folders/ab/T/zellij-501/contract_version_1/чужое'),
    41: (40, 'claude'),
}


class Encode(unittest.TestCase):
    def test_path_to_projects_dir(self):
        self.assertEqual(c.encode('/Users/albert/claude/kvant-lab/takt'),
                         '-Users-albert-claude-kvant-lab-takt')

    def test_dot_becomes_dash_too(self):
        self.assertEqual(
            c.encode('/Users/albert/claude/kvant-lab/autovoronka/.claude/worktrees/prod'),
            '-Users-albert-claude-kvant-lab-autovoronka--claude-worktrees-prod')


class Table(unittest.TestCase):
    md = """# X
| папка | что это | где живёт |
|---|---|---|
| `takt/` | таск-менеджер на двоих | VPS, https://takt.ipeffer.online |
| `bots/` | Секретарь, Хомяк, Эскиз | VPS, `/home/agent/<бот>` |
| sova | одностраничник СОВА, статика | Vercel |
| `kvant-lab/` | Студия: `autovoronka/` и `takt/` |
"""

    def test_finds_description_by_folder_name(self):
        t = c.parse_table(self.md)
        self.assertEqual(t['takt'][0], 'таск-менеджер на двоих')
        self.assertEqual(t['takt'][1], 'VPS, https://takt.ipeffer.online')

    def test_strips_backticks_and_slash(self):
        t = c.parse_table(self.md)
        self.assertIn('bots', t)
        self.assertEqual(t['bots'][1], 'VPS, /home/agent/<бот>')

    def test_plain_name_and_two_column_table(self):
        t = c.parse_table(self.md)
        self.assertEqual(t['sova'][0], 'одностраничник СОВА, статика')
        self.assertEqual(t['kvant-lab'], ('Студия: autovoronka/ и takt/', ''))


class Discover(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        mk = lambda *p: os.makedirs(os.path.join(self.root, *p), exist_ok=True)
        mk('kvant-lab', 'takt')
        mk('kvant-lab', 'autovoronka', '.claude', 'worktrees', 'prod')
        mk('kvant-lab', 'bots', 'sekretar')
        mk('kvant-lab', 'bots', 'homyak', '.git')
        mk('clients', 'sova')
        mk('archive', 'old')
        mk('.hidden')
        with open(os.path.join(self.root, "kvant-lab", "CLAUDE.md"), "w") as fh: fh.write(
            '| папка | что | где |\n|---|---|---|\n| `takt/` | таск-менеджер | VPS |\n')
        with open(os.path.join(self.root, "kvant-lab", "bots", "sekretar", "CLAUDE.md"), "w") as fh: fh.write("# s\n")

    def paths(self, rows):
        return [os.path.relpath(r.path, self.root) for r in rows]

    def test_levels_root_segments_projects_parts(self):
        rows = c.discover(self.root)
        p = self.paths(rows)
        self.assertEqual(p[0], '.')
        self.assertIn('kvant-lab', p)
        self.assertIn('kvant-lab/takt', p)
        self.assertIn('kvant-lab/autovoronka/.claude/worktrees/prod', p)
        self.assertIn('kvant-lab/bots/sekretar', p)   # есть CLAUDE.md
        self.assertIn('kvant-lab/bots/homyak', p)     # есть .git
        self.assertIn('clients/sova', p)

    def test_skips_archive_hidden_and_plain_subfolders(self):
        p = self.paths(c.discover(self.root))
        self.assertNotIn('archive', p)
        self.assertNotIn('archive/old', p)
        self.assertNotIn('.hidden', p)
        self.assertNotIn('kvant-lab/autovoronka/.claude', p)

    def test_description_and_depth(self):
        rows = {os.path.relpath(r.path, self.root): r for r in c.discover(self.root)}
        self.assertEqual(rows['kvant-lab/takt'].what, 'таск-менеджер')
        self.assertEqual(rows['kvant-lab/takt'].where, 'VPS')
        self.assertEqual(rows['kvant-lab'].depth, 1)
        self.assertEqual(rows['kvant-lab/takt'].depth, 2)
        self.assertEqual(rows['kvant-lab/autovoronka/.claude/worktrees/prod'].depth, 3)
        self.assertEqual(rows['kvant-lab/autovoronka/.claude/worktrees/prod'].label, 'prod')

    def test_visible_filters_third_level_noise(self):
        rows = {os.path.relpath(r.path, self.root): r for r in c.discover(self.root)}
        self.assertTrue(c.visible(rows['kvant-lab/takt']))                                  # проект всегда
        self.assertTrue(c.visible(rows['kvant-lab/autovoronka/.claude/worktrees/prod']))    # рабочая копия
        self.assertTrue(c.visible(rows['kvant-lab/bots/sekretar']))                         # есть CLAUDE.md
        self.assertFalse(c.visible(rows['kvant-lab/bots/homyak']))                          # только .git, сессий нет
        rows['kvant-lab/bots/homyak'].sessions = 2
        self.assertTrue(c.visible(rows['kvant-lab/bots/homyak']))
        agent = c.Row(self.root + '/x/.claude/worktrees/agent-a31d7c8adec9c4246', 3, 'agent-a31d7c8adec9c4246', 'рабочая копия')
        self.assertFalse(c.visible(agent))

    def test_session_name_default(self):
        rows = {os.path.relpath(r.path, self.root): r for r in c.discover(self.root)}
        self.assertEqual(c.session_name(rows['kvant-lab/takt'], ''), 'takt')
        self.assertEqual(c.session_name(rows['kvant-lab/takt'], 'бизнес'), 'takt · бизнес')
        self.assertEqual(c.session_name(rows['kvant-lab/autovoronka/.claude/worktrees/prod'], ''),
                         'autovoronka · prod')


class Menu(unittest.TestCase):
    def setUp(self):
        self.rows = c.discover(Discover.setUp.__globals__ and tempfile.mkdtemp())

    def test_menu_without_sessions_offers_new_and_back_only(self):
        r = c.Row('/x/p', 2, 'p', 'd', '', 'p')
        codes = [k for k, _ in c.menu_items(r, [r])]
        self.assertEqual(codes, ['new', 'back'])

    def test_menu_with_sessions_and_parts(self):
        r = c.Row('/x/p', 2, 'p', 'd', '', 'p', sessions=3, last=1.0)
        part = c.Row('/x/p/.claude/worktrees/prod', 3, 'prod', 'рабочая копия', '', 'p')
        hidden = c.Row('/x/p/.claude/worktrees/agent-a31d7c8adec9c4246', 3, 'agent-a31d7c8adec9c4246', 'рабочая копия', '', 'p')
        codes = [k for k, _ in c.menu_items(r, [r, part, hidden])]
        self.assertEqual(codes, ['continue', 'new', 'resume', 'sep', 'go:/x/p/.claude/worktrees/prod', 'back'])

    def test_live_session_gets_attach_item(self):
        r = c.Row('/x/p', 2, 'p', 'd', '', 'p', live=[{'sessionId': 'abc', 'name': 'n', 'state': 'idle', 'blocked': True}])
        codes = [k for k, _ in c.menu_items(r, [r])]
        self.assertIn('attach:abc', codes)

    def test_plain_strips_colors(self):
        self.assertEqual(c.plain(['/p\t\033[1mx\033[0m y']), ['x y'])


class Live(unittest.TestCase):
    def test_same_session_in_two_processes_is_one_entry(self):
        # фоновая джоба и `claude --resume` той же сессии в терминале: claude agents отдаёт обе
        agents = [{'cwd': '/c', 'sessionId': 'x', 'name': 'root · линкедин', 'state': 'blocked', 'kind': 'background'},
                  {'cwd': '/c', 'sessionId': 'x', 'name': 'claude-41', 'status': 'busy', 'kind': 'interactive'},
                  {'cwd': '/c', 'sessionId': 'y', 'name': 'rop', 'state': 'working'}]
        live = c.group_live(agents)
        self.assertEqual([s['sessionId'] for s in live['/c']], ['x', 'y'])
        self.assertEqual(live['/c'][0]['name'], 'root · линкедин')
        self.assertTrue(live['/c'][0]['blocked'])
        self.assertFalse(live['/c'][1]['blocked'])

    def test_generic_name_replaced_and_interactive_busy_is_working(self):
        agents = [{'cwd': '/c', 'sessionId': 'z', 'name': 'claude-7', 'status': 'busy'},
                  {'cwd': '/c', 'sessionId': 'z', 'name': 'takt · оценка', 'state': 'idle'}]
        live = c.group_live(agents)
        self.assertEqual(live['/c'][0]['name'], 'takt · оценка')
        self.assertEqual(c._status(c.Row('/c', 2, 'c', live=live['/c'])), 'работает')

    def test_interactive_listed_first_still_attaches_to_background(self):
        agents = [{'cwd': '/c', 'sessionId': 'x', 'name': 'claude-41', 'status': 'busy', 'kind': 'interactive', 'pid': 3},
                  {'cwd': '/c', 'sessionId': 'x', 'id': 'x1', 'name': 'root · линкедин', 'state': 'blocked', 'kind': 'background'}]
        live = c.group_live(agents)
        self.assertEqual(len(live['/c']), 1)
        self.assertEqual(c.open_action('x', live['/c']), 'bg:x1')
        self.assertEqual(live['/c'][0]['name'], 'root · линкедин')

    def test_blocked_from_job_state(self):
        live = c.group_live([{'cwd': '/c', 'sessionId': 'q', 'name': 'n', 'state': 'working'}], blocked={'q'})
        self.assertTrue(live['/c'][0]['blocked'])

class OpenSession(unittest.TestCase):
    def test_live_background_session_is_attached_not_resumed(self):
        live = [{'sessionId': 'a4ff9cb7-e4fe', 'id': 'a4ff9cb7', 'kind': 'background', 'blocked': False}]
        self.assertEqual(c.open_action('a4ff9cb7-e4fe', live), 'bg:a4ff9cb7')

    def test_interactive_or_finished_session_is_resumed(self):
        live = [{'sessionId': 'x', 'id': None, 'kind': 'background', 'blocked': False}]   # фоновая без id
        self.assertEqual(c.open_action('x', live), 'session:x')
        self.assertEqual(c.open_action('y', live), 'session:y')
        self.assertEqual(c.open_action('x', live, 'attach'), 'attach:x')

    def test_session_open_in_another_terminal_is_not_reopened(self):
        live = [{'sessionId': 'x', 'id': None, 'kind': 'interactive', 'pid': 31, 'blocked': False}]
        with mock.patch.object(c, 'procs', return_value=PROCS):
            self.assertEqual(c.open_action('x', live), 'busy:x')

    def test_session_in_zellij_window_is_attached(self):
        # окно из пульта («+ Окно»), `cz` или самой панели: Claude — потомок сервера zellij
        live = [{'sessionId': 'x', 'id': None, 'kind': 'interactive', 'pid': 11, 'blocked': False}]
        with mock.patch.object(c, 'procs', return_value=PROCS):
            self.assertEqual(c.open_action('x', live), 'zj:autovoronka · prod')

    def test_windows_marked_once_and_open_action_uses_mark(self):
        live = {'/a': [{'sessionId': 'x', 'kind': 'interactive', 'pid': 11}, {'sessionId': 'y', 'kind': 'interactive', 'pid': 31}],
                '/b': [{'sessionId': 'z', 'kind': 'background', 'id': 'z1', 'pid': 22}]}
        c.mark_windows(live, PROCS)
        self.assertEqual([s.get('zellij') for s in live['/a']], ['autovoronka · prod', ''])
        self.assertNotIn('zellij', live['/b'][0])                         # фоновой окно не нужно: у неё claude attach
        with mock.patch.object(c, 'procs', side_effect=AssertionError('ps второй раз')):
            self.assertEqual(c.open_action('x', live['/a']), 'zj:autovoronka · prod')
            self.assertEqual(c.open_action('y', live['/a']), 'busy:y')

    def test_add_stats_marks_windows_of_live_sessions(self):
        import json
        agents = [{'cwd': '/a', 'sessionId': 'x', 'kind': 'interactive', 'pid': 11, 'name': 'n', 'status': 'idle'}]
        out = mock.Mock(stdout=json.dumps(agents))
        with mock.patch.object(c.subprocess, 'run', return_value=out), mock.patch.object(c, 'procs', return_value=PROCS):
            rows = c.add_stats([c.Row('/a', 2, 'a')])
        self.assertEqual(rows[0].live[0]['zellij'], 'autovoronka · prod')

    def test_add_stats_waits_for_slow_agents(self):
        # claude agents --json отвечает за 5–8 с (замер 07.12): при 8 с ожидания живые сессии пропадали без ошибки
        out = mock.Mock(stdout='[]')
        with mock.patch.object(c.subprocess, 'run', return_value=out) as run, mock.patch.object(c, 'procs', return_value=PROCS):
            c.add_stats([c.Row('/a', 2, 'a')])
        self.assertEqual(run.call_args.kwargs['timeout'], c.AGENTS_TIMEOUT)
        self.assertEqual(c.AGENTS_TIMEOUT, 20)

    def test_title_of_takes_heading_of_claude_md(self):
        d = tempfile.mkdtemp()
        self.assertEqual(c.title_of(d, 'Клиенты'), 'Клиенты')
        self.assertEqual(c.title_of(d), os.path.basename(d))
        with open(os.path.join(d, 'CLAUDE.md'), 'w', encoding='utf-8') as fh:
            fh.write('Вступление\n# Студия KVANT LAB\n## Раздел\n')
        self.assertEqual(c.title_of(d, 'x'), 'Студия KVANT LAB')

    def test_zellij_window_found_by_process_parents(self):
        self.assertEqual(c.zellij_of(11, PROCS), 'autovoronka · prod')
        self.assertEqual(c.zellij_of(22, PROCS), 'kvant-lab 19')      # в окне сначала оболочка, в ней claude
        self.assertEqual(c.zellij_of(31, PROCS), '')                  # обычный терминал
        self.assertEqual(c.zellij_of(41, PROCS), '')                  # zellij с другой папкой сокетов: attach её не найдёт
        self.assertEqual(c.zellij_of(None, PROCS), '')
        self.assertEqual(c.zellij_of(999, PROCS), '')

    def test_launch_zj_attaches_to_window_without_new_claude(self):
        import contextlib, io
        err = io.StringIO()
        env = {k: v for k, v in os.environ.items() if k != 'ZELLIJ'}
        with mock.patch.dict(os.environ, dict(env, C_DRY='1'), clear=True), mock.patch.object(c, 'procs', return_value=PROCS), \
                mock.patch.object(c, 'ZELLIJ', sys.executable), contextlib.redirect_stderr(err):
            c.launch(c.Row(tempfile.mkdtemp(), 2, 'p'), 'zj:autovoronka · prod')
        self.assertIn('zellij attach', err.getvalue())
        self.assertIn('autovoronka · prod', err.getvalue())
        self.assertNotIn('claude -', err.getvalue())

    def test_launch_zj_closed_window_is_not_resurrected(self):
        # окно закрылось после запуска панели: zellij attach воскресил бы его прежней командой — второй Claude
        import contextlib, io
        err = io.StringIO()
        env = {k: v for k, v in os.environ.items() if k != 'ZELLIJ'}
        with mock.patch.dict(os.environ, dict(env, C_DRY='1'), clear=True), mock.patch.object(c, 'procs', return_value=PROCS), \
                mock.patch.object(c, 'ZELLIJ', sys.executable), contextlib.redirect_stderr(err):
            c.launch(c.Row(tempfile.mkdtemp(), 2, 'p'), 'zj:kvant-lab 18')
            c.launch(c.Row(tempfile.mkdtemp(), 2, 'p'), 'zj:чужое')      # сервер есть, но в другой папке сокетов
        self.assertEqual(err.getvalue().count('уже закрыто'), 2)
        self.assertNotIn('zellij attach', err.getvalue())

    def test_launch_zj_inside_zellij_only_hints(self):
        import contextlib, io
        err = io.StringIO()
        with mock.patch.dict(os.environ, {'C_DRY': '1', 'ZELLIJ': '0'}), \
                mock.patch.object(c, 'ZELLIJ', sys.executable), contextlib.redirect_stderr(err):
            c.launch(c.Row(tempfile.mkdtemp(), 2, 'p'), 'zj:kvant-lab 19')
        self.assertIn('cz "kvant-lab 19"', err.getvalue())
        self.assertNotIn('zellij attach', err.getvalue())

    def test_launch_busy_does_not_start_claude(self):
        import contextlib, io
        err = io.StringIO()
        os.environ['C_DRY'] = '1'          # страховка: без неё ошибка в launch выполнила бы exec claude
        try:
            with contextlib.redirect_stderr(err):
                c.launch(c.Row(tempfile.mkdtemp(), 2, 'p'), 'busy:x')
        finally:
            os.environ.pop('C_DRY')
        self.assertIn('уже открыта', err.getvalue())
        self.assertNotIn('claude -', err.getvalue())

    def test_launch_bg_runs_claude_attach(self):
        import contextlib, io
        d = tempfile.mkdtemp()
        err = io.StringIO()
        os.environ['C_DRY'] = '1'
        try:
            with contextlib.redirect_stderr(err):
                c.launch(c.Row(d, 2, 'p'), 'bg:a4ff9cb7')
        finally:
            os.environ.pop('C_DRY')
        self.assertIn('claude attach a4ff9cb7', err.getvalue())


if __name__ == '__main__':
    unittest.main()
