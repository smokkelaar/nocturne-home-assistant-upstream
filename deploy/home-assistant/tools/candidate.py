"""Resolve paired upstream artifacts and assemble isolated build contexts."""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import urllib.error
import urllib.request
from versions import require_upgrade

BASE = Path(__file__).resolve().parents[1]
UPSTREAM = 'nightscout/nocturne'
BRIDGE_COMMIT = 'fe91be237ae7d2e4ea920ce67b77b4e33d50dc3b'
RELEASE_032_COMMIT = 'ea4e97c380005dfdd53c157720bd93ba30ef9050'
ACCEPT = ', '.join(['application/vnd.oci.image.index.v1+json',
                   'application/vnd.docker.distribution.manifest.list.v2+json',
                   'application/vnd.oci.image.manifest.v1+json',
                   'application/vnd.docker.distribution.manifest.v2+json'])


class UpstreamNotReady(Exception):
    pass


class UpstreamSuperseded(ValueError):
    pass


def fetch(url, headers=None):
    request = urllib.request.Request(url, headers={'User-Agent': 'nocturne-ha-publisher', **(headers or {})})
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read(10_000_001)
        if len(raw) > 10_000_000:
            raise ValueError('Metadata exceeds size limit')
        digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
        advertised = response.headers.get('Docker-Content-Digest')
        if advertised and digest != advertised:
            raise ValueError('Registry digest mismatch')
        return json.loads(raw), digest


def github(path, repository=UPSTREAM):
    token = os.environ.get('GH_TOKEN')
    return fetch(f'https://api.github.com/repos/{repository}/{path}',
                 {'Authorization': 'Bearer ' + token} if token else {})[0]


def registry(repository, reference, arch, revision=None, labels=None):
    auth = fetch(f'https://ghcr.io/token?service=ghcr.io&scope=repository:{repository}:pull')[0]
    headers = {'Authorization': 'Bearer ' + auth['token'], 'Accept': ACCEPT}
    image, digest = fetch(f'https://ghcr.io/v2/{repository}/manifests/{reference}', headers)
    if 'manifests' in image:
        matches = [m for m in image['manifests'] if m.get('platform', {}).get('os') == 'linux'
                   and m['platform'].get('architecture') == arch]
        if len(matches) != 1:
            raise ValueError('Expected exactly one image for ' + arch)
        digest = matches[0]['digest']
        image, actual = fetch(f'https://ghcr.io/v2/{repository}/manifests/{digest}', headers)
        if actual != digest:
            raise ValueError('Child manifest digest mismatch')
    config_digest = image['config']['digest']
    config, actual = fetch(f'https://ghcr.io/v2/{repository}/blobs/{config_digest}', headers)
    if actual != config_digest or config.get('architecture') != arch or config.get('os') != 'linux':
        raise ValueError('Image platform/config mismatch')
    environment = dict(x.split('=', 1) for x in config.get('config', {}).get('Env', []) if '=' in x)
    label = config.get('config', {}).get('Labels', {}).get('org.opencontainers.image.revision')
    embedded = label or environment.get('GIT_COMMIT')
    if revision and embedded != revision:
        raise ValueError('API source revision mismatch')
    for key, expected in (labels or {}).items():
        if config.get('config', {}).get('Labels', {}).get(key) != expected:
            raise ValueError('HA label mismatch: ' + key)
    return digest


def paired_run(commit, branch=None, repository=UPSTREAM):
    suffix = f'&branch={branch}' if branch else ''
    def source_github(path):
        return github(path) if repository == UPSTREAM else github(path, repository)
    workflow = source_github('actions/workflows/docker-publish.yml')
    workflow_id = workflow.get('id')
    if not isinstance(workflow_id, int) or isinstance(workflow_id, bool) or workflow_id <= 0:
        raise ValueError('Invalid upstream publisher workflow ID')
    runs = source_github(f'actions/workflows/{workflow_id}/runs?per_page=50&head_sha=' + commit + suffix)
    matching = [run for run in runs['workflow_runs'] if run.get('head_sha') == commit]
    for run in matching:
        if run.get('conclusion') != 'success':
            continue
        jobs = source_github(f"actions/runs/{run['id']}/jobs?per_page=100")['jobs']
        names = {j['name']: j['conclusion'] for j in jobs}
        if names.get('build-and-push') == 'success' or all(names.get(k) == 'success'
                for k in ('dotnet-images', 'web-image', 'report')):
            return run['id']
    if not matching or (matching[0].get('status') is not None and matching[0]['status'] != 'completed'):
        raise UpstreamNotReady('Upstream publication has not completed for ' + commit)
    if matching[0].get('conclusion') == 'cancelled':
        raise UpstreamSuperseded('Upstream publication was cancelled for ' + commit)
    raise ValueError('No complete paired upstream publishing run for ' + commit)


