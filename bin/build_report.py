"""Turn one debug build's logs into result.json. Runs inside the build sandbox.

  build_report.py NAME retry           print a ctest regex of the failures to run again
  build_report.py NAME near            choose the tests near the files in NAME.near, and what to build
                                       for them: near.tests (a ctest regex) and near.targets
  build_report.py NAME STAGE [TEXT]    write the result (STAGE: error, configure, build, tests)

A PR or fix is compared with main's own result, so it answers only for failures
that main does not have.
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

OUT, BASE = Path('/srv/out'), Path('/srv/base/result.json')
FIRST, BUILD = Path('/srv/first'), Path('/srv/build')
MAX_TESTS, MAX_LINES, MAX_WARNINGS = 25, 40, 20
ERROR = re.compile(r'error:|undefined reference|multiple definition|No rule to make target|CMake Error')
REPORT = re.compile(r'SUMMARY:|runtime error:|ERROR: (?:Address|Leak)|ASSERT|Assertion|\bFAIL|terminate called|Timeout')


def clean(line):
    """One printable line with the sandbox's paths made repo-relative."""
    line = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', line).replace('/srv/build/src/', '').replace('../src/', '')
    return ''.join(c if c.isprintable() else ' ' for c in line.strip())[:300]


def excerpt(text, wanted, after=3, limit=MAX_LINES):
    """The matching lines with what follows them. A file compiled for several
    targets repeats its errors; each is shown once."""
    lines, keep, seen = text.splitlines(), set(), set()
    for i, line in enumerate(lines):
        if wanted.search(line) and i not in keep and line not in seen:
            seen.add(line)
            keep.update(range(i, min(len(lines), i + after + 1)))
    chosen = sorted(keep)[:limit] or range(max(0, len(lines) - 15), len(lines))
    return [c for c in (clean(lines[i]) for i in chosen) if c]


def located(text, limit=60):
    """Replace binary offsets with file:line. The sanitizers' own lookup cannot
    read the large test programs."""
    found = {}
    for binary, offset in re.findall(r'\((/srv/build/out/[\w./-]+)\+(0x[0-9a-f]+)\)', text)[:limit]:
        found.setdefault(binary, {})[offset] = ''
    for binary, offsets in found.items():
        try:
            reply = subprocess.run(['llvm-symbolizer', f'--obj={binary}', '--no-inlines', '--functions=none', '--output-style=GNU',
                                    *offsets], capture_output=True, text=True, timeout=300).stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired):
            continue
        for offset, place in zip(offsets, reply):
            if not place.startswith('?'):
                text = text.replace(f'({binary}+{offset})', place)
    return text


def frames(text):
    """The first stack frames that are in AetherSDR's own code."""
    own = [clean(l) for l in text.splitlines() if re.match(r'\s*#\d+ 0x', l) and re.search(r'src/(?:src|tests|tools)/', l)]
    return own[:6]


def tests(path):
    if not path.is_file():
        return {}
    return {c.get('name'): (c.get('status'), c.findtext('system-out') or '') for c in ET.parse(path).getroot().iter('testcase')}


def warnings(text):
    """Compiler warnings without line numbers, so moved code does not look new."""
    found = re.findall(r'^(\S+?\.(?:cpp|cc|c|h|hpp)):\d+:\d+: warning: (.*)$', text, re.M)
    return sorted({clean(f'{Path(f).as_posix()}: {m}') for f, m in found if 'third_party/' not in f})


def read(name):
    path = OUT / name
    return path.read_text(errors='replace') if path.is_file() else ''


def base():
    try:
        return json.loads(BASE.read_text())
    except (OSError, ValueError):
        return {}


def registered(text):
    """(name, command, properties) of each test in a CTestTestfile.cmake. ctest
    itself leaves out the command of a program that isn't built yet."""
    quoted = re.compile(r'"((?:[^"\\]|\\.)*)"|\[(=*)\[(.*?)\]\2\]', re.S)
    words = lambda line: [re.sub(r'\\(.)', r'\1', a) if not c else c for a, _, c in quoted.findall(line)]
    found = [words(line) for line in re.findall(r'^add_test\((.*)\)$', text, re.M)]
    properties = {w[0]: line for line in re.findall(r'^set_tests_properties\((.*)\)$', text, re.M) if (w := words(line))}
    return [(w[0], w[1:], properties.get(w[0], '')) for w in found if len(w) > 1]


