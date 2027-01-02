"""Build a tiny, read-only search fixture without starting any Discord code."""
import ast
from pathlib import Path


def selected(root, module, names):
    source = (root / 'features' / f'{module}.py').read_text(encoding='utf-8')
    parts = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        else:
            continue
        if name in names:
            if name in parts or getattr(node, 'decorator_list', []):
                raise ValueError(f'Unexpected definition: {name}')
            parts[name] = ast.get_source_segment(source, node)
    if set(parts) != set(names):
        raise ValueError('Search fixture no longer matches the application')
    return '\n\n'.join(parts.values()) + '\n'


def build(root, dest):
    (dest / 'features').mkdir()
    (dest / 'features/__init__.py').touch()
    (dest / 'registry.py').write_bytes((root / 'data/menu_registry.py').read_bytes())
    (dest / 'features/wording.py').write_text(selected(root, 'wording', ('TW', 'text_for_code')))
    (dest / 'lang.py').write_text(selected(root, 'language_preferences', ('TW', 'HK', 'menu_text')))
    (dest / 'lookup.py').write_text(
        'import re, unicodedata\nfrom typing import NamedTuple\n'
        'from registry import MenuItem, QUICK_MENU_ITEMS, SECTION_MENU_ITEMS\n'
        'from lang import menu_text\n' + selected(root, 'menu_search', (
            'ALIASES', '_key', '_strength', 'SearchMatch', '_matches', 'find_paths')))
