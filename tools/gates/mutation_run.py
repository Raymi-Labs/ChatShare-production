#!/usr/bin/env python3
"""Lightweight mutation runner for Python 3.12+.

Generates mutations by token-level replacement in a target file, runs a test
command for each, and reports survived (undetected) mutations.

Only targets the highest-risk operator classes in allocation logic:
  - Comparison operators: < > <= >= == !=
  - Boolean connectives: and or
  - Off-by-one integer literals inside conditionals
"""
import io
import os
import subprocess
import sys
import tokenize
from pathlib import Path

TARGET = Path('carpool/carpool/public_benefit.py')
TEST_CMD = [
    sys.executable, '-m', 'pytest', '-x', '-q', '--tb=no',
    '-p', 'no:cacheprovider',
    'carpool/tests/test_ledger_invariants.py',
    'carpool/tests/test_allocate.py',
]
ENV = {**os.environ, 'PYTHONPATH': 'carpool', 'PYTHON_DOTENV_DISABLED': '1'}

COMPARE_FLIPS = {
    '<': '<=', '<=': '<', '>': '>=', '>=': '>', '==': '!=', '!=': '==',
}
BOOL_FLIPS = {'and': 'or', 'or': 'and'}


def collect_mutations(source: str):
    """Yield (description, mutated_source) for each candidate mutation."""
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    for i, tok in enumerate(tokens):
        kind, val, start, end, _ = tok
        # comparison operators
        if kind == tokenize.OP and val in COMPARE_FLIPS:
            flipped = COMPARE_FLIPS[val]
            yield f"line {start[0]}: {val} → {flipped}", _replace_token(tokens, i, flipped)
        # boolean connectives
        if kind == tokenize.NAME and val in BOOL_FLIPS:
            # only flip if it looks like a boolean connective (between expressions)
            prev = tokens[i-1][1] if i > 0 else ''
            if prev not in ('def', 'class', 'import', 'from', '='):
                flipped = BOOL_FLIPS[val]
                yield f"line {start[0]}: {val} → {flipped}", _replace_token(tokens, i, flipped)
        # off-by-one on small integers in comparisons
        if kind == tokenize.NUMBER and val.isdigit() and int(val) in range(0, 10):
            context = tokens[max(0, i-2):i+2]
            ops = [t[1] for t in context if t[0] == tokenize.OP and t[1] in COMPARE_FLIPS]
            if ops:
                for delta in (+1, -1):
                    new_val = str(int(val) + delta)
                    if int(new_val) >= 0:
                        yield f"line {start[0]}: {val} → {new_val}", _replace_token(tokens, i, new_val)


def _replace_token(tokens, idx, new_val):
    out = []
    for i, tok in enumerate(tokens):
        if i == idx:
            out.append((tok[0], new_val, tok[2], tok[3], tok[4]))
        else:
            out.append(tok)
    return tokenize.untokenize(out)


def run_tests(source: str, original: str, target_path: Path):
    target_path.write_text(source, encoding='utf-8')
    result = subprocess.run(TEST_CMD, capture_output=True, env=ENV, timeout=120)
    return result.returncode == 0  # True = tests PASS = mutation survived


def main():
    original = TARGET.read_text(encoding='utf-8')
    mutations = list(collect_mutations(original))
    print(f"Generated {len(mutations)} mutations from {TARGET}")

    survived = []
    killed = []
    errors = []

    for i, (desc, mutated) in enumerate(mutations):
        try:
            # quick syntax check before running tests
            compile(mutated, str(TARGET), 'exec')
        except SyntaxError:
            continue
        try:
            if run_tests(mutated, original, TARGET):
                survived.append(desc)
                print(f"  SURVIVED  [{i+1}/{len(mutations)}] {desc}")
            else:
                killed.append(desc)
                print(f"  killed    [{i+1}/{len(mutations)}] {desc}")
        except subprocess.TimeoutExpired:
            errors.append(desc)
            print(f"  TIMEOUT   [{i+1}/{len(mutations)}] {desc}")
        except Exception as e:
            errors.append(desc)
            print(f"  ERROR     [{i+1}/{len(mutations)}] {desc}: {e}")

    TARGET.write_text(original, encoding='utf-8')

    total = len(killed) + len(survived)
    rate = len(killed) / total * 100 if total else 0
    print("\n--- Mutation summary ---")
    print(f"Total:    {total}")
    print(f"Killed:   {len(killed)}  ({rate:.0f}%)")
    print(f"Survived: {len(survived)}")
    if survived:
        print("\nSurvived mutations (tests did NOT catch these):")
        for s in survived:
            print(f"  {s}")
    if errors:
        print(f"\nErrors/timeouts: {len(errors)}")
    return len(survived)


if __name__ == '__main__':
    sys.exit(main())