def require_successful_main_tests(commit):
    """Keep Main on a tested source revision, even when its images exist."""
    workflow = github('actions/workflows/tests.yml')
    workflow_id = workflow.get('id')
    if not isinstance(workflow_id, int) or isinstance(workflow_id, bool) or workflow_id <= 0:
        raise ValueError('Invalid upstream Tests workflow ID')
    runs = github(f'actions/workflows/{workflow_id}/runs?per_page=50&head_sha={commit}&branch=main')
    matching = [run for run in runs['workflow_runs'] if run.get('head_sha') == commit]
    if not matching or matching[0].get('conclusion') != 'success':
        raise UpstreamNotReady('Upstream Tests have not succeeded for ' + commit)
    return matching[0]['id']


def latest_publishable_main():
    """Peel translation-only skip-CI commits to the source with a publisher run.

    A pending or failed code publication is handled separately by paired_run.
    This function only peels translation commits that intentionally skip CI.
    """
    current = github('commits/main')
    for _ in range(20):
        subject = current.get('commit', {}).get('message', '').split('\n', 1)[0].lower()
        files = current.get('files', [])
        parents = current.get('parents', [])
        if ('[skip ci]' not in subject or not files or len(files) >= 300
                or not all(re.fullmatch(r'src/Web/locales/[A-Za-z0-9_-]+\.po', file.get('filename', ''))
                           for file in files)):
            return current['sha']
        if len(parents) != 1 or not re.fullmatch(r'[0-9a-f]{40}', parents[0].get('sha', '')):
            raise ValueError('Translation-only main commit needs exactly one valid parent')
        current = github('commits/' + parents[0]['sha'])
    raise ValueError('Too many consecutive translation-only main commits')


def last_verified_main_ancestor(current, published=None):
    """Use a newer, fully published main ancestor while the tip is still building.

    GitHub can cancel a publisher run whenever another code commit lands. Only
    successful paired builds on the current ancestry, never a downgrade from
    the store, qualify for this bounded fallback.
    """
    workflow = github('actions/workflows/docker-publish.yml')
    workflow_id = workflow.get('id')
    if not isinstance(workflow_id, int) or isinstance(workflow_id, bool) or workflow_id <= 0:
        raise ValueError('Invalid upstream publisher workflow ID')
    runs = github(f'actions/workflows/{workflow_id}/runs?branch=main&status=success&per_page=30')
    best = None
    for run in runs['workflow_runs']:
        commit = run.get('head_sha')
        if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit):
            continue
        if github(f'compare/{commit}...{current}').get('status') not in ('ahead', 'identical'):
            continue
        if published and github(f'compare/{published}...{commit}').get('status') not in ('ahead', 'identical'):
            continue
        try:
            run_id = paired_run(commit, 'main')
            require_successful_main_tests(commit)
        except (UpstreamNotReady, ValueError):
            continue
        if best is None:
            best = (commit, run_id)
        elif github(f'compare/{best[0]}...{commit}').get('status') == 'ahead':
            best = (commit, run_id)
    return best


