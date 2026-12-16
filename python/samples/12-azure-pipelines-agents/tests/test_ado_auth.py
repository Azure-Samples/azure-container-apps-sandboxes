import base64
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'controller'))
from ado_auth import ado_auth_headers


class AuthTests(unittest.TestCase):
    def test_pat_does_not_use_azure_credential(self):
        cred = Mock()
        read = Mock(return_value='dummy-test-token')
        headers = ado_auth_headers('pat', cred, read)
        self.assertEqual(base64.b64decode(headers['Authorization'].split()[1]), b':dummy-test-token')
        read.assert_called_once_with('ADO_CONTROLLER_PAT')
        cred.get_token.assert_not_called()

    def test_managed_identity_mode(self):
        cred = Mock()
        cred.get_token.return_value.token = 'dummy-bearer'
        read = Mock()
        self.assertEqual(ado_auth_headers('managed-identity', cred, read)['Authorization'], 'Bearer dummy-bearer')
        read.assert_not_called()

    def test_invalid_mode_fails(self):
        with self.assertRaises(ValueError):
            ado_auth_headers('unknown', Mock(), Mock())
