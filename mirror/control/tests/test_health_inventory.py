from mirror_control import clock, serviceability

from tests.conftest import add_account


def test_known_dead_session_cannot_be_sold_but_existing_binding_is_preserved(db,at):
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','session_dead',?)",(at,)))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is None
  assert db.read_now(lambda c:serviceability.serviceable_on(c,'acc-1')) is not None

def test_new_credentials_do_not_reopen_a_dead_session(db,at):
 """凭据版本更新不能把死号重新变成可售。

 旧规则写的是"更新的凭据取代更早的观测"，但 slot keepalive 每几小时就会导出
 一次**死会话**，每次导出都推进 `credential_created_at`，于是 session_dead 的
 号反复复活（2026-11-20：13 个商业号里 7 个可售，6 个其实已死）。
 清除这个闸门只能靠一次成功的健康观测（探针每 60 秒一次）。
 """
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','session_dead',?)",(at-1,)))
  from mirror_control import accounts
  db.write_now(lambda c:accounts.put_credentials_on(c,'acc-1',session_token='synthetic-rotated'))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is None

def test_a_successful_observation_reopens_the_account(db,at):
 """恢复路径：健康探针转 ok 之后，新销售资格自动回来。"""
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','session_dead',?)",(at-1,)))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is None
  db.write_now(lambda c:c.execute("UPDATE account_health SET state='ok',checked_at=? WHERE account_id='acc-1'",(at,)))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is not None

def test_soft_limit_does_not_look_like_a_dead_session(db,at):
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES ('acc-1','soft_limited',?)",(at,)))
  assert db.read_now(lambda c:serviceability.get_on(c,'acc-1',at=at)) is not None
