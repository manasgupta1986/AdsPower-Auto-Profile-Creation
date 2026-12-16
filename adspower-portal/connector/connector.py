import json
import threading
import ipaddress
import secrets
from pathlib import Path
import os
import platform
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

RELEASE = "stability-v4.2-geo"
PORTAL_BASE_URL = os.getenv("PORTAL_BASE_URL", "http://127.0.0.1:8000")
CONNECTOR_NAME = os.getenv("CONNECTOR_NAME", platform.node() or "local-connector")
CONNECTOR_HOST_OS = os.getenv("CONNECTOR_HOST_OS", platform.system())
CONNECTOR_TOKEN = os.getenv("PORTAL_CONNECTOR_SHARED_TOKEN", "change-connector-token")
ADSP_LOCAL_API_BASE = os.getenv("ADSP_LOCAL_API_BASE", "http://localhost:50325")
ADSP_LOCAL_API_BEARER = os.getenv("ADSP_LOCAL_API_BEARER", "")
POLL_SECONDS = int(os.getenv("CONNECTOR_POLL_SECONDS", "5"))
CATEGORY_REFRESH_SECONDS = int(os.getenv("CONNECTOR_CATEGORY_REFRESH_SECONDS", "300"))

CATEGORY_CACHE: Dict[str, Dict[str, str]] = {
    "extension": {},
    "application": {},
}
CONNECTOR_CATEGORY_SNAPSHOT: List[Dict] = []
LAST_CATEGORY_REFRESH_TS = 0.0


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def portal_headers():
    return {"x-connector-token": CONNECTOR_TOKEN, "Content-Type": "application/json"}


def adsp_headers():
    headers = {"Content-Type": "application/json"}
    if ADSP_LOCAL_API_BEARER:
        headers["Authorization"] = f"Bearer {ADSP_LOCAL_API_BEARER}"
    return headers


def normalize_label(value: Optional[str]) -> str:
    return " ".join(str(value or "").strip().lower().split())


def get_connector_extension_categories_snapshot(force_refresh: bool = False) -> List[Dict]:
    global CONNECTOR_CATEGORY_SNAPSHOT, LAST_CATEGORY_REFRESH_TS
    now = time.time()
    if not force_refresh and CONNECTOR_CATEGORY_SNAPSHOT and (now - LAST_CATEGORY_REFRESH_TS) < CATEGORY_REFRESH_SECONDS:
        return CONNECTOR_CATEGORY_SNAPSHOT

    extension_rows = fetch_all_extension_categories()
    application_rows = fetch_all_application_categories()
    merged: Dict[str, Dict] = {}

    for row in application_rows:
        category_id = str(row.get("id") or "").strip()
        category_name = str(row.get("name") or "").strip()
        normalized = normalize_label(category_name)
        if not category_id or not category_name or not normalized:
            continue
        CATEGORY_CACHE["application"][normalized] = category_id
        merged[normalized] = {
            "category_id": category_id,
            "category_name": category_name,
            "category_source": "application",
            "application_category_id": category_id,
            "extension_category_id": "",
        }

    for row in extension_rows:
        category_id = str(row.get("category_id") or "").strip()
        category_name = str(row.get("category_name") or "").strip()
        normalized = normalize_label(category_name)
        if not category_id or not category_name or not normalized:
            continue
        CATEGORY_CACHE["extension"][normalized] = category_id
        existing = merged.get(normalized)
        if existing:
            existing["extension_category_id"] = category_id
            existing["category_name"] = existing.get("category_name") or category_name
        else:
            merged[normalized] = {
                "category_id": category_id,
                "category_name": category_name,
                "category_source": "extension",
                "application_category_id": "",
                "extension_category_id": category_id,
            }

    snapshot = [merged[key] for key in sorted(merged, key=lambda item: merged[item]["category_name"].lower())]
    CONNECTOR_CATEGORY_SNAPSHOT = snapshot
    LAST_CATEGORY_REFRESH_TS = now
    return CONNECTOR_CATEGORY_SNAPSHOT


def portal_post(path, payload):
    last = None
    for attempt in range(3):
        try:
            response = requests.post(PORTAL_BASE_URL.rstrip("/") + path,
                headers=portal_headers(), json=payload, timeout=(10, 75))
            response.raise_for_status()
            return response.json()
        except requests.HTTPError as exc:
            if exc.response.status_code < 500:
                raise
            last = exc
        except requests.RequestException as exc:
            last = exc
        time.sleep(min(2 ** attempt, 8))
    raise last


