import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from panel import core as c


def agent(d, name):
    os.makedirs(os.path.join(d, '.claude', 'agents'), exist_ok=True)
    with open(os.path.join(d, '.claude', 'agents', name + '.md'), 'w') as f:
        f.write(f'---\nname: {name}\ndescription: x\n---\n')


class FolderAgents(unittest.TestCase):
    """Как Claude Code: агенты папки и родителей, но не выше корня git (замер 15.11.2026)."""
    def test_parent_seen_until_git_root(self):
        with tempfile.TemporaryDirectory() as t:
            seg, plain, repo = t + '/seg', t + '/seg/plain', t + '/seg/repo'
            os.makedirs(plain); os.makedirs(repo + '/.git')
            agent(seg, 'seg-agent'); agent(repo, 'repo-agent')
            self.assertEqual(c.folder_agents(plain), ['seg-agent'])
            self.assertEqual(c.folder_agents(repo), ['repo-agent'])
            os.makedirs(repo + '/sub')
            self.assertEqual(c.folder_agents(repo + '/sub'), ['repo-agent'])
