import ipaddress
import json
import os
import time
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch
from test_release import m, c, client, headers, ReleaseTests
from app import geolocation as g

class GeoTests(ReleaseTests):
    # Reuse fixture/helpers, not the inherited tests (runner below also tests originals).
    def setUp(self):
        super().setUp()
        with m.engine.begin() as conn:
            conn.execute(g.cache.delete())
            conn.execute(g.gate.update().values(next_allowed=0,lease_until=0,lease_token='',code='GEO_BUSY'))
        self.env=patch.dict(os.environ,{'PORTAL_GEO_API_KEY':'secret-test-key'});self.env.start()
        self.addCleanup(self.env.stop)

    def response(self,status=200,**body):
        r=Mock(status_code=status,headers={})
        r.json.return_value=body or {'ip':'8.8.8.8','country_code':'US','region':'California','city':'Mountain View'}
        return r

    def lookup(self):
        return m.app.state.geo_service.lookup('8.8.8.8')

    def test_geo_authenticated_key_central_and_cache(self):
        with patch.object(g.requests,'get',return_value=self.response()) as get:
            a=self.lookup();b=self.lookup()
        self.assertTrue(a['ok']);self.assertTrue(b['cache_hit']);self.assertEqual(get.call_count,1)
        self.assertEqual(get.call_args.kwargs['params'],{'key':'secret-test-key'})
        self.assertNotIn('secret-test-key',json.dumps(a))
        self.assertFalse(get.call_args.kwargs['allow_redirects'])

    def test_geo_429_shared_persistent_cooldown(self):
        r=self.response(429,error=True,reason='RateLimited');r.headers={'Retry-After':'1800'}
        with patch.object(g.requests,'get',return_value=r) as get:
            a=self.lookup()
            restarted=g.GeoService(m.engine)
            b=restarted.lookup('1.1.1.1')
        self.assertEqual(a['code'],'GEO_RATE_LIMITED');self.assertGreaterEqual(a['retry_after'],1800)
        self.assertEqual(b['code'],'GEO_RATE_LIMITED');self.assertEqual(get.call_count,1)

    def test_geo_retry_after_http_date(self):
        d=datetime.now(timezone.utc)+timedelta(hours=2)
        self.assertGreater(g.retry_delay(d.strftime('%a, %d %b %Y %H:%M:%S GMT')),7100)
        self.assertEqual(g.retry_delay(None),900)

    def test_geo_200_ratelimited_detected(self):
        with patch.object(g.requests,'get',return_value=self.response(error=True,reason='RateLimited')):
            self.assertEqual(self.lookup()['code'],'GEO_RATE_LIMITED')

    def test_geo_missing_key_no_network(self):
        with patch.dict(os.environ,{'PORTAL_GEO_API_KEY':''}),patch.object(g.requests,'get') as get:
            self.assertEqual(self.lookup()['code'],'GEO_NOT_CONFIGURED');get.assert_not_called()

    def test_geo_auth_error_no_secret(self):
        with patch.object(g.requests,'get',return_value=self.response(403,error=True)):
            result=self.lookup()
        self.assertEqual(result['code'],'GEO_AUTH_FAILED');self.assertNotIn('secret-test-key',json.dumps(result))

    def test_geo_network_failure_sanitized(self):
        with patch.object(g.requests,'get',side_effect=g.requests.Timeout('https://ipapi.co/?key=secret-test-key')):
            result=self.lookup()
        self.assertEqual(result['code'],'GEO_UNAVAILABLE');self.assertNotIn('secret-test-key',json.dumps(result))

    def test_geo_invalid_or_wrong_ip_never_cached(self):
        with patch.object(g.requests,'get',return_value=self.response(ip='1.1.1.1',country_code='US')):
            self.assertEqual(self.lookup()['code'],'GEO_INVALID_RESPONSE')
        with m.engine.connect() as conn:
            self.assertIsNone(conn.execute(g.select(g.cache)).first())

    def test_geo_endpoint_auth_claim_status_and_public_ip(self):
        url=f'/api/connector/jobs/{self.id}/geolocation'
        data={'claim_token':'claim-a','resolved_public_ip':'8.8.8.8'}
        self.assertEqual(client.post(url,json=data).status_code,401)
        self.claim()
        with patch.object(g.requests,'get',return_value=self.response()) as get:
            self.assertEqual(client.post(url,headers=headers,json={**data,'claim_token':'wrong'}).status_code,409)
            self.assertEqual(client.post(url,headers=headers,json={**data,'resolved_public_ip':'127.0.0.1'}).status_code,400)
            self.assertTrue(client.post(url,headers=headers,json=data).json()['ok'])
            with m.SessionLocal() as db:
                job=db.get(m.ProvisionJob,self.id);job.status='cancelled';db.commit()
            self.assertEqual(client.post(url,headers=headers,json=data).status_code,409)
            self.assertEqual(get.call_count,1)

    def test_geo_lease_busy_no_external_call(self):
        with m.engine.begin() as conn:
            conn.execute(g.gate.update().values(lease_until=time.time()+80,lease_token='other'))
        with patch.object(g.requests,'get') as get:
            self.assertEqual(self.lookup()['code'],'GEO_BUSY');get.assert_not_called()

    def test_geo_connector_persists_cooldown_and_browser_ip(self):
        state={'stage':'geo','claim_token':'claim-a','job':{'id':self.id},'profile_id':'existing-profile',
               'browser_verified':True,'check':{'resolved_public_ip':'8.8.8.8'}}
        c.save_state(state)
        with patch.object(c,'portal_post',return_value={'ok':False,'code':'GEO_RATE_LIMITED',
                'message':g.MESSAGES['GEO_RATE_LIMITED'],'retry_after':1800}),\
             patch.object(c,'send_result',return_value={}),patch.object(c,'resolve_browser_ip') as probe:
            c.advance(state)
        saved=c.load_state()
        self.assertEqual(saved['stage'],'geo');self.assertEqual(saved['failure_code'],'GEO_RATE_LIMITED')
        self.assertEqual(saved['profile_id'],'existing-profile');self.assertEqual(saved['check']['resolved_public_ip'],'8.8.8.8')
        self.assertGreater(datetime.fromisoformat(saved['next_retry_at']).timestamp()-time.time(),1790)
        probe.assert_not_called()

    def test_geo_connector_success_only_updates_location(self):
        check={'resolved_public_ip':'8.8.8.8'}
        state={'claim_token':'claim-a','job':{'id':self.id}}
        reply={'ok':True,'cache_hit':True,'location':{'resolved_public_ip':'8.8.8.8','resolved_country':'US','resolved_city':'Test','resolved_region':'Test'}}
        with patch.object(c,'portal_post',return_value=reply) as post:
            c.add_geolocation(check,state)
        self.assertEqual(check['resolved_country'],'US');self.assertTrue(check['geo_cache_hit'])
        self.assertEqual(post.call_args.args[1]['claim_token'],'claim-a')

    def test_geo_recovery_to_completed_without_recreation(self):
        self.claim()
        state={'stage':'geo','claim_token':'claim-a','job':{'id':self.id},'profile_id':'existing-profile',
               'create_result':{'status_code':200,'body':{'code':0}},'browser_verified':True,
               'check':{'resolved_public_ip':'8.8.8.8'}}
        c.save_state(state)
        def post(path,payload):
            r=client.post(path,headers=headers,json=payload);r.raise_for_status();return r.json()
        with patch.object(g.requests,'get',return_value=self.response()),patch.object(c,'portal_post',side_effect=post),patch.object(c,'create_profile_in_adspower') as create,patch.object(c,'resolve_browser_ip') as probe:
            c.advance(state)
        with m.SessionLocal() as db:
            job=db.get(m.ProvisionJob,self.id)
            self.assertEqual(job.status,'completed');self.assertEqual(job.resolved_public_ip,'8.8.8.8')
            self.assertEqual(job.adspower_profile_id,'existing-profile')
        create.assert_not_called();probe.assert_not_called();self.assertFalse(c.STATE_FILE.exists())

    def test_geo_expired_cache_is_refreshed(self):
        with m.engine.begin() as conn:
            conn.execute(g.insert(g.cache).values(ip='8.8.8.8',expires_at=time.time()-5,location_json='{}'))
        with patch.object(g.requests,'get',return_value=self.response()) as get:
            self.assertFalse(self.lookup()['cache_hit']);self.assertEqual(get.call_count,1)

    def test_geo_cache_available_during_quota_cooldown(self):
        location={'resolved_public_ip':'8.8.8.8','resolved_country':'US'}
        with m.engine.begin() as conn:
            conn.execute(g.insert(g.cache).values(ip='8.8.8.8',expires_at=time.time()+100,location_json=json.dumps(location)))
            conn.execute(g.gate.update().values(next_allowed=time.time()+1800,code='GEO_RATE_LIMITED'))
        with patch.object(g.requests,'get') as get:
            self.assertTrue(self.lookup()['cache_hit']);get.assert_not_called()

    def test_geo_tables_are_additive(self):
        with m.SessionLocal() as db:
            before=db.query(m.ProvisionJob).count();proxies=db.query(m.ProxyRecord).count()
        g.GeoService(m.engine)
        with m.SessionLocal() as db:
            self.assertEqual(before,db.query(m.ProvisionJob).count());self.assertEqual(proxies,db.query(m.ProxyRecord).count())

# Avoid running inherited release tests again in this class.
for name in list(ReleaseTests.__dict__):
    if name.startswith('test_') and not name.startswith('test_geo_'):
        setattr(GeoTests,name,None)

del ReleaseTests
