#!/usr/bin/env python3
"""Bring data/portfolio.json, the README, the website and the resume up to date with every repository.

    python3 tools/refresh_portfolio.py             # read every repository, update the files, write the report
    python3 tools/refresh_portfolio.py --offline   # use stats files from a local folder instead (for testing):
                                                    #   --stats-dir DIR   with DIR/<repository>.json

Run by .github/workflows/auto-update.yml every few hours. What it does:

1. For each repository in data/portfolio.json it reads portfolio-stats.json at the top of that repository
   (public, on its default branch), if the repository publishes one. That file holds the repository's own test
   count, made by the repository's CI, e.g. {"tests": 615, "result": "615 / 615 (383 Playwright E2E · ...)"}.
2. It looks at the latest finished CI run on each repository's default branch.
3. It lists the public repositories, to notice new ones.
4. If a test count changed, it updates data/portfolio.json and rewrites the numbers that come from it:
   the README (summary, badges, charts and the repository's own rows), the website (hero numbers, Shop tile,
   project list and its 6 translations) and the resume. History (news items, changelog lines) is left alone.
   tools/make_status_svg.py, tools/make_resume_pdf.py and tools/check_site.py are run by the workflow afterwards.
5. It writes _report.md: new repositories, failed CI runs, anything it could not do. The workflow turns that
   into a GitHub issue, so nothing is decided silently.

Exit code 0 also when nothing changed; the workflow commits only if git sees a difference.
"""
import datetime
import html
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER = 'rbchy'
DATA = ROOT / 'data' / 'portfolio.json'
REPORT = ROOT / '_report.md'
LANGS = ['bn', 'es', 'zh', 'tl', 'vi', 'ko']
BN_DIGITS = str.maketrans('0123456789', '০১২৩৪৫৬৭৮৯')
NUM = r'\d[\d,]*'


def fmt(n):
    return f'{n:,}'


# --- reading GitHub ------------------------------------------------------------------------------------------

def get(url, raw=False):
    headers = {'User-Agent': 'rbchy-portfolio-refresh'}
    token = os.environ.get('GITHUB_TOKEN')
    if token and 'api.github.com' in url:
        headers['Authorization'] = f'Bearer {token}'
        headers['Accept'] = 'application/vnd.github+json'
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as res:
            body = res.read().decode('utf-8')
            return body if raw else json.loads(body)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def read_stats(name, stats_dir):
    if stats_dir:
        f = pathlib.Path(stats_dir) / f'{name}.json'
        return json.loads(f.read_text(encoding='utf-8')) if f.exists() else None
    text = get(f'https://raw.githubusercontent.com/{OWNER}/{name}/HEAD/portfolio-stats.json', raw=True)
    return json.loads(text) if text else None


def latest_ci(repo):
    if not repo.get('workflow'):
        return None
    info = get(f'https://api.github.com/repos/{OWNER}/{repo["name"]}')
    if not info:
        return {'conclusion': 'missing', 'url': ''}
    runs = get(f'https://api.github.com/repos/{OWNER}/{repo["name"]}/actions/workflows/{repo["workflow"]}/runs'
               f'?branch={info["default_branch"]}&status=completed&per_page=1')
    if not runs or not runs.get('workflow_runs'):
        return {'conclusion': 'none', 'url': ''}
    run = runs['workflow_runs'][0]
    return {'conclusion': run['conclusion'], 'url': run['html_url']}


def public_repos():
    names, page = [], 1
    while True:
        batch = get(f'https://api.github.com/users/{OWNER}/repos?type=owner&per_page=100&page={page}')
        if not batch:
            return names
        names += [r['name'] for r in batch if not r['fork'] and not r['archived'] and not r['private']]
        page += 1


# --- rewriting numbers ---------------------------------------------------------------------------------------

def _style(s, style):
    if style == 'bn':
        return s.translate(BN_DIGITS)
    if style == 'dot':  # Spanish and Vietnamese write 5.497
        return s.replace(',', '.')
    return s


def apply_pairs(text, pairs, style='en'):
    """Replace whole numbers (never part of a longer one) old → new, keeping how each was written (5,497 or 5497).
    Done in two steps through markers, so 145 → 383 and 383 → 400 in the same call cannot mix."""
    digit = '০-৯' if style == 'bn' else '0-9'
    for i, (old, _new) in enumerate(pairs):
        for form in sorted({fmt(old), str(old)}, key=len, reverse=True):
            comma = ',' in form
            text = re.sub(rf'(?<![{digit},.]){re.escape(_style(form, style))}(?![{digit}]|[,.][{digit}])',
                          f'\x01{i}{"c" if comma else "p"}\x02', text)
    def back(m):
        new = pairs[int(m.group(1))][1]
        return _style(fmt(new) if m.group(2) == 'c' else str(new), style)
    return re.sub('\x01(\\d+)([cp])\x02', back, text)


