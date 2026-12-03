# SPDX-License-Identifier: BSD-3-Clause
"""Retention protects the deployment and its rollback before any release is deleted."""

import hashlib
import json
import sys

import pytest

import prune_test_builds as pruning


def test_retention_keeps_live_rollback_and_undeployed_dependencies(monkeypatch):
    deployment, previous = 'd' * 40, 'b' * 40

    def gh(*args):
        if 'git/commits/' in args[-1]:
            assert args[-1].endswith(deployment)
            return json.dumps({'parents': [{'sha': previous}]})
        raise AssertionError(args)

    def snapshots(sha, *, live):
        if live:
            assert sha == deployment
            return {'v26.18.6'}
        assert sha == previous
        return {'v26.18.5'}

    all_builds = [{'tag_name': f'v26.18.{i}', 'id': i} for i in range(8, 0, -1)]
    monkeypatch.setattr(pruning, 'gh', gh)
    monkeypatch.setattr(pruning, 'releases', lambda: all_builds)
    monkeypatch.setattr(pruning, 'live_sha', lambda: deployment)
    monkeypatch.setattr(pruning, 'snapshot_refs', snapshots)
    monkeypatch.setattr(
        pruning, 'component_refs', lambda build: {'v26.18.4'} if build['id'] == 7 else set()
    )
    assert [item['id'] for item in pruning.plan(deployment, 'v26.18.8')] == [3, 2, 1]
    assert pruning.plan(deployment, 'v26.18.7') == []
    monkeypatch.setattr(pruning, 'live_sha', lambda: previous)
    with pytest.raises(ValueError, match='branch moved'):
        pruning.plan(deployment, 'v26.18.8')


def test_retention_refuses_an_ambiguous_rollback(monkeypatch):
    deployment = 'd' * 40
    builds = [{'tag_name': f'v26.18.{i}'} for i in (3, 2, 1)]
    monkeypatch.setattr(pruning, 'releases', lambda: builds)
    monkeypatch.setattr(pruning, 'live_sha', lambda: deployment)
    monkeypatch.setattr(
        pruning, 'gh', lambda *_: json.dumps({'parents': [{'sha': 'a' * 40}, {'sha': 'b' * 40}]})
    )

    assert pruning.plan(deployment, 'v26.18.3') == [], 'A merge has no single rollback target.'


def test_live_refs_cover_each_platform_and_refuse_a_different_target(monkeypatch):
    deployed = 'a' * 40
    release = pruning.RELEASES[1] + 'v26.17.10/archive.7z'
    component = (
        '<PackageUpdate><Name>a.b</Name><Version>26.17.10</Version>'
        '<DownloadableArchives>app.7z</DownloadableArchives></PackageUpdate>'
    )
    xml = f'<Updates>{component}</Updates>'.encode()
    rules = [
        'RewriteCond %{REQUEST_FILENAME} !-f\n'
        f'RewriteRule ^{path.removesuffix("Updates.xml")}.*$ {release} [R=302,L]\n'
        for path in pruning.UPDATES
        if '/testing/' in path
    ]
    files = {path: xml for path in pruning.UPDATES}
    files['.htaccess'] = ''.join(rules).encode()
    files[pruning.FEED] = b'{}'

    def gh(*args):
        path, _, ref = args[-1].partition('?ref=')
        assert ref == deployed
        return files[path.split('/contents/', 1)[1]]

    def answer(url, method):
        path = url.removeprefix(pruning.HOST)
        if method == 'GET':
            return (200, '', files[path])
        assert method == 'HEAD'
        return (302, release, b'') if '/testing/' in path else (200, '', b'')

    monkeypatch.setattr(pruning, 'gh', gh)
    monkeypatch.setattr(pruning, 'answer', answer)
    assert pruning.snapshot_refs(deployed, live=True) == {'v26.17.10'}
    assert pruning.snapshot_refs(deployed, live=False) == {'v26.17.10'}
    monkeypatch.setattr(
        pruning,
        'answer',
        lambda url, method: (403, '', b'') if method == 'HEAD' else answer(url, method),
    )
    with pytest.raises(ValueError, match='does not serve the expected archive'):
        pruning.snapshot_refs(deployed, live=True)


def test_component_dependencies_are_bound_to_the_uploaded_record(monkeypatch):
    record = json.dumps(
        {
            'version': '26.18.4',
            'schema': 'edi.components/1',
            'platforms': {
                platform: {'app': {'version': '26.18.1'}} for platform in pruning.PLATFORMS
            },
        }
    ).encode()
    asset = {'name': 'components.json', 'digest': f'sha256:{hashlib.sha256(record).hexdigest()}'}
    build = {'tag_name': 'v26.18.4', 'assets': [asset]}
    monkeypatch.setattr(pruning, 'gh', lambda *_args: record)
    assert pruning.component_refs(build) == {'v26.18.1'}
    asset['digest'] = None
    with pytest.raises(ValueError, match='no verified component record'):
        pruning.component_refs(build)


def test_release_listing_orders_counters_and_ignores_drafts(monkeypatch):
    def release(tag, *, draft=False, prerelease=True):
        return {'tag_name': tag, 'draft': draft, 'prerelease': prerelease}

    monkeypatch.setattr(
        pruning,
        'gh',
        lambda *_args: json.dumps(
            [
                [release('v26.18.2'), release('v26.18.11', draft=True)],
                [
                    release('v26.18.10'),
                    release('v26.18.12', prerelease=False),
                    release('v2026.11.0'),
                ],
            ]
        ),
    )
    assert [item['tag_name'] for item in pruning.releases()] == ['v26.18.10', 'v26.18.2']


def test_apply_rechecks_identity_and_deletes_only_by_release_id(monkeypatch):
    deployment = 'd' * 40
    release = dict(id=14, tag_name='v26.18.1', draft=False, prerelease=True, updated_at='then')
    requests = []
    updated = dict(release, prerelease=False)

    def gh(*args):
        requests.append(args)
        return json.dumps(updated)

    monkeypatch.setattr(pruning, 'gh', gh)
    monkeypatch.setattr(pruning, 'plan', lambda *_args: [release])
    monkeypatch.setattr(pruning, 'live_sha', lambda: deployment)
    monkeypatch.setattr(
        sys, 'argv', ['prune', '--deployment', deployment, '--selected', 'v26.18.5']
    )
    pruning.main()
    assert requests == []

    sys.argv.append('--apply')
    with pytest.raises(ValueError, match='changed during pruning'):
        pruning.main()
    endpoint = f'repos/{pruning.TEST_BUILDS}/releases/14'
    assert requests == [('api', endpoint)]

    updated.update(release)
    pruning.main()
    assert requests[-1] == ('api', '--method', 'DELETE', endpoint)
