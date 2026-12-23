"""Focused checks for merge train report attestation."""
import io
import json
import unittest

from test_isolation import IsolatedTestCase
import zipfile

from tools.merge_train_reports import EVENTS, WORKFLOW_PATH, attest_report, trusted_run


REPOSITORY = 'sample-org/sample-repo'
DEFAULT_BRANCH = 'release+字'
HEAD = 'a' * 40
RUN_ID = 71
ATTEMPT = 2
WORKFLOW_ID = 19
REASON = 'test-failure'
WORKFLOW_PATH = '.github/workflows/merge-train.yml'
REPORT_PATH = 'merge-train-culprit.json'
ARTIFACT_NAME = f'merge-train-culprit-{ATTEMPT}'


def archive(payload, *, member=REPORT_PATH, extra=()):
    stream = io.BytesIO()
    body = payload if isinstance(payload, bytes) else json.dumps(payload)
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr(member, body)
        for name, data in extra:
            bundle.writestr(name, data)
    return stream.getvalue()


def fixture(event='schedule'):
    workflow = {'id': WORKFLOW_ID, 'path': WORKFLOW_PATH}
    run = {
        'id': RUN_ID, 'run_attempt': ATTEMPT, 'workflow_id': WORKFLOW_ID,
        'path': f'{WORKFLOW_PATH}@{DEFAULT_BRANCH}',
        'repository': {'full_name': REPOSITORY},
        'status': 'completed', 'conclusion': 'success', 'event': event,
        'head_branch': DEFAULT_BRANCH, 'head_sha': 'c' * 40,
    }
    payload = {
        'schema_version': 1, 'repository': REPOSITORY, 'number': 23,
        'head': HEAD, 'reason': REASON, 'run_id': RUN_ID,
        'run_attempt': ATTEMPT,
    }
    artifacts = {'artifacts': [{
        'id': 808, 'name': ARTIFACT_NAME, 'expired': False, 'size_in_bytes': 512,
    }]}
    data = archive(payload)
    calls = []

    def read_json(path):
        calls.append(path)
        return {
            f'repos/{REPOSITORY}/actions/workflows/merge-train.yml': workflow,
            f'repos/{REPOSITORY}/actions/runs/{RUN_ID}/attempts/{ATTEMPT}': run,
            f'repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?name={ARTIFACT_NAME}': artifacts,
        }[path]

    def read_bytes(path):
        calls.append(path)
        assert path == f'repos/{REPOSITORY}/actions/artifacts/808/zip'
        return data

    return [payload, workflow, run, artifacts, calls, read_json, read_bytes, lambda: data]


