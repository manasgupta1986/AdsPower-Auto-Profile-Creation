"""Central, authenticated ipapi.co lookup with DB-backed cache and circuit breaker.
Provider secrets never leave the portal. No profile creation or deletion here.
"""
import ipaddress
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Column, Float, MetaData, String, Table, Text, insert, select, update
from sqlalchemy.exc import IntegrityError

metadata = MetaData()
cache = Table('portal_geo_cache_v42', metadata,
    Column('ip', String(45), primary_key=True), Column('expires_at', Float, nullable=False),
    Column('location_json', Text, nullable=False))
gate = Table('portal_geo_gate_v42', metadata,
    Column('provider', String(30), primary_key=True), Column('next_allowed', Float, nullable=False),
    Column('lease_until', Float, nullable=False), Column('lease_token', String(64), nullable=False),
    Column('code', String(60), nullable=False))

MESSAGES = {
 'GEO_NOT_CONFIGURED': 'Location API key is not configured on the portal. Ask your administrator to set PORTAL_GEO_API_KEY. Saved IP retained; no new profile will be created.',
 'GEO_RATE_LIMITED': 'Location provider quota reached. Lookups paused centrally until the displayed retry time. Saved IP retained; only location lookup will retry.',
 'GEO_AUTH_FAILED': 'Location provider rejected the central API key. Administrator must check the subscription/key. Profile remains held.',
 'GEO_BUSY': 'Another central location lookup is in progress. Saved IP retained; location lookup will retry.',
 'GEO_UNAVAILABLE': 'Central location provider temporarily unavailable. Saved IP retained; only location lookup will retry.',
 'GEO_INVALID_RESPONSE': 'Location provider returned incomplete or mismatched data. Profile remains held; saved IP retained.',
}

def wait(code, seconds):
    seconds = max(1, int(seconds + 0.999))
    return {'ok': False, 'code': code, 'message': MESSAGES[code], 'retry_after': seconds,
            'next_retry_at': datetime.fromtimestamp(time.time()+seconds, timezone.utc).isoformat()}


def retry_delay(header, minimum=900):
    # Honor Retry-After if supplied, including HTTP dates. No invented reset time.
    try:
        value = float(header)
        if value != value or value == float('inf'):
            return minimum
        return max(minimum, min(int(value), 31536000))
    except (ValueError, TypeError, OverflowError):
        try:
            value = parsedate_to_datetime(header).timestamp() - time.time()
            return max(minimum, min(int(value), 31536000))
        except (ValueError, TypeError, OverflowError):
            return minimum


class GeoInput(BaseModel):
    claim_token: str = Field(min_length=1, max_length=256)
    resolved_public_ip: str = Field(min_length=2, max_length=45)


