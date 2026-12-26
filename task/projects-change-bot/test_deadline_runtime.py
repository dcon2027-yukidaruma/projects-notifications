import importlib.util
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import deadline_reminders as d
import deadline_runtime as runtime
from test_deadline_reminders import metadata, snapshot, item, at
import test_deadline_reminders as fixtures


ROOT = Path(__file__).resolve().parent


class RuntimeTests(unittest.TestCase):
    def test_disabled_is_noop_no_network(self):
        base = object()
        self.assertIs(runtime.configure(base, {}, object(), '.', '.', object(), 'fake'), base)
    def test_unknown_target_or_partial_configuration_rejected(self):
        for value in ({'enabled': True}, {'enabled': True, 'channel_id': None, 'targets_verified': True},
                      {'enabled': True, 'channel_id': '700000000000000018', 'targets_verified': False}):
            with self.assertRaises(ValueError): runtime.options({'deadline_reminders': value, 'bot_user_id': d.APPLICATION})
    def test_candidate_transport_and_composition(self):
        candidate_root = Path(os.environ.get('DCON_DEADLINE_CANDIDATE_ROOT', str(ROOT / 'deadline-candidate')))
        plan_path = candidate_root / 'plan.json'
        if not plan_path.exists():
            self.skipTest('Current production runtime snapshot is not yet imported')
        plan = json.loads(plan_path.read_text())
        path = candidate_root / 'releases' / plan['runtime_revision'] / 'entrypoint.py'
        spec = importlib.util.spec_from_file_location('deadline_candidate_entrypoint', path)
        entry = importlib.util.module_from_spec(spec); spec.loader.exec_module(entry)
        fixture = fixtures.GatewayTests(); fixture.setUp()
        request = fixture.gateway.request
        transport = entry.PinnedDiscord('fake-only', d.APPLICATION, True, request)
        transport.verify_identity()
        channel = fixture.destination.channel_id
        with self.assertRaises(entry.Blocked): transport('GET', '/channels/' + channel)
        config = {'bot_user_id': d.APPLICATION, 'deadline_reminders': {
            'enabled': True, 'channel_id': channel, 'targets_verified': True}}
        with tempfile.TemporaryDirectory() as directory:
            base = SimpleNamespace(tick=lambda now, **kw: {'poll': 'ok', 'weekly': 'unchanged'}, close=lambda: None)
            github = SimpleNamespace(request=lambda payload: {'data': {'organization': {'projectV2': metadata()}}})
            module = SimpleNamespace(GitHubReader=lambda token: github, stable_collect=lambda reader: snapshot(item()))
            # Expected source layout points at this exact verified module directory.
            worker = runtime.configure(base, config, transport, directory, ROOT.parent.parent,
                module, 'fake-only', clock=lambda: at())
            try:
                self.assertEqual(worker.tick(at())['deadline_reminders']['sent'], 1)
                self.assertEqual(worker.tick(at())['deadline_reminders']['sent'], 0)
                self.assertEqual(len(fixture.posts), 1)
                self.assertEqual(worker.tick(at())['weekly'], 'unchanged')
            finally: worker.close()
        for unsafe in ({'content': 'text', 'embeds': [{}], 'allowed_mentions': d.NO_MENTIONS},
                       {'embeds': [{}], 'allowed_mentions': {'parse': ['everyone']}}):
            with self.assertRaises(entry.Blocked): transport('POST', '/channels/' + channel + '/messages', unsafe)
        with self.assertRaises(entry.Blocked): transport('GET', '/channels/700000000000000013')
        transport._allow_post = False
        with self.assertRaises(entry.Blocked): transport('POST', '/channels/' + channel + '/messages',
            {'embeds': [{}], 'allowed_mentions': d.NO_MENTIONS})


if __name__ == '__main__': unittest.main()
