"""Market/source/dependency contracts; runnable without MoviePilot installed."""
import ast
import json
from pathlib import Path
import tomllib

from packaging.specifiers import SpecifierSet
from packaging.version import Version
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize('name', ['SymediaBatchBridge', 'DoubanRankPlusOptimized'])
def test_v3_market_matches_source_and_dependency_manifest(name):
    current = json.loads((ROOT / 'package.v3.json').read_text(encoding='utf-8'))[name]
    legacy = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))[name]
    directory = ROOT / 'plugins.v3' / name.lower()
    tree = ast.parse((directory / '__init__.py').read_text(encoding='utf-8'))
    plugin = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    declarations = {n.targets[0].id: ast.literal_eval(n.value) for n in plugin.body
                    if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                    and n.targets[0].id in ('plugin_name', 'plugin_version', 'plugin_desc', 'plugin_author')}
    assert declarations['plugin_version'] == current['version']
    assert declarations['plugin_name'] == current['name']
    assert declarations['plugin_desc'] == current['description']
    assert declarations['plugin_author'] == current['author']
    version = Version(current['version'])
    assert version.major == Version(legacy['version']).major + 1
    assert legacy['v3'] is False
    assert Version('3.2.4') in SpecifierSet(current['system_version'])
    assert Version('2.99') not in SpecifierSet(current['system_version'])
    history = [Version(k.removeprefix('v')) for k in current['history']]
    assert history[0] == version and history == sorted(history, reverse=True)
    project = tomllib.loads((directory / 'pyproject.toml').read_text(encoding='utf-8'))['project']
    assert project['dynamic'] == ['version'] and 'version' not in project
    assert not (directory / 'requirements.txt').exists() and not (directory / 'uv.lock').exists()


def test_shared_chatgpt_remains_available_to_v3():
    legacy = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))['ChatGPTPlusUltra']
    assert legacy.get('v3') is not False
    assert Version('3.2.4') in SpecifierSet(legacy.get('system_version', ''))
    assert not (ROOT / 'plugins.v3/chatgptplusultra').exists()
