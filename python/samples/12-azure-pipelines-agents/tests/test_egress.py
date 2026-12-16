"""Regression test: egress policy must pass the sandbox SDK's client-side validation.

Requires controller/requirements.txt (azure-containerapps-sandbox 1.0.0b2, Python 3.13);
skipped when the SDK is not installed.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'controller'))

try:
    from azure.containerapps.sandbox._egress_helpers import validate_egress_policy
    import reconcile
except ImportError:  # SDK/dependencies not installed in this interpreter
    reconcile = None


@unittest.skipIf(reconcile is None, 'azure-containerapps-sandbox not installed')
class EgressPolicyTests(unittest.TestCase):
    def test_policy_passes_sdk_validation_without_legacy_host_rules(self):
        policy = reconcile.allowlist_egress_policy('dev.azure.com, *.nuget.org,,dev.azure.com')
        validate_egress_policy(policy)  # raised ValueError for the legacy host_rules form
        self.assertFalse(policy.host_rules)
        self.assertEqual(policy.default_action, 'Deny')
        self.assertEqual([r.match.host for r in policy.rules], ['dev.azure.com', '*.nuget.org'])
        self.assertEqual({r.action.type for r in policy.rules}, {'Allow'})
        self.assertTrue(all(r.name and not r.name.startswith('aca-host-rule-') for r in policy.rules))

    def test_empty_allowlist_is_rejected(self):
        with self.assertRaises(ValueError):
            reconcile.allowlist_egress_policy(' , ')


if __name__ == '__main__':
    unittest.main()