def heartbeat():
    try:
        categories = get_connector_extension_categories_snapshot()
    except Exception as exc:
        print(f"Category sync warning: {type(exc).__name__}", flush=True)
        categories = CONNECTOR_CATEGORY_SNAPSHOT
    portal_post("/api/connector/heartbeat", {"name": CONNECTOR_NAME, "host_os": CONNECTOR_HOST_OS,
        "extension_categories": categories, "protocol_version": 2})
    print("Heartbeat OK", flush=True)


def fetch_job(claim_token):
    try:
        job = portal_post("/api/connector/fetch-job", {"name": CONNECTOR_NAME,
            "host_os": CONNECTOR_HOST_OS, "protocol_version": 2,
            "claim_token": claim_token}).get("job")
        with MONITOR_LOCK:
            MONITOR.update(last_fetch_at=utcnow_iso(), last_fetch_result='claimed' if job else 'no_matching_job')
        event('JOB_RECEIVED' if job else 'WAITING_FOR_JOBS')
        return job
    except Exception:
        with MONITOR_LOCK:
            MONITOR.update(last_fetch_at=utcnow_iso(), last_fetch_result='failed')
        event('JOB_FETCH_FAILED')
        raise


def send_result(job_id, status, result):
    return portal_post(f"/api/connector/jobs/{job_id}/result", {"status": status, "result": result})


def adsp_get(path: str, params: Optional[Dict] = None) -> Dict:
    endpoint = f"{ADSP_LOCAL_API_BASE}{path}"
    res = requests.get(endpoint, headers=adsp_headers(), params=params or {}, timeout=30)
    res.raise_for_status()
    return res.json() if "application/json" in res.headers.get("content-type", "") else {"raw": res.text}


def adsp_post(path: str, payload: Dict, timeout: int = 30):
    endpoint = f"{ADSP_LOCAL_API_BASE}{path}"
    res = requests.post(endpoint, headers=adsp_headers(), data=json.dumps(payload), timeout=timeout)
    body = res.json() if "application/json" in res.headers.get("content-type", "") else res.text
    return res.status_code, body


def fetch_all_extension_categories() -> List[Dict]:
    rows = []
    page = 1
    while True:
        data = adsp_get("/api/v2/category/list", {"page": page, "limit": 100})
        batch = (((data or {}).get("data") or {}).get("list") or [])
        if not batch:
            break
        rows.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return rows


def fetch_all_application_categories() -> List[Dict]:
    rows = []
    page = 1
    while True:
        data = adsp_get("/api/v1/application/list", {"page": page, "page_size": 100})
        batch = (((data or {}).get("data") or {}).get("list") or [])
        if not batch:
            break
        rows.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return rows


def resolve_extension_category_id(category_name: str) -> Tuple[str, Dict]:
    clean_name = str(category_name or "").strip()
    if not clean_name:
        raise ValueError("Extension category name is empty")
    if clean_name.isdigit():
        return clean_name, {"source": "direct_numeric", "matched_name": clean_name}

    wanted = normalize_label(clean_name)
    if wanted in {"use team's extensions", "use teams extensions", "use team extensions", "team extensions", "follow team application", "team default"}:
        return "0", {"source": "team_default", "matched_name": clean_name}
    if wanted in CATEGORY_CACHE["application"]:
        return CATEGORY_CACHE["application"][wanted], {"source": "application_cache", "matched_name": clean_name}
    if wanted in CATEGORY_CACHE["extension"]:
        return CATEGORY_CACHE["extension"][wanted], {"source": "extension_cache", "matched_name": clean_name}

    application_rows = fetch_all_application_categories()
    for row in application_rows:
        name = row.get("name") or ""
        normalized = normalize_label(name)
        category_id = str(row.get("id") or "").strip()
        if normalized and category_id:
            CATEGORY_CACHE["application"][normalized] = category_id
    if wanted in CATEGORY_CACHE["application"]:
        return CATEGORY_CACHE["application"][wanted], {"source": "application_category", "matched_name": clean_name}

    extension_rows = fetch_all_extension_categories()
    for row in extension_rows:
        name = row.get("category_name") or ""
        normalized = normalize_label(name)
        category_id = str(row.get("category_id") or "").strip()
        if normalized and category_id:
            CATEGORY_CACHE["extension"][normalized] = category_id
    if wanted in CATEGORY_CACHE["extension"]:
        return CATEGORY_CACHE["extension"][wanted], {"source": "extension_category_fallback", "matched_name": clean_name}

    suggestions = []
    for row in application_rows:
        name = row.get("name") or ""
        if wanted in normalize_label(name) or normalize_label(name) in wanted:
            suggestions.append(name)
    for row in extension_rows:
        name = row.get("category_name") or ""
        if wanted in normalize_label(name) or normalize_label(name) in wanted:
            suggestions.append(name)
    suggestions = list(dict.fromkeys([s for s in suggestions if s]))[:5]
    suffix = f" Suggested matches: {', '.join(suggestions)}" if suggestions else ""
    raise ValueError(f"Extension category '{clean_name}' was not found in AdsPower.{suffix}")


