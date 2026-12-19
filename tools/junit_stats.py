#!/usr/bin/env python3
"""Count the tests in a CI run's JUnit XML reports and write portfolio-stats.json.

Used by .github/workflows/portfolio-stats.yml (a reusable workflow every portfolio repository calls at the end
of its CI). rbchy/rbchy's tools/refresh_portfolio.py then reads portfolio-stats.json from each repository.

    python3 junit_stats.py --name REPO --reports DIR [--files GLOBS] [--count unique|all] [--result TEMPLATE]
                           [--old-data URL_OR_FILE] [--out portfolio-stats.json]

DIR holds the run's downloaded artifacts, one folder per artifact (actions/download-artifact).
Counted: every <testcase> in the matching JUnit XML files, and every scenario in matching Cucumber JSON files. A test with <skipped/> counts as skipped; a run with a
failure or error is not counted at all (the job only runs after green tests, so this is a safety net).
--count unique (default) counts a test once even when several reports hold it (TestNG's two report styles,
the same suite in several browsers). --count all counts every report.

The "result" text keeps the shape the portfolio already uses for this repository ("66 / 66", "83 passed ·
2 skipped (bot wall)", "2,039 tests · 19 / 19 gates"): the numbers in it are replaced, the words stay.
--result can give the shape instead, with {tests} {passed} {skipped} and {count:PREFIX} (tests in the
artifacts whose name starts with PREFIX).
"""
import argparse
import fnmatch
import json
import os
import pathlib
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET

NUM = r'\d[\d,]*'


def fmt(n):
    return f'{n:,}'


def read_cases(reports, patterns):
    """{artifact name: [(key, skipped, failed)]} from every matching XML file."""
    out = {}
    for artifact in sorted(p for p in pathlib.Path(reports).iterdir() if p.is_dir()):
        cases = []
        for f in sorted(artifact.rglob('*')):
            rel = f.relative_to(artifact).as_posix()
            if not f.is_file() or not any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.removeprefix('**/')) for p in patterns):
                continue
            if f.suffix == '.json':
                cases += [(f'{artifact.name}/{rel}',) + c for c in read_cucumber_json(f)]
                continue
            try:
                root = ET.parse(f).getroot()
            except ET.ParseError:
                continue
            for case in root.iter('testcase'):
                key = (case.get('classname') or '', case.get('name') or '')
                skipped = case.find('skipped') is not None
                failed = case.find('failure') is not None or case.find('error') is not None
                cases.append((f'{artifact.name}/{rel}', key, skipped, failed))
        if cases:
            out[artifact.name] = cases
    return out


def read_cucumber_json(path):
    """Scenarios in a Cucumber JSON report (cucumber-js, Cypress cucumber preprocessor, Behave json):
    a list of features, each with "elements"; a scenario fails if a step failed, passes if every step passed."""
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeDecodeError):
        return []
    if not isinstance(data, list):
        return []
    cases = []
    for feature in data:
        if not isinstance(feature, dict):
            continue
        for el in feature.get('elements') or []:
            if el.get('type', 'scenario') not in ('scenario', 'scenario_outline') or el.get('keyword', '').strip().lower() == 'background':
                continue
            key = (feature.get('uri') or feature.get('name') or '', f"{el.get('id') or el.get('name')}:{el.get('line', '')}")
            if el.get('status'):  # Behave writes the scenario's status
                status = {el['status']}
            else:
                status = {(st.get('result') or {}).get('status', 'skipped') for st in el.get('steps') or []}
            failed = bool(status & {'failed', 'error', 'undefined', 'ambiguous'})
            skipped = not failed and status != {'passed'}
            cases.append((key, skipped, failed))
    return cases


def tally(cases, unique):
    """(passed, skipped, failed). unique: a test held by several report files (TestNG's two report styles,
    the same suite in several browsers) counts once, but a name that repeats inside one file (Cucumber
    scenario outline rows) counts every time: per test name, the most times any one file holds it."""
    if not unique:
        rows = [(skip, fail) for _f, _k, skip, fail in cases]
    else:
        per_file, status = {}, {}
        for f, key, skip, fail in cases:
            per_file.setdefault(key, {}).setdefault(f, 0)
            per_file[key][f] += 1
            old = status.get(key, (True, False))
            status[key] = (old[0] and skip, old[1] or fail)
        rows = [status[key] for key, files in per_file.items() for _ in range(max(files.values()))]
    passed = sum(1 for skip, fail in rows if not skip and not fail)
    skipped = sum(1 for skip, fail in rows if skip and not fail)
    failed = sum(1 for _skip, fail in rows if fail)
    return passed, skipped, failed


