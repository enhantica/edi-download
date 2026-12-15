# SPDX-License-Identifier: BSD-3-Clause
"""The testing channel beside a release: test-build indexes, their redirects and the testing feed.

Run with ``python -m pytest tests`` from the repository root. No network: the sites are built here.
"""

import io
import json
import re
import sys
import tarfile
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_site  # noqa: E402
import redirects  # noqa: E402

PLATFORMS = ('linux-x86_64', 'macos-arm64', 'windows-x86_64')
COMPONENT = r'(org\.easydiffraction(?:\.[A-Za-z0-9_-]+)+)'
ARCHIVE = r'([A-Za-z][A-Za-z0-9._-]*\.7z)'
EDI = 'https://github.com/enhantica/edi/releases/download'
TESTS = 'https://github.com/enhantica/edi-test-builds/releases/download'


def rules(where: str, platform: str, test_builds: tuple[str, ...] = ()) -> str:
    """Redirect rules as edi's tools/release/distribution.py writes them for one platform."""
    pairs = []
    if test_builds:
        pairs.append(('(' + '|'.join(re.escape(v) for v in test_builds) + ')', TESTS))
    pairs.append(
        (r'((?:[0-9]{4}\.(?:0[1-9]|1[0-2])\.(?:0|[1-9][0-9]*)|[1-9][0-9]\.[1-9][0-9]*))', EDI)
    )
    return ''.join(
        'RewriteCond %{REQUEST_FILENAME} !-f\n'
        f'RewriteRule ^{where}/{COMPONENT}/{versions}{ARCHIVE}$'
        f' {base}/v$2/component-{platform}-$1-$2$3 [R=302,L]\n'
        for versions, base in pairs
    )


def index(folder: Path, name: str, where: str, packages: dict[str, str], rule_text: str) -> Path:
    """A repository index archive: Updates.xml, each component's meta.7z and .sha1, the rules."""
    files = {
        f'{where}/Updates.xml': '<Updates>'
        + ''.join(
            f'<PackageUpdate><Name>{n}</Name><Version>{v}</Version>'
            '<DownloadableArchives>content.7z</DownloadableArchives></PackageUpdate>'
            for n, v in packages.items()
        )
        + '</Updates>',
        f'{where}/redirect.htaccess': rule_text,
    }
    for component, version in packages.items():
        files[f'{where}/{component}/{version}meta.7z'] = 'meta'
        files[f'{where}/{component}/{version}content.7z.sha1'] = 'sha1'
    path = folder / name
    with tarfile.open(path, 'w:gz') as archive:
        for member, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


@pytest.fixture
def site(tmp_path: Path) -> Path:
    """A site from release 26.20's indexes and test build 26.20.1's, which reuses 26.20's app."""
    assets, testing, site = tmp_path / 'assets', tmp_path / 'testing', tmp_path / 'site'
    for folder in (assets, testing, site):
        folder.mkdir()
    app, voice = 'org.easydiffraction.app', 'org.easydiffraction.app.voice'
    for platform in PLATFORMS:
        where = f'repository/{platform}'
        index(
            assets,
            f'repoindex-stable-{platform}.tar.gz',
            where,
            {app: '26.20'},
            rules(where, platform),
        )
        where = f'repository/testing/{platform}'
        index(
            testing,
            f'repoindex-testing-{platform}.tar.gz',
            where,
            {app: '26.20', voice: '26.20.1'},
            rules(where, platform, ('26.19', '26.20.1')),
        )
    build_site.write_repositories(assets, site, None, '26.20', testing)
    return site


def test_test_build_archives_redirect_to_their_pre_release(site: Path) -> None:
    found = redirects.archive_redirects(site)
    platform = 'linux-x86_64'
    voice = f'repository/testing/{platform}/org.easydiffraction.app.voice/26.20.1content.7z'
    assert (
        found[voice]
        == f'{TESTS}/v26.20.1/component-{platform}-org.easydiffraction.app.voice-26.20.1content.7z'
    )
    # An unchanged component of the test build keeps the release's archive, on edi's release.
    reused = f'repository/testing/{platform}/org.easydiffraction.app/26.20content.7z'
    assert (
        found[reused]
        == f'{EDI}/v26.20/component-{platform}-org.easydiffraction.app-26.20content.7z'
    )
    stable = f'repository/{platform}/org.easydiffraction.app/26.20content.7z'
    assert (
        found[stable]
        == f'{EDI}/v26.20/component-{platform}-org.easydiffraction.app-26.20content.7z'
    )
    assert len(found) == 9
    # The .sha1 files stay on the host.
    assert (site / f'{voice}.sha1').is_file()


def test_a_rule_to_another_repository_is_refused() -> None:
    text = rules('repository/testing/linux-x86_64', 'linux-x86_64', ('26.21',)).replace(
        'edi-test-builds', 'edi-other'
    )
    with pytest.raises(SystemExit, match='not a rule the download site takes'):
        redirects.parse_rules(text, 'redirect.htaccess')


