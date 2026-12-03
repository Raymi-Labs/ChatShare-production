from mirror_control import clock, commerce
from mirror_control.access_web import public_commerce

from tests.conftest import add_account


def test_public_grant_exposes_stable_client_scoped_account_reference(db,at):
 with clock.frozen(at):
  add_account(db)
  db.write_now(lambda c:commerce.set_policy_on(c,'acc-1','shared_5',at))
  refs=[]
  for client,subject in [('a','first'),('a','second'),('b','third')]:
   hold=db.write_now(lambda c:commerce.reserve_on(c,client_id=client,subject_ref=subject,tier='plus',pool_policy='shared_5',duration_seconds=86400,request_key='hold-'+subject,at=at))
   g=db.write_now(lambda c:commerce.activate_on(c,client_id=client,reservation_id=hold['reservation_id'],request_key='activate-'+subject,at=at))
   view=public_commerce(g);assert 'account_id' not in view
   assert view['account_alias']!='acc-1'
   refs.append(view['account_alias'])
   assert db.read_now(lambda c:commerce.grant_on(c,client,g['grant_id']))['account_alias']==refs[-1]
  assert refs[0]==refs[1] and refs[0]!=refs[2]
