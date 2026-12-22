"""Offline tests of the reconciler with fakes. Skipped only when the sandbox SDK is absent."""
import json
import os
import sys
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, os.path.dirname(__file__))
from test_egress import SDK_INSTALLED

if SDK_INSTALLED:
    import reconcile
    from azure.containerapps.sandbox import SandboxGroupClient
    from azure.core.credentials import AccessToken
    from azure.core.exceptions import HttpResponseError


@unittest.skipUnless(SDK_INSTALLED, 'azure-containerapps-sandbox not installed')
class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        p = patch.object(reconcile, 'event', lambda kind, **f: self.events.append((kind, f)))
        p.start()
        self.addCleanup(p.stop)
        c = self.c = object.__new__(reconcile.Controller)
        c.guard, c.prefix, c.placeholder = Mock(), 'aca-azp', 'aca-azp-placeholder'
        c.max, c.idle, c.hard = 3, 300, 4500
        c.sbg, c.boot = MagicMock(), Mock()
        c.disable, c.delete_agent = Mock(), Mock()
        c.jobs = Mock(return_value=[])
        c.agents = Mock(return_value={c.placeholder: {'id': 1, 'name': c.placeholder, 'status': 'offline'}})

    def sandbox(self, name, age):
        return NS(id='sb-' + name, state='Running',
                  labels={'agent': name, 'created': str(int(time.time()) - age), 'role': 'worker'})

    def deleted(self):
        return [f['sandboxId'] for k, f in self.events if k == 'sandbox-delete-requested']

    def test_agent_api_outage_still_enforces_hard_lifetime_only(self):
        self.c.agents.side_effect = OSError('down')
        self.c.sandboxes = Mock(return_value=[self.sandbox('old', 5000), self.sandbox('young', 1000)])
        with self.assertRaises(OSError):  # the pass must still count as failed
            self.c.reconcile()
        self.assertEqual(self.deleted(), ['sb-old'])
        self.c.boot.assert_not_called()

    def test_failed_delete_does_not_block_other_expired_sandboxes(self):
        self.c.sbg.get_sandbox_client.return_value.delete.side_effect = [HttpResponseError('x'), None]
        self.c.delete_expired([self.sandbox('a', 5000), self.sandbox('b', 5000)], int(time.time()))
        self.assertEqual(self.deleted(), ['sb-b'])

    def test_failing_placeholder_boot_does_not_block_cleanup(self):
        self.c.agents.return_value = {}
        self.c.boot.side_effect = RuntimeError('invalid disk image')
        self.c.sandboxes = Mock(return_value=[self.sandbox('orphan', 5000)])
        with self.assertRaises(RuntimeError):
            self.c.reconcile()
        self.assertEqual(self.deleted(), ['sb-orphan'])
        self.c.boot.assert_called_once_with(self.c.placeholder, placeholder=True)

    def test_unregistered_sandbox_is_not_capacity(self):
        self.c.jobs.return_value = [{'requestId': 1}]
        self.c.sandboxes = Mock(return_value=[self.sandbox('failed-boot', 30)])
        self.c.reconcile()
        self.assertEqual(self.c.boot.call_count, 1)

    def test_inventory_reports_oldest_sandbox(self):
        self.c.sandboxes = Mock(return_value=[self.sandbox('a', 100), self.sandbox('b', 4900)])
        self.c.reconcile()
        self.assertGreaterEqual(dict(self.events)['inventory']['oldestAgeSeconds'], 4900)

    def test_create_request_hides_group_identity(self):
        """The real SDK pipeline must put identitySettings on the wire."""
        sent = []

        class StopHere(Exception):
            pass

        def send(request, **_):
            sent.append(request)
            raise StopHere

        transport = MagicMock()
        transport.send.side_effect = send
        cred = Mock(spec=['get_token'])
        cred.get_token.return_value = AccessToken('t', int(time.time()) + 3600)
        self.c.sbg = SandboxGroupClient('https://management.swedencentral.azuredevcompute.io', cred,
            subscription_id='s', resource_group='r', sandbox_group='g', transport=transport)
        with patch.dict(os.environ, {'SANDBOX_DISK_ID': 'disk-1'}), self.assertRaises(StopHere):
            self.c.create_sandbox('aca-azp-1', False)
        body = json.loads(sent[0].content if hasattr(sent[0], 'content') else sent[0].data)
        self.assertEqual(body['identitySettings'], [{'identity': 'system', 'lifecycle': 'None'}])
        self.assertEqual(body['sourcesRef'], {'diskImage': {'id': 'disk-1'}})
        self.assertEqual(body['resources'], {'cpu': '4000m', 'memory': '8192Mi'})
        self.assertEqual(body['labels']['role'], 'worker')

    def test_unconfirmed_identity_setting_stops_bootstrap(self):
        del self.c.boot  # use the real method
        self.c.create_sandbox = Mock(return_value='sb-1')
        self.c.wait_running = Mock(return_value=NS(identity_settings=None))
        with self.assertRaisesRegex(RuntimeError, 'identity'):
            self.c.boot('aca-azp-1')
        self.c.sbg.get_sandbox_client.return_value.start_exec_session.assert_not_called()

    def test_identity_hidden(self):
        hidden = NS(identity='system', lifecycle='None')
        self.assertTrue(reconcile.identity_hidden(NS(identity_settings=[hidden])))
        for settings in (None, [], [NS(identity='system', lifecycle='Main')],
                         [hidden, NS(identity='/some/uami', lifecycle='All')]):
            self.assertFalse(reconcile.identity_hidden(NS(identity_settings=settings)))


@unittest.skipUnless(SDK_INSTALLED, 'azure-containerapps-sandbox not installed')
class EgressEnforcementTests(unittest.TestCase):
    def run_probe(self, answers, hosts='dev.azure.com', timeout=5):
        sandbox = Mock()
        sandbox.exec.side_effect = [NS(stdout=a) for a in answers]
        reconcile.wait_for_egress_enforcement(sandbox, hosts, timeout=timeout, interval=0)
        return sandbox.exec.call_count

    def test_waits_until_denied_host_is_blocked(self):
        self.assertEqual(self.run_probe(['200', '200', '403', '302']), 4)

    def test_connection_failure_is_not_proof_of_denial(self):
        with self.assertRaises(RuntimeError):
            self.run_probe(['000'], timeout=0)

    def test_blocked_allowed_host_is_not_ready(self):
        with self.assertRaises(RuntimeError):
            self.run_probe(['403', '403'], timeout=0)

    def test_allowlist_covering_probe_is_rejected(self):
        with self.assertRaises(ValueError):
            self.run_probe([], hosts='dev.azure.com,*.com')


@unittest.skipUnless(SDK_INSTALLED, 'azure-containerapps-sandbox not installed')
class DeadlineTests(unittest.TestCase):
    def test_hung_pass_exits(self):
        with patch.object(reconcile.os, '_exit') as leave, patch.object(reconcile, 'event'):
            reconcile.start_deadline(0.01).join(5)
        leave.assert_called_once_with(1)

    def test_deadline_is_shorter_than_parent(self):
        self.assertLess(reconcile.PASS_DEADLINE_SECONDS, 360)


if __name__ == '__main__':
    unittest.main()
