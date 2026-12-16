import unittest,time
from unittest.mock import patch
from test_release import m,c,ROOT,client,headers
from sqlalchemy import event

class StabilityTests(unittest.TestCase):
 def setUp(self):
  p=patch.object(c,'get_job_permission',return_value={'status':'running','paused':False})
  p.start();self.addCleanup(p.stop)
 def test_250_project_tree_bounded_queries(self):
  with m.SessionLocal() as db:
   for i in range(250):
    p=m.Project(name='Scale '+str(i),code='SCALE'+str(i));db.add(p);db.flush();db.add(m.SubProject(project_id=p.id,name='Main'))
   db.commit()
  queries=[]
  def record(*args):queries.append(args[2])
  event.listen(m.engine,'before_cursor_execute',record)
  try:
   with m.SessionLocal() as db:
    tree=m.project_tree(db=db,user=None)
   self.assertGreaterEqual(len(tree),250);self.assertLessEqual(len(queries),3)
   self.assertTrue(all('subprojects' in x for x in tree))
  finally:event.remove(m.engine,'before_cursor_execute',record)
 def test_1000_jobs_page_and_summary(self):
  with m.SessionLocal() as db:
   p=m.Project(name='Page',code='PAGE');db.add(p);db.flush();sub=m.SubProject(project_id=p.id,name='Main');db.add(sub);db.flush()
   for i in range(1000):
    db.add(m.ProvisionJob(project_id=p.id,sub_project_id=sub.id,profile_name='page'+str(i),analyst_name='A',country_code='US',device_type='desktop',os_type='windows',payload_json='{}',status='pending'))
   db.commit();pid=p.id;sid=sub.id
  with m.SessionLocal() as db:
   page=m.list_jobs(pid,sub_project_id=sid,limit=100,offset=0,db=db,user=None)
   self.assertEqual(len(page['jobs']),100);self.assertEqual(page['summary']['total'],1000);self.assertTrue(page['pagination']['has_more'])
   next_page=m.list_jobs(pid,sub_project_id=sid,limit=100,offset=100,db=db,user=None)
   self.assertNotEqual(page['jobs'][0]['id'],next_page['jobs'][0]['id'])
 def test_geo_failure_does_not_repeat_browser(self):
  state={'stage':'verify','claim_token':'s','job':{'id':1},'profile_id':'pid','browser_may_be_open':False}
  c.save_state(state)
  with patch.object(c,'resolve_browser_ip',return_value={'resolved_public_ip':'8.8.8.8'}) as probe,patch.object(c,'add_geolocation',side_effect=RuntimeError('geo unavailable')),patch.object(c,'send_result',return_value={}):
   c.advance(state)
   saved=c.load_state();self.assertEqual(saved['stage'],'geo');self.assertEqual(saved['failure_step'],'geolocation');self.assertIn('next_retry_at',saved)
   saved.pop('next_retry_at');c.save_state(saved);c.advance(saved)
   self.assertEqual(probe.call_count,1)
 def test_close_retry_does_not_reopen_browser(self):
  state={'stage':'close_browser','claim_token':'s','job':{'id':1},'profile_id':'pid','browser_may_be_open':True,'browser_verified':True,'check':{'resolved_public_ip':'8.8.8.8'}}
  c.save_state(state)
  with patch.object(c,'stop_profile',side_effect=RuntimeError('close unconfirmed')),patch.object(c,'resolve_browser_ip') as probe,patch.object(c,'send_result',return_value={}):
   c.advance(state);self.assertEqual(c.load_state()['stage'],'close_browser');probe.assert_not_called()
 def test_diagnostics_exposes_safe_failure_fields(self):
  result=client.post('/api/connector/monitor',headers=headers,json={'name':'Safe','host_os':'Windows','failure_code':'GEOLOCATION_TIMEOUT','failure_step':'geolocation','retry_count':2,'last_error_at':'2026-12-15T10:00:00+00:00','next_retry_at':'2026-12-15T10:01:00+00:00','raw_password':'DO_NOT_STORE'})
  self.assertEqual(result.status_code,200)
  with m.SessionLocal() as db:
   d=m.serialize_connector(db.scalar(m.select(m.ConnectorHeartbeat).where(m.ConnectorHeartbeat.name=='Safe')))['diagnostics']
   self.assertEqual(d['failure_step'],'geolocation');self.assertEqual(d['retry_count'],2);self.assertNotIn('raw_password',d)
 def test_ui_navigation_no_sidebar_reload(self):
  html=(ROOT/'app/templates/app.html').read_text()
  code=html.split('async function selectProject(')[1].split('async function changeSubProject(')[0]
  self.assertNotIn('await loadProjects()',code)
  periodic=html.split('let refreshBusy = false;')[1]
  self.assertNotIn('loadReview()',periodic)
  self.assertIn('selectionGeneration',code)
 def test_csv_aliases(self):
  p=m.parse_proxy_row({'provider':'Decodo','country_c':'usa','state_nam':'All','proxy_host':'example.com','proxy_port':'10000','proxy_user':'session1','proxy_password':'test','proxy_kind':'residential'})
  self.assertEqual(p['proxy_username'],'session1');self.assertEqual(p['country_code'],'US')

if __name__=='__main__':unittest.main(verbosity=2)
