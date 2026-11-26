import base64
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import update_image_values as values
import open_dev_image_pr as prs

OLD = 'b' * 40
NEW = 'c' * 40
DIGEST = 'sha256:' + 'd' * 64
BOT = 'image-pr[bot]'


def inputs():
    return dict(service='recommend', tag='sha-' + NEW, digest=DIGEST,
                source_repo='kdt-ureka/ureka-recommend', source_sha=NEW,
                source_run_url='https://github.com/kdt-ureka/ureka-recommend/actions/runs/1')


def fixture():
    return ('# unchanged header\nimage:\n  requireRegistry: true\n  repository: ureka/recommend\n'
            '  tag: sha-' + OLD + '\n  digest: sha256:' + 'a' * 64 + '\n  pullPolicy: IfNotPresent\n'
            'resources:\n  requests:\n    cpu: 50m\n')


class ValuesTests(unittest.TestCase):
    def test_valid_inputs(self):
        values.validate(**inputs())

    def test_bad_service_and_path_traversal(self):
        for service in ('../prod', 'recommend/../../auth', 'Recommend', '', 'ingest'):
            with self.subTest(service=service), self.assertRaises(values.InvalidInput):
                values.validate(**{**inputs(), 'service': service})

    def test_bad_tag_digest_provenance(self):
        for key, bad in [('tag', 'sha-short'), ('tag', 'sha-' + NEW + '\n'),
                         ('digest', 'sha256:short'), ('digest', DIGEST.upper()),
                         ('digest', DIGEST + '\n'), ('source_sha', 'e' * 40),
                         ('source_repo', 'other/ureka-recommend'), ('source_repo', 'kdt-ureka/ureka-auth'),
                         ('source_run_url', 'https://example.invalid/run'),
                         ('source_run_url', inputs()['source_run_url'] + '\n')]:
            with self.subTest(key=key), self.assertRaises(values.InvalidInput):
                values.validate(**{**inputs(), key: bad})

    def test_two_lines_only_and_previous_pair(self):
        after, old_tag, old_digest = values.patch_values(fixture(), 'recommend', 'sha-' + NEW, DIGEST)
        expected = fixture().replace('sha-' + OLD, 'sha-' + NEW).replace('sha256:' + 'a' * 64, DIGEST)
        self.assertEqual(after, expected)
        self.assertEqual((old_tag, old_digest), ('sha-' + OLD, 'sha256:' + 'a' * 64))

    def test_missing_duplicate_wrong_repo_or_wrong_block(self):
        for bad in (fixture().replace('  tag: sha-' + OLD + '\n', ''),
                    fixture().replace('  digest: sha256:' + 'a' * 64 + '\n', ''),
                    fixture() + '  tag: sha-' + OLD + '\n',
                    fixture() + '  digest: sha256:' + 'a' * 64 + '\n',
                    fixture() + '  tag: invalid\n',
                    fixture() + '  tag : invalid\n',
                    fixture() + 'image: # duplicate\n',
                    fixture().replace('ureka/recommend', 'ureka/auth'),
                    fixture().replace('  repository:', '    repository:'),
                    fixture().replace('image:\n', 'image:\nimage:\n'),
                    fixture().replace('image:\n', 'other:\n')):
            with self.subTest(), self.assertRaises(values.InvalidInput):
                values.patch_values(bad, 'recommend', 'sha-' + NEW, DIGEST)

    def test_dev_only_and_idempotent_file_update(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            dev = root / values.image_path('recommend')
            dev.parent.mkdir(parents=True)
            dev.write_text(fixture())
            others = [root / 'environments/eks/prod/ureka-recommend.yaml',
                      root / 'environments/kind/dev/ureka-recommend.yaml',
                      root / values.image_path('auth')]
            for path in others:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('unchanged')
            self.assertTrue(values.update_file(root, 'recommend', 'sha-' + NEW, DIGEST)[0])
            self.assertFalse(values.update_file(root, 'recommend', 'sha-' + NEW, DIGEST)[0])
            self.assertTrue(all(path.read_text() == 'unchanged' for path in others))

    def test_symlink_target_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / values.image_path('recommend')
            target.parent.mkdir(parents=True)
            outside = root / 'untouched.yaml'
            outside.write_text(fixture())
            target.symlink_to(outside)
            with self.assertRaises(values.InvalidInput):
                values.update_file(root, 'recommend', 'sha-' + NEW, DIGEST)
            self.assertEqual(outside.read_text(), fixture())

    def test_current_six_service_files_match_strict_format(self):
        for service in values.SERVICES:
            text = (ROOT / values.image_path(service)).read_text()
            after, _, _ = values.patch_values(text, service, 'sha-' + NEW, DIGEST)
            self.assertIn('  repository: ureka/' + service + '\n', after)


class FakeGitHub:
    def __init__(self):
        self.main = 'a' * 40
        self.before = fixture()
        self.branch = None
        self.branch_text = None
        self.files = [{'filename': values.image_path('recommend')}]
        self.pulls = []
        self.calls = []
        self.status = {}
        self.fail_pull = False
        self.lose_ref_response = False
        self.base_changed = False
        self.main_reads = 0

    def call(self, method, path, data=None, **options):
        self.calls.append((method, path, data, options))
        if method == 'GET' and path == prs.API + '/git/ref/heads/main':
            self.main_reads += 1
            sha = 'f' * 40 if self.base_changed and self.main_reads > 1 else self.main
            return {'object': {'sha': sha}}
        if method == 'GET' and path.startswith('repos/kdt-ureka/ureka-recommend/compare/'):
            return {'status': self.status.get(path.split('/compare/')[1], 'ahead')}
        if method == 'GET' and '/contents/' in path:
            text = self.before if path.endswith('?ref=' + self.main) else self.branch_text
            return {'content': base64.b64encode(text.encode()).decode(), 'sha': 'synthetic-blob'}
        if method == 'GET' and '/pulls?' in path:
            return [pr for pr in self.pulls if pr.get('state', 'open') == 'open']
        if method == 'GET' and '/git/ref/heads/auto/' in path:
            return self.branch
        if method == 'GET' and '/compare/main...' in path:
            return {'files': self.files}
        if method == 'POST' and path.endswith('/git/refs'):
            self.branch = {'object': {'sha': self.main}}
            self.branch_text = self.before
            if self.lose_ref_response:
                self.lose_ref_response = False
                raise prs.ApiError('lost response')
            return self.branch
        if method == 'PUT' and '/contents/' in path:
            self.branch_text = base64.b64decode(data['content']).decode()
            self.branch = {'object': {'sha': 'e' * 40}}
            return {'commit': {'sha': 'e' * 40}}
        if method == 'POST' and path.endswith('/pulls'):
            if self.fail_pull:
                raise prs.ApiError('pull creation failed')
            pr = self.pr(NEW, 10)
            pr.update(body=data['body'], title=data['title'])
            self.pulls.append(pr)
            return pr
        if method == 'PATCH' and '/pulls/' in path:
            number = int(path.rsplit('/', 1)[1])
            next(pr for pr in self.pulls if pr['number'] == number)['state'] = data['state']
            return {}
        raise AssertionError('unexpected mocked API request')

    @staticmethod
    def pr(sha, number):
        return {'number': number, 'body': prs.marker('recommend', sha) + '\n\nfixture',
                'user': {'login': BOT}, 'base': {'ref': 'main'},
                'head': {'ref': 'auto/dev-image-recommend-' + sha[:7], 'repo': {'full_name': prs.REPO}}}

    def writes(self):
        return [c for c in self.calls if c[0] != 'GET']


class PullRequestTests(unittest.TestCase):
    def test_new_pr_is_dev_only_with_rollback_and_links(self):
        api = FakeGitHub()
        self.assertTrue(prs.run(api, inputs(), BOT).endswith('/pull/10'))
        write = next(c for c in api.writes() if c[0] == 'PUT')
        self.assertIn('/contents/environments/eks/dev/ureka-recommend.yaml', write[1])
        self.assertEqual(write[2]['branch'], 'auto/dev-image-recommend-' + NEW[:7])
        self.assertNotEqual(write[2]['branch'], 'main')
        body = api.pulls[0]['body']
        for value in (OLD, DIGEST, inputs()['source_run_url'], '/commit/' + NEW, 'prod'):
            self.assertIn(value, body)

    def test_rerun_creates_no_duplicate_commit_or_pr(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.calls.clear()
        prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())
        self.assertEqual(len(api.pulls), 1)

    def test_replacement_created_before_old_owned_pr_closed(self):
        api = FakeGitHub()
        api.pulls = [api.pr(OLD, 2)]
        prs.run(api, inputs(), BOT)
        writes = api.writes()
        self.assertLess(next(i for i, c in enumerate(writes) if c[1].endswith('/pulls')),
                        next(i for i, c in enumerate(writes) if c[0] == 'PATCH'))
        self.assertEqual(api.pulls[0]['state'], 'closed')

    def test_failure_creating_new_pr_does_not_close_previous(self):
        api = FakeGitHub()
        api.pulls = [api.pr(OLD, 2)]
        api.fail_pull = True
        with self.assertRaises(prs.ApiError):
            prs.run(api, inputs(), BOT)
        self.assertNotIn('state', api.pulls[0])
        api.fail_pull = False
        prs.run(api, inputs(), BOT)
        self.assertEqual(api.pulls[0]['state'], 'closed')

    def test_lost_branch_response_can_resume_without_force_reset(self):
        api = FakeGitHub()
        api.lose_ref_response = True
        with self.assertRaises(prs.ApiError):
            prs.run(api, inputs(), BOT)
        prs.run(api, inputs(), BOT)
        self.assertEqual(len(api.pulls), 1)
        self.assertFalse(any(c[0] == 'PATCH' and '/git/refs' in c[1] for c in api.calls))

    def test_late_older_image_cannot_replace_dev_or_pending(self):
        for pending in (False, True):
            api = FakeGitHub()
            if pending:
                api.pulls = [api.pr('e' * 40, 2)]
                api.status['e' * 40 + '...' + NEW] = 'behind'
            else:
                api.status[OLD + '...' + NEW] = 'behind'
            prs.run(api, inputs(), BOT)
            self.assertFalse(api.writes())

    def test_source_not_on_main_is_rejected(self):
        api = FakeGitHub()
        api.status[NEW + '...main'] = 'diverged'
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_invalid_input_never_calls_api(self):
        api = Mock()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, {**inputs(), 'service': '../prod'}, BOT)
        api.call.assert_not_called()

    def test_human_pr_is_not_adopted(self):
        api = FakeGitHub()
        human = api.pr(NEW, 3)
        human['user']['login'] = 'human'
        api.pulls = [human]
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_existing_branch_with_other_files_is_rejected(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.files.append({'filename': 'environments/eks/prod/ureka-recommend.yaml'})
        api.calls.clear()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_sha7_collision_and_manual_image_edits_are_rejected(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.branch_text = api.branch_text.replace('sha-' + NEW, 'sha-' + 'e' * 40)
        api.calls.clear()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_manual_non_image_edit_in_target_file_is_rejected(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.branch_text += '\nreplicaCount: 99\n'
        api.calls.clear()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_deleted_fork_repository_is_ignored(self):
        api = FakeGitHub()
        fork = api.pr(NEW, 3)
        fork['head']['repo'] = None
        api.pulls = [fork]
        prs.run(api, inputs(), BOT)
        self.assertNotIn('state', fork)
        self.assertEqual(len(api.pulls), 2)

    def test_source_calls_use_only_caller_read_token(self):
        result = Mock(returncode=0, stdout='{"status":"ahead"}')
        with patch.dict(os.environ, {'GH_TOKEN': 'synthetic-app', 'SOURCE_GITHUB_TOKEN': 'synthetic-source'}, clear=True), patch.object(prs.subprocess, 'run', return_value=result) as run:
            prs.GitHub().call('GET', 'repos/kdt-ureka/ureka-recommend/compare/base...head', source=True)
            self.assertEqual(run.call_args.kwargs['env']['GH_TOKEN'], 'synthetic-source')
            self.assertNotIn('synthetic-source', str(run.call_args.args[0]))

    def test_base_race_is_rejected_before_writes(self):
        api = FakeGitHub()
        api.base_changed = True
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_same_dev_image_is_noop_and_immutable_digest_mismatch_fails(self):
        api = FakeGitHub()
        api.before = values.patch_values(api.before, 'recommend', 'sha-' + NEW, DIGEST)[0]
        prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())
        with self.assertRaises(values.InvalidInput):
            prs.run(api, {**inputs(), 'digest': 'sha256:' + 'f' * 64}, BOT)

    def test_token_is_env_only_and_error_output_is_suppressed(self):
        result = Mock(returncode=1, stdout='private-output', stderr='private-output')
        with patch.dict(os.environ, {'GH_TOKEN': 'synthetic'}, clear=True), patch.object(prs.subprocess, 'run', return_value=result) as run:
            with self.assertRaisesRegex(prs.ApiError, '^GitHub API request failed$'):
                prs.GitHub().call('GET', prs.API + '/pulls')
            self.assertNotIn('synthetic', str(run.call_args.args[0]))

    def test_manual_or_pr_caller_is_rejected_before_api(self):
        env = {'IMAGE_SERVICE': 'recommend', 'IMAGE_TAG': 'sha-' + NEW, 'IMAGE_DIGEST': DIGEST,
               'SOURCE_REPO': inputs()['source_repo'], 'SOURCE_SHA': NEW,
               'SOURCE_RUN_URL': inputs()['source_run_url'], 'CALLER_EVENT': 'pull_request'}
        with patch.dict(os.environ, env, clear=True), patch.object(prs, 'GitHub') as api:
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                prs.main()
            api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
