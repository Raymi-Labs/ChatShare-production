import sqlite3

from check_public_borrow import verify


def test_exact_qa_lease_must_be_returned_in_both_ledgers():
    with sqlite3.connect(':memory:') as commercial, sqlite3.connect(':memory:') as public:
        commercial.executescript("""
        CREATE TABLE pool_leases(site,lease_id, request_id,account_id,created_at,expires_at,released_at,release_reason);
        INSERT INTO pool_leases VALUES ('public','lease','req','account',120,300,NULL,'');
        """)
        public.executescript("""
        CREATE TABLE pb_signin_accounts(subject,visitor_hash);
        CREATE TABLE pb_leases(lease_id,account_id,visitor_hash,external,created_at,released_at,release_reason);
        INSERT INTO pb_signin_accounts VALUES ('test-user','visitor');
        INSERT INTO pb_leases VALUES ('lease','account','visitor',1,121,140,'explicit');
        """)
        def check(subject='test-user', account='account', since=100):
            return verify(commercial, public, 'req', subject, account, since, 400)
        assert check() == 'explicit_return_not_confirmed'
        commercial.execute("UPDATE pool_leases SET released_at=300,release_reason='expired'")
        assert check() == 'explicit_return_not_confirmed'
        commercial.execute("UPDATE pool_leases SET released_at=141,release_reason='released'")
        assert check() == 'returned'
        assert check(subject='other-user') == 'public_lease_not_found_for_actor'
        assert check(account='other-account') == 'shared_lease_not_found'
        assert check(since=135) == 'shared_lease_wrong_window'
