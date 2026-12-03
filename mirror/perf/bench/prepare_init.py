"""Generate isolated policy documents; never import local production configuration."""
import argparse
from pathlib import Path
import subprocess
import sys
import types

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser()
parser.add_argument('--baseline', required=True)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
output = args.output.resolve()
output.mkdir(parents=True, exist_ok=True)
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import conftest  # Isolate config/data before application imports.
from gateway import chat_ui_policy

baseline = types.ModuleType('baseline_policy')
baseline.__file__ = chat_ui_policy.__file__
exec(subprocess.check_output(['git', 'show', args.baseline + ':gateway/chat_ui_policy.py'],
                             cwd=ROOT, text=True), baseline.__dict__)
for name, module in [('baseline', baseline), ('candidate', chat_ui_policy)]:
    document = module.inject_chat_ui_policy(
        '<html><head><meta charset="utf-8"></head><body></body></html>', preparation_context='a'*64)
    (output / (name + '.html')).write_text(document)