def mask_payload_preview(payload: Dict, extension_resolution: Optional[Dict] = None) -> Dict:
    proxy_cfg = payload.get("user_proxy_config") or {}
    masked_proxy = {}
    if proxy_cfg:
        masked_proxy = {
            "proxy_soft": proxy_cfg.get("proxy_soft"),
            "proxy_type": proxy_cfg.get("proxy_type"),
            "proxy_host": proxy_cfg.get("proxy_host"),
            "proxy_port": proxy_cfg.get("proxy_port"),
            "proxy_user": proxy_cfg.get("proxy_user"),
            "proxy_password": "***" if proxy_cfg.get("proxy_password") else "",
        }
    return {
        "name": payload.get("name"),
        "group_id": payload.get("group_id"),
        "country": payload.get("country"),
        "ipchecker": payload.get("ipchecker"),
        "sys_app_cate_id": payload.get("sys_app_cate_id"),
        "extension_resolution": extension_resolution or {},
        "user_proxy_config": masked_proxy,
    }


def prepare_payload_for_adspower(payload: Dict) -> Tuple[Dict, Dict]:
    prepared = json.loads(json.dumps(payload))
    extension_name = str(prepared.pop("extension_category_name", "") or "").strip()
    extension_resolution = {}

    if extension_name:
        category_id, extension_resolution = resolve_extension_category_id(extension_name)
        prepared["sys_app_cate_id"] = str(category_id)
        extension_resolution = {
            **extension_resolution,
            "input_name": extension_name,
            "resolved_sys_app_cate_id": str(category_id),
        }

    ipchecker = str(prepared.get("ipchecker", "") or "").strip().lower()
    if ipchecker not in {"ip2location", "ipapi"}:
        prepared.pop("ipchecker", None)
    else:
        prepared["ipchecker"] = ipchecker

    return prepared, extension_resolution


def create_profile_in_adspower(payload):
    prepared_payload, extension_resolution = prepare_payload_for_adspower(payload)
    endpoint = f"{ADSP_LOCAL_API_BASE}/api/v2/browser-profile/create"
    res = requests.post(endpoint, headers=adsp_headers(), data=json.dumps(prepared_payload), timeout=60)
    body = res.json() if "application/json" in res.headers.get("content-type", "") else res.text
    return {
        "status_code": res.status_code,
        "body": body,
        "payload_preview": mask_payload_preview(prepared_payload, extension_resolution),
    }


def extract_created_profile_id(result: Dict) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    body = result.get("body")
    if not isinstance(body, dict):
        return None
    data = body.get("data") or {}
    if isinstance(data, dict):
        for key in ["profile_id", "id", "browser_id", "user_id"]:
            value = data.get(key)
            if value not in {None, ""}:
                return str(value)
    for key in ["profile_id", "id", "browser_id", "user_id"]:
        value = body.get(key)
        if value not in {None, ""}:
            return str(value)
    return None


# Monitoring has its own thread and bounded network timeouts; never creates/deletes profiles.
MONITOR_LOCK = threading.Lock()
MONITOR = {"stage": "starting", "stage_started_at": utcnow_iso(), "job_id": None,
           "last_fetch_at": None, "last_fetch_result": "not_checked",
           "event_code": "STARTING", "event_at": utcnow_iso(),
           "adsp_check_at": None, "adsp_state": "not_checked"}
STOP_MONITOR = threading.Event()


def event(code):
    with MONITOR_LOCK:
        changed = MONITOR.get('event_code') != code
        MONITOR.update(event_code=code, event_at=utcnow_iso())
    if changed:
        print(f"[{utcnow_iso()}] {code}", flush=True)


def progress(stage, job_id=None):
    with MONITOR_LOCK:
        if MONITOR.get('stage') == stage and MONITOR.get('job_id') == job_id:
            return
        MONITOR.update(stage=stage, job_id=job_id, stage_started_at=utcnow_iso())
    print(f"[{utcnow_iso()}] Job {job_id or '-'} — {stage}", flush=True)


