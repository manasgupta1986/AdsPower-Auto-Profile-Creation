import json
import os
import platform
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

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


def heartbeat():
    try:
        extension_categories = get_connector_extension_categories_snapshot()
    except Exception as exc:
        print(f"Category sync warning: {exc}")
        extension_categories = []
    payload = {"name": CONNECTOR_NAME, "host_os": CONNECTOR_HOST_OS, "extension_categories": extension_categories}
    res = requests.post(f"{PORTAL_BASE_URL}/api/connector/heartbeat", headers=portal_headers(), json=payload, timeout=20)
    res.raise_for_status()
    print(f"Heartbeat OK: categories={len(extension_categories)}")


def fetch_job():
    payload = {"name": CONNECTOR_NAME, "host_os": CONNECTOR_HOST_OS, "extension_categories": CONNECTOR_CATEGORY_SNAPSHOT}
    res = requests.post(f"{PORTAL_BASE_URL}/api/connector/fetch-job", headers=portal_headers(), json=payload, timeout=30)
    res.raise_for_status()
    job = res.json().get("job")
    print(f"Fetch job OK: {'assigned' if job else 'none'}")
    return job


def send_result(job_id, status, result):
    payload = {"status": status, "result": result}
    res = requests.post(f"{PORTAL_BASE_URL}/api/connector/jobs/{job_id}/result", headers=portal_headers(), json=payload, timeout=30)
    res.raise_for_status()
    print(f"Result sent: job_id={job_id} status={status}")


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
        for key in ["profile_id", "profile_no", "id", "browser_id", "user_id", "serial_number"]:
            value = data.get(key)
            if value not in {None, ""}:
                return str(value)
    for key in ["profile_id", "profile_no", "id", "browser_id", "user_id", "serial_number"]:
        value = body.get(key)
        if value not in {None, ""}:
            return str(value)
    return None


def build_requests_proxies(proxy_cfg: Dict) -> Dict[str, str]:
    proxy_type = str(proxy_cfg.get("proxy_type") or "http").strip().lower()
    host = str(proxy_cfg.get("proxy_host") or "").strip()
    port = str(proxy_cfg.get("proxy_port") or "").strip()
    username = str(proxy_cfg.get("proxy_user") or "").strip()
    password = str(proxy_cfg.get("proxy_password") or "").strip()
    if not host or not port:
        raise ValueError("Proxy host and port are required for outside-IP validation")

    if proxy_type in {"socks5", "socks", "socks5h"}:
        scheme = "socks5h"
    elif proxy_type == "https":
        scheme = "https"
    else:
        scheme = "http"

    auth = ""
    if username or password:
        auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
    proxy_url = f"{scheme}://{auth}{host}:{port}"
    return {"http": proxy_url, "https": proxy_url}


def get_json_through_proxy(url: str, proxies: Dict[str, str], timeout: int = 20) -> Dict:
    session = requests.Session()
    session.trust_env = False
    res = session.get(url, proxies=proxies, timeout=timeout, headers={"User-Agent": "AdsPowerPortalConnector/1.0"})
    res.raise_for_status()
    return res.json() if "application/json" in res.headers.get("content-type", "") else {"raw": res.text}