def pairs_for(old_repo, new_stats):
    """Old → new numbers of one repository, taken from its result text when both texts have the same shape."""
    pairs = []
    old_nums = [int(x.replace(',', '')) for x in re.findall(NUM, old_repo['result'])]
    new_nums = [int(x.replace(',', '')) for x in re.findall(NUM, new_stats['result'])]
    if re.sub(NUM, '#', old_repo['result']) == re.sub(NUM, '#', new_stats['result']) and len(old_nums) == len(new_nums):
        pairs = list(zip(old_nums, new_nums))
    pairs.append((old_repo['tests'], new_stats['tests']))
    seen = {}
    for old, new in pairs:
        if old != new:
            seen.setdefault(old, set()).add(new)
    return [(old, news.pop()) for old, news in seen.items() if len(news) == 1]


def numbers(data):
    repos = data['repos']
    by = {r['name']: r for r in repos}
    out = {'total': sum(r['tests'] for r in repos), 'repos': len(repos),
           'green': sum(1 for r in repos if r.get('workflow')),
           'shop': by['RbcTcsWorld']['tests'], 'suite': by['RbcTcsWorld_ECommerceSuite']['tests']}
    for area in data['areas']:
        out[f'area:{area["key"]}'] = sum(r['tests'] for r in repos if r['area'] == area['key'])
    return out