def monitor_loop():
    next_probe = 0
    while not STOP_MONITOR.is_set():
        started = time.monotonic()
        # Read-only API reachability check once per minute, not concurrent profile operations.
        if started >= next_probe:
            try:
                response = requests.get(ADSP_LOCAL_API_BASE.rstrip('/') + '/api/v2/category/list',
                    params={'page': 1, 'limit': 1}, headers=adsp_headers(), timeout=(2, 3))
                data = response.json()
                probe = 'api_responding' if response.ok and isinstance(data, dict) and data.get('code') == 0 else 'api_response_error'
            except Exception:
                probe = 'unreachable'
            with MONITOR_LOCK:
                MONITOR.update(adsp_check_at=utcnow_iso(), adsp_state=probe)
            next_probe = started + 60
        with MONITOR_LOCK:
            payload = dict(MONITOR)
        payload.update(name=CONNECTOR_NAME, host_os=CONNECTOR_HOST_OS, release=RELEASE)
        try:
            response = requests.post(PORTAL_BASE_URL.rstrip('/') + '/api/connector/monitor',
                headers=portal_headers(), json=payload, timeout=(3, 8))
            response.raise_for_status()
            answer = response.json()
            print(f"[{utcnow_iso()}] STATUS CHECK OK | stage={payload['stage']} | "
                  f"job={payload.get('job_id') or '-'} | eligible pending={answer.get('eligible_pending')} | "
                  f"portal received={answer.get('checked_at')}", flush=True)
        except Exception as exc:
            print(f"[{utcnow_iso()}] STATUS CHECK DELAYED ({type(exc).__name__}); "
                  "processing state preserved; retry on next monitoring cycle", flush=True)
        STOP_MONITOR.wait(max(0, 20 - (time.monotonic() - started)))


# Durable single-job state machine. No AdsPower create operation is retried automatically.
STATE_DIR = Path(os.getenv("CONNECTOR_STATE_DIR", str(Path(__file__).resolve().parent / "state")))
STATE_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = STATE_DIR / ("active-" + "".join(c if c.isalnum() or c in '-_' else '_' for c in CONNECTOR_NAME) + ".json")


def save_state(state):
    progress(state.get('stage', 'starting'), (state.get('job') or {}).get('id'))
    with MONITOR_LOCK:
        for key in ['failure_code','failure_step','retry_count','last_error_at','next_retry_at','last_progress_at']:
            MONITOR[key] = state.get(key)
    temp = STATE_FILE.with_suffix(".tmp")
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(state, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, STATE_FILE)
    try:
        os.chmod(STATE_FILE, 0o600)
    except OSError:
        pass


def load_state():
    if not STATE_FILE.exists():
        return None
    # Corrupt journal is a hard stop, never silently create a new job.
    with open(STATE_FILE, encoding="utf-8") as stream:
        return json.load(stream)


def api_ok(status, body):
    return status == 200 and isinstance(body, dict) and body.get("code") == 0


def browser_running_state(profile_id):
    """Return Active/Inactive only after code=0 and an explicit documented state.
    Unknown/error/timeout is NEVER interpreted as stopped. No raw responses logged.
    """
    outcomes = []
    for path, params, label in [
        ('/api/v2/browser-profile/active', {'profile_id': profile_id}, 'v2'),
        ('/api/v1/browser/active', {'user_id': profile_id}, 'v1'),
    ]:
        try:
            response = requests.get(ADSP_LOCAL_API_BASE.rstrip('/') + path,
                params=params, headers=adsp_headers(), timeout=(3, 5))
            body = response.json()
            if response.status_code == 200 and isinstance(body, dict) and body.get('code') == 0:
                data = body.get('data')
                value = str(data.get('status', '')).lower() if isinstance(data, dict) else ''
                if value in {'active', 'inactive'}:
                    return value, label + ':confirmed_' + value
            outcomes.append(label + ':http_' + str(response.status_code) + ':no_confirmed_state')
        except requests.Timeout:
            outcomes.append(label + ':timeout')
        except requests.ConnectionError:
            outcomes.append(label + ':connection_error')
        except Exception:
            outcomes.append(label + ':unreadable_response')
    return None, ','.join(outcomes)


