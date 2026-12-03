"""Same-fixture visual comparison; no content masking, report every changed pixel."""
import argparse
import json
from pathlib import Path

from PIL import Image, ImageChops

parser = argparse.ArgumentParser()
parser.add_argument('prefix', type=Path)
args = parser.parse_args()
result = {}
for kind in ('home', 'dashboard', 'free', 'plus', 'pro'):
    before = Image.open(f'{args.prefix}-{kind}-baseline.png').convert('RGB')
    after = Image.open(f'{args.prefix}-{kind}-candidate.png').convert('RGB')
    assert before.size == after.size
    pixels = list(ImageChops.difference(before, after).get_flattened_data())
    ratio = sum(max(pixel)>16 for pixel in pixels)/len(pixels)
    result[kind] = {'size': before.size, 'changed_ratio': ratio, 'pass': ratio<=0.005}
print(json.dumps(result, indent=2))
assert all(row['pass'] for row in result.values()), 'Visual regression >0.5%'