def recipe_hash():
    digest = hashlib.sha256()
    for path in sorted(BASE.rglob('*')):
        if path.is_file() and '__pycache__' not in path.parts:
            digest.update(path.relative_to(BASE).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def links(commit, release, wrapper_repository, wrapper_commit, workflow_run, source_repository=UPSTREAM):
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or not re.fullmatch(r'[0-9a-f]{40}', wrapper_commit):
        raise ValueError('Source links require full commit SHAs')
    return {
        'source_url': f'https://github.com/{source_repository}/tree/{commit}',
        'release_url': f'https://github.com/{source_repository}/releases/tag/{release}' if release else None,
        'wrapper_url': f'https://github.com/{wrapper_repository}/tree/{wrapper_commit}/deploy/home-assistant',
        'build_url': f'https://github.com/{source_repository}/actions/runs/{workflow_run}',
    }


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def previous_package(owner_repo, channel):
    try:
        return fetch(f'https://raw.githubusercontent.com/{owner_repo}/home-assistant/{channel}/config.json')[0]
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        return None


def baseline_for_arch(previous, arch):
    # A newly supported architecture has no previous image to restore from.
    # The workflow rehearses cold restore using the candidate itself instead.
    if not previous or arch not in previous['platforms']:
        return ''
    return previous['image'].replace('{arch}', 'aarch64' if arch == 'arm64' else arch)


def require_complete_pr_matrix(matrix, deferred, platforms):
    expected = {(channel, arch) for channel in ('stable', 'main') for arch in platforms}
    included = matrix.get('include', [])
    actual = {(item['channel'], item['arch']) for item in included}
    if deferred or actual != expected or len(included) != len(expected):
        missing = ', '.join(f'{channel}/{arch}' for channel, arch in sorted(expected - actual))
        pending = ', '.join(sorted({item['channel'] for item in deferred}))
        details = []
        if missing:
            details.append('missing ' + missing)
        if pending:
            details.append('upstream publication pending for ' + pending)
        raise ValueError('PR validation requires every Stable/Main image; ' + '; '.join(details))


def select(destination, owner_repo, version, wrapper_commit, platforms, force=False, main_rollout=None):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', owner_repo):
        raise ValueError('Invalid repository')
    require_upgrade(version)
    source_repository = UPSTREAM
    rollout_enabled = main_rollout is not None
    bridge = False
    release_tag = None
    if rollout_enabled:
        if not isinstance(main_rollout, dict) or not {'repository', 'commit', 'commit_at'} <= main_rollout.keys():
            raise ValueError('Main rollout requires repository, commit and commit_at')
        source_repository = main_rollout['repository']
        if source_repository != UPSTREAM or not isinstance(main_rollout['commit'], str) or not re.fullmatch('[0-9a-f]{40}', main_rollout['commit']):
            raise ValueError('Main rollout must identify official Nightscout upstream and an exact commit')
        if not isinstance(main_rollout['commit_at'], str) or datetime.fromisoformat(main_rollout['commit_at'].replace('Z', '+00:00')).tzinfo is None:
            raise ValueError('Main rollout source timestamp must include timezone')
        bridge = 'migration_bridge' in main_rollout
        if bridge and (main_rollout['migration_bridge'] != 'v0.3.0'
                       or main_rollout['commit'] != BRIDGE_COMMIT):
            raise ValueError('Migration bridge requires the exact official Nocturne v0.3.0 commit')
        release_tag = main_rollout.get('release')
        if release_tag is not None and (release_tag != 'v0.3.2'
                                        or main_rollout['commit'] != RELEASE_032_COMMIT or bridge):
            raise ValueError('Release rollout requires the exact official Nocturne v0.3.2 commit')
    release = github('releases/latest') if not rollout_enabled else None
    if release and (release['draft'] or release['prerelease'] or not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', release['tag_name'])):
        raise ValueError('Stable requires a regular published release')
    stable_commit = github('commits/' + release['tag_name'])['sha'] if not main_rollout else main_rollout['commit']
    # Resolve the branch first: a paginated run list can omit the current build.
    # paired_run below requires successful images for this exact source revision.
    # If its publisher is still running, a newer verified ancestor may advance Main.
    main_commit = latest_publishable_main() if not main_rollout else main_rollout['commit']
    recipe = recipe_hash()
    matrix = []
    deferred = []
    for channel, commit, tag in [('stable', stable_commit, release['tag_name'][1:] if release else 'main-' + stable_commit[:7]),
                                 ('main', main_commit, 'main-' + main_commit[:7])]:
        if main_rollout:
            tag = 'main-' + commit[:7]
        previous = None
        try:
            previous = fetch(f'https://raw.githubusercontent.com/{owner_repo}/home-assistant/{channel}/provenance.json')[0]
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        published = previous_package(owner_repo, channel)
        if channel == 'main' and not main_rollout:
            stored_commit = previous.get('commit') if isinstance(previous, dict) else None
            if ((previous is None) != (published is None)
                    or (previous is not None and (not isinstance(stored_commit, str)
                        or not re.fullmatch(r'[0-9a-f]{40}', stored_commit)))):
                reason = 'Main store has no valid source provenance'
                deferred.append({'channel': channel, 'commit': commit, 'reason': reason})
                print(f'::warning title=Main provenance::{reason}; keep the existing store intact.')
                continue
            if stored_commit:
                try:
                    ancestry = github(f'compare/{stored_commit}...{commit}').get('status')
                except (urllib.error.URLError, ValueError, TypeError, KeyError) as error:
                    ancestry = None
                    print(f'::warning title=Main ancestry lookup::{error}')
                if ancestry not in ('ahead', 'identical'):
                    reason = 'Main source is not a verified descendant of the stored source'
                    deferred.append({'channel': channel, 'commit': commit, 'reason': reason})
                    print(f'::warning title=Main ancestry::{reason}; keep the existing store intact.')
                    continue
        if not force and previous and previous['commit'] == commit and previous['recipe'] == recipe and previous['platforms'] == platforms:
            continue
        try:
            run_id = (paired_run(commit, 'main', source_repository) if main_rollout
                      else paired_run(commit, 'main' if channel == 'main' else None))
            if channel == 'main' and not main_rollout:
                require_successful_main_tests(commit)
        except (UpstreamNotReady, UpstreamSuperseded) as error:
            if isinstance(error, UpstreamSuperseded) and (channel != 'main' or main_rollout):
                raise
            fallback = None
            if channel == 'main' and not main_rollout:
                try:
                    fallback = last_verified_main_ancestor(commit, stored_commit)
                except (urllib.error.URLError, ValueError, TypeError, KeyError) as lookup_error:
                    print(f'::warning title=Main verified-ancestor lookup::{lookup_error}; defer Main.')
            if fallback:
                commit, run_id = fallback
                tag = 'main-' + commit[:7]
                if (not force and previous and previous['commit'] == commit
                        and previous['recipe'] == recipe and previous['platforms'] == platforms):
                    continue
            else:
                deferred.append({'channel': channel, 'commit': commit, 'reason': str(error)})
                print(f'::notice title=Upstream publication pending::{channel}: {error}; retry on the next scheduled run.')
                continue
        require_upgrade(version, published['version'] if published else None)
        source_release = 'v0.3.0' if bridge else release_tag
        if source_release is None and channel == 'stable' and not main_rollout:
            source_release = release['tag_name']
        refs = links(commit, source_release, owner_repo, wrapper_commit, run_id, source_repository)
        provenance = {'channel': channel, 'commit': commit,
                      'upstream_tag': '0.3.0' if bridge else release_tag[1:] if release_tag else tag,
                      'upstream_run': run_id, 'recipe': recipe, 'version': version,
                      'wrapper_commit': wrapper_commit, 'repository': owner_repo,
                      'platforms': platforms, 'links': refs,
                      'baseline_image': previous.get('image') if previous else None, 'images': {}}
        provenance['source_repository'] = source_repository
        if bridge:
            provenance.update(migration_bridge='v0.3.0', image_tag=tag)
        elif release_tag:
            provenance['image_tag'] = tag
        request = urllib.request.Request(f'https://raw.githubusercontent.com/{source_repository}/{commit}/.github/workflows/docker-publish.yml', headers={'User-Agent': 'nocturne-ha-publisher'})
        with urllib.request.urlopen(request, timeout=30) as response:
            workflow = response.read(200_000).decode('utf-8')
        pnpm = re.search(r'PNPM_VERSION: [\"\']?([0-9]+\.[0-9]+\.[0-9]+)', workflow)
        if not pnpm:
            request = urllib.request.Request(f'https://raw.githubusercontent.com/{source_repository}/{commit}/src/Web/package.json', headers={'User-Agent': 'nocturne-ha-publisher'})
            with urllib.request.urlopen(request, timeout=30) as response:
                package = json.loads(response.read(200_000))
            package_manager = package.get('packageManager') if isinstance(package, dict) else None
            pnpm = re.fullmatch(r'pnpm@([0-9]+\.[0-9]+\.[0-9]+)', package_manager or '')
            if not pnpm:
                raise ValueError('Upstream must declare a pinned pnpm packageManager or PNPM_VERSION')
        for arch in platforms:
            pins = {kind: registry(f'{source_repository}/nocturne-{kind}', tag, arch,
                                  commit if kind == 'api' else None) for kind in ('api', 'web')}
            provenance['images'][arch] = pins
            context = destination / f'{channel}-{arch}'
            shutil.copytree(BASE / 'shared/rootfs', context / 'rootfs', dirs_exist_ok=True)
            shutil.copytree(BASE / 'shared/build', context / 'build', dirs_exist_ok=True)
            dockerfile = (BASE / 'shared/Dockerfile.in').read_text().replace('{{PNPM_VERSION}}', pnpm[1])
            for kind, pin in pins.items():
                dockerfile = re.sub(rf'FROM ghcr.io/nightscout/nocturne/nocturne-{kind}@sha256:[0-9a-f]{{64}}',
                                   f'FROM ghcr.io/{source_repository}/nocturne-{kind}@{pin}', dockerfile)
            dockerfile = re.sub(r'ARG BUILD_VERSION=\S+', 'ARG BUILD_VERSION=' + version, dockerfile)
            dockerfile = re.sub(r'ARG BUILD_ARCH=\S+', 'ARG BUILD_ARCH=' + ('aarch64' if arch == 'arm64' else arch), dockerfile)
            dockerfile = dockerfile.replace('https://github.com/smokkelaar/nocturne-home-assistant',
                                            'https://github.com/' + owner_repo)
            # Every source from the 0.3.0 bridge on keeps the volume-ownership check in front of run.py.
            dockerfile = dockerfile.replace('ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/opt/nocturne-ha/run.py"]',
                                            'ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/opt/nocturne-ha/bridge_entry.py"]')
            (context / 'Dockerfile').write_text(dockerfile, encoding='utf-8')
            metadata = json.loads((context / 'rootfs/opt/nocturne-ha/version.json').read_text())
            metadata.update(app='0.2.0', package=version, nocturne=tag if channel == 'stable' and not main_rollout else 'main@' + commit[:7],
                            source_commit=commit, base_commit=commit, channel=channel, links=refs,
                            name='Nocturne ' + channel.title(), default_public_url='https://homeassistant.local:' + ('8448' if channel == 'stable' else '8449'),
                            cookie_namespace='NocturneStable_' if channel == 'stable' else 'NocturneMain_')
            metadata['source_repository'] = source_repository
            if rollout_enabled:
                metadata.update(repository=source_repository, commit_at=main_rollout['commit_at'],
                                base='Nocturne main', release='Official main ' + commit[:7],
                                release_url=refs['source_url'],
                                purpose='Use the verified official Nightscout main build without Personal changes.',
                                purpose_url=refs['source_url'], test_url=refs['build_url'])
            elif channel == 'stable':
                metadata.update(nocturne=tag, base='Nocturne v' + tag, release=tag,
                                release_url=refs['release_url'],
                                purpose='Use the newest official Nocturne release.',
                                purpose_url=refs['release_url'], test_url=refs['build_url'])
            else:
                metadata.update(base='Nocturne main', release='Official main ' + commit[:7],
                                release_url=refs['source_url'],
                                purpose='Follow the newest official Nightscout main build without Personal changes.',
                                purpose_url=refs['source_url'], test_url=refs['build_url'])
            if bridge:
                metadata.update(nocturne='0.3.0', base='Nocturne v0.3.0',
                                release='Nocturne 0.3.0 database bridge',
                                release_url=refs['release_url'],
                                purpose='Run the required one-time database migration before Nocturne 0.3.1 or later.',
                                purpose_url=refs['release_url'])
            elif release_tag:
                metadata.update(nocturne=release_tag[1:], base='Nocturne ' + release_tag,
                                release=release_tag[1:], release_url=refs['release_url'],
                                purpose='Use the current official Nocturne release after the 0.3.0 migration bridge.',
                                purpose_url=refs['release_url'])
            write(context / 'rootfs/opt/nocturne-ha/version.json', metadata)
            matrix.append({'channel': channel, 'arch': arch,
                           'hass_arch': 'aarch64' if arch == 'arm64' else arch,
                           'runner': 'ubuntu-24.04-arm' if arch == 'arm64' else 'ubuntu-24.04',
                           'context': context.as_posix(), 'baseline': baseline_for_arch(previous, arch)})
        write(destination / (channel + '.json'), provenance)
    write(destination / 'matrix.json', {'include': matrix})
    write(destination / 'deferred.json', deferred)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--platforms', default='amd64')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--main-rollout', type=Path)
    args = parser.parse_args()
    platforms = args.platforms.split(',')
    if not platforms or any(p not in ('amd64', 'arm64') for p in platforms) or len(set(platforms)) != len(platforms):
        raise SystemExit('Unsupported platforms')
    rollout = json.loads(args.main_rollout.read_text()) if args.main_rollout else None
    select(args.output, args.repository, args.version, args.commit, platforms, args.force, rollout)