def stop_profile(profile_id):
    # Handles already-closed browsers and lost close acknowledgements safely.
    with MONITOR_LOCK:
        job_id = MONITOR.get('job_id')
    progress('checking_browser_closed', job_id)
    running, evidence = browser_running_state(profile_id)
    if running == 'inactive':
        event('BROWSER_ALREADY_CLOSED')
        return {'closed': True, 'evidence': evidence}
    progress('closing_browser', job_id)
    stop_outcome = 'not_attempted'
    try:
        status, body = adsp_post('/api/v2/browser-profile/stop', {'profile_id': profile_id}, timeout=20)
        # Acknowledgement is useful but not sufficient: verify actual state below.
        stop_outcome = 'http_' + str(status) + (':acknowledged' if api_ok(status, body) else ':not_acknowledged')
    except requests.Timeout:
        stop_outcome = 'request_timeout'
    except requests.ConnectionError:
        stop_outcome = 'connection_error'
    except Exception:
        stop_outcome = 'unreadable_response'
    progress('checking_browser_closed', job_id)
    for attempt in range(5):
        running, evidence = browser_running_state(profile_id)
        if running == 'inactive':
            event('BROWSER_CLOSED_CONFIRMED')
            return {'closed': True, 'evidence': evidence, 'stop_outcome': stop_outcome}
        if attempt < 4:
            time.sleep(2)
    event('BROWSER_CLOSE_UNCONFIRMED')
    raise RuntimeError('Browser close unconfirmed; ' + stop_outcome + '; status=' +
        str(running or 'unknown') + '; ' + evidence +
        '. Check this profile in AdsPower; keep it on hold. No new profile was created by this close check.')


def delete_profile_in_adspower(profile_id):
    status, body = adsp_post("/api/v2/browser-profile/delete", {"Profile_id": [profile_id]})
    if not api_ok(status, body):
        raise RuntimeError("AdsPower did not confirm deletion; cleanup remains pending")
    return {"status_code": status, "body": body}