def rewrite(old_data, new_data, changed):
    """Rewrite README.md, index.html, resume.html and the website translations. Returns a list of notes."""
    notes = []
    old_n, new_n = numbers(old_data), numbers(new_data)
    g = {k: (old_n[k], new_n[k]) for k in old_n if old_n[k] != new_n[k]}

    def tmpl(text, template, key):
        if key not in g:
            return text
        old, new = g[key]
        a, b = template.format(fmt(old)), template.format(fmt(new))
        a2, b2 = template.format(old), template.format(new)
        return text.replace(a, b).replace(a2, b2)

    def repo_lines(text, name, pairs):
        link = re.compile(rf'github\.com/{OWNER}/{re.escape(name)}[)/"\]]')
        return '\n'.join(apply_pairs(line, pairs) if link.search(line) else line for line in text.split('\n'))

    # README
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    for template, key in [('**{}**', 'total'), ('automated%20tests-{}', 'shop'), ('automated%20tests-{}', 'suite'),
                          ('Public%20Repos-{}', 'repos'), ('**{}**', 'repos')]:
        readme = tmpl(readme, template, key)
    for area in new_data['areas']:
        label = area['label'][0].upper() + area['label'][1:]
        readme = tmpl(readme, f'"{label}" : {{}}', f'area:{area["key"]}')
    if 'green' in g or 'repos' in g:
        readme = readme.replace(f'**{old_n["green"]} / {old_n["repos"]}**', f'**{new_n["green"]} / {new_n["repos"]}**')
    for name, pairs in changed.items():
        readme = repo_lines(readme, name, pairs)
    # the status board's alt text: totals, areas, top repositories and the date
    lines = readme.split('\n')
    for i, line in enumerate(lines):
        if 'project-status.svg' in line and 'alt=' in line:
            # only totals and each repository's own test count here, not its breakdown (a breakdown number such
            # as "38 unit" must not turn "38 public repositories" into something else)
            totals = {r['name']: r['tests'] for r in old_data['repos']}
            alt_pairs = [v for k, v in g.items() if k != 'green'] + \
                        [(totals[name], next(r['tests'] for r in new_data['repos'] if r['name'] == name)) for name in changed]
            line = apply_pairs(line, list(dict(alt_pairs).items()))
            lines[i] = line.replace(f'({old_data["as_of"]})', f'({new_data["as_of"]})')
    (ROOT / 'README.md').write_text('\n'.join(lines), encoding='utf-8')

    # website
    page = (ROOT / 'index.html').read_text(encoding='utf-8')
    for template, key in [('<span>{}</span>', 'shop'), ('({} automated tests', 'shop'), ('All {} public repositories', 'repos'),
                          ('data-stat="total">{}<', 'total'), ('data-stat="repos">{}<', 'repos')]:
        page = tmpl(page, template, key)
    renamed = {}
    for name, pairs in changed.items():
        m = re.search(r'\{"n": "' + re.escape(name) + r'"[^}]*\}', page)
        if not m:
            continue
        entry = json.loads(m.group(0))
        new_d = apply_pairs(entry['d'], pairs)
        if new_d != entry['d']:
            renamed[entry['d']] = (new_d, pairs)
            page = page.replace(m.group(0), m.group(0).replace(json.dumps(entry['d'], ensure_ascii=False)[1:-1],
                                                                json.dumps(new_d, ensure_ascii=False)[1:-1]))
    (ROOT / 'index.html').write_text(page, encoding='utf-8')
    # translations are keyed by the English text, so a changed text needs its key and its numbers changed
    for lang in LANGS:
        path = ROOT / 'i18n' / f'{lang}.json'
        table = json.loads(path.read_text(encoding='utf-8'))
        out = {}
        for key, value in table.items():
            hit = renamed.get(html.unescape(key))
            if hit:
                new_d, pairs = hit
                key = apply_pairs(key, pairs)
                value = apply_pairs(value, pairs, 'bn' if lang == 'bn' else 'dot' if lang in ('es', 'vi') else 'en')
            out[key] = value
        if out != table:
            path.write_text(json.dumps(out, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')

    # resume
    resume = (ROOT / 'resume.html').read_text(encoding='utf-8')
    for template, key in [('{} automated tests', 'total'), ('{} automated tests', 'shop'), ('{} UI, API', 'suite'),
                          ('{} public GitHub repositories', 'repos')]:
        resume = tmpl(resume, template, key)
    for name, pairs in changed.items():
        resume = repo_lines(resume, name, pairs)
    (ROOT / 'resume.html').write_text(resume, encoding='utf-8')
    return notes


# --- main ----------------------------------------------------------------------------------------------------

def main():
    offline = '--offline' in sys.argv
    stats_dir = sys.argv[sys.argv.index('--stats-dir') + 1] if '--stats-dir' in sys.argv else None
    old_data = json.loads(DATA.read_text(encoding='utf-8'))
    new_data = json.loads(json.dumps(old_data))
    report = []
    changed = {}

    for repo in new_data['repos']:
        try:
            stats = read_stats(repo['name'], stats_dir)
        except Exception as e:  # one repository must not stop the others
            report.append(f'- ⚠️ `{repo["name"]}`: could not read portfolio-stats.json ({e})')
            continue
        if not stats:
            continue
        if not isinstance(stats.get('tests'), int) or stats['tests'] <= 0 or not stats.get('result'):
            report.append(f'- ⚠️ `{repo["name"]}`: portfolio-stats.json has no usable "tests" / "result"')
            continue
        if stats['tests'] != repo['tests'] or stats['result'] != repo['result']:
            old = dict(repo)
            changed[repo['name']] = pairs_for(old, stats)
            repo['tests'], repo['result'] = stats['tests'], stats['result']
            if stats.get('stack'):
                repo['stack'] = stats['stack']
            report.append(f'- ✅ `{repo["name"]}`: {old["result"]} → **{stats["result"]}**')

    if not offline:
        failing = []
        for repo in new_data['repos']:
            try:
                ci = latest_ci(repo)
            except Exception as e:
                report.append(f'- ⚠️ `{repo["name"]}`: could not read CI ({e})')
                continue
            if ci and ci['conclusion'] != 'success':
                failing.append(f'- ❌ [`{repo["name"]}`]({ci["url"] or f"https://github.com/{OWNER}/{repo["name"]}/actions"}): '
                               f'latest CI run on the default branch is **{ci["conclusion"]}**')
        if failing:
            report.append('\n**CI not green** (the site and resume say every repository has green CI):')
            report += failing
        try:
            known = {r['name'] for r in new_data['repos']}
            new = [n for n in public_repos() if n not in known]
            if new:
                report.append('\n**New public repositories, not yet in the portfolio** (add them to data/portfolio.json '
                              'with an area, stack and description, or ignore):')
                report += [f'- 🆕 [`{n}`](https://github.com/{OWNER}/{n})' for n in sorted(new)]
        except Exception as e:
            report.append(f'- ⚠️ could not list the public repositories ({e})')

    if changed:
        new_data['as_of'] = datetime.date.today().strftime('%-d %b %Y')
        DATA.write_text(json.dumps(new_data, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
        rewrite(old_data, new_data, changed)
        o, n = numbers(old_data), numbers(new_data)
        report.insert(0, f'Total automated tests: {fmt(o["total"])} → **{fmt(n["total"])}** across {n["repos"]} repositories.\n')

    REPORT.write_text('\n'.join(report) + '\n' if report else '', encoding='utf-8')
    print('\n'.join(report) if report else 'Nothing changed.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
