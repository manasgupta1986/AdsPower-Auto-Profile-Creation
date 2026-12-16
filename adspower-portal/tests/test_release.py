import os,sys,tempfile,importlib.util,json,unittest,threading
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
TMP=tempfile.TemporaryDirectory()
os.environ.update(PORTAL_DB_PATH=TMP.name+'/portal.db',PORTAL_CONNECTOR_SHARED_TOKEN='test-token',CONNECTOR_STATE_DIR=TMP.name+'/state')
sys.path.insert(0,str(ROOT))
from app import main as m
from fastapi.testclient import TestClient
client=TestClient(m.app)
headers={'x-connector-token':'test-token'}
spec=importlib.util.spec_from_file_location('test_connector',ROOT/'connector/connector.py'); c=importlib.util.module_from_spec(spec); spec.loader.exec_module(c)

class ReleaseTests(unittest.TestCase):
 def setUp(self):
  permission=patch.object(c,'get_job_permission',return_value={'status':'running','paused':False})
  permission.start();self.addCleanup(permission.stop)
  with m.SessionLocal() as db:
   db.query(m.ExecutionControl).delete()
   for model in [m.ProvisionJob,m.ProxyRecord,m.CountryPlan,m.Analyst,m.SubProject,m.Project]:
    db.query(model).delete()
   p=m.Project(name='Test',code='TEST'); db.add(p);db.flush()
   sub=m.SubProject(project_id=p.id,name='Sub');db.add(sub);db.flush()
   proxy=m.ProxyRecord(project_id=p.id,sub_project_id=sub.id,proxy_host='example.com',proxy_port='8000',assigned=True,assignment_status='reserved')
   db.add(proxy);db.flush()
   j=m.ProvisionJob(project_id=p.id,sub_project_id=sub.id,proxy_record_id=proxy.id,profile_name='test_001',analyst_name='Tester',country_code='US',state_name='All',city_name='All',device_type='desktop',os_type='windows',payload_json='{}',status='pending');db.add(j);db.commit(); self.id=j.id; self.pid=p.id
  c.STATE_FILE.unlink(missing_ok=True)
 def claim(self,token='claim-a'):
  return client.post('/api/connector/fetch-job',headers=headers,json={'name':'test','host_os':'Windows','protocol_version':2,'claim_token':token})
 def validate(self,ip='8.8.8.8',country='US',token='claim-a',job_id=None):
  return client.post(f'/api/connector/jobs/{job_id or self.id}/validate-outside-ip',headers=headers,json={'profile_id':'profile-id','resolved_public_ip':ip,'resolved_country':country,'claim_token':token})
 def result(self,status,check=None):
  return client.post(f'/api/connector/jobs/{self.id}/result',headers=headers,json={'status':status,'result':{'claim_token':'claim-a','body':{'code':0,'data':{'profile_id':'profile-id'}},'outside_ip_check':check or {}}})
 def test_health_and_login(self):
  self.assertEqual(client.get('/health').json()['release'],'stability-v4.2-geo'); self.assertEqual(client.get('/login').status_code,200)
 def test_claim_retry_and_old_connector_rejected(self):
  self.assertEqual(client.post('/api/connector/fetch-job',headers=headers,json={'name':'old','host_os':'Windows'}).status_code,409)
  self.assertEqual(self.claim().json()['job']['id'],self.id)
  self.assertEqual(self.claim().json()['job']['id'],self.id)
  self.assertIsNone(self.claim('other').json()['job'])
 def test_concurrent_claims_only_one_wins(self):
  results=[]
  def run(n): results.append(self.claim('parallel-'+str(n)).json())
  threads=[threading.Thread(target=run,args=(i,)) for i in range(3)]
  for t in threads:t.start()
  for t in threads:t.join()
  self.assertEqual(sum(bool(x.get('job')) for x in results),1)
 def test_accept_and_idempotent_result(self):
  self.claim(); self.assertTrue(self.validate().json()['accepted']);self.assertEqual(self.result('completed').status_code,200);self.assertTrue(self.result('completed').json()['already_finalized'])
 def test_private_ip_rejected(self):
  self.claim();self.assertEqual(self.validate(ip='127.0.0.1').status_code,400)
 def test_location_mismatch_held(self):
  self.claim();v=self.validate(country='IN').json();self.assertTrue(v['unique']);self.assertFalse(v['accepted']);self.assertEqual(v['location_status'],'country_mismatch');self.assertEqual(self.result('completed').status_code,409)
  self.assertEqual(self.result('location_review').status_code,200)
  with m.SessionLocal() as db:self.assertTrue(db.get(m.ProxyRecord,db.get(m.ProvisionJob,self.id).proxy_record_id).assigned)
 def test_unverified_cannot_release_lock(self):
  self.claim(); self.assertEqual(self.result('unverified').status_code,200)
  with m.SessionLocal() as db:self.assertEqual(db.get(m.ProxyRecord,db.get(m.ProvisionJob,self.id).proxy_record_id).assignment_status,'reserved')
 def test_duplicate_across_subprojects_and_other_master_allowed(self):
  self.claim();self.validate();self.result('completed')
  with m.SessionLocal() as db:
   sub=m.SubProject(project_id=self.pid,name='Second');db.add(sub);db.flush()
   job=m.ProvisionJob(project_id=self.pid,sub_project_id=sub.id,profile_name='second',analyst_name='A',country_code='US',state_name='All',city_name='All',device_type='desktop',os_type='windows',payload_json='{}',status='running',claim_token='claim-b');db.add(job);db.commit(); jid=job.id
  v=self.validate(token='claim-b',job_id=jid).json();self.assertFalse(v['unique']);self.assertEqual(v['duplicate_of']['job_id'],self.id)
  with m.SessionLocal() as db:
   p=m.Project(name='Other',code='OTHER');db.add(p);db.flush();job=db.get(m.ProvisionJob,jid);job.project_id=p.id;db.commit()
  self.assertTrue(self.validate(token='claim-b',job_id=jid).json()['unique'])
 def test_delete_failure_not_marked_deleted(self):
  self.claim();self.validate()
  self.assertEqual(self.result('failed',{'status':'duplicate_deleted','delete_result':{'status_code':200,'body':{'code':-1}}}).status_code,409)
  self.assertEqual(self.result('failed',{'status':'duplicate_deleted','delete_result':{'status_code':200,'body':{'code':0}}}).status_code,200)
 def test_wrong_claim_rejected(self):
  self.claim(); self.assertEqual(self.validate(token='wrong').status_code,409)
 def test_hong_kong_consistent(self):
  self.assertEqual(m.COUNTRY_NAME_MAP['HK'],'Hong Kong'); self.assertEqual(m.COUNTRY_PREFIX_MAP['hk'],'HK')
  self.assertIn("['HK','Hong Kong']",(ROOT/'app/templates/app.html').read_text())
  self.assertIn('HK',json.loads((ROOT/'app/static/location_index.json').read_text()))
  job=type('Job',(),{'country_code':'CN','state_name':'Hong Kong SAR','city_name':'All'})()
  self.assertEqual(m.location_assessment(job,'HK','Hong Kong','Hong Kong'),'match')
 def test_result_delivery_journal_survives_network_failure(self):
  state={'stage':'result','claim_token':'claim-a','job':{'id':1},'profile_id':'pid','final_status':'completed','check':{'status':'accepted'}};c.save_state(state)
  with patch.object(c,'send_result',side_effect=RuntimeError('network down')):
   c.advance(c.load_state())
  self.assertEqual(c.load_state()['stage'],'result')
  saved=c.load_state();self.assertIn('next_retry_at',saved);saved.pop('next_retry_at');c.save_state(saved)
  with patch.object(c,'send_result',return_value={'ok':True}):c.advance(c.load_state())
  self.assertFalse(c.STATE_FILE.exists())
 def test_creation_ambiguous_never_recreated(self):
  state={'stage':'creating','claim_token':'claim-a','job':{'id':1}};c.save_state(state)
  with patch.object(c,'create_profile_in_adspower') as create,patch.object(c,'send_result',return_value={}):
   c.advance(state);self.assertFalse(create.called);self.assertEqual(c.load_state()['stage'],'manual_review')
 def test_validation_timeout_never_deletes(self):
  state={'stage':'validate','claim_token':'claim-a','job':{'id':1},'profile_id':'pid','check':{'resolved_public_ip':'8.8.8.8'}};c.save_state(state)
  with patch.object(c,'portal_post',side_effect=RuntimeError('timeout')),patch.object(c,'delete_profile_in_adspower') as delete:
   c.advance(state);self.assertFalse(delete.called);self.assertEqual(c.load_state()['stage'],'validate')
 def test_cleanup_failure_journal_kept(self):
  state={'stage':'cleanup','claim_token':'claim-a','job':{'id':1},'profile_id':'pid','check':{}};c.save_state(state)
  with patch.object(c,'delete_profile_in_adspower',side_effect=RuntimeError('failure')),patch.object(c,'send_result',return_value={}):c.advance(state)
  self.assertEqual(c.load_state()['stage'],'cleanup')
 def test_profile_number_not_used_as_id(self):
  self.assertIsNone(c.extract_created_profile_id({'body':{'data':{'profile_no':'123'}}}))

