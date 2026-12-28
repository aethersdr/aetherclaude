"""The code scanner's own folder, and the list of GitHub tools the MCP scanner reads."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FAKE = '''#!/bin/bash
[ "$(cat "$HOME/.defenseclaw/config.yaml")" = "config_version: 9" ] || exit 1
[ "$(stat -c %a "$HOME/.defenseclaw")" = 700 ] || exit 1
echo "$HOME" >> "$FAKE_LOG"
echo '{"findings":[{"id":"CG-EXEC-001","severity":"HIGH","title":"t","line_number":2}]}'
'''


class Scan(unittest.TestCase):
    def test_the_scanner_has_its_own_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            repo, home, scanner = tmp / 'repo', tmp / 'home', tmp / 'scanner'
            home.mkdir()
            scanner.write_text(FAKE)
            scanner.chmod(0o755)
            env = {'PATH': os.environ['PATH'], 'HOME': str(home), 'TMPDIR': str(tmp), 'CODEGUARD_BIN': str(scanner),
                   'FAKE_LOG': str(tmp / 'log'), 'CODEGUARD_EVENTS_DB': str(tmp / 'events.db'),
                   'CODEGUARD_LATEST_JSON': str(tmp / 'latest.json'), 'GIT_CONFIG_NOSYSTEM': '1'}

            def git(*args):
                subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-C', str(tmp), *args], check=True, env=env)
            git('init', '-q', '-b', 'main', str(repo))
            (repo / 'a.py').write_text('one\n')
            git('-C', 'repo', 'add', '-A')
            git('-C', 'repo', 'commit', '-qm', 'one')
            (repo / 'a.py').write_text('one\ntwo\n')
            out = subprocess.run([str(ROOT / 'bin/codeguard-scan.sh'), str(repo), 'pr', '1'], env=env, capture_output=True, text=True)
            result = json.loads(out.stdout)
            self.assertEqual((len(result['findings']), result['errors']), (1, []), out.stderr)
            used = (tmp / 'log').read_text().strip()
            self.assertNotEqual(used, str(home))
            self.assertFalse(Path(used).exists())
            self.assertEqual(list(home.iterdir()), [])


class ToolList(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_scanned_tools_are_the_servers_tools(self):
        """After a change to the tools: write the answer's "result" to config/mcp-tools.json."""
        with tempfile.TemporaryDirectory() as home:
            out = subprocess.run(['node', str(ROOT / 'bin/github-mcp-server.js')], input='{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
                                 capture_output=True, text=True, timeout=20, env={'PATH': os.environ['PATH'], 'HOME': home})
        self.assertEqual(json.loads((ROOT / 'config/mcp-tools.json').read_text()), json.loads(out.stdout)['result'])


if __name__ == '__main__':
    unittest.main()