def replace_numbers(text, pairs):
    for i, (old, _new) in enumerate(pairs):
        for form in sorted({fmt(old), str(old)}, key=len, reverse=True):
            text = re.sub(rf'(?<![0-9,.]){re.escape(form)}(?![0-9]|[,.][0-9])', f'\x01{i}{"c" if "," in form else "p"}\x02', text)
    return re.sub('\x01(\\d+)([cp])\x02', lambda m: fmt(pairs[int(m.group(1))][1]) if m.group(2) == 'c' else str(pairs[int(m.group(1))][1]), text)


def new_result(old, tests, passed, skipped):
    """Keep the portfolio's wording for this repository and change only its numbers."""
    if not old:
        return f'{fmt(tests)} / {fmt(tests)}' if not skipped else f'{fmt(passed)} passed · {fmt(skipped)} skipped'
    text, pairs = old['result'], []
    m_pass, m_skip = re.search(rf'({NUM}) passed', text), re.search(rf'({NUM}) skipped', text)
    if m_pass:
        pairs.append((int(m_pass.group(1).replace(',', '')), passed))
    if m_skip:
        pairs.append((int(m_skip.group(1).replace(',', '')), skipped))
    if not pairs:
        pairs.append((old['tests'], tests))
    pairs = [(a, b) for a, b in dict(pairs).items() if a != b]
    return replace_numbers(text, pairs) if pairs else text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--name', required=True)
    ap.add_argument('--reports', required=True)
    ap.add_argument('--files', default='**/TEST-*.xml **/*junit*.xml **/*-results.xml')
    ap.add_argument('--count', choices=['unique', 'all'], default='unique')
    ap.add_argument('--result', default='')
    ap.add_argument('--old-data', default='https://raw.githubusercontent.com/rbchy/rbchy/HEAD/data/portfolio.json')
    ap.add_argument('--out', default='portfolio-stats.json')
    a = ap.parse_args()

    by_artifact = read_cases(a.reports, a.files.split())
    everything = [c for cases in by_artifact.values() for c in cases]
    passed, skipped, failed = tally(everything, a.count == 'unique')
    tests = passed + skipped
    for name, cases in by_artifact.items():
        p, s, f = tally(cases, a.count == 'unique')
        print(f'  {name}: {p} passed, {s} skipped, {f} failed')
    print(f'{a.name}: {tests} tests ({passed} passed, {skipped} skipped, {failed} failed)')
    if not tests:
        print('::warning::No JUnit test results were found in this run\'s artifacts, so portfolio-stats.json was not changed.')
        return 0
    if failed:
        print('::warning::Some tests failed in this run, so portfolio-stats.json was not changed.')
        return 0

    try:
        src = a.old_data
        text = pathlib.Path(src).read_text(encoding='utf-8') if os.path.exists(src) else \
            urllib.request.urlopen(urllib.request.Request(src, headers={'User-Agent': 'junit-stats'}), timeout=30).read().decode('utf-8')
        old = next((r for r in json.loads(text)['repos'] if r['name'] == a.name), None)
    except Exception as e:
        print(f'::warning::could not read the portfolio data ({e}); using a plain result text')
        old = None

    if a.result:
        def count(m):
            p, s, _ = tally([c for n, cs in by_artifact.items() if n.startswith(m.group(1)) for c in cs], a.count == 'unique')
            return fmt(p + s)
        result = re.sub(r'\{count:([^}]+)\}', count, a.result)
        result = result.format(tests=fmt(tests), passed=fmt(passed), skipped=fmt(skipped))
    else:
        result = new_result(old, tests, passed, skipped)

    stats = {'name': a.name, 'tests': tests, 'result': result, 'passed': passed, 'skipped': skipped,
             'counted_from': 'JUnit reports of the latest green CI run on the default branch'}
    pathlib.Path(a.out).write_text(json.dumps(stats, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'portfolio-stats.json: {result}' + (f'   (portfolio now says: {old["result"]})' if old else ''))
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as s:
            s.write(f'### Portfolio stats\n\n**{result}**' + (f' (portfolio now: {old["result"]})' if old else '') + '\n\n')
            s.write('| Artifact | Passed | Skipped |\n|---|---|---|\n')
            for name, cases in by_artifact.items():
                p, sk, _ = tally(cases, a.count == 'unique')
                s.write(f'| {name} | {p} | {sk} |\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