class MonitoringTests(unittest.TestCase):
 def test_monitor_requires_auth(self):
  self.assertEqual(client.post('/api/connector/monitor',json={'name':'unauthorized','host_os':'Windows'}).status_code,401)
 def test_monitor_records_server_time_and_no_secrets(self):
  response=client.post('/api/connector/monitor',headers=headers,json={
   'name':'monitor-test','host_os':'Windows','release':'monitoring-v3','stage':'waiting_for_jobs',
   'last_fetch_result':'no_matching_job','event_code':'WAITING_FOR_JOBS',
   'password':'MUST_NOT_STORE','claim_token':'MUST_NOT_STORE'})
  self.assertEqual(response.status_code,200);self.assertIn('checked_at',response.json())
  with m.SessionLocal() as db:
   row=db.scalar(m.select(m.ConnectorHeartbeat).where(m.ConnectorHeartbeat.name=='monitor-test'))
   data=m.serialize_connector(row)
   self.assertIsNotNone(data['monitor_received_at']);self.assertNotIn('MUST_NOT_STORE',json.dumps(data))
   self.assertIn('eligible_pending',data['diagnostics'])
 def test_monitor_loop_independent_of_processing(self):
  import threading,time
  c.STOP_MONITOR.clear()
  fake=unittest.mock.Mock();fake.json.return_value={'code':0,'checked_at':'test','eligible_pending':0};fake.ok=True
  with patch.object(c.requests,'get',return_value=fake),patch.object(c.requests,'post',return_value=fake) as post:
   thread=threading.Thread(target=c.monitor_loop,daemon=True);thread.start()
   deadline=time.monotonic()+2
   while not post.called and time.monotonic()<deadline:time.sleep(0.01)
   c.STOP_MONITOR.set();thread.join(2)
   self.assertTrue(post.called);self.assertFalse(thread.is_alive())
 def test_monitor_shows_assignment_counts(self):
  with m.SessionLocal() as db:
   p=m.Project(name='Monitor count',code='MONCOUNT');db.add(p);db.flush()
   for name in ['target-name','different-name',None]:
    db.add(m.ProvisionJob(project_id=p.id,connector_name=name,profile_name='monitor',analyst_name='A',country_code='US',device_type='desktop',os_type='windows',payload_json='{}',status='pending'))
   db.commit()
  res=client.post('/api/connector/monitor',headers=headers,json={'name':'target-name','host_os':'Windows'})
  self.assertEqual(res.status_code,200)
  with m.SessionLocal() as db:
   cdata=m.serialize_connector(db.scalar(m.select(m.ConnectorHeartbeat).where(m.ConnectorHeartbeat.name=='target-name')))['diagnostics']
   self.assertGreaterEqual(cdata['eligible_pending'],2);self.assertEqual(cdata['other_assignments']['different-name'],1)

if __name__=='__main__': unittest.main(verbosity=2)
