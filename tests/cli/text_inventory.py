"""Index public text and byte functions and lexical call candidates."""

import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FUNCTION = re.compile(r'^\s*(pub\s+)?(?:unsafe\s+)?fn\s+(\w+).*', re.M)
CALL = re.compile(r'\b(\w+)\s*\(')


def inventory():
    paths = subprocess.check_output(
        ['git', 'ls-files', '*.kova'], cwd=ROOT, text=True).splitlines()
    entries = {}
    names = set()
    for path in paths:
        if not path.startswith(('std/text/', 'std/bytes/', 'std/unicode/text/')):
            continue
        source = (ROOT / path).read_text(encoding='utf-8')
        matches = list(FUNCTION.finditer(source))
        for index, match in enumerate(matches):
            if not match[1]:
                continue
            stop = matches[index + 1].start() if index + 1 < len(matches) else len(source)
            body = source[match.start():stop]
            line = source.count('\n', 0, match.start(2)) + 1
            entries[f'{path}:{line}'] = {
                'name': match[2], 'signature': body.split('{', 1)[0].strip(),
                'calls': sorted(set(CALL.findall(body)) - {match[2]}),
            }
            names.add(match[2])
    callers = defaultdict(list)
    for path in paths:
        source = (ROOT / path).read_text(encoding='utf-8')
        if not re.search(r'std[./](?:text|bytes|unicode[./]text)', source) and not path.startswith(('std/text/', 'std/bytes/', 'std/unicode/text/')):
            continue
        for number, line in enumerate(source.splitlines(), 1):
            for name in names.intersection(CALL.findall(line.split('//')[0])):
                if not re.search(r'\bfn\s+' + name + r'\b', line):
                    callers[name].append(f'{path}:{number}')
    return {'entries': entries, 'candidate_callers': callers}


if __name__ == '__main__':
    print(json.dumps(inventory(), indent=2, sort_keys=True))
