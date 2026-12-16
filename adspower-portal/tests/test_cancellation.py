import os,sys,tempfile,unittest,importlib.util,re
from unittest.mock import patch,Mock
os.environ.update(PORTAL_DB_PATH=tempfile.mktemp(suffix='.db'),DATABASE_URL='',CONNECTOR_STATE_DIR=tempfile.mkdtemp(),PORTAL_CONNECTOR_SHARED_TOKEN='test-token')
sys.path.insert(0,str(__import__('pathlib').Path(__file__).resolve().parents[1]))
from app import main as m
from fastapi.testclient import TestClient
client=TestClient(m.app);client.cookies.set('portal_session',m.serializer.dumps({'user_id':1}))
headers={'x-connector-token':'test-token'}
spec=importlib.util.spec_from_file_location('conn',str(__import__('pathlib').Path(__file__).resolve().parents[1]/'connector/connector.py'));c=importlib.util.module_from_spec(spec);spec.loader.exec_module(c)
class CancelTests(unittest.TestCase):
 def setUp(self):
  with m.SessionLocal() as db:
   db.query(m.ProvisionJob).delete();db.query(m.ProxyRecord).delete();db.query(m.Project).delete();db.query(m.ExecutionControl).delete()
   p=m.Project(name='Cancel Test',code='CT');db.add(p);db.flush()
   self.ids={};self.proxies={}
   for status in ['pending','running','unverified','cleanup_pending','manual_review','location_review','completed','failed']:
    proxy=m.ProxyRecord(project_id=p.id,proxy_host='proxy.example',proxy_port='1000',assigned=True,assignment_status='reserved');db.add(proxy);db.flush()
    j=m.ProvisionJob(project_id=p.id,proxy_record_id=proxy.id,profile_name=status,analyst_name='A',country_code='US',device_type='desktop',os_type='windows',status=status,payload_json='{}',claim_token='token-'+status,connector_name='Deepak',adspower_profile_id=None if status=='pending' else 'profile-'+status,result_json='{"original":true}')
    db.add(j);db.flush();self.ids[status]=j.id;self.proxies[status]=proxy.id
   db.commit()
 def cancel(self):
  preview=client.get('/admin/cancel-jobs');self.assertEqual(preview.status_code,200)
  token=re.search(r'name="token" value="([^"]+)"',preview.text).group(1)
  return client.post('/admin/cancel-jobs',data={'token':token,'stopped':'yes','confirmation':'CANCEL UNFINISHED JOBS'})
 def test_cancel_only_unfinished_and_preserve_data(self):
  self.assertEqual(self.cancel().status_code,200)
  with m.SessionLocal() as db:
   for old,jid in self.ids.items():
    j=db.get(m.ProvisionJob,jid)
    self.assertEqual(j.status,'cancelled' if old in m.CANCEL_STATES else old)
    self.assertTrue(db.get(m.ProxyRecord,self.proxies[old]).assigned)
    self.assertIn('original',j.result_json)
   self.assertTrue(m.execution_paused(db));self.assertEqual(db.scalar(m.select(m.func.count()).select_from(m.ProvisionJob)),8)
 def test_non_admin_denied(self):
  with m.SessionLocal() as db:
   user=m.User(username='viewer',password_hash='unused',role='viewer');db.add(user);db.commit();uid=user.id
  with TestClient(m.app) as other:
   other.cookies.set('portal_session',m.serializer.dumps({'user_id':uid}))
   self.assertEqual(other.get('/admin/cancel-jobs').status_code,403)
 def test_invalid_confirmation_rejected(self):
  self.assertEqual(client.post('/admin/cancel-jobs',data={'token':'invalid'}).status_code,400)
 def test_cancelled_result_rejected(self):
  self.cancel();jid=self.ids['unverified']
  r=client.post(f'/api/connector/jobs/{jid}/result',headers=headers,json={'status':'completed','result':{'claim_token':'token-unverified'}})
  self.assertEqual(r.status_code,409)
 def test_paused_queue_no_claim(self):
  self.cancel()
  r=client.post('/api/connector/fetch-job',headers=headers,json={'name':'Deepak','host_os':'Windows','protocol_version':2,'claim_token':'new-claim'})
  self.assertTrue(r.json()['paused']);self.assertIsNone(r.json()['job'])
 def test_cancel_permission_and_archive_no_adspower(self):
  self.cancel();jid=self.ids['unverified']
  r=client.get(f'/api/connector/jobs/{jid}/permission',headers={**headers,'x-job-claim':'token-unverified'})
  self.assertEqual(r.json()['status'],'cancelled')
  state={'stage':'verify','job':{'id':jid},'claim_token':'token-unverified','profile_id':'profile'};c.save_state(state)
  fake=Mock();fake.json.return_value={'status':'cancelled','paused':True}
  with patch.object(c.requests,'get',return_value=fake),patch.object(c,'create_profile_in_adspower') as create,patch.object(c,'stop_profile') as stop,patch.object(c,'delete_profile_in_adspower') as delete:
   c.advance(state);create.assert_not_called();stop.assert_not_called();delete.assert_not_called()
  self.assertFalse(c.STATE_FILE.exists());self.assertTrue(list(c.STATE_DIR.glob('cancelled-job-*.json')))
 def test_permission_failure_no_operation(self):
  state={'stage':'verify','job':{'id':1},'claim_token':'x'}
  with patch.object(c.requests,'get',side_effect=RuntimeError('offline')),patch.object(c,'resolve_browser_ip') as probe:
   with self.assertRaises(RuntimeError):c.advance(state)
   probe.assert_not_called()
if __name__=='__main__':unittest.main(verbosity=2)