def near(changed, listed, ninja, src, out):
    """The tests that are made from a changed file, or whose own files under
    tests/ or tools/ name one (a .cpp also counts under its header's name), and
    the programs to build: theirs, and the app if more than tests and docs changed."""
    made = {}
    for target, source in re.findall(r'^build (?:\S*/)?CMakeFiles/([^/\s]+)\.dir/\S+\.o: \S+ (\S+)', ninja, re.M):
        made.setdefault(target, set()).add(source.removeprefix(f'{src}/'))
    words = {Path(c).name for c in changed} | {Path(c).stem + '.h' for c in changed if Path(c).suffix in ('.cpp', '.cc', '.c', '.mm')}
    named = re.compile(r'(?<![\w.-])(?:' + '|'.join(map(re.escape, sorted(words))) + r')(?![\w-])') if words else None
    texts, found = {}, []

    def names_one(name):
        if name not in texts:
            path = src / name
            texts[name] = bool(named and path.is_file() and named.search(path.read_text(errors='replace')))
        return texts[name]

    programs = set(re.findall(r'^build (\S+): (?:C|CXX)_EXECUTABLE_LINKER__', ninja, re.M))
    targets = set()
    for name, command, properties in listed:
        own = {a.removeprefix(f'{src}/') for a in command[1:]} | made.get(Path(command[0]).name, set())
        if own & set(changed) or any(names_one(o) for o in own if o.startswith(('tests/', 'tools/'))):
            found.append(name)
            targets |= programs & set(re.findall(re.escape(f'{out}/') + r'([\w./+-]+)', ' '.join([*command, properties])))
    if any(not c.startswith(('tests/', 'docs/')) and not c.endswith('.md') for c in changed):
        default = re.search(r'^build all: phony(.*)$', ninja, re.M)
        targets |= {p for p in programs & set(default[1].split() if default else [])
                    if not any(s.startswith('tests/') for s in made.get(Path(p).name, ()))}
    return found, sorted(targets)


def failing(found):
    return {n for n, (status, _) in found.items() if status == 'fail'}


def summarise(name, stage, text=''):
    known = {} if name == 'main' else base()
    result = {'name': name, 'stage': stage, 'base': known.get('source'), 'tests': 0, 'failed': [], 'known': [],
              'flaky': [], 'new_warnings': [], 'errors': []}
    if stage == 'error':
        return {**result, 'state': 'error', 'errors': [clean(text)]}
    if stage in ('configure', 'build'):
        log = read(f'{stage}.log')
        return {**result, 'state': 'failed', 'errors': excerpt(log, ERROR, after=2)}
    seen = warnings(read('build.log'))
    first, second = tests(OUT / 'tests.xml'), tests(OUT / 'again.xml')
    if (OUT / 'near.json').is_file():
        result['near'] = True
    if not first and not (result.get('near') and json.loads(read('near.json')) == []):
        return {**result, 'state': 'error', 'errors': ['The tests did not finish.']}
    bad, old = failing(first), set(known.get('failing', []))
    if name.startswith('commit-'):   # every test ran twice
        if not second:
            return {**result, 'state': 'error', 'errors': ['The second test run did not finish.']}
        real, bad = bad & failing(second), bad | failing(second)
    else:
        real = {n for n in bad if n in old or second.get(n, ('fail',))[0] == 'fail'}
    result.update(tests=len(first), known=sorted(real & old), flaky=sorted(bad - real))
    if name == 'main':
        return {**result, 'state': 'passed', 'failing': sorted(bad), 'warnings': seen}
    for test in sorted(real - old)[:MAX_TESTS]:
        output = located(second.get(test, first[test])[1])
        output = re.sub(r'(?m)^(?:Shadow|(?:=>|  )0x[0-9a-f]+:).*\n', '', output)
        result['failed'].append({'test': test, 'output': excerpt(output, REPORT, limit=20), 'frames': frames(output)})
    result['more_failed'] = max(0, len(real - old) - MAX_TESTS)
    result['new_warnings'] = [w for w in seen if w not in set(known.get('warnings', []))][:MAX_WARNINGS] if known else []
    if not known:
        return {**result, 'state': 'error', 'errors': ['There is no result for main to compare with yet.']}
    return {**result, 'state': 'failed' if real - old else 'passed'}


def regex(tests):
    return '^(' + '|'.join(re.escape(n) for n in sorted(tests)) + ')$' if tests else ''


def main(name, stage, text=''):
    if stage == 'near':
        out = BUILD / 'out'
        listed = [t for f in sorted(out.rglob('CTestTestfile.cmake')) for t in registered(f.read_text(errors='replace'))]
        if not listed:
            sys.exit('no tests are registered')
        found, targets = near(json.loads((FIRST / f'{name}.near').read_text()), listed,
                              (out / 'build.ninja').read_text(errors='replace'), BUILD / 'src', out)
        (OUT / 'near.json').write_text(json.dumps(found))
        (BUILD / 'near.tests').write_text(regex(found))
        (BUILD / 'near.targets').write_text(''.join(f'{t}\n' for t in targets))
        print(len(found), 'tests near the change; building', ' '.join(targets) or 'nothing')
        return
    if stage == 'retry':
        bad = failing(tests(OUT / 'tests.xml')) - set(base().get('failing', []))
        if bad and name != 'main':
            print(regex(bad))
        return
    result = summarise(name, stage, text)
    (OUT / 'result.json.new').write_text(json.dumps(result, indent=1))
    (OUT / 'result.json.new').replace(OUT / 'result.json')
    print(name, result['state'], 'at', stage, f"tests={result['tests']} new={len(result['failed'])} known={len(result['known'])}")


if __name__ == '__main__':
    main(*sys.argv[1:])