class GeoService:
    def __init__(self, engine):
        self.engine = engine
        metadata.create_all(engine)
        try:
            with engine.begin() as conn:
                conn.execute(insert(gate).values(provider='ipapi.co', next_allowed=0,
                    lease_until=0, lease_token='', code='GEO_BUSY'))
        except IntegrityError:
            pass  # Another worker already initialized the provider gate.

    def _finish(self, token, code, seconds, location=None):
        now = time.time()
        with self.engine.begin() as conn:
            # Atomic ownership check prevents an expired worker clearing a new lease.
            changed = conn.execute(update(gate).where(gate.c.provider=='ipapi.co',
                gate.c.lease_token==token).values(lease_until=0, lease_token='',
                next_allowed=now+seconds, code=code)).rowcount
            if location is not None and changed:
                # Serialized provider lease makes delete/insert safe across workers.
                ip = location['resolved_public_ip']
                conn.execute(cache.delete().where((cache.c.ip==ip) | (cache.c.expires_at<=now)))
                conn.execute(insert(cache).values(ip=ip, expires_at=now+86400,
                    location_json=json.dumps(location)))

    def lookup(self, ip):
        now = time.time()
        with self.engine.connect() as conn:
            row = conn.execute(select(cache).where(cache.c.ip==ip, cache.c.expires_at>now)).mappings().first()
        if row:
            return {'ok':True, 'cache_hit':True, 'location':json.loads(row['location_json'])}
        key = os.getenv('PORTAL_GEO_API_KEY', '').strip()
        if not key:
            return wait('GEO_NOT_CONFIGURED', 3600)
        token = secrets.token_hex(16)
        with self.engine.begin() as conn:
            acquired = conn.execute(update(gate).where(gate.c.provider=='ipapi.co',
                gate.c.next_allowed<=now, gate.c.lease_until<=now).values(
                lease_until=now+90, lease_token=token, code='GEO_BUSY')).rowcount
            if not acquired:
                state = conn.execute(select(gate).where(gate.c.provider=='ipapi.co')).mappings().one()
                code = state['code'] if state['next_allowed']>now else 'GEO_BUSY'
                return wait(code, max(state['next_allowed'], state['lease_until'])-now)
        try:
            # Redirects disabled to avoid forwarding credentials to any other host.
            response = requests.get('https://ipapi.co/'+ip+'/json/', params={'key':key},
                                    timeout=(5, 25), allow_redirects=False)
            try:
                data = response.json()
            except ValueError:
                data = {}
            reason = str(data.get('reason','')).lower() if isinstance(data,dict) else ''
            if response.status_code==429 or reason=='ratelimited':
                delay = retry_delay(response.headers.get('Retry-After'))
                self._finish(token, 'GEO_RATE_LIMITED', delay)
                return wait('GEO_RATE_LIMITED',delay)
            if response.status_code in (401,403) or 'auth' in reason:
                self._finish(token, 'GEO_AUTH_FAILED',3600)
                return wait('GEO_AUTH_FAILED',3600)
            if response.status_code!=200:
                self._finish(token,'GEO_UNAVAILABLE',300)
                return wait('GEO_UNAVAILABLE',300)
            if not isinstance(data,dict) or data.get('error'):
                raise ValueError('invalid provider data')
            country = str(data.get('country_code') or '').upper()
            observed = str(ipaddress.ip_address(data.get('ip','')))
            if observed!=ip or not re.fullmatch('[A-Z]{2}',country):
                raise ValueError('mismatched IP or missing country')
            def clean(value):
                return str(value)[:200] if value else None
            location = {'resolved_public_ip':ip,'resolved_country':country,
                'resolved_region':clean(data.get('region')),'resolved_city':clean(data.get('city')),
                'checked_at':datetime.now(timezone.utc).isoformat()}
            self._finish(token, 'GEO_BUSY',1,location)
            return {'ok':True,'cache_hit':False,'location':location}
        except requests.RequestException:
            # Never expose exception URLs, which could contain the API key.
            self._finish(token,'GEO_UNAVAILABLE',300)
            return wait('GEO_UNAVAILABLE',300)
        except (ValueError,TypeError):
            self._finish(token,'GEO_INVALID_RESPONSE',600)
            return wait('GEO_INVALID_RESPONSE',600)


def install_geolocation(app, engine, sessions, Job, require_token, assert_claim):
    service = GeoService(engine)
    app.state.geo_service = service

    @app.post('/api/connector/jobs/{job_id}/geolocation')
    def locate(job_id:int, data:GeoInput, request:Request):
        require_token(request)
        try:
            address = ipaddress.ip_address(data.resolved_public_ip)
            if isinstance(address,ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            if not address.is_global:
                raise ValueError('non-public')
            ip = str(address)
        except ValueError:
            raise HTTPException(400, 'A valid public browser IP is required')
        with sessions() as db:
            job = db.get(Job,job_id)
            if not job:
                raise HTTPException(404,'Job not found')
            assert_claim(job,data.claim_token)
            if job.status not in {'running','unverified'}:
                raise HTTPException(409,'This job is not eligible for location recovery')
        # Do not hold a job database session open during external I/O.
        return service.lookup(ip)
