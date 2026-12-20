#!/usr/bin/env python3
"""Create a dev-only image PR using GitHub APIs; never commit to main or merge a PR."""
import base64
import json
import os
import re
import subprocess

from update_image_values import InvalidInput, image_paths, inputs_from_env, patch_all, validate

REPO = 'kdt-ureka/ureka-gitops'
API = 'repos/' + REPO


class ApiError(RuntimeError):
    pass


class GitHub:
    def call(self, method, path, data=None, *, source=False, paginate=False, absent=False):
        env = dict(os.environ, GH_HOST='github.com')
        if source:
            env['GH_TOKEN'] = env.get('SOURCE_GITHUB_TOKEN', '')
        if not env.get('GH_TOKEN'):
            raise ApiError('required authentication is missing')
        command = ['gh', 'api', '--method', method, path]
        if paginate:
            command += ['--paginate', '--slurp']
        if data is not None:
            command += ['--input', '-']
        result = subprocess.run(command, input=None if data is None else json.dumps(data),
                                env=env, capture_output=True, text=True)
        if result.returncode:
            # No raw errors: they may echo request content or authentication details.
            if absent and 'HTTP 404' in result.stderr:
                return None
            raise ApiError('GitHub API request failed')
        value = json.loads(result.stdout)
        return [item for page in value for item in page] if paginate else value


def marker(service, sha):
    return '<!-- ureka-dev-image:' + service + ':' + sha + ' -->'


def owned_sha(pr, service, bot):
    head = pr.get('head') or {}
    body = pr.get('body') or ''
    match = re.match(r'<!-- ureka-dev-image:' + re.escape(service) + r':([0-9a-f]{40}) -->\n', body)
    if (not match or (pr.get('user') or {}).get('login') != bot
            or (head.get('repo') or {}).get('full_name') != REPO or (pr.get('base') or {}).get('ref') != 'main'
            or head.get('ref') != 'auto/dev-image-' + service + '-' + match[1][:7]):
        return None
    return match[1]


def is_newer(api, source_repo, old, new):
    if old == new:
        return True
    status = api.call('GET', 'repos/' + source_repo + '/compare/' + old + '...' + new, source=True)['status']
    if status == 'behind':
        return False
    if status != 'ahead':
        raise InvalidInput('source commits diverged; manual review required')
    return True


def pr_body(values, old_tag, old_digest, paths=()):
    service, sha = values['service'], values['source_sha']
    return (marker(service, sha) + '\n\n'
            + '서비스 커밋: https://github.com/' + values['source_repo'] + '/commit/' + sha + '\n'
            + '게시 CI: ' + values['source_run_url'] + '\n\n'
            + '- tag: `' + values['tag'] + '`\n- digest: `' + values['digest'] + '`\n\n'
            + ('변경 파일(같은 이미지 쌍): ' + ', '.join('`' + p + '`' for p in paths) + '\n\n' if len(paths) > 1 else '')
            + 'EKS dev만 변경합니다. prod는 dev 확인 뒤 별도 PR로 승격합니다. kind는 변경하지 않습니다.\n\n'
            + '되돌리기: 이 PR을 revert하거나 아래 이전 쌍을 별도 PR로 복원합니다.\n'
            + '- 이전 tag: `' + old_tag + '`\n- 이전 digest: `' + old_digest + '`\n')


def verify_files(api, branch, paths, after):
    """The branch must hold exactly the expected text in the target files and change nothing else."""
    for path in paths:
        current = api.call('GET', API + '/contents/' + path + '?ref=' + branch)
        if base64.b64decode(current['content']).decode('utf-8') != after[path]:
            raise InvalidInput('existing branch differs; manual review required')
    files = [item['filename'] for item in api.call('GET', API + '/compare/main...' + branch).get('files', [])]
    if sorted(files) != sorted(paths):
        raise InvalidInput('existing branch differs; manual review required')


def check_branch(api, branch, main_sha, paths, after, head):
    commit = api.call('GET', API + '/git/commits/' + head)
    if [parent.get('sha') for parent in commit.get('parents', [])] != [main_sha]:
        raise InvalidInput('existing branch differs; manual review required')
    verify_files(api, branch, paths, after)


def create_commit(api, main_sha, service, paths, after):
    base_tree = api.call('GET', API + '/git/commits/' + main_sha)['tree']['sha']
    tree = api.call('POST', API + '/git/trees', {
        'base_tree': base_tree,
        'tree': [{'path': path, 'mode': '100644', 'type': 'blob', 'content': after[path]} for path in paths]})
    commit = api.call('POST', API + '/git/commits', {
        'message': 'chore: EKS dev ' + service + ' 이미지 갱신 (자동)', 'tree': tree['sha'], 'parents': [main_sha]})
    if not re.fullmatch(r'[0-9a-f]{40}', commit['sha']):
        raise InvalidInput('invalid commit')
    return commit['sha']


