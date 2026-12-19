"""Static checks for repo rules that CLAUDE.md states in prose.

Each test reads source files only; nothing is imported from the app, so these
run without Flask/gevent and never touch data/ or the network.
"""
import ast
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


def _files(rel_dir, exts):
    for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, rel_dir)):
        dirnames[:] = [d for d in dirnames if d != '__pycache__']
        for name in filenames:
            if name.lower().endswith(exts):
                yield os.path.join(dirpath, name)


class CoreLayerBoundary(unittest.TestCase):
    """core/ is the shared engine: Flask, gevent and pywebview stay out of it."""

    FORBIDDEN = re.compile(r'^\s*(?:import|from)\s+(flask|gevent|webview)\b', re.M)

    def test_core_imports_no_web_or_shell_frameworks(self):
        hits = []
        for path in _files('core', ('.py',)):
            with open(path, encoding='utf-8') as f:
                for m in self.FORBIDDEN.finditer(f.read()):
                    hits.append(f'{os.path.relpath(path, ROOT)}: {m.group(0).strip()}')
        self.assertEqual(hits, [])


class WebAssets(unittest.TestCase):

    def test_no_overflow_x_hidden(self):
        # hidden makes a scroll container and breaks the sticky header/action bar; use clip.
        hits = []
        for path in _files('web', ('.css', '.html', '.js')):
            with open(path, encoding='utf-8') as f:
                for n, line in enumerate(f, 1):
                    if re.search(r'overflow-x\s*:\s*hidden', line):
                        hits.append(f'{os.path.relpath(path, ROOT)}:{n}')
        self.assertEqual(hits, [])

    def test_no_webfonts(self):
        # Startup must stay offline, so the UI uses system fonts only.
        hits = []
        for path in _files('web', ('.woff', '.woff2', '.ttf', '.otf', '.eot')):
            hits.append(os.path.relpath(path, ROOT))
        for path in _files('web', ('.css', '.html', '.js')):
            with open(path, encoding='utf-8') as f:
                text = f.read()
            if re.search(r'@font-face|fonts\.googleapis|fonts\.gstatic', text):
                hits.append(os.path.relpath(path, ROOT))
        self.assertEqual(hits, [])


class SettingsIdList(unittest.TestCase):
    """server.py parses settings_id_list.js by regex; every id must be a config key."""

    @staticmethod
    def _id_list():
        # Same parse as app/web/server.py, so a format the server can't read fails here.
        raw = _read('web/static/js/settings_id_list.js')
        return json.loads(re.sub(r'(var id_list\s*=\s*|\s*\n?)', '', raw).replace('\'', '"'))

    @staticmethod
    def _default_setting_keys():
        tree = ast.parse(_read('core/config.py'))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == '__init_settings':
                for stmt in ast.walk(node):
                    if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Dict)
                            and any(isinstance(t, ast.Name) and t.id == 'settings' for t in stmt.targets)):
                        return {k.value for k in stmt.value.keys if isinstance(k, ast.Constant)}
        raise AssertionError('default settings dict not found in core/config.py __init_settings')

    def test_ids_are_config_keys(self):
        missing = [i for i in self._id_list() if i not in self._default_setting_keys()]
        self.assertEqual(missing, [])

    def test_ids_have_an_element_in_the_page(self):
        html = _read('web/templates/index.html')
        missing = [i for i in self._id_list() if f'id="{i}"' not in html]
        self.assertEqual(missing, [])


class Disclaimer(unittest.TestCase):
    """The 免責聲明 must not name an operating company as the service's vendor."""

    COMPANIES = re.compile(r'智冠|Soft-?World|遊戲橘子|Gamania', re.I)

    def test_readme_disclaimer_names_no_vendor_company(self):
        readme = _read('README.md')
        m = re.search(r'^## 免責聲明\s*$(.*?)(?=^## )', readme, re.M | re.S)
        if m is None:
            self.fail('README.md has no ## 免責聲明 section')
        self.assertEqual(self.COMPANIES.findall(m.group(1)), [])


if __name__ == '__main__':
    unittest.main()