class AttestReportTests(IsolatedTestCase):
    def invoke(self, values, *, number=23, head=HEAD, reason=REASON):
        return attest_report(
            repository=REPOSITORY, default_branch=DEFAULT_BRANCH, number=number,
            head=head, reason=reason, run_id=RUN_ID, run_attempt=ATTEMPT,
            read_json=values[5], read_bytes=values[6],
        )

    def test_accepts_exact_successful_artifact(self):
        values = fixture()
        self.assertTrue(self.invoke(values))
        self.assertEqual(values[4], [
            f'repos/{REPOSITORY}/actions/workflows/merge-train.yml',
            f'repos/{REPOSITORY}/actions/runs/{RUN_ID}/attempts/{ATTEMPT}',
            f'repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts?name={ARTIFACT_NAME}',
            f'repos/{REPOSITORY}/actions/artifacts/808/zip',
        ])
        values = fixture()
        values[0]['reason'] = 'merge-conflict'
        values[6] = lambda path: archive(values[0])
        self.assertTrue(self.invoke(values, reason='merge-conflict'))

    def test_trusted_run_shares_identity_and_can_ignore_conclusion(self):
        run = fixture()[2]
        self.assertTrue(trusted_run(run, workflow_id=WORKFLOW_ID, repository=REPOSITORY,
                                    default_branch=DEFAULT_BRANCH))
        run['conclusion'] = 'failure'
        self.assertFalse(trusted_run(run, workflow_id=WORKFLOW_ID, repository=REPOSITORY,
                                     default_branch=DEFAULT_BRANCH))
        self.assertTrue(trusted_run(run, workflow_id=WORKFLOW_ID, repository=REPOSITORY,
                                    default_branch=DEFAULT_BRANCH, require_success=False))
        run['status'] = 'in_progress'
        self.assertFalse(trusted_run(run, workflow_id=WORKFLOW_ID, repository=REPOSITORY,
                                     default_branch=DEFAULT_BRANCH, require_success=False))

    def test_trusted_run_accepts_only_fixed_path_with_default_branch_qualification(self):
        run = fixture()[2]
        self.assertEqual(WORKFLOW_PATH, '.github/workflows/merge-train.yml')
        self.assertIn('pull_request_target', EVENTS)
        run['path'] = f'{WORKFLOW_PATH}@refs/heads/{DEFAULT_BRANCH}'
        self.assertTrue(trusted_run(run, workflow_id=WORKFLOW_ID, repository=REPOSITORY,
                                    default_branch=DEFAULT_BRANCH))
        run['path'] = f'{WORKFLOW_PATH}@candidate/topic'
        self.assertFalse(trusted_run(run, workflow_id=WORKFLOW_ID, repository=REPOSITORY,
                                     default_branch=DEFAULT_BRANCH))
        run = fixture(event='pull_request_target')[2]
        run['head_branch'] = 'candidate/topic'
        self.assertTrue(trusted_run(run, workflow_id=WORKFLOW_ID, repository=REPOSITORY,
                                    default_branch=DEFAULT_BRANCH))

    def test_trusted_run_requires_strict_numeric_workflow_identity(self):
        run = fixture()[2]
        for expected, actual in ((True, True), (WORKFLOW_ID, True), (1.0, 1.0),
                                 (WORKFLOW_ID + 1, WORKFLOW_ID)):
            run['workflow_id'] = actual
            self.assertFalse(trusted_run(run, workflow_id=expected, repository=REPOSITORY,
                                         default_branch=DEFAULT_BRANCH))

    def test_attestation_keeps_strict_run_id_and_attempt_checks(self):
        workflow_path = f'repos/{REPOSITORY}/actions/workflows/merge-train.yml'
        attempt_path = f'repos/{REPOSITORY}/actions/runs/1/attempts/1'
        for field in ('id', 'run_attempt'):
            run = fixture()[2]
            run.update(id=1, run_attempt=1)
            run[field] = True

            def read_json(path):
                if path == workflow_path:
                    return {'id': WORKFLOW_ID, 'path': WORKFLOW_PATH}
                if path == attempt_path:
                    return run
                raise AssertionError(f'unexpected API path: {path}')

            with self.subTest(field=field):
                self.assertFalse(attest_report(
                    repository=REPOSITORY, default_branch=DEFAULT_BRANCH, number=23,
                    head=HEAD, reason=REASON, run_id=1, run_attempt=1,
                    read_json=read_json, read_bytes=lambda path: b'',
                ))

    def test_rejects_invalid_paths_and_ids_without_reading(self):
        calls = []
        invalid = [
            {'repository': repository}
            for repository in ('../other/repo', 'org/..', 'org/repo/extra')
        ] + [
            {'number': 0}, {'run_id': 0}, {'run_attempt': 0},
            {'run_id': 9_223_372_036_854_775_808},
        ]
        for values in invalid:
            self.assertFalse(attest_report(
                repository=values.get('repository', REPOSITORY),
                default_branch=DEFAULT_BRANCH, number=values.get('number', 23),
                head=HEAD, reason=REASON, run_id=values.get('run_id', RUN_ID),
                run_attempt=values.get('run_attempt', ATTEMPT),
                read_json=lambda path: calls.append(path),
                read_bytes=lambda path: calls.append(path),
            ))
        self.assertEqual(calls, [])

    def test_pull_request_target_uses_trusted_workflow_source_with_pr_head_branch(self):
        values = fixture(event='pull_request_target')
        values[2]['head_branch'] = 'candidate/topic'
        values[2]['head_sha'] = 'c' * 40  # event SHA is the default branch commit
        self.assertTrue(self.invoke(values))

    def test_rejects_untrusted_workflow_or_run_metadata(self):
        for field, value in (
            ('path', '.github/workflows/other.yml'),
            ('workflow_id', WORKFLOW_ID + 1), ('id', RUN_ID + 1),
            ('run_attempt', ATTEMPT + 1), ('status', 'in_progress'),
            ('conclusion', 'failure'), ('event', 'pull_request'), ('event', []),
            ('head_branch', 'candidate/topic'),
        ):
            with self.subTest(field=field):
                values = fixture()
                values[2][field] = value
                self.assertFalse(self.invoke(values))
        values = fixture()
        values[1]['id'] = WORKFLOW_ID + 1
        self.assertFalse(self.invoke(values))
        values = fixture()
        values[2]['repository']['full_name'] = 'other-org/other-repo'
        self.assertFalse(self.invoke(values))
        values = fixture()
        values[2]['path'] = f'{WORKFLOW_PATH}@someone-else'
        self.assertFalse(self.invoke(values))

    def test_other_events_must_be_attributed_to_default_branch(self):
        for event in ('schedule', 'workflow_dispatch', 'workflow_run'):
            values = fixture(event=event)
            values[2]['head_branch'] = 'candidate/topic'
            self.assertFalse(self.invoke(values))

    def test_rejects_artifact_payload_mismatch_or_wrong_shape(self):
        for field, value in (
            ('repository', 'other-org/other-repo'), ('number', True),
            ('head', 'b' * 40), ('reason', 'different'), ('run_id', RUN_ID + 1),
            ('run_attempt', ATTEMPT + 1), ('schema_version', True),
            ('reason', 'some-other-reason'),
        ):
            with self.subTest(field=field):
                values = fixture()
                values[0][field] = value
                values[7] = lambda payload=values[0]: archive(payload)
                values[6] = lambda path, data=values[7]: data()
                self.assertFalse(self.invoke(values))
        values = fixture()
        values[0]['extra'] = 'unexpected'
        values[7] = lambda payload=values[0]: archive(payload)
        values[6] = lambda path, data=values[7]: data()
        self.assertFalse(self.invoke(values))

    def test_rejects_missing_expired_duplicate_and_suspicious_archives(self):
        for mutate in (
            lambda artifacts: artifacts.update(artifacts=[]),
            lambda artifacts: artifacts['artifacts'][0].update(name='merge-train-culprit-1'),
            lambda artifacts: artifacts['artifacts'][0].update(expired=True),
            lambda artifacts: artifacts['artifacts'].append(dict(artifacts['artifacts'][0])),
            lambda artifacts: artifacts['artifacts'][0].update(id=0),
            lambda artifacts: artifacts['artifacts'][0].update(size_in_bytes=999999999),
        ):
            values = fixture()
            mutate(values[3])
            self.assertFalse(self.invoke(values))
        values = fixture()
        values[7] = lambda: archive(values[0], member='../merge-train-culprit.json')
        values[6] = lambda path: values[7]()
        self.assertFalse(self.invoke(values))
        values = fixture()
        values[7] = lambda: archive(values[0], extra=[('unexpected.json', '{}')])
        values[6] = lambda path: values[7]()
        self.assertFalse(self.invoke(values))
        values = fixture()
        values[6] = lambda path: archive(b'x' * 16_385)
        self.assertFalse(self.invoke(values))
        values = fixture()
        duplicate_key = (
            b'{"schema_version":1,"schema_version":1,"repository":"sample-org/sample-repo",'
            b'"number":23,"head":"' + HEAD.encode() + b'","reason":"test-failure",'
            b'"run_id":71,"run_attempt":2}'
        )
        values[6] = lambda path: archive(duplicate_key)
        self.assertFalse(self.invoke(values))

    def test_reader_transport_errors_propagate(self):
        values = fixture()

        def broken(path):
            raise RuntimeError('sanitized infrastructure failure')

        with self.assertRaisesRegex(RuntimeError, 'sanitized infrastructure failure'):
            attest_report(repository=REPOSITORY, default_branch=DEFAULT_BRANCH,
                          number=23, head=HEAD, reason=REASON, run_id=RUN_ID,
                          run_attempt=ATTEMPT, read_json=broken,
                          read_bytes=values[6])
        values = fixture()

        def broken_bytes(path):
            raise RuntimeError('sanitized archive transport failure')

        with self.assertRaisesRegex(RuntimeError, 'sanitized archive transport failure'):
            attest_report(repository=REPOSITORY, default_branch=DEFAULT_BRANCH,
                          number=23, head=HEAD, reason=REASON, run_id=RUN_ID,
                          run_attempt=ATTEMPT, read_json=values[5],
                          read_bytes=broken_bytes)


if __name__ == '__main__':
    unittest.main()
