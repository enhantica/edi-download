# SPDX-License-Identifier: BSD-3-Clause
"""Prune unused test-build assets after a successful download deployment (edi ADR-0071)."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from redirects import ASSET, RELEASES, answer, listed_archives, parse_rules, target

TEST_BUILDS = 'enhantica/edi-test-builds'
SITES = 'enhantica/edi-sites'
HOST = 'https://download.easydiffraction.org/'
PREVIEW = re.compile(r'v([1-9][0-9])\.([1-9][0-9]*)\.([1-9][0-9]*)')
PLATFORMS = ('linux-x86_64', 'macos-arm64', 'windows-x86_64')
UPDATES = [
    f'repository/{channel}{platform}/Updates.xml'
    for channel in ('', 'testing/')
    for platform in PLATFORMS
]
FEED = 'releases/testing-v2.json'


def gh(*args: str) -> bytes:
    return subprocess.check_output(['gh', *args], timeout=30)


def releases() -> list[dict]:
    pages = json.loads(
        gh('api', '--paginate', '--slurp', f'repos/{TEST_BUILDS}/releases?per_page=100')
    )
    builds = [
        item
        for page in pages
        for item in page
        if not item['draft'] and item['prerelease'] and PREVIEW.fullmatch(item['tag_name'])
    ]
    if len({item['tag_name'] for item in builds}) != len(builds):
        raise ValueError('Ambiguous test-build release tags')
    return sorted(builds, key=lambda item: preview_key(item['tag_name']), reverse=True)


def preview_key(tag: str) -> tuple[int, ...]:
    return tuple(map(int, PREVIEW.fullmatch(tag).groups()))


def live_sha() -> str:
    branch = json.loads(gh('api', f'repos/{SITES}/branches/deploy-download'))
    return branch['commit']['sha']


def snapshot_refs(sha: str, *, live: bool) -> set[str]:
    """Find every archive reference in an exact deployment, and verify the live metadata."""
    with tempfile.TemporaryDirectory() as folder:
        site = Path(folder)
        for path in [*UPDATES, '.htaccess', FEED]:
            value = gh(
                'api',
                '-H',
                'Accept: application/vnd.github.raw+json',
                f'repos/{SITES}/contents/{path}?ref={sha}',
            )
            if live and path != '.htaccess' and answer(HOST + path, 'GET') != (200, '', value):
                raise ValueError(f'The host does not serve {path} from {sha}')
            local = site / path
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(value)
        rules = parse_rules((site / '.htaccess').read_text(encoding='utf-8'), sha)
        paths = listed_archives(site)
        repositories = {path.rsplit('/', 2)[0] + '/Updates.xml' for path in paths}
        if set(UPDATES) != repositories:
            raise ValueError(f'Deployment {sha} has incomplete component indexes')
        targets = {path: target(rules, site, path) for path in paths}
        if any(
            (url is None and '/testing/' in path) or (url and not ASSET.fullmatch(url))
            for path, url in targets.items()
        ):
            raise ValueError(f'Deployment {sha} has malformed archive targets')
        if live:
            with ThreadPoolExecutor(max_workers=8) as pool:
                observed = pool.map(lambda path: answer(HOST + path, 'HEAD')[:2], targets)
                for (path, url), reply in zip(targets.items(), observed, strict=True):
                    # Full stable repositories serve their own archives.
                    expected = (302, url) if url else (200, '')
                    if reply != expected:
                        raise ValueError(
                            f'The host does not serve the expected archive for {path}'
                        )
        return {
            url.removeprefix(RELEASES[1]).split('/', 1)[0]
            for url in targets.values()
            if url and url.startswith(RELEASES[1])
        }


def component_refs(build: dict) -> set[str]:
    """Keep the dependencies of the two newest releases even if one skipped deployment."""
    tag = build['tag_name']
    record = gh(
        'release',
        'download',
        tag,
        '--repo',
        TEST_BUILDS,
        '--pattern',
        'components.json',
        '--output',
        '-',
    )
    sums = [asset.get('digest') for asset in build['assets'] if asset['name'] == 'components.json']
    if sums != [f'sha256:{hashlib.sha256(record).hexdigest()}']:
        raise ValueError(f'{tag} has no verified component record')
    data = json.loads(record)
    platforms = data['platforms']
    if (
        data['schema'] != 'edi.components/1'
        or f'v{data["version"]}' != tag
        or set(platforms) != set(PLATFORMS)
        or not all(platforms.values())
    ):
        raise ValueError(f'{tag} has an incomplete component record')
    refs = {f'v{entry["version"]}' for parts in platforms.values() for entry in parts.values()}
    return {ref for ref in refs if PREVIEW.fullmatch(ref)}


def plan(deployment: str, selected: str) -> list[dict]:
    """List older releases outside the active, rollback and newest-two reference sets."""
    builds = releases()
    if len(builds) < 3 or builds[0]['tag_name'] != selected:
        return []
    if live_sha() != deployment:
        raise ValueError('The deployment branch moved before pruning')
    commit = json.loads(gh('api', f'repos/{SITES}/git/commits/{deployment}'))
    if len(commit['parents']) != 1:
        return []  # no unambiguous rollback target
    keep = snapshot_refs(deployment, live=True)
    keep.update(snapshot_refs(commit['parents'][0]['sha'], live=False))
    for build in builds[:2]:
        keep.update(component_refs(build))
    return [build for build in builds[2:] if build['tag_name'] not in keep]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--latest', action='store_true', help='print the newest published test tag'
    )
    parser.add_argument('--deployment')
    parser.add_argument('--selected')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.latest:
        if args.deployment or args.selected or args.apply:
            parser.error('--latest only selects a test build')
        builds = releases()
        if builds:
            print(builds[0]['tag_name'])
        return
    if not re.fullmatch(r'[0-9a-f]{40}', args.deployment or '') or not PREVIEW.fullmatch(
        args.selected or ''
    ):
        parser.error('expected an exact deployment commit and a calendar preview tag')
    unused = plan(args.deployment, args.selected)
    for build in unused:
        tag, release_id = build['tag_name'], build['id']
        if args.apply:
            if live_sha() != args.deployment:
                raise ValueError('The deployment branch moved during pruning')
            # Deleting by ID keeps the Git tag reserved. Refuse an object edited during proof.
            endpoint = f'repos/{TEST_BUILDS}/releases/{release_id}'
            current = json.loads(gh('api', endpoint))
            keys = ('id', 'tag_name', 'draft', 'prerelease', 'updated_at')
            if any(current[key] != build[key] for key in keys):
                raise ValueError(f'Release {tag} changed during pruning')
            gh('api', '--method', 'DELETE', endpoint)
        print(f'{"Pruned" if args.apply else "Would prune"} {tag} (release {release_id})')
    if not unused:
        print('No unused test-build pre-releases to prune')


if __name__ == '__main__':
    main()
