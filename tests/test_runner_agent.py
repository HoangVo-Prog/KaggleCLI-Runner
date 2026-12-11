"""Offline tests for v2.2.0 agent-native commands (info, doctor, schema, next_action, watch download/tail, ledger gc)."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from kaggle_runner.agent import tail_log_text
from kaggle_runner.cli import main
from kaggle_runner.errors import RunnerError
from kaggle_runner.store import Store


class AgentFakeProvider:
    def __init__(self, account, state):
        self.account = account
        self.state = state
        self.alias = account.get('alias') or account['username']

    def verify(self):
        from kaggle_runner.credentials import resolve_credential
        tok = resolve_credential(self.account.get('credential_ref') or 'env:KAGGLE_API_TOKEN')
        if self.alias in self.state['auth_fail'] or tok == 'bad-token':
            raise RunnerError('AUTH_FAILED', 'Synthetic auth failure.', 3)
        return self.account['username']

    def push(self, run, folder):
        if self.alias in self.state['uncertain']:
            return {'phase': 'UNCERTAIN', 'code': 'LOST_RECEIPT'}
        if self.alias in self.state['cap_fail']:
            return {'phase': 'REJECTED', 'code': 'CAPACITY_CPU', 'retry_after': 60}
        if self.alias in self.state['rate_limit']:
            raise RunnerError('RATE_LIMIT', 'Synthetic 429', 7)
        ref = run['metadata']['id']
        return {'phase': 'TRACKED', 'ref': ref, 'url': 'https://www.kaggle.com/code/' + ref, 'version': 1}

    def status(self, run):
        rid = run['run_id']
        return self.state['status'].get(rid, 'COMPLETE')

    def delete(self, run):
        return {'deleted': True, 'ref': run['ref']}

    def quota(self):
        return {
            'total_seconds': 108000.0, 'used_seconds': 0.0, 'reserved_seconds': 0.0,
            'minimum_seconds': 108000.0, 'refresh_at': '2026-12-20T00:00:00.000000Z',
        }

    def logs(self, run):
        return self.state['logs'].get(run['run_id'], f"line1:{self.alias}\nline2:done\n")

    def output(self, run, path):
        if path.exists():
            raise RunnerError('FRESH_DESTINATION_REQUIRED', 'Exists.', 7)
        path.mkdir(parents=True)
        (path / 'metrics.json').write_text(json.dumps({'accuracy': 0.99}), encoding='utf-8')
        return {'files': [{'path': 'metrics.json', 'size': 18, 'sha256': 'abc'}], 'count': 1}


class AgentInterfaceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'ledger'
        self.script = self.tmp / 'train.py'
        self.script.write_text('print("ok")\n', encoding='utf-8')
        self.state = {
            'auth_fail': set(), 'uncertain': set(), 'cap_fail': set(), 'rate_limit': set(),
            'status': {}, 'logs': {},
        }
        net_block = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        net_block.start()
        self.addCleanup(net_block.stop)

    def call(self, *args, expected=0, json_mode=True):
        out = StringIO()
        argv = [*map(str, args), *(['--json'] if json_mode else [])]
        with redirect_stdout(out):
            code = main(argv, root=self.root, adapter_factory=lambda acc: AgentFakeProvider(acc, self.state))
        text = out.getvalue().strip()
        data = json.loads(text) if json_mode else text
        self.assertEqual(code, expected, text)
        return data

    def test_info_and_doctor_uninitialized_never_create_ledger(self):
        env_path = self.tmp / '.env'
        env_path.write_text(
            "KAGGLE_OWNER=alice\nKAGGLE_API_TOKEN=secret-tok-alice\nKAGGLE_OWNER_2=\nKAGGLE_API_TOKEN_2=\n",
            encoding='utf-8',
        )
        info = self.call('--env-file', env_path, 'info')
        self.assertFalse(info['paths']['ledger_initialized'])
        self.assertIsNone(info['paths']['schema_version'])
        self.assertTrue(info['env_file_status']['provided'])
        self.assertEqual(info['env_file_status']['discovered_slots'][0]['registered'], False)
        self.assertNotIn('secret-tok-alice', json.dumps(info))
        self.assertFalse(self.root.exists())

        doc = self.call('--env-file', env_path, 'doctor')
        self.assertTrue(doc['summary']['healthy'])
        self.assertFalse(self.root.exists())
        by_id = {c['id']: c for c in doc['checks']}
        self.assertEqual(by_id['storage.sqlite']['status'], 'warn')

    def test_schema_command_all_single_and_invalid(self):
        all_schema = self.call('schema')
        cmds = all_schema['schema']['commands']
        self.assertIn('submit', cmds)
        self.assertIn('info', cmds)
        self.assertIn('doctor', cmds)
        self.assertIn('gc', cmds['ledger']['subcommands'])

        sub_schema = self.call('schema', 'submit')
        self.assertEqual(list(sub_schema['schema']['commands']), ['submit'])
        arg_names = {a['name'] for a in sub_schema['schema']['commands']['submit']['arguments']}
        self.assertTrue({'compute', 'key', 'watch', 'download_out', 'tail_log'}.issubset(arg_names))

        bad = self.call('schema', 'nonexistent_cmd', expected=2)
        self.assertEqual(bad['reason_code'], 'INVALID_INPUT')

    def test_info_doctor_remote_stuck_runs_and_next_action_hints(self):
        env_path = self.tmp / '.env'
        env_path.write_text(
            "KAGGLE_OWNER=alice\nKAGGLE_API_TOKEN=tok-a\nKAGGLE_OWNER_2=bob\nKAGGLE_API_TOKEN_2=tok-b\n",
            encoding='utf-8',
        )
        self.call('account', 'sync', '--env-file', env_path, '--tag', 'team')

        info = self.call('--env-file', env_path, 'info')
        self.assertTrue(info['paths']['ledger_initialized'])
        self.assertEqual(info['fleet_summary']['accounts_total'], 2)
        self.assertEqual(info['fleet_summary']['fleet_cpu']['local_free'], 10)
        self.assertTrue(all(s['registered'] for s in info['env_file_status']['discovered_slots']))

        # Missing env without --env-file -> doctor fails exit 3 cleanly
        bad_doc = self.call('doctor', expected=3)
        self.assertFalse(bad_doc['summary']['healthy'])
        self.assertEqual(bad_doc['next_action']['action'], 'diagnose_credentials')

        # Healthy remote verify with --env-file
        ok_doc = self.call('--env-file', env_path, 'doctor', '--remote')
        self.assertTrue(ok_doc['summary']['healthy'])
        self.assertEqual({c['id']: c['status'] for c in ok_doc['checks']}['accounts.credentials'], 'pass')

        # UNCERTAIN outcome emits strict do_not_resubmit=True next_action
        self.state['uncertain'].add('alice')
        unc = self.call('--env-file', env_path, 'submit', self.script, '--compute', 'cpu',
                        '--account', 'alice', '--key', 'unc-hint', expected=6)
        self.assertTrue(unc['next_action']['do_not_resubmit'])
        self.assertIn('recover', unc['next_action']['command'])
        self.state['uncertain'].clear()

        # LOCAL_CAPACITY (or CAPACITY_CPU across both) emits wait_or_inspect_slots hint
        self.state['cap_fail'].update({'alice', 'bob'})
        cap = self.call('--env-file', env_path, 'submit', self.script, '--compute', 'cpu',
                        '--key', 'cap-hint', expected=4)
        self.assertEqual(cap['next_action']['action'], 'wait_or_inspect_slots')
        self.assertFalse(cap['next_action']['retry_allowed'])
        self.state['cap_fail'].clear()

        # Doctor flags the stuck UNCERTAIN run with recover command
        stuck_doc = self.call('--env-file', env_path, 'doctor')
        stuck_check = next(c for c in stuck_doc['checks'] if c['id'] == 'ledger.stuck_runs')
        self.assertEqual(stuck_check['status'], 'warn')
        self.assertIn('kgr recover', stuck_check['remediation_cmd'])

    def test_tail_log_cap_and_submit_watch_download_error_flows(self):
        # Verify 16 KB hard cap on tail_log_text
        big = '\n'.join(f'line-{i:04d}-' + ('x' * 200) for i in range(400)) + '\n'
        tailed = tail_log_text(big, lines=200, max_bytes=16384)
        self.assertTrue(tailed['truncated'])
        self.assertLessEqual(tailed['bytes'], 16384)
        self.assertIn('line-0399', tailed['text'])

        with patch.dict(os.environ, {'TOK_A': 'ta'}):
            self.call('account', 'add', '--owner', 'alice', '--alias', 'alice', '--credential-ref', 'env:TOK_A')
            dl_dir = self.tmp / 'dl_ok'
            sub = self.call(
                'submit', self.script, '--compute', 'cpu', '--key', 'e2e-ok', '--timeout-seconds', '120',
                '--watch', '--poll-interval', '0.01', '--download-out', dl_dir,
                '--layout', 'by-account', '--manifest', '--tail-log', '10',
            )
            rid = sub['run_id']
            self.assertEqual(sub['run']['status'], 'COMPLETE')
            self.assertEqual(sub['download']['summary']['logs_downloaded'], 1)
            self.assertEqual(sub['download']['summary']['outputs_downloaded'], 1)
            self.assertTrue((dl_dir / 'manifest.json').is_file())
            self.assertTrue((dl_dir / 'alice' / 'outputs' / rid / 'metrics.json').is_file())
            self.assertEqual(sub['log_tail']['run_id'], rid)
            self.assertIn('line2:done', sub['log_tail']['text'])

            # Remote ERROR run via submit --watch still downloads logs + tail_log and hints inspect_log_and_fix
            err_dir = self.tmp / 'dl_err'
            def push_and_err(acc):
                prov = AgentFakeProvider(acc, self.state)
                orig = prov.push
                def wrapped_push(run, folder):
                    self.state['status'][run['run_id']] = 'ERROR'
                    self.state['logs'][run['run_id']] = 'Trace line\nValueError: bad hyperparam\n'
                    return orig(run, folder)
                prov.push = wrapped_push
                return prov

            out = StringIO()
            with redirect_stdout(out):
                code = main([
                    'submit', str(self.script), '--compute', 'cpu', '--key', 'e2e-err', '--timeout-seconds', '120',
                    '--watch', '--poll-interval', '0.01', '--download-out', str(err_dir),
                    '--tail-log', '5', '--json',
                ], root=self.root, adapter_factory=push_and_err)
            self.assertEqual(code, 0, out.getvalue())
            err_payload = json.loads(out.getvalue())
            self.assertEqual(err_payload['run']['status'], 'ERROR')
            self.assertIn('ValueError: bad hyperparam', err_payload['log_tail']['text'])
            self.assertEqual(err_payload['next_action']['action'], 'inspect_log_and_fix')
            self.assertTrue(err_payload['next_action']['retry_allowed'])

    def test_ledger_gc_prunes_only_terminal_locks(self):
        with patch.dict(os.environ, {'TOK_A': 'ta'}):
            self.call('account', 'add', '--owner', 'alice', '--alias', 'alice', '--credential-ref', 'env:TOK_A')
            done = self.call('submit', self.script, '--compute', 'cpu', '--key', 'gc-done')
            self.state['status'][done['run_id']] = 'COMPLETE'
            self.call('refresh', done['run_id'])

            active = self.call('submit', self.script, '--compute', 'cpu', '--key', 'gc-active')
            store = Store(self.root)
            done_lock = self.root / 'locks' / f"dispatch-{done['run_id']}.lock"
            active_lock = self.root / 'locks' / f"dispatch-{active['run_id']}.lock"
            self.assertTrue(done_lock.is_file())
            self.assertTrue(active_lock.is_file())

            preview = self.call('ledger', 'gc', '--dry-run')
            self.assertEqual(preview['gc']['removed'], [done_lock.name])
            self.assertEqual(preview['gc']['skipped_active'], [active_lock.name])
            self.assertTrue(done_lock.is_file())

            real = self.call('ledger', 'gc')
            self.assertEqual(real['gc']['removed'], [done_lock.name])
            self.assertFalse(done_lock.is_file())
            self.assertTrue(active_lock.is_file())
            self.assertEqual(len(store.gc_locks()['removed']), 0)


if __name__ == '__main__':
    unittest.main()
