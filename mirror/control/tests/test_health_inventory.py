from mirror_control import serviceability,clock
from tests.conftest import add_account

def test_known_dead_session_cannot_be_sold_but_existing_binding_is_preserved(db,at):
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','session_dead',?)",(at,)))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is None
  assert db.read_now(lambda c:serviceability.serviceable_on(c,'acc-1')) is not None

def test_new_credentials_supersede_old_bad_observation(db,at):
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','session_dead',?)",(at-1,)))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is not None

def test_soft_limit_does_not_look_like_a_dead_session(db,at):
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','soft_limited',?)",(at,)))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is not None