class BrowserProbe:
    def __init__(self, ws):
        self.ws = ws
        self.serial = 0

    def call(self, method, params=None, session_id=None):
        self.serial += 1
        current = self.serial
        message = {"id": current, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        self.ws.send(json.dumps(message))
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            self.ws.settimeout(max(0.1, deadline - time.monotonic()))
            response = json.loads(self.ws.recv())
            if response.get("id") == current:
                if "error" in response:
                    raise RuntimeError("Browser debug command failed: " + method)
                return response.get("result", {})
        raise RuntimeError("Browser debug response deadline exceeded")

    def read_ip(self, session_id):
        self.call("Page.navigate", {"url": "https://api.ipify.org?format=json"}, session_id)
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            time.sleep(0.5)
            response = self.call("Runtime.evaluate", {
                "expression": "document.readyState === 'complete' ? document.body.innerText : ''",
                "returnByValue": True}, session_id)
            raw = response.get("result", {}).get("value", "")
            try:
                value = json.loads(raw).get("ip")
                ip = ipaddress.ip_address(value)
                if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                    ip = ip.ipv4_mapped
                if ip.is_global:
                    return str(ip)
            except (ValueError, TypeError, AttributeError):
                pass
        raise RuntimeError("Browser outside-IP page did not return a public IP")


def resolve_browser_ip(profile_id, state):
    import websocket
    # Persist BEFORE opening: an interrupted start may have opened the browser.
    state['browser_may_be_open'] = True
    save_state(state)
    status, body = adsp_post("/api/v2/browser-profile/start", {
        "profile_id": profile_id, "headless": "1", "last_opened_tabs": "0", "proxy_detection": "0"}, timeout=75)
    if not api_ok(status, body):
        raise RuntimeError("AdsPower could not start the browser for IP verification")
    endpoint = body.get("data", {}).get("ws", {}).get("puppeteer")
    if not endpoint:
        raise RuntimeError("AdsPower returned no browser debug websocket")
    ws = None
    try:
        ws = websocket.create_connection(endpoint, timeout=40, suppress_origin=True)
        probe = BrowserProbe(ws)
        targets = probe.call("Target.getTargets").get("targetInfos", [])
        # New profiles must never retain unverified survey tabs. Work only on this new profile.
        target = probe.call("Target.createTarget", {"url": "about:blank"})['targetId']
        for other in targets:
            if other.get('type') == 'page':
                probe.call("Target.closeTarget", {"targetId": other['targetId']})
        session = probe.call("Target.attachToTarget", {"targetId": target, "flatten": True})['sessionId']
        probe.call("Page.enable", {}, session)
        first = probe.read_ip(session)
        probe.call("Page.navigate", {"url": "about:blank"}, session)
        second = probe.read_ip(session)
        probe.call("Page.navigate", {"url": "about:blank"}, session)
        if first != second:
            raise RuntimeError("Outside IP changed during browser verification; use a sticky proxy session")
    finally:
        if ws:
            ws.close()
    state['check'] = {"resolved_public_ip": first,
        "source": "AdsPower browser / ipify; geo: ipapi.co", "checked_at": utcnow_iso(),
        "resolved_country": None, "resolved_region": None, "resolved_city": None}
    save_state(state)
    state['browser_verified'] = True
    state['stage'] = 'close_browser'
    state['last_progress_at'] = utcnow_iso()
    save_state(state)
    return {"resolved_public_ip": first, "source": "AdsPower browser / ipify; geo: ipapi.co",
            "checked_at": utcnow_iso(), "resolved_country": None,
            "resolved_region": None, "resolved_city": None}


class GeolocationWait(RuntimeError):
    def __init__(self, code, message, retry_after):
        super().__init__(message)
        self.code = code
        self.retry_after = max(30, int(retry_after))


def add_geolocation(check, state=None):
    # The provider key stays on the portal. Never query the free endpoint here.
    if not state:
        raise GeolocationWait('GEO_CONTEXT_REQUIRED', 'Saved job context required; profile remains on hold.', 600)
    reply = portal_post(f"/api/connector/jobs/{state['job']['id']}/geolocation", {
        'claim_token': state['claim_token'], 'resolved_public_ip': check['resolved_public_ip']})
    if not reply.get('ok'):
        raise GeolocationWait(reply.get('code', 'GEO_UNAVAILABLE'),
            reply.get('message', 'Central location lookup unavailable; profile remains on hold.'),
            reply.get('retry_after', 600))
    geo = reply['location']
    if geo.get('resolved_public_ip') != check['resolved_public_ip'] or not geo.get('resolved_country'):
        raise GeolocationWait('GEO_INVALID_RESPONSE', 'Location response incomplete; saved IP retained.', 600)
    check.update({k: geo.get(k) for k in ['resolved_country','resolved_region','resolved_city']})
    check.update(geo_source='ipapi.co (central authenticated)', geo_cache_hit=bool(reply.get('cache_hit')),
                 geo_checked_at=geo.get('checked_at'))
    return check


def result_payload(state, check=None):
    result = dict(state.get('create_result') or {})
    result['claim_token'] = state['claim_token']
    if state.get('profile_id'):
        result['body'] = {"code": 0, "data": {"profile_id": state['profile_id']}}
    result['outside_ip_check'] = dict(check or state.get('check') or {})
    return result


FAILURE_GUIDANCE = {
    'browser_probe': 'Browser verification failed. Check proxy connectivity, AdsPower browser startup and debug access.',
    'browser_close': 'Browser closure could not be confirmed. Check this profile in AdsPower; do not delete or recreate it.',
    'geolocation': 'IP location lookup failed. The verified browser IP is saved; only location lookup will retry.',
    'portal_validation': 'Portal admission could not be confirmed. Profile remains held; no deletion on a network error.',
    'cleanup': 'Duplicate deletion not confirmed. Profile and proxy remain reserved.',
    'result_delivery': 'Final result not acknowledged. Saved result will be resent without recreating the profile.',
}


def record_failure(state, step, exc, status='unverified'):
    count = int(state.get('retry_count', 0)) + 1
    delay = min(300, 30 * (2 ** min(count - 1, 4)))
    if isinstance(exc, GeolocationWait):
        delay = max(delay, exc.retry_after)
    state.update(retry_count=count, failure_step=step,
                 failure_code=exc.code if isinstance(exc, GeolocationWait) else step.upper() + '_' + type(exc).__name__.upper(),
                 last_error_at=utcnow_iso(), next_retry_at=datetime.fromtimestamp(time.time() + delay, timezone.utc).isoformat())
    save_state(state)
    report_hold(state, status, str(exc) if isinstance(exc, GeolocationWait) else FAILURE_GUIDANCE.get(step, 'Operation needs attention. State retained.'))
    print(f"[{utcnow_iso()}] Job {state['job']['id']} | {state['failure_code']} | retry in {delay}s", flush=True)


def checkpoint(state, stage):
    state['stage'] = stage
    state['last_progress_at'] = utcnow_iso()
    for key in ['retry_count','failure_step','failure_code','last_error_at','next_retry_at']:
        state.pop(key, None)
    save_state(state)


def report_hold(state, status, error=None):
    progress(status, state['job']['id'])
    if MONITOR.get('event_code') != 'BROWSER_CLOSE_UNCONFIRMED':
        event(status.upper())
    if error:
        print(f'[{utcnow_iso()}] Job {state["job"]["id"]}: {status}; details in portal Result column.', flush=True)
    check = dict(state.get('check') or {})
    check['status'] = status
    for key in ['failure_code','failure_step','retry_count','last_error_at','next_retry_at','last_progress_at']:
        if key in state:
            check[key] = state[key]
    if error:
        check['error'] = str(error)
    try:
        send_result(state['job']['id'], status, result_payload(state, check))
    except Exception as exc:
        print(f"Hold report pending: {type(exc).__name__}", flush=True)


def get_job_permission(state):
    response=requests.get(PORTAL_BASE_URL.rstrip('/') + f"/api/connector/jobs/{state['job']['id']}/permission",
        headers={**portal_headers(),'x-job-claim':state['claim_token']},timeout=(5,15))
    response.raise_for_status()
    return response.json()


def advance(state):
    if state.get('job'):
        # Server authorization is checked before every recovery cycle; fail closed.
        permission=get_job_permission(state)
        if permission.get('status') == 'cancelled':
            archive=STATE_DIR / ('cancelled-job-' + str(state['job']['id']) + '-' + secrets.token_hex(4) + '.json')
            os.replace(STATE_FILE,archive)
            progress('cancelled_archived',state['job']['id'])
            event('CANCELLED_JOB_ARCHIVED_NO_PROFILE_ACTION')
            return
        if permission.get('paused'):
            progress('admin_paused',state['job']['id'])
            return
    stage = state['stage']
    next_retry = state.get('next_retry_at')
    if next_retry:
        try:
            if datetime.fromisoformat(next_retry).timestamp() > time.time():
                return
        except (ValueError, TypeError):
            pass
    if stage == 'claim':
        progress('checking_jobs')
        job = fetch_job(state['claim_token'])
        if not job:
            progress('waiting_for_jobs')
            STATE_FILE.unlink(missing_ok=True)
            return
        state.update(job=job, stage='ready')
        save_state(state)
        stage = 'ready'
    if stage == 'creating':
        # Crash or ambiguous response: never retry create, as it may already exist.
        state['stage'] = 'manual_review'
        save_state(state)
        stage = 'manual_review'
    if stage == 'ready':
        state['stage'] = 'creating'
        save_state(state)
        try:
            result = create_profile_in_adspower(state['job']['payload'])
        except Exception:
            state['stage'] = 'manual_review'
            save_state(state)
            report_hold(state, 'manual_review', 'Create response was ambiguous. Check AdsPower by profile name; do not recreate automatically.')
            return
        state['create_result'] = result
        if not api_ok(result.get('status_code'), result.get('body')):
            # Even explicit create failures are held for manual reconciliation, not blindly replayed.
            state['stage'] = 'manual_review'
        else:
            state['profile_id'] = extract_created_profile_id(result)
            state['stage'] = 'verify' if state['profile_id'] else 'manual_review'
        save_state(state)
        stage = state['stage']
    if stage == 'manual_review':
        report_hold(state, 'manual_review', 'Creation needs manual reconciliation. This connector is paused; do not delete its state file without checking AdsPower and portal locks.')
        return
    if stage == 'location_review':
        report_hold(state, 'location_review', 'Requested and detected location differ or are unknown. Fix the provider targeting or geolocation issue, then restart the connector to recheck.')
        return
    if stage == 'verify':
        progress('checking_browser_ip', state['job']['id'])
        try:
            if state.get('browser_may_be_open'):
                stop_profile(state['profile_id'])
                state['browser_may_be_open'] = False
                save_state(state)
            if state.get('browser_verified') and state.get('check', {}).get('resolved_public_ip'):
                checkpoint(state, 'close_browser')
            else:
                state['check'] = resolve_browser_ip(state['profile_id'], state)
                # resolve_browser_ip persists a new valid two-observation checkpoint itself.
                checkpoint(state, 'close_browser')
            stage = 'close_browser'
        except Exception as exc:
            record_failure(state, 'browser_probe', exc)
            return
    if stage == 'close_browser':
        progress('checking_browser_closed', state['job']['id'])
        try:
            if state.get('browser_may_be_open'):
                stop_profile(state['profile_id'])
                state['browser_may_be_open'] = False
            checkpoint(state, 'geo')
            stage = 'geo'
        except Exception as exc:
            record_failure(state, 'browser_close', exc)
            return
    if stage == 'geo':
        progress('geolocation', state['job']['id'])
        try:
            add_geolocation(state['check'], state)
            checkpoint(state, 'validate')
            stage = 'validate'
        except Exception as exc:
            record_failure(state, 'geolocation', exc)
            return
    if stage == 'validate':
        progress('validating_master_ip', state['job']['id'])
        try:
            check = state['check']
            validation = portal_post(f"/api/connector/jobs/{state['job']['id']}/validate-outside-ip", {
                "claim_token": state['claim_token'], "profile_id": state['profile_id'],
                **{key: check.get(key) for key in ['resolved_public_ip','resolved_country','resolved_region','resolved_city']}})
            check['validation'] = validation
            if not validation.get('unique'):
                state['stage'] = 'cleanup'
            elif not validation.get('accepted'):
                check['status'] = 'location_review'
                state['stage'] = 'location_review'
            else:
                check['status'] = 'accepted'
                state.update(stage='result', final_status='completed')
            save_state(state)
            stage = state['stage']
            if stage == 'location_review':
                report_hold(state, 'location_review')
                return
        except Exception as exc:
            # Do not report a hold that could overwrite a possibly committed admission.
            count = int(state.get('retry_count', 0)) + 1
            delay = min(300, 30 * 2 ** min(count - 1, 4))
            state.update(retry_count=count, failure_step='portal_validation',
                failure_code='PORTAL_VALIDATION_' + type(exc).__name__.upper(), last_error_at=utcnow_iso(),
                next_retry_at=datetime.fromtimestamp(time.time() + delay, timezone.utc).isoformat())
            save_state(state)
            event('PORTAL_VALIDATION_RETRY')
            return
    if stage == 'cleanup':
        progress('deleting_duplicate', state['job']['id'])
        try:
            state['check']['delete_result'] = delete_profile_in_adspower(state['profile_id'])
            state['check']['status'] = 'duplicate_deleted'
            state.update(stage='result', final_status='failed')
            save_state(state)
            stage = 'result'
        except Exception as exc:
            record_failure(state, 'cleanup', exc, 'cleanup_pending')
            return
    if stage == 'result':
        progress('sending_result', state['job']['id'])
        try:
            send_result(state['job']['id'], state['final_status'], result_payload(state))
        except Exception as exc:
            # Retain final result; do not mutate portal into hold after finalization.
            state['next_retry_at'] = datetime.fromtimestamp(time.time()+30, timezone.utc).isoformat()
            state['failure_code'] = 'RESULT_DELIVERY_' + type(exc).__name__.upper()
            state['failure_step'] = 'result_delivery'
            save_state(state)
            event('RESULT_DELIVERY_RETRY')
            return
        print(f"Job {state['job']['id']}: {state['final_status']} (acknowledged)", flush=True)
        STATE_FILE.unlink(missing_ok=True)


def main():
    # Prevent two copies on the same machine/state directory from executing one journal.
    lock = open(STATE_FILE.with_suffix('.lock'), 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit('Connector already running for this state directory/name')
    print(f"Starting {RELEASE}: {CONNECTOR_NAME}. Held profiles must not be used.", flush=True)
    state = load_state()
    if state:
        save_state(state)
    if state and state.get('stage') == 'location_review':
        state['stage'] = 'verify'
        save_state(state)
    STOP_MONITOR.clear()
    threading.Thread(target=monitor_loop, name='status-monitor', daemon=True).start()
    last_heartbeat = 0
    while True:
        try:
            if time.monotonic() - last_heartbeat > 45:
                try:
                    heartbeat()
                except Exception as exc:
                    print(f"Heartbeat pending: {type(exc).__name__}; recovery continues", flush=True)
                last_heartbeat = time.monotonic()
            state = load_state()
            if not state and os.getenv('CONNECTOR_RECOVERY_ONLY', '0') == '1':
                progress('recovery_only_idle')
                time.sleep(5)
                continue
            if not state:
                state = {'stage': 'claim' , 'claim_token': secrets.token_urlsafe(24)}
                save_state(state)
            advance(state)
        except KeyboardInterrupt:
            STOP_MONITOR.set()
            print('Stopped safely; local journal retained for restart.', flush=True)
            return
        except Exception as exc:
            event('RECOVERY_PENDING')
            print(f"Recovery pending: {type(exc).__name__}. State preserved; do not recreate job.", flush=True)
        time.sleep(max(POLL_SECONDS, 5))


if __name__ == '__main__':
    main()
