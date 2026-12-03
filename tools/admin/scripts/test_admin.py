import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import admin


class Acceptance(unittest.TestCase):
    def test_support_case_only_uses_fixed_case_endpoint(self):
        with tempfile.TemporaryDirectory() as root:
            c=admin.Client('https://chatshare.tv',root)
            with patch.object(c,'request',return_value={'sources':{}}) as request:
                self.assertEqual(c.support_case('synthetic@example.test'),{'sources':{}})
                request.assert_called_once_with('/api/manage/support-case',
                    {'key':'synthetic@example.test','hours':72},timeout=20)
                with self.assertRaises(admin.Failure):
                    c.support_case('../case-fixture')

    def test_health_check_reports_only_owner_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            c = admin.Client('https://chatshare.tv', root)
            with patch.object(c,'catalog',return_value={'capabilities':{'skill_operator':True}}), patch.object(c,'request',return_value={'account_id':'example','state':'probe_failed',
                    'probe_status':'inconclusive','ticket':'not output'}) as request:
                self.assertEqual(c.health_check('public-pool','example')['probe_status'],'inconclusive')
                request.assert_called_once_with('/api/manage/skill/public-pool/accounts/example/health-probe',{},timeout=56)
                with self.assertRaises(admin.Failure):
                    c.health_check('public-pool','../example')
    def test_password_only_and_logout(self):
        requests = []
        email = 'wy-fixture@example.test'

        class FakeClient:
            def __init__(self, base, directory):
                self.directory = directory

            def session(self, require_admin):
                assert require_admin is False

            def request(self, path, payload=None):
                requests.append(path)
                if path == '/api/auth/login':
                    assert payload == {'email': email, 'password': 'fixture-only'}
                    return {'csrf_token': 'test', 'user': {'email': email, 'is_admin': False}}
                if path == '/api/entitlements':
                    return {'entitlements': [{'tier': 'plus', 'status': 'active',
                                               'expires_at': 4102444800}]}
                assert path == '/api/auth/logout'
                return {'user': None}

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'qa.json'
            admin.private_write(path, json.dumps({'username': email, 'password': 'fixture-only'}))
            with patch.object(admin, 'Client', FakeClient):
                result = admin.acceptance_password_preflight('https://chatshare.tv', path)
                self.assertEqual(result['status'], 'browser_required')
                self.assertEqual(result['end_to_end'], 'not_run')
                with self.assertRaisesRegex(admin.Failure, 'unsupported_acceptance_origin'):
                    admin.acceptance_password_preflight('https://wrong.example.test', path)
        self.assertEqual(requests, ['/api/auth/login', '/api/entitlements', '/api/auth/logout'])

    def test_sensitive_apply_is_blocked_before_request(self):
        with tempfile.TemporaryDirectory() as root:
            c = admin.Client('https://chatshare.tv', root)
            plan = {'fingerprint': 'fixture', 'phase': 'prepared', 'source':'commercial-business',
                    'payload': {'resource': 'customers', 'action': 'ban'}}
            policy = {'capabilities':{'skill_policy':True,'skill_operator':True,'skill_actions':[]}}
            with patch.object(c, 'catalog', return_value=policy), patch.object(c, 'plan', return_value=plan), patch.object(c, 'request') as request:
                with self.assertRaisesRegex(admin.Failure, 'human_dashboard_required'):
                    c.apply('fixture', 'fixture')
                request.assert_not_called()

    def test_scoped_write_routes_to_server_policy(self):
        with tempfile.TemporaryDirectory() as root:
            c=admin.Client('https://chatshare.tv',root)
            plan={'fingerprint':'fixture','phase':'prepared','source':'commercial-business',
                  'payload':{'resource':'orders','action':'reconcile','values':{}},'secret_files':{}}
            body={'capabilities':{'skill_policy':True,'skill_operator':True,
                'skill_actions':[['commercial-business','orders','reconcile']]}}
            with patch.object(c,'catalog',return_value=body), patch.object(c,'plan',return_value=plan), patch.object(c,'request',return_value={'state':'queued'}) as request:
                self.assertEqual(c.apply('fixture','fixture'),{'state':'queued'})
                request.assert_called_once_with('/api/manage/skill/commercial-business/operations',plan['payload'])

    def test_qa_checks_wy_before_creating_a_seat_and_never_emits_ticket(self):
        with tempfile.TemporaryDirectory() as root:
            c=admin.Client('https://chatshare.tv',root)
            run='12345678-1234-4234-8234-123456789012'
            with patch.object(c,'catalog',return_value={'capabilities':{'skill_qa_seat':True}}), patch.object(
                    admin,'acceptance_password_preflight',return_value={'borrow_subject_verified':False}) as preflight, patch.object(
                    c,'request',return_value={'run_id':run,'state':'offered','ticket':'never'}) as request:
                with self.assertRaisesRegex(admin.Failure,'wy_borrow_subject_not_verified'):
                    c.qa_seat('open',run,'account','private.json')
                request.assert_not_called()
                preflight.return_value={'borrow_subject_verified':True}
                self.assertEqual(c.qa_seat('open',run,'account','private.json'),{'run_id':run,'state':'offered'})


if __name__ == '__main__':
    unittest.main()