def resolve_outside_ip(payload: Dict) -> Dict:
    proxy_cfg = payload.get("user_proxy_config") if isinstance(payload, dict) else None
    if not isinstance(proxy_cfg, dict):
        raise ValueError("Job payload is missing user_proxy_config for outside-IP validation")
    proxies = build_requests_proxies(proxy_cfg)

    ip_value = None
    country = region = city = None
    last_error = None
    check_sources = [
        ("https://api.ipify.org?format=json", "ipify"),
        ("https://api64.ipify.org?format=json", "ipify64"),
        ("https://ipinfo.io/json", "ipinfo"),
    ]

    for url, source in check_sources:
        try:
            data = get_json_through_proxy(url, proxies)
            if source.startswith("ipify"):
                ip_value = str(data.get("ip") or "").strip() or None
            else:
                ip_value = str(data.get("ip") or "").strip() or None
                country = str(data.get("country") or "").strip() or None
                region = str(data.get("region") or "").strip() or None
                city = str(data.get("city") or "").strip() or None
            if ip_value:
                break
        except Exception as exc:
            last_error = exc

    if not ip_value:
        raise RuntimeError(f"Could not resolve outside IP through proxy: {last_error}")

    if not any([country, region, city]):
        try:
            geo = get_json_through_proxy(f"https://ipapi.co/{ip_value}/json/", proxies)
            country = str(geo.get("country_name") or geo.get("country") or "").strip() or country
            region = str(geo.get("region") or geo.get("region_code") or "").strip() or region
            city = str(geo.get("city") or "").strip() or city
        except Exception:
            pass

    return {
        "resolved_public_ip": ip_value,
        "resolved_country": country,
        "resolved_region": region,
        "resolved_city": city,
        "checked_at": utcnow_iso(),
    }


def validate_outside_ip(job_id: int, profile_id: str, outside_ip_result: Dict) -> Dict:
    payload = {
        "profile_id": profile_id,
        "resolved_public_ip": outside_ip_result.get("resolved_public_ip"),
        "resolved_country": outside_ip_result.get("resolved_country"),
        "resolved_region": outside_ip_result.get("resolved_region"),
        "resolved_city": outside_ip_result.get("resolved_city"),
    }
    res = requests.post(
        f"{PORTAL_BASE_URL}/api/connector/jobs/{job_id}/validate-outside-ip",
        headers=portal_headers(),
        json=payload,
        timeout=30,
    )
    res.raise_for_status()
    return res.json()


def delete_profile_in_adspower(profile_id: str) -> Dict:
    status_code, body = adsp_post("/api/v2/browser-profile/delete", {"Profile_id": [profile_id]}, timeout=30)
    return {"status_code": status_code, "body": body}


def main():
    print(f"Starting connector {CONNECTOR_NAME} for {PORTAL_BASE_URL} -> {ADSP_LOCAL_API_BASE}")
    while True:
        try:
            heartbeat()
            job = fetch_job()
            if not job:
                time.sleep(POLL_SECONDS)
                continue
            print(f"Processing job: id={job['id']} profile={job.get('profile_name')}")
            try:
                result = create_profile_in_adspower(job["payload"])
                create_ok = result.get("status_code") == 200 and isinstance(result.get("body"), dict) and result["body"].get("code") == 0
                status = "completed" if create_ok else "failed"

                if create_ok:
                    profile_id = extract_created_profile_id(result)
                    if not profile_id:
                        status = "failed"
                        result["outside_ip_check"] = {
                            "status": "validation_failed",
                            "error": "AdsPower created the profile but no profile ID was returned, so outside-IP validation could not proceed.",
                            "checked_at": utcnow_iso(),
                        }
                    else:
                        try:
                            outside_ip_check = resolve_outside_ip(job["payload"])
                            validation = validate_outside_ip(job["id"], profile_id, outside_ip_check)
                            outside_ip_check["validation"] = validation
                            if validation.get("unique"):
                                outside_ip_check["status"] = "accepted"
                                status = "completed"
                            else:
                                outside_ip_check["status"] = "duplicate_deleted"
                                outside_ip_check["delete_result"] = delete_profile_in_adspower(profile_id)
                                status = "failed"
                            result["outside_ip_check"] = outside_ip_check
                        except Exception as ip_exc:
                            failure_payload = {
                                "status": "validation_failed",
                                "error": str(ip_exc),
                                "checked_at": utcnow_iso(),
                            }
                            try:
                                failure_payload["delete_result"] = delete_profile_in_adspower(profile_id)
                            except Exception as delete_exc:
                                failure_payload["delete_error"] = str(delete_exc)
                            result["outside_ip_check"] = failure_payload
                            status = "failed"
            except Exception as job_exc:
                status = "failed"
                result = {"error": str(job_exc)}
            send_result(job["id"], status, result)
        except Exception as exc:
            print(f"Connector loop error: {type(exc).__name__}: {exc}")
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
