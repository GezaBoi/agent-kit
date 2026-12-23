import hashlib
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import types
import unittest

from test_isolation import IsolatedTestCase
import zipfile
from unittest.mock import patch
import tomllib

from tools.merge_train_cli import (
    DEFAULT_CRON,
    GitHubRequestError,
    caller_details,
    api_json,
    canonical_origin,
    download_artifact,
    disable,
    main,
    managed_body,
    latest_trusted_snapshot,
    parse_snapshot,
    render_caller,
    replace_config_table,
    run_readonly,
    status,
    validate_coordinate,
    validate_cron,
    validate_sha,
)


class MergeTrainCliTests(IsolatedTestCase):
    def fake_program(self, directory, name, content):
        path = Path(directory) / name
        path.write_text('#!/bin/sh\n' + content)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def git_repo(self, path):
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', 'init', '-q', str(path)], check=True)

    def test_release_coordinates_and_cron_are_strict(self):
        self.assertEqual(validate_coordinate('neutral-kit/agent-kit'), 'neutral-kit/agent-kit')
        for value in ('owner/repo/extra', 'owner/repo\nother/repo', '../repo', 'owner/repo '):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_coordinate(value)
        self.assertEqual(validate_sha('a' * 40), 'a' * 40)
        for value in ('A' * 40, 'b' * 39, 'b' * 40 + 'c'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_sha(value)
        self.assertEqual(validate_cron(DEFAULT_CRON), DEFAULT_CRON)
        for value in ('17 */4 * * *\nrun: bad', '60 * * * *', '* * 1-99 * *', 'x * * * *'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_cron(value)

    def test_generated_marker_is_checksum_of_exact_utf8_body(self):
        template = ('name: Merge Train\n\non:\n  schedule:\n    - cron: __AGENT_KIT_WORKFLOW_CRON__\n'
                    'jobs:\n  call:\n    uses: __AGENT_KIT_WORKFLOW_REPOSITORY__/.github/workflows/merge-train.yml@__AGENT_KIT_WORKFLOW_SHA__\n')
        rendered = render_caller(template, 'neutral-kit/agent-kit', 'c' * 40)
        marker, body = rendered.split('\n', 1)
        self.assertEqual(marker, '# agent-kit:merge-train-sha256 ' + hashlib.sha256(body.encode('utf-8')).hexdigest())
        self.assertEqual(caller_details(rendered), {
            'repository': 'neutral-kit/agent-kit', 'sha': 'c' * 40, 'cron': DEFAULT_CRON,
        })
        self.assertEqual(managed_body(rendered), body)
        with self.assertRaisesRegex(ValueError, 'changed since generation'):
            managed_body(rendered + '# local edit\n')

    def test_toml_enabled_update_preserves_unrelated_tables_and_comments(self):
        from unittest.mock import patch
        import types

        class Config:
            def __init__(self, enabled):
                self.enabled = enabled

        schema = types.ModuleType('tools.merge_train_config')
        schema.validate_merge_train = lambda table: Config(table['enabled'])
        text = ('# preserve this\n[merge_train]\nbranch_prefixes = ["candidate/"] # keep\n'
                'required_checks = {}\nenabled = false # preserve enabled comment\n\n[unrelated]\nvalue = 4\n')
        with patch.dict('sys.modules', {'tools.merge_train_config': schema}):
            updated = replace_config_table(text, True)
        self.assertIn('# preserve this', updated)
        self.assertIn('branch_prefixes = ["candidate/"] # keep', updated)
        self.assertIn('[unrelated]\nvalue = 4', updated)
        self.assertIn('enabled = true # preserve enabled comment\n', updated)

    def test_missing_prepared_table_fails_without_scaffolding(self):
        original = 'project = "Neutral"\n[other]\nvalue = 1\n'
        with self.assertRaisesRegex(ValueError, r'\[merge_train\]'):
            replace_config_table(original, True)
        self.assertEqual(original, 'project = "Neutral"\n[other]\nvalue = 1\n')

    def test_snapshot_schema_and_bounds(self):
        value = {'schema_version': 1, 'enabled': True, 'eligible_count': 3, 'min_batch': 6,
                 'max_wait_hours': 24, 'oldest_wait_hours': 5.25, 'reason': 'waiting',
                 'observed_at': '2026-01-02T03:04:05Z'}
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr('merge-train-status.json', json.dumps(value))
        self.assertEqual(parse_snapshot(archive.getvalue()), value)
        value['reason'] = 'published'
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as bundle:
            bundle.writestr('merge-train-status.json', json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'gate reason'):
            parse_snapshot(archive.getvalue())

    def test_offline_status_separates_local_availability_and_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'agent-kit.toml').write_text('[merge_train]\nenabled = true\n')
            schema = types.ModuleType('tools.merge_train_config')
            schema.validate_merge_train = lambda table: types.SimpleNamespace(enabled=table['enabled'])
            with patch.dict('sys.modules', {'tools.merge_train_config': schema}):
                with patch('tools.merge_train_cli.latest_trusted_snapshot', side_effect=AssertionError('network path used')):
                    with patch('builtins.print') as output:
                        status(root, offline=True, as_json=True)
            report = json.loads(output.call_args.args[0])
            self.assertEqual(report['local']['availability'], 'caller-missing')
            self.assertFalse(report['local']['trusted'])
            self.assertIsNone(report['local']['caller_release_sha'])
            self.assertEqual(report['snapshot_freshness'], 'unavailable')
            self.assertEqual(report['gate'], 'no prior trusted run')

    def test_status_defaults_unconfigured_repositories_to_disabled_offline(self):
        cases = (None, 'project = "Neutral"\n[other]\nvalue = 1\n',
                 '[merge_train]\nbranch_prefixes = ["candidate/"]\n')
        for content in cases:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.git_repo(root)
                if content is not None:
                    (root / 'agent-kit.toml').write_text(content)
                with patch('tools.merge_train_cli.latest_trusted_snapshot', side_effect=AssertionError('disabled status must stay offline')):
                    old = Path.cwd()
                    try:
                        os.chdir(root)
                        with contextlib.redirect_stdout(io.StringIO()) as output:
                            self.assertEqual(main(['status', '--json']), 0)
                    finally:
                        os.chdir(old)
                report = json.loads(output.getvalue())
                self.assertEqual(report['local']['availability'], 'disabled')
                self.assertFalse(report['local']['enabled'])
                self.assertEqual(report['snapshot_freshness'], 'unavailable')

    def test_disable_is_idempotent_without_table_or_workflow(self):
        for config_content in (None, 'project = "Neutral"\n[other]\nvalue = 2\n'):
            with self.subTest(config_content=config_content), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.git_repo(root)
                config = root / 'agent-kit.toml'
                if config_content is not None:
                    config.write_text(config_content)
                unrelated = root / 'notes.txt'
                unrelated.write_text('leave this intact\n')
                self.assertFalse(disable(root))
                self.assertFalse(disable(root))
                self.assertEqual(config.read_text() if config.exists() else None, config_content)
                self.assertEqual(unrelated.read_text(), 'leave this intact\n')
                self.assertFalse((root / '.github/workflows/merge-train.yml').exists())

    def test_disable_keeps_edited_caller_but_turns_off_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.git_repo(root)
            (root / 'agent-kit.toml').write_text(
                '[merge_train]\nenabled = true\nbranch_prefixes = ["candidate/"]\n'
                'approvers = ["reviewer"]\nrequired_checks = {}\n'
                'test_image = "neutral-runner@sha256:' + 'a' * 64 + '"\n'
                'test_command = ["printf", "ok"]\n')
            workflow = root / '.github/workflows/merge-train.yml'
            workflow.parent.mkdir(parents=True)
            body = ('name: Merge Train\non:\n  schedule:\n    - cron: 17 */4 * * *\n'
                    'jobs:\n  call:\n    uses: neutral-kit/agent-kit/.github/workflows/merge-train.yml@' + 'b' * 40 + '\n')
            original = '# agent-kit:merge-train-sha256 ' + hashlib.sha256(body.encode()).hexdigest() + '\n' + body + '# local extension\n'
            workflow.write_text(original)
            old = Path.cwd()
            try:
                os.chdir(root)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(main(['disable']), 0)
            finally:
                os.chdir(old)
            self.assertFalse(tomllib.loads((root / 'agent-kit.toml').read_text())['merge_train']['enabled'])
            self.assertEqual(workflow.read_text(), original)
            self.assertIn('caller workflow retained', output.getvalue().lower())

    def test_disable_removes_intact_orphan_caller_without_creating_config(self):
        template = ('name: Merge Train\non:\n  schedule:\n    - cron: __AGENT_KIT_WORKFLOW_CRON__\n'
                    'jobs:\n  call:\n    uses: __AGENT_KIT_WORKFLOW_REPOSITORY__/.github/workflows/merge-train.yml@__AGENT_KIT_WORKFLOW_SHA__\n')
        caller = render_caller(template, 'neutral-kit/agent-kit', 'c' * 40)
        for config_content in (None, 'project = "Neutral"\n[other]\nvalue = 3\n'):
            with self.subTest(config_content=config_content), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.git_repo(root)
                config = root / 'agent-kit.toml'
                if config_content is not None:
                    config.write_text(config_content)
                workflow = root / '.github/workflows/merge-train.yml'
                workflow.parent.mkdir(parents=True)
                workflow.write_text(caller)
                self.assertFalse(disable(root))
                self.assertFalse(workflow.exists())
                self.assertEqual(config.read_text() if config.exists() else None, config_content)

    def test_status_and_disable_still_reject_symlinked_config_and_caller_paths(self):
        for target in ('agent-kit.toml', '.github/workflows/merge-train.yml'):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                root = base / 'repo'
                self.git_repo(root)
                outside = base / 'outside'
                outside.write_text('project = "Neutral"\n')
                link = root / target
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(outside)
                with patch('tools.merge_train_cli.latest_trusted_snapshot', side_effect=AssertionError('symlink path must fail before network')):
                    with self.assertRaisesRegex(ValueError, 'symlink'):
                        status(root)
                with self.assertRaisesRegex(ValueError, 'symlink'):
                    disable(root)
                self.assertEqual(outside.read_text(), 'project = "Neutral"\n')

    def test_fake_git_and_gh_bound_readonly_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            self.fake_program(path, 'git', "printf '%s\\n' 'https://github.com/neutral-kit/merge-train-demo.git'\n")
            self.fake_program(path, 'gh', "printf '%s\\n' \"$*\" > \"$GH_ARGS_FILE\"\ncase \"$*\" in *json-fixture*) printf '{\\\"ok\\\":true}' ;; *) printf 'artifact-bytes' ;; esac\n")
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ.get('PATH', ''),
                       GH_ARGS_FILE=str(path / 'gh-args'))
            with patch.dict(os.environ, env):
                self.assertEqual(canonical_origin(path), 'neutral-kit/merge-train-demo')
                self.assertEqual(download_artifact('neutral-kit/merge-train-demo', 731), b'artifact-bytes')
                self.assertIn('actions/artifacts/731/zip', (path / 'gh-args').read_text())
                self.assertEqual(api_json('json-fixture'), {'ok': True})
                self.assertIn('api --hostname github.com json-fixture', (path / 'gh-args').read_text())
                self.assertEqual(run_readonly(['gh', 'api', 'fixture'], 32), b'artifact-bytes')
                with self.assertRaisesRegex(ValueError, 'size limit'):
                    run_readonly(['gh', 'api', 'fixture'], 4)

    def test_run_readonly_normalizes_wait_timeout_after_stdout_closes(self):
        read_fd, write_fd = os.pipe()
        os.close(write_fd)

        class Process:
            def __init__(self):
                self.stdout = os.fdopen(read_fd, 'rb')
                self.killed = False

            def wait(self, timeout=None):
                if not self.killed:
                    raise subprocess.TimeoutExpired(['fake-gh'], timeout)
                return 0

            def kill(self):
                self.killed = True

        process = Process()
        try:
            with patch('tools.merge_train_cli.subprocess.Popen', return_value=process):
                with self.assertRaises(GitHubRequestError):
                    run_readonly(['fake-gh'], 16, timeout=1)
            self.assertTrue(process.killed)
        finally:
            process.stdout.close()

    def test_snapshot_uses_latest_older_usable_artifact_and_reports_newer_gap(self):
        from datetime import datetime, timezone
        from tools.merge_train_reports import EVENTS, WORKFLOW_PATH

        origin = 'neutral-kit/merge-train-demo'
        repository = 'Neutral-Kit/Merge-Train-Demo'
        workflow_id = 37
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        status_data = {'schema_version': 1, 'enabled': True, 'eligible_count': 3, 'min_batch': 6,
                       'max_wait_hours': 24, 'oldest_wait_hours': 5.25, 'reason': 'waiting',
                       'observed_at': now}
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr('merge-train-status.json', json.dumps(status_data))
        status_zip = archive.getvalue()

        def run(run_id, event, created_at, *, branch='main', path_suffix='@refs/heads/main', conclusion='success'):
            return {'id': run_id, 'workflow_id': workflow_id,
                    'path': WORKFLOW_PATH + path_suffix,
                    'repository': {'full_name': repository}, 'status': 'completed',
                    'conclusion': conclusion, 'event': event, 'head_branch': branch,
                    'created_at': created_at,
                    'html_url': f'https://github.com/{repository}/actions/runs/{run_id}'}

        timestamps = ('2026-12-14T13:00:00Z', '2026-12-14T12:00:00Z',
                      '2026-12-14T11:00:00Z', '2026-12-14T10:00:00Z', '2026-12-14T09:00:00Z')
        event_runs = {
            'schedule': [run(101, 'schedule', timestamps[0]),
                         run(100, 'schedule', timestamps[1], conclusion='failure')],
            'workflow_dispatch': [run(99, 'workflow_dispatch', timestamps[2])],
            'pull_request_target': [run(98, 'pull_request_target', timestamps[3],
                                        branch='candidate/topic', path_suffix='')],
            'workflow_run': [run(97, 'workflow_run', timestamps[4])],
        }
        api_calls = []
        downloads = []
        malformed_artifact_list = False

        def read_json(endpoint):
            api_calls.append(endpoint)
            if endpoint == f'repos/{origin}':
                return {'full_name': repository, 'default_branch': 'main'}
            if endpoint == f'repos/{repository}/actions/workflows/merge-train.yml':
                return {'id': workflow_id, 'path': WORKFLOW_PATH}
            for event, runs in event_runs.items():
                if f'event={event}&' in endpoint:
                    return {'workflow_runs': runs}
            if endpoint.endswith('/runs/101/artifacts?name=merge-train-status&per_page=100'):
                if malformed_artifact_list:
                    return {'artifacts': [None]}
                raise GitHubRequestError('temporary artifact listing failure')
            if endpoint.endswith('/runs/100/artifacts?name=merge-train-status&per_page=100'):
                return {'artifacts': [{'id': 807, 'name': 'merge-train-status',
                                      'expired': True, 'size_in_bytes': len(status_zip)}]}
            if endpoint.endswith('/runs/99/artifacts?name=merge-train-status&per_page=100'):
                return {'artifacts': []}
            if endpoint.endswith('/runs/98/artifacts?name=merge-train-status&per_page=100'):
                return {'artifacts': [{'id': 808, 'name': 'merge-train-status',
                                      'expired': False, 'size_in_bytes': len(status_zip)}]}
            raise AssertionError(f'unexpected API endpoint: {endpoint}')

        with patch('tools.merge_train_cli.canonical_origin', return_value=origin):
            with patch('tools.merge_train_cli.api_json', side_effect=read_json):
                with patch('tools.merge_train_cli.download_artifact', side_effect=lambda *args: downloads.append(args) or status_zip):
                    snapshot = latest_trusted_snapshot(Path('.'))
        self.assertEqual(snapshot['trusted_run_id'], 98)
        self.assertEqual(snapshot['trusted_run_created_at'], timestamps[3])
        self.assertEqual(snapshot['newest_trusted_run_created_at'], timestamps[0])
        self.assertTrue(snapshot['newer_trusted_run_without_snapshot'])
        self.assertEqual(snapshot['eligible_count'], 3)
        self.assertEqual(snapshot['actions_url'], f'https://github.com/{repository}/actions/runs/98')
        self.assertIn(f'repos/{repository}/actions/workflows/merge-train.yml', api_calls)
        queried = {event for event in EVENTS if any(f'event={event}&' in call for call in api_calls)}
        self.assertEqual(queried, set(EVENTS))

        malformed_artifact_list = True
        downloads.clear()
        with patch('tools.merge_train_cli.canonical_origin', return_value=origin):
            with patch('tools.merge_train_cli.api_json', side_effect=read_json):
                with patch('tools.merge_train_cli.download_artifact', side_effect=lambda *args: downloads.append(args) or status_zip):
                    with self.assertRaisesRegex(ValueError, 'artifact listing'):
                        latest_trusted_snapshot(Path('.'))
        self.assertEqual(downloads, [])

        mismatch_calls = []

        def mismatched_repository(endpoint):
            mismatch_calls.append(endpoint)
            return {'full_name': 'other-kit/other-repo', 'default_branch': 'main'}

        with patch('tools.merge_train_cli.canonical_origin', return_value=origin):
            with patch('tools.merge_train_cli.api_json', side_effect=mismatched_repository):
                with self.assertRaisesRegex(ValueError, 'does not match'):
                    latest_trusted_snapshot(Path('.'))
        self.assertEqual(mismatch_calls, [f'repos/{origin}'])


if __name__ == '__main__':
    unittest.main()
