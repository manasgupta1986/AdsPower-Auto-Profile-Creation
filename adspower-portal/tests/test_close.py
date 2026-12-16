import importlib.util,os,tempfile,unittest
from unittest.mock import patch,Mock
os.environ['CONNECTOR_STATE_DIR']=tempfile.mkdtemp()
spec=importlib.util.spec_from_file_location('c',str(__import__('pathlib').Path(__file__).resolve().parents[1]/'connector/connector.py'));c=importlib.util.module_from_spec(spec);spec.loader.exec_module(c)
class CloseTests(unittest.TestCase):
 def setUp(self):
  p=patch.object(c,'get_job_permission',return_value={'status':'running','paused':False})
  p.start();self.addCleanup(p.stop)
 def test_already_closed_no_stop(self):
  with patch.object(c,'browser_running_state',return_value=('inactive','v2:confirmed_inactive')),patch.object(c,'adsp_post') as stop:
   self.assertTrue(c.stop_profile('pid')['closed']);stop.assert_not_called()
 def test_failed_stop_but_confirmed_closed(self):
  with patch.object(c,'browser_running_state',side_effect=[('active','v2'),('inactive','v2')]),patch.object(c,'adsp_post',return_value=(200,{'code':-1})):
   self.assertTrue(c.stop_profile('pid')['closed'])
 def test_timeout_but_confirmed_closed(self):
  with patch.object(c,'browser_running_state',side_effect=[('active','v2'),('inactive','v2')]),patch.object(c,'adsp_post',side_effect=c.requests.Timeout):
   self.assertTrue(c.stop_profile('pid')['closed'])
 def test_stop_success_but_active_stays_held(self):
  with patch.object(c,'browser_running_state',return_value=('active','v2')),patch.object(c,'adsp_post',return_value=(200,{'code':0})),patch.object(c.time,'sleep'):
   with self.assertRaisesRegex(RuntimeError,'status=active'):c.stop_profile('pid')
 def test_unknown_never_closed(self):
  with patch.object(c,'browser_running_state',return_value=(None,'v1:timeout')),patch.object(c,'adsp_post',return_value=(200,{'code':0})),patch.object(c.time,'sleep'):
   with self.assertRaisesRegex(RuntimeError,'status=unknown'):c.stop_profile('pid')
 def test_v1_fallback(self):
  bad=Mock(status_code=404);bad.json.return_value={'code':-1}
  good=Mock(status_code=200);good.json.return_value={'code':0,'data':{'status':'Inactive'}}
  with patch.object(c.requests,'get',side_effect=[bad,good]):self.assertEqual(c.browser_running_state('pid')[0],'inactive')
 def test_error_not_interpreted_as_inactive(self):
  bad=Mock(status_code=200);bad.json.return_value={'code':-1,'data':{'status':'Inactive'}}
  with patch.object(c.requests,'get',return_value=bad):self.assertIsNone(c.browser_running_state('pid')[0])
 def test_saved_job_recovery_does_not_create(self):
  state={'stage':'verify','claim_token':'test','job':{'id':26832},'profile_id':'pid','browser_may_be_open':True}
  with patch.object(c,'stop_profile',return_value={'closed':True}),patch.object(c,'resolve_browser_ip',side_effect=RuntimeError('test hold')),patch.object(c,'send_result',return_value={}),patch.object(c,'create_profile_in_adspower') as create:
   c.advance(state);create.assert_not_called();self.assertEqual(c.load_state()['job']['id'],26832)
if __name__=='__main__':unittest.main(verbosity=2)