def run(api, values, bot):
    validate(**values)
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*\[bot\]', bot):
        raise InvalidInput('invalid app actor')
    service, sha = values['service'], values['source_sha']
    paths = image_paths(service)
    branch = 'auto/dev-image-' + service + '-' + sha[:7]
    main_sha = api.call('GET', API + '/git/ref/heads/main')['object']['sha']
    if not re.fullmatch(r'[0-9a-f]{40}', main_sha):
        raise InvalidInput('invalid base commit')
    originals = {path: api.call('GET', API + '/contents/' + path + '?ref=' + main_sha) for path in paths}
    before = {path: base64.b64decode(originals[path]['content']).decode('utf-8') for path in paths}
    after, old_tag, old_digest = patch_all(before, service, values['tag'], values['digest'])
    if after == before:
        return 'already deployed to dev; no PR needed'
    if old_tag == values['tag']:
        raise InvalidInput('immutable source tag has a different digest')
    # Caller token reads its own private source repository; App token writes only gitops.
    reachable = api.call('GET', 'repos/' + values['source_repo'] + '/compare/' + sha + '...main', source=True)['status']
    if reachable not in ('ahead', 'identical'):
        raise InvalidInput('source commit is not on main')
    if not is_newer(api, values['source_repo'], old_tag[4:], sha):
        return 'older than current dev; skipped'
    pulls = api.call('GET', API + '/pulls?state=open&base=main&per_page=100', paginate=True)
    own = [pr for pr in pulls if owned_sha(pr, service, bot)]
    for pr in own:
        if not is_newer(api, values['source_repo'], owned_sha(pr, service, bot), sha):
            return 'older than pending automatic PR; skipped'
    matching = [pr for pr in pulls if (pr.get('head') or {}).get('ref') == branch
                and ((pr.get('head') or {}).get('repo') or {}).get('full_name') == REPO]
    if any(not owned_sha(pr, service, bot) for pr in matching):
        raise InvalidInput('branch has a non-automation PR; refusing to modify it')
    existing = api.call('GET', API + '/git/ref/heads/' + branch, absent=True)
    if len(paths) > 1:
        # Several files go in ONE commit created before the branch exists, so the branch never
        # shows a half-written state. Any existing branch must be exactly that one commit.
        if existing:
            check_branch(api, branch, main_sha, paths, after, existing['object']['sha'])
        elif api.call('GET', API + '/git/ref/heads/main')['object']['sha'] != main_sha:
            raise InvalidInput('main changed; rerun after reading new state')
        else:
            commit = create_commit(api, main_sha, service, paths, after)
            api.call('POST', API + '/git/refs', {'ref': 'refs/heads/' + branch, 'sha': commit})
    else:
        path = paths[0]
        write_content = not existing
        if existing:
            # Reruns never force-push/reset an existing branch. Refuse human edits or SHA7 collisions.
            current = api.call('GET', API + '/contents/' + path + '?ref=' + branch)
            text = base64.b64decode(current['content']).decode('utf-8')
            files = api.call('GET', API + '/compare/main...' + branch).get('files', [])
            if existing['object']['sha'] == main_sha and text == before[path]:
                # Resume a branch creation whose subsequent contents write failed.
                write_content = True
            elif text != after[path] or len(files) != 1 or files[0]['filename'] != path:
                raise InvalidInput('existing branch differs; manual review required')
        # Detect base changes before writes. A rerun reads the new main instead of racing a deployment.
        if api.call('GET', API + '/git/ref/heads/main')['object']['sha'] != main_sha:
            raise InvalidInput('main changed; rerun after reading new state')
        if not existing:
            api.call('POST', API + '/git/refs', {'ref': 'refs/heads/' + branch, 'sha': main_sha})
        if write_content:
            api.call('PUT', API + '/contents/' + path, {
                'branch': branch, 'message': 'chore: EKS dev ' + service + ' 이미지 갱신 (자동)',
                'sha': originals[path]['sha'], 'content': base64.b64encode(after[path].encode()).decode()})
    # Re-read the final branch before any PR is created or any older PR is closed.
    head = api.call('GET', API + '/git/ref/heads/' + branch)['object']['sha']
    verify_files(api, branch, paths, after)
    if api.call('GET', API + '/git/ref/heads/' + branch)['object']['sha'] != head:
        raise InvalidInput('branch changed during verification; rerun')
    if matching:
        pr = matching[0]
        # Preserve the original rollback pair/body on idempotent reruns.
    else:
        pr = api.call('POST', API + '/pulls', {
            'base': 'main', 'head': branch,
            'title': 'chore: EKS dev ' + service + ' 이미지를 ' + sha[:7] + '로 갱신 (자동)',
            'body': pr_body(values, old_tag, old_digest, paths)})
    # Create/verify the replacement first; never close the only proposal before a new PR exists.
    for old in own:
        if old['number'] != pr['number']:
            api.call('PATCH', API + '/pulls/' + str(old['number']), {'state': 'closed'})
    return 'https://github.com/' + REPO + '/pull/' + str(pr['number'])


def main():
    values = inputs_from_env()
    try:
        validate(**values)
        if (os.environ.get('CALLER_EVENT') != 'push' or os.environ.get('CALLER_REF') != 'refs/heads/main'
                or values['source_repo'] != os.environ.get('CALLER_REPO')
                or values['source_sha'] != os.environ.get('CALLER_SHA')
                or values['source_run_url'] != os.environ.get('CALLER_RUN_URL')):
            raise InvalidInput('caller does not match a main push')
        print(run(GitHub(), values, os.environ.get('APP_BOT', '')))
    except (InvalidInput, ApiError, OSError, ValueError, KeyError, TypeError):
        raise SystemExit('Dev image PR update failed; raw inputs and API output suppressed.')


if __name__ == '__main__':
    main()