def test_host_readback_requires_the_new_testing_site(site: Path, monkeypatch) -> None:
    host = 'https://downloads.example/'
    links = redirects.archive_redirects(site)
    feed = site / 'releases/testing-v2.json'
    feed.parent.mkdir()
    feed.write_text('staged feed')
    unavailable = 'repository/testing/macos-arm64/'

    def host_answer(url: str, _method: str):
        path = url.removeprefix(host)
        if path.startswith(unavailable):
            return 404, '', b''
        if path in links:
            return 302, links[path], b''
        return 200, '', (site / path).read_bytes()

    monkeypatch.setattr(redirects, 'answer', host_answer)
    with pytest.raises(SystemExit, match=unavailable):
        redirects.readback(site, host, wait=-1)
    unavailable = 'releases/testing-v2.json'
    with pytest.raises(SystemExit, match=unavailable):
        redirects.readback(site, host, wait=-1)
    unavailable = 'unused'
    redirects.readback(site, host, wait=-1)


def test_host_readback_checks_each_release_in_a_repository(site: Path, monkeypatch) -> None:
    host = 'https://downloads.example/'
    links = redirects.archive_redirects(site)
    feed = site / 'releases/testing-v2.json'
    feed.parent.mkdir()
    feed.write_text('staged feed')
    where = 'repository/testing/linux-x86_64/'
    releases = {
        url.split('/releases/download/')[1].split('/')[0]
        for path, url in links.items()
        if path.startswith(where)
    }
    assert len(releases) == 2

    for stale in sorted(releases):

        def host_answer(url: str, _method: str, stale: str = stale):
            path = url.removeprefix(host)
            if path in links and path.startswith(where) and f'/{stale}/' in links[path]:
                return 404, '', b''
            if path in links:
                return 302, links[path], b''
            return 200, '', (site / path).read_bytes()

        monkeypatch.setattr(redirects, 'answer', host_answer)
        with pytest.raises(SystemExit, match=where):
            redirects.readback(site, host, wait=-1)


def test_a_testing_index_holds_only_its_own_repository(tmp_path: Path) -> None:
    where = 'repository/testing/linux-x86_64'
    good = index(
        tmp_path,
        'repoindex-testing-linux-x86_64.tar.gz',
        where,
        {'org.easydiffraction.app': '26.21'},
        rules(where, 'linux-x86_64', ('26.21',)),
    )
    with tarfile.open(good) as opened:
        build_site.check_members(opened.getmembers(), good.name, index=True)
    # The same files at the stable path are not the testing repository's.
    stray = index(
        tmp_path,
        'repoindex-testing-macos-arm64.tar.gz',
        'repository/macos-arm64',
        {'org.easydiffraction.app': '26.21'},
        rules('repository/macos-arm64', 'macos-arm64'),
    )
    with tarfile.open(stray) as opened, pytest.raises(SystemExit, match='must not serve'):
        build_site.check_members(opened.getmembers(), stray.name, index=True)


def test_three_testing_indexes_are_required(tmp_path: Path) -> None:
    assets, testing = tmp_path / 'assets', tmp_path / 'testing'
    assets.mkdir()
    testing.mkdir()
    for platform in PLATFORMS:
        where = f'repository/{platform}'
        index(
            assets,
            f'repoindex-stable-{platform}.tar.gz',
            where,
            {'org.easydiffraction.app': '26.20'},
            rules(where, platform),
        )
    with pytest.raises(SystemExit, match='three testing repository indexes'):
        build_site.write_repositories(assets, tmp_path / 'site', None, '26.20', testing)


def version_key(version: str) -> tuple[int, int]:
    year, number = version.split('.')
    return int(year), int(number)


@pytest.mark.parametrize(
    ('build', 'release', 'served'),
    [
        ('26.21', '26.20', 'testing'),
        ('26.21', '26.22', 'release'),
        ('26.18.1', '26.18', 'testing'),
        ('26.18.9', '26.19', 'release'),
        (None, '26.20', 'release'),
    ],
)
def test_testing_feed_is_the_newer_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: str | None, release: str, served: str
) -> None:
    monkeypatch.setitem(sys.modules, 'versions', types.SimpleNamespace(version_key=version_key))
    assets, testing, releases = tmp_path / 'assets', tmp_path / 'testing', tmp_path / 'releases'
    for folder in (assets, testing, releases):
        folder.mkdir()
    (assets / 'release-history.json').write_text(json.dumps({'releases': [{'version': release}]}))
    if build:
        (testing / 'release-history.json').write_text(
            json.dumps({'releases': [{'version': build}]})
        )
    build_site.write_testing_feed(assets, testing if build else None, releases, release)
    written = json.loads((releases / 'testing-v2.json').read_text())['releases'][0]['version']
    assert written == (build if served == 'testing' else release)
    assert not (releases / 'testing.json').exists()


def test_a_tag_from_before_test_builds_serves_the_release_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, 'versions', None)  # import fails, as at an old tag
    assets, testing, releases = tmp_path / 'assets', tmp_path / 'testing', tmp_path / 'releases'
    for folder in (assets, testing, releases):
        folder.mkdir()
    (assets / 'release-history.json').write_text('{"releases": [{"version": "2026.11.0"}]}')
    (testing / 'release-history.json').write_text('{"releases": [{"version": "26.21"}]}')
    build_site.write_testing_feed(assets, testing, releases, '2026.11.0')
    assert '2026.11.0' in (releases / 'testing-v2.json').read_text()
