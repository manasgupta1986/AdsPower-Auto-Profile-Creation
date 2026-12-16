import csv
import ipaddress
import unicodedata
import io
import json
import math
import os
import secrets
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from passlib.context import CryptContext
from pydantic import BaseModel
from sqlalchemy import func, update, Index, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, create_engine, inspect, select, text
from sqlalchemy.orm import selectinload, DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker
from itsdangerous import URLSafeSerializer, BadSignature

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("PORTAL_DB_PATH", os.path.join(os.path.dirname(BASE_DIR), "portal.db"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
SECRET_KEY = os.getenv("PORTAL_SECRET_KEY", "change-me-in-production")
ADMIN_USERNAME = os.getenv("PORTAL_ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("PORTAL_ADMIN_PASSWORD", "ChangeMe123!")
CONNECTOR_SHARED_TOKEN = os.getenv("PORTAL_CONNECTOR_SHARED_TOKEN", "change-connector-token")
CONNECTOR_STALE_SECONDS = int(os.getenv("PORTAL_CONNECTOR_STALE_SECONDS", "120"))


def normalize_database_url(database_url: str) -> str:
    if database_url.startswith("postgres://"):
        return "postgresql+psycopg://" + database_url[len("postgres://"):]
    if database_url.startswith("postgresql://") and "+psycopg" not in database_url:
        return "postgresql+psycopg://" + database_url[len("postgresql://"):]
    return database_url


if os.getenv("RENDER") and not DATABASE_URL and not os.getenv("PORTAL_DB_PATH"):
    raise RuntimeError("Deployment stopped to protect data: set DATABASE_URL to the existing PostgreSQL database, or PORTAL_DB_PATH to your existing persistent-disk SQLite database. Do not start with a new bundled database.")

SQLALCHEMY_DATABASE_URL = normalize_database_url(DATABASE_URL) if DATABASE_URL else f"sqlite:///{DB_PATH}"
engine_kwargs = {"pool_pre_ping": True}
if SQLALCHEMY_DATABASE_URL.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
engine = create_engine(SQLALCHEMY_DATABASE_URL, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")
serializer = URLSafeSerializer(SECRET_KEY, salt="adspower-portal-session")


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(100), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(50), default="admin")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    code: Mapped[str] = mapped_column(String(100), unique=True)
    project_kind: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="master")
    ads_group: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    extension_category: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    naming_pattern: Mapped[str] = mapped_column(String(255), default="Analyst_Project_Country_Device_OS_Sequence")
    desktop_pct: Mapped[float] = mapped_column(Float, default=50)
    mobile_pct: Mapped[float] = mapped_column(Float, default=50)
    windows_pct: Mapped[float] = mapped_column(Float, default=50)
    mac_pct: Mapped[float] = mapped_column(Float, default=50)
    android_pct: Mapped[float] = mapped_column(Float, default=50)
    iphone_pct: Mapped[float] = mapped_column(Float, default=50)
    default_proxy_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    default_proxy_soft: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    default_ipchecker: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    remark_template: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    connector_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    subprojects: Mapped[List["SubProject"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    analysts: Mapped[List["Analyst"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    countries: Mapped[List["CountryPlan"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    proxies: Mapped[List["ProxyRecord"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    jobs: Mapped[List["ProvisionJob"]] = relationship(back_populates="project", cascade="all, delete-orphan")


class SubProject(Base):
    __tablename__ = "subprojects"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    name: Mapped[str] = mapped_column(String(255))
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    project: Mapped[Project] = relationship(back_populates="subprojects")


class Analyst(Base):
    __tablename__ = "analysts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    sub_project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("subprojects.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(255))
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    project: Mapped[Project] = relationship(back_populates="analysts")



class CountryPlan(Base):
    __tablename__ = "country_plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    sub_project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("subprojects.id"), nullable=True)
    country_code: Mapped[str] = mapped_column(String(50))
    state_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    city_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    total_profiles: Mapped[int] = mapped_column(Integer)
    analyst_ids_csv: Mapped[str] = mapped_column(Text, default="")
    project: Mapped[Project] = relationship(back_populates="countries")

class ProxyRecord(Base):
    __tablename__ = "proxy_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    sub_project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("subprojects.id"), nullable=True)
    provider: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    country_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    state_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    city_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    proxy_kind: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    proxy_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    proxy_soft: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    ipchecker: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    proxy_host: Mapped[str] = mapped_column(String(255))
    proxy_port: Mapped[str] = mapped_column(String(20))
    proxy_username: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    proxy_password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    raw_proxy: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    assigned: Mapped[bool] = mapped_column(Boolean, default=False)
    assignment_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True, default="free")
    assigned_profile_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    assigned_job_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    assigned_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    assigned_adspower_profile_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    resolved_public_ip: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    resolved_ip_country: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    resolved_ip_region: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    resolved_ip_city: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    resolved_ip_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    resolved_ip_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    project: Mapped[Project] = relationship(back_populates="proxies")

class ProvisionJob(Base):
    __tablename__ = "provision_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    sub_project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("subprojects.id"), nullable=True)
    connector_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    profile_name: Mapped[str] = mapped_column(String(255))
    analyst_name: Mapped[str] = mapped_column(String(255))
    country_code: Mapped[str] = mapped_column(String(50))
    state_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    city_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    device_type: Mapped[str] = mapped_column(String(50))
    os_type: Mapped[str] = mapped_column(String(50))
    proxy_record_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    claim_token: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    profile_signature: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    duplicate_risk_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    adspower_profile_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    resolved_public_ip: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    resolved_ip_country: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    resolved_ip_region: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    resolved_ip_city: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    outside_ip_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ip_uniqueness_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    duplicate_public_ip_job_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    duplicate_public_ip_profile_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    duplicate_public_ip_profile_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="pending")
    payload_json: Mapped[str] = mapped_column(Text)
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    project: Mapped[Project] = relationship(back_populates="jobs")

class ConnectorHeartbeat(Base):
    diagnostics_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    monitor_received_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    __tablename__ = "connector_heartbeats"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    host_os: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    extension_categories_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))


Base.metadata.create_all(bind=engine)


def ensure_runtime_schema():
    schema_additions = {
        "projects": {
            "project_kind": "VARCHAR(20)",
            "default_proxy_type": "VARCHAR(20)",
            "default_proxy_soft": "VARCHAR(100)",
            "default_ipchecker": "VARCHAR(50)",
        },
        "analysts": {
            "sub_project_id": "INTEGER",
        },
        "country_plans": {
            "sub_project_id": "INTEGER",
            "state_name": "VARCHAR(255)",
            "city_name": "VARCHAR(255)",
        },
        "proxy_records": {
            "sub_project_id": "INTEGER",
            "state_name": "VARCHAR(255)",
            "city_name": "VARCHAR(255)",
            "proxy_kind": "VARCHAR(30)",
            "proxy_type": "VARCHAR(20)",
            "proxy_soft": "VARCHAR(100)",
            "ipchecker": "VARCHAR(50)",
            "assignment_status": "VARCHAR(30)",
            "assigned_profile_name": "VARCHAR(255)",
            "assigned_job_id": "INTEGER",
            "assigned_at": "TIMESTAMP",
            "assigned_adspower_profile_id": "VARCHAR(255)",
            "resolved_public_ip": "VARCHAR(100)",
            "resolved_ip_country": "VARCHAR(100)",
            "resolved_ip_region": "VARCHAR(255)",
            "resolved_ip_city": "VARCHAR(255)",
            "resolved_ip_status": "VARCHAR(50)",
            "resolved_ip_checked_at": "TIMESTAMP",
        },
        "provision_jobs": {
            "claim_token": "VARCHAR(100)",
            "sub_project_id": "INTEGER",
            "state_name": "VARCHAR(255)",
            "city_name": "VARCHAR(255)",
            "proxy_record_id": "INTEGER",
            "profile_signature": "VARCHAR(500)",
            "duplicate_risk_json": "TEXT",
            "adspower_profile_id": "VARCHAR(255)",
            "resolved_public_ip": "VARCHAR(100)",
            "resolved_ip_country": "VARCHAR(100)",
            "resolved_ip_region": "VARCHAR(255)",
            "resolved_ip_city": "VARCHAR(255)",
            "outside_ip_checked_at": "TIMESTAMP",
            "ip_uniqueness_status": "VARCHAR(50)",
            "duplicate_public_ip_job_id": "INTEGER",
            "duplicate_public_ip_profile_id": "VARCHAR(255)",
            "duplicate_public_ip_profile_name": "VARCHAR(255)",
        },
        "connector_heartbeats": {
            "diagnostics_json": "TEXT",
            "monitor_received_at": "TIMESTAMP",
            "extension_categories_json": "TEXT",
            "category_synced_at": "TIMESTAMP",
        },
    }
    with engine.begin() as conn:
        inspector = inspect(conn)
        for table_name, columns in schema_additions.items():
            existing = {col["name"] for col in inspector.get_columns(table_name)}
            for column_name, column_type in columns.items():
                if column_name not in existing:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))

ensure_runtime_schema()



def first_existing_dir(paths, required_file=None):
    for p in paths:
        if required_file:
            if os.path.isfile(os.path.join(p, required_file)):
                return p
        elif os.path.isdir(p):
            return p
    return None


STATIC_DIR = first_existing_dir([
    os.path.join(BASE_DIR, "static"),
    os.path.join(os.getcwd(), "app", "static"),
    os.path.join(os.getcwd(), "static"),
    os.path.join(os.getcwd(), "adspower-portal", "app", "static"),
])

TEMPLATE_DIR = first_existing_dir([
    os.path.join(BASE_DIR, "templates"),
    os.path.join(os.getcwd(), "app", "templates"),
    os.path.join(os.getcwd(), "templates"),
    os.path.join(os.getcwd(), "adspower-portal", "app", "templates"),
], required_file="login.html")

if not STATIC_DIR:
    STATIC_DIR = os.path.join(BASE_DIR, "static")
    os.makedirs(STATIC_DIR, exist_ok=True)

if not TEMPLATE_DIR:
    raise RuntimeError(
        f"Could not find templates folder. BASE_DIR={BASE_DIR}, CWD={os.getcwd()}"
    )

# Idempotent, non-unique indexes for navigation, queues, and Master IP checks.
for _index in [
    Index('ix_stability_jobs_scope_id', ProvisionJob.project_id, ProvisionJob.sub_project_id, ProvisionJob.id),
    Index('ix_stability_jobs_queue', ProvisionJob.status, ProvisionJob.connector_name, ProvisionJob.id),
    Index('ix_stability_jobs_master_ip', ProvisionJob.project_id, ProvisionJob.resolved_public_ip),
    Index('ix_stability_subprojects_parent', SubProject.project_id),
    Index('ix_stability_proxy_parent', ProxyRecord.project_id),
]:
    _index.create(bind=engine, checkfirst=True)


app = FastAPI(title="AdsPower Profile Provisioning Portal")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATE_DIR)




DEFAULT_EXTENSION_CATEGORY = "Use team's extensions"
DEFAULT_NAMING_PATTERN = "Analyst_Project_Country_Device_OS_Sequence"


class ProjectCreate(BaseModel):
    name: str
    code: Optional[str] = None
    ads_group: Optional[str] = None
    extension_category: Optional[str] = DEFAULT_EXTENSION_CATEGORY
    default_proxy_type: Optional[str] = "http"
    default_proxy_soft: Optional[str] = "other"
    default_ipchecker: Optional[str] = "ip2location"
    naming_pattern: str = DEFAULT_NAMING_PATTERN


class ProjectSettings(BaseModel):
    desktop_pct: float
    mobile_pct: float
    windows_pct: float
    mac_pct: float
    android_pct: float
    iphone_pct: float
    ads_group: Optional[str] = None
    extension_category: Optional[str] = DEFAULT_EXTENSION_CATEGORY
    default_proxy_type: Optional[str] = "http"
    default_proxy_soft: Optional[str] = "other"
    default_ipchecker: Optional[str] = "ip2location"
    connector_name: Optional[str] = None
    remark_template: Optional[str] = None


class SubProjectCreate(BaseModel):
    name: str
    notes: Optional[str] = None


class CountryPlanIn(BaseModel):
    country_code: str
    state_name: Optional[str] = "All"
    city_name: Optional[str] = "All"
    total_profiles: int
    analyst_ids: List[int]


class ConnectorIn(BaseModel):
    name: str
    host_os: str
    extension_categories: Optional[List[Dict]] = None
    protocol_version: int = 1
    claim_token: Optional[str] = None


class JobResultIn(BaseModel):
    status: str
    result: Dict


class OutsideIpValidationIn(BaseModel):
    profile_id: Optional[str] = None
    resolved_public_ip: str
    resolved_country: Optional[str] = None
    resolved_region: Optional[str] = None
    resolved_city: Optional[str] = None
    claim_token: Optional[str] = None


class LoginIn(BaseModel):
    username: str
    password: str


def utcnow():
    return datetime.now(timezone.utc)


def ensure_aware_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def seed_admin():
    with SessionLocal() as db:
        existing = db.scalar(select(User).where(User.username == ADMIN_USERNAME))
        if not existing:
            db.add(User(username=ADMIN_USERNAME, password_hash=pwd_context.hash(ADMIN_PASSWORD), role="admin"))
            db.commit()


seed_admin()


def set_session(response: RedirectResponse, user_id: int):
    token = serializer.dumps({"user_id": user_id})
    response.set_cookie("portal_session", token, httponly=True, samesite="lax")


def clear_session(response: RedirectResponse):
    response.delete_cookie("portal_session")


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = request.cookies.get("portal_session")
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = serializer.loads(token)
    except BadSignature:
        raise HTTPException(status_code=401, detail="Invalid session")
    user = db.get(User, payload.get("user_id"))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Invalid user")
    return user


def require_connector_token(request: Request):
    auth = request.headers.get("x-connector-token", "")
    if auth != CONNECTOR_SHARED_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid connector token")


def normalize_name(value: str) -> str:
    return "_".join(value.strip().replace("/", " ").replace("-", " ").split())


def normalize_extension_category(value: Optional[str]) -> str:
    cleaned = str(value or "").strip()
    return cleaned or DEFAULT_EXTENSION_CATEGORY


def country_display_name(country_code: str) -> str:
    code = str(country_code or "").strip().upper()
    return COUNTRY_NAME_MAP.get(code, code or "UNKNOWN")


def normalize_location_value(value: Optional[str], default: str = "All") -> str:
    cleaned = str(value or "").strip()
    return cleaned or default


def location_label(country_code: str, state_name: Optional[str], city_name: Optional[str]) -> str:
    country = country_display_name(country_code)
    state = normalize_location_value(state_name)
    city = normalize_location_value(city_name)
    parts = [country]
    if state != "All":
        parts.append(state)
    if city != "All":
        parts.append(city)
    return " | ".join(parts)


def proxy_identity_key(proxy_host: str, proxy_port: str, proxy_username: Optional[str]) -> str:
    host = str(proxy_host or "").strip().lower()
    port = str(proxy_port or "").strip()
    username = str(proxy_username or "").strip().lower()
    return f"{host}:{port}:{username}"


def build_profile_slot_signature(project_id: int, analyst_name: str, country_code: str, state_name: Optional[str], city_name: Optional[str], device_type: str, os_type: str, sequence: int) -> str:
    state_value = normalize_location_value(state_name)
    city_value = normalize_location_value(city_name)
    return "::".join([
        str(project_id),
        normalize_name(analyst_name).lower(),
        str(country_code or "").strip().upper(),
        normalize_name(state_value).lower(),
        normalize_name(city_value).lower(),
        normalize_name(device_type).lower(),
        normalize_name(os_type).lower(),
        f"{int(sequence):03d}",
    ])


def extract_profile_sequence(profile_name: str) -> int:
    tail = str(profile_name or "").rsplit("_", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def safe_json_loads(raw: Optional[str], default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def extract_adspower_profile_id(result: Dict) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    body = result.get("body")
    candidate_sources = []
    if isinstance(body, dict):
        data = body.get("data")
        if isinstance(data, dict):
            candidate_sources.append(data)
        candidate_sources.append(body)
    for source in candidate_sources:
        for key in ["id", "browser_id", "user_id", "profile_id", "serial_number"]:
            value = source.get(key)
            if value not in {None, ""}:
                return str(value)
    return None


def normalize_public_ip(value: Optional[str]) -> Optional[str]:
    try:
        address = ipaddress.ip_address(str(value or "").strip())
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return str(address) if address.is_global else None
    except ValueError:
        return None


def extract_outside_ip_check(result: Dict) -> Dict:
    if not isinstance(result, dict):
        return {}
    outside_ip_check = result.get("outside_ip_check")
    return outside_ip_check if isinstance(outside_ip_check, dict) else {}


def apply_outside_ip_state(job: ProvisionJob, proxy_obj: Optional[ProxyRecord], outside_ip_check: Dict):
    if not isinstance(outside_ip_check, dict) or not outside_ip_check:
        return
    resolved_public_ip = normalize_public_ip(outside_ip_check.get("resolved_public_ip"))
    resolved_country = str(outside_ip_check.get("resolved_country") or "").strip() or None
    resolved_region = str(outside_ip_check.get("resolved_region") or "").strip() or None
    resolved_city = str(outside_ip_check.get("resolved_city") or "").strip() or None
    status_hint = str(outside_ip_check.get("status") or "").strip().lower()
    validation = outside_ip_check.get("validation") if isinstance(outside_ip_check.get("validation"), dict) else {}
    duplicate_of = validation.get("duplicate_of") if isinstance(validation.get("duplicate_of"), dict) else {}

    if resolved_public_ip:
        job.resolved_public_ip = resolved_public_ip
        if proxy_obj:
            proxy_obj.resolved_public_ip = resolved_public_ip
    if resolved_country is not None:
        job.resolved_ip_country = resolved_country
        if proxy_obj:
            proxy_obj.resolved_ip_country = resolved_country
    if resolved_region is not None:
        job.resolved_ip_region = resolved_region
        if proxy_obj:
            proxy_obj.resolved_ip_region = resolved_region
    if resolved_city is not None:
        job.resolved_ip_city = resolved_city
        if proxy_obj:
            proxy_obj.resolved_ip_city = resolved_city
    if resolved_public_ip or status_hint or validation:
        checked_at = utcnow()
        job.outside_ip_checked_at = checked_at
        if proxy_obj:
            proxy_obj.resolved_ip_checked_at = checked_at

    if duplicate_of:
        duplicate_job_id = duplicate_of.get("job_id")
        job.duplicate_public_ip_job_id = int(duplicate_job_id) if duplicate_job_id not in {None, ""} else None
        job.duplicate_public_ip_profile_id = str(duplicate_of.get("adspower_profile_id") or "").strip() or None
        job.duplicate_public_ip_profile_name = str(duplicate_of.get("profile_name") or "").strip() or None
    elif validation.get("unique") is True:
        job.duplicate_public_ip_job_id = None
        job.duplicate_public_ip_profile_id = None
        job.duplicate_public_ip_profile_name = None

    derived_status = None
    if validation.get("unique") is True:
        derived_status = "accepted"
    elif validation.get("unique") is False:
        derived_status = "duplicate"
    elif status_hint in {"duplicate", "duplicate_deleted"}:
        derived_status = "duplicate"
    elif status_hint in {"ip_resolution_failed", "validation_failed"}:
        derived_status = "ip_check_failed"

    if derived_status:
        job.ip_uniqueness_status = derived_status
        if proxy_obj:
            proxy_obj.resolved_ip_status = derived_status


def find_public_ip_conflict(db: Session, job: ProvisionJob, resolved_public_ip: str) -> Optional[ProvisionJob]:
    normalized_ip = normalize_public_ip(resolved_public_ip)
    if not normalized_ip:
        return None
    candidates = db.scalars(select(ProvisionJob).where(
        ProvisionJob.project_id == job.project_id,
        ProvisionJob.id != job.id,
        ProvisionJob.resolved_public_ip == normalized_ip
    ).order_by(ProvisionJob.updated_at.desc(), ProvisionJob.id.desc())).all()
    for other in candidates:
        uniqueness = str(getattr(other, "ip_uniqueness_status", "") or "").strip().lower()
        if uniqueness in {"duplicate", "deleted_duplicate", "ip_check_failed", "create_failed", "validation_failed"}:
            continue
        if uniqueness in {"accepted", "confirmed"} or other.status in {"running", "completed", "unverified", "cleanup_pending", "manual_review", "location_review"}:
            return other
    return None


def build_profile_name(analyst_name: str, project_name: str, country_code: str, state_name: Optional[str], city_name: Optional[str], device_type: str, os_type: str, sequence: int) -> str:
    analyst_part = normalize_name(analyst_name)
    project_part = normalize_name(project_name)
    country_part = normalize_name(country_display_name(country_code))
    parts = [analyst_part, project_part, country_part]
    state_value = normalize_location_value(state_name)
    city_value = normalize_location_value(city_name)
    if state_value != "All":
        parts.append(normalize_name(state_value))
    if city_value != "All":
        parts.append(normalize_name(city_value))
    parts.extend([normalize_name(device_type).upper(), normalize_name(os_type).upper(), f"{sequence:03d}"])
    return "_".join(parts)


def normalize_proxy_kind(value: Optional[str]) -> Optional[str]:
    raw = " ".join(str(value or "").strip().lower().replace("_", " ").replace("-", " ").split())
    if not raw:
        return None
    if raw in {"residential", "resi", "desktop", "desktop only", "desktop proxy"}:
        return "residential"
    if raw in {"mobile", "mobile proxy", "4g", "5g", "lte", "cellular", "mobile only"}:
        return "mobile"
    return raw


def generate_unique_project_code(db: Session, name: str) -> str:
    base = normalize_name(name).upper() or "PROJECT"
    base = "".join(ch for ch in base if ch.isalnum() or ch == "_")[:30] or "PROJECT"
    candidate = base
    index = 2
    while db.scalar(select(Project).where(Project.code == candidate)):
        suffix = f"_{index}"
        candidate = (base[: max(1, 30 - len(suffix))] + suffix)[:30]
        index += 1
    return candidate


def split_even(total: int, buckets: List[str]) -> Dict[str, int]:
    if not buckets:
        return {}
    base = total // len(buckets)
    remainder = total % len(buckets)
    result = {}
    for idx, key in enumerate(sorted(buckets)):
        result[key] = base + (1 if idx < remainder else 0)
    return result


def allocate_segments(total: int, project: Project) -> Dict[str, int]:
    desktop = round(total * (project.desktop_pct / 100.0))
    mobile = total - desktop
    windows = round(desktop * (project.windows_pct / 100.0))
    mac = desktop - windows
    android = round(mobile * (project.android_pct / 100.0))
    iphone = mobile - android
    return {
        "desktop": desktop,
        "mobile": mobile,
        "windows": windows,
        "mac": mac,
        "android": android,
        "iphone": iphone,
    }


def validate_project_settings(data: ProjectSettings):
    def near(a, b):
        return abs(a - b) < 0.01

    if not near(data.desktop_pct + data.mobile_pct, 100.0):
        raise HTTPException(status_code=400, detail="Desktop and Mobile percentages must total 100")
    if not near(data.windows_pct + data.mac_pct, 100.0):
        raise HTTPException(status_code=400, detail="Windows and Mac percentages must total 100")
    if not near(data.android_pct + data.iphone_pct, 100.0):
        raise HTTPException(status_code=400, detail="Android and iPhone percentages must total 100")
    if data.default_proxy_type and data.default_proxy_type.strip().lower() not in {"http", "https", "socks5"}:
        raise HTTPException(status_code=400, detail="Default proxy type must be http, https, or socks5")
    if data.default_ipchecker and data.default_ipchecker.strip().lower() not in {"ip2location", "ipapi"}:
        raise HTTPException(status_code=400, detail="Default IP checker must be ip2location or ipapi")


def project_to_dict(project: Project):
    kind = str(getattr(project, "project_kind", None) or "").strip().lower() or "legacy"
    return {
        "id": project.id,
        "name": project.name,
        "code": project.code,
        "project_kind": kind,
        "ads_group": project.ads_group,
        "extension_category": normalize_extension_category(project.extension_category),
        "naming_pattern": project.naming_pattern or DEFAULT_NAMING_PATTERN,
        "desktop_pct": project.desktop_pct,
        "mobile_pct": project.mobile_pct,
        "windows_pct": project.windows_pct,
        "mac_pct": project.mac_pct,
        "android_pct": project.android_pct,
        "iphone_pct": project.iphone_pct,
        "default_proxy_type": project.default_proxy_type,
        "default_proxy_soft": project.default_proxy_soft,
        "default_ipchecker": project.default_ipchecker,
        "remark_template": project.remark_template,
        "connector_name": project.connector_name,
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "subproject_count": len(getattr(project, "subprojects", []) or []),
    }


def subproject_to_dict(s: SubProject):
    return {
        "id": s.id,
        "project_id": s.project_id,
        "name": s.name,
        "notes": s.notes,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


_legacy_scopes_checked = set()


def ensure_default_subproject(project: Project, db: Session) -> SubProject:
    subproject = db.scalar(select(SubProject).where(SubProject.project_id == project.id).order_by(SubProject.id.asc()))
    created = subproject is None
    if created:
        subproject = SubProject(project_id=project.id, name="Main", notes="Default sub-project for existing data")
        db.add(subproject)
        db.flush()
    if project.id not in _legacy_scopes_checked:
        dirty = created
        for model in [Analyst, CountryPlan, ProxyRecord, ProvisionJob]:
            exists = db.scalar(select(model.id).where(model.project_id == project.id, model.sub_project_id.is_(None)).limit(1))
            if exists is not None:
                db.execute(update(model).where(model.project_id == project.id, model.sub_project_id.is_(None)).values(sub_project_id=subproject.id))
                dirty = True
        if dirty:
            db.commit()
        _legacy_scopes_checked.add(project.id)
    return subproject


def resolve_subproject(project: Project, db: Session, sub_project_id: Optional[int]) -> SubProject:
    if sub_project_id in {None, 0, "0", ""}:
        return ensure_default_subproject(project, db)
    subproject = db.get(SubProject, int(sub_project_id))
    if not subproject or subproject.project_id != project.id:
        raise HTTPException(status_code=404, detail="Sub-project not found")
    return subproject


def analyst_to_dict(a: Analyst):
    return {"id": a.id, "project_id": a.project_id, "sub_project_id": a.sub_project_id, "name": a.name, "email": a.email}


def country_to_dict(c: CountryPlan):
    analyst_ids = [int(x) for x in c.analyst_ids_csv.split(",") if x.strip()]
    return {
        "id": c.id,
        "project_id": c.project_id,
        "sub_project_id": c.sub_project_id,
        "country_code": c.country_code,
        "state_name": normalize_location_value(c.state_name),
        "city_name": normalize_location_value(c.city_name),
        "total_profiles": c.total_profiles,
        "analyst_ids": analyst_ids,
    }


COUNTRY_NAME_MAP = {
    "AF": "Afghanistan", "AL": "Albania", "DZ": "Algeria", "AD": "Andorra", "AO": "Angola", "AG": "Antigua and Barbuda", "AR": "Argentina", "AM": "Armenia", "AU": "Australia", "AT": "Austria", "AZ": "Azerbaijan", "BS": "Bahamas", "BH": "Bahrain", "BD": "Bangladesh", "BB": "Barbados", "BY": "Belarus", "BE": "Belgium", "BZ": "Belize", "BJ": "Benin", "BT": "Bhutan", "BO": "Bolivia", "BA": "Bosnia and Herzegovina", "BW": "Botswana", "BR": "Brazil", "BN": "Brunei", "BG": "Bulgaria", "BF": "Burkina Faso", "BI": "Burundi", "CV": "Cabo Verde", "KH": "Cambodia", "CM": "Cameroon", "CA": "Canada", "CF": "Central African Republic", "TD": "Chad", "CL": "Chile", "CN": "China", "HK": "Hong Kong", "CO": "Colombia", "KM": "Comoros", "CG": "Congo", "CK": "Cook Islands", "CR": "Costa Rica", "HR": "Croatia", "CU": "Cuba", "CY": "Cyprus", "CZ": "Czech Republic", "CI": "Côte d'Ivoire", "CD": "Democratic Republic of the Congo", "DK": "Denmark", "DJ": "Djibouti", "DM": "Dominica", "DO": "Dominican Republic", "EC": "Ecuador", "EG": "Egypt", "SV": "El Salvador", "GQ": "Equatorial Guinea", "ER": "Eritrea", "EE": "Estonia", "SZ": "Eswatini", "ET": "Ethiopia", "FJ": "Fiji", "FI": "Finland", "FR": "France", "GA": "Gabon", "GM": "Gambia", "GE": "Georgia", "DE": "Germany", "GH": "Ghana", "GR": "Greece", "GD": "Grenada", "GT": "Guatemala", "GN": "Guinea", "GW": "Guinea-Bissau", "GY": "Guyana", "HT": "Haiti", "VA": "Holy See", "HN": "Honduras", "HU": "Hungary", "IS": "Iceland", "IN": "India", "ID": "Indonesia", "IR": "Iran", "IQ": "Iraq", "IE": "Ireland", "IL": "Israel", "IT": "Italy", "JM": "Jamaica", "JP": "Japan", "JO": "Jordan", "KZ": "Kazakhstan", "KE": "Kenya", "KI": "Kiribati", "XK": "Kosovo", "KW": "Kuwait", "KG": "Kyrgyzstan", "LA": "Laos", "LV": "Latvia", "LB": "Lebanon", "LS": "Lesotho", "LR": "Liberia", "LY": "Libya", "LI": "Liechtenstein", "LT": "Lithuania", "LU": "Luxembourg", "MG": "Madagascar", "MW": "Malawi", "MY": "Malaysia", "MV": "Maldives", "ML": "Mali", "MT": "Malta", "MH": "Marshall Islands", "MR": "Mauritania", "MU": "Mauritius", "MX": "Mexico", "FM": "Micronesia", "MD": "Moldova", "MC": "Monaco", "MN": "Mongolia", "ME": "Montenegro", "MA": "Morocco", "MZ": "Mozambique", "MM": "Myanmar", "NA": "Namibia", "NR": "Nauru", "NP": "Nepal", "NL": "Netherlands", "NZ": "New Zealand", "NI": "Nicaragua", "NE": "Niger", "NG": "Nigeria", "NU": "Niue", "KP": "North Korea", "MK": "North Macedonia", "NO": "Norway", "OM": "Oman", "PK": "Pakistan", "PW": "Palau", "PS": "Palestine", "PA": "Panama", "PG": "Papua New Guinea", "PY": "Paraguay", "PE": "Peru", "PH": "Philippines", "PL": "Poland", "PT": "Portugal", "QA": "Qatar", "RO": "Romania", "RU": "Russia", "RW": "Rwanda", "KN": "Saint Kitts and Nevis", "LC": "Saint Lucia", "VC": "Saint Vincent and the Grenadines", "WS": "Samoa", "SM": "San Marino", "ST": "Sao Tome and Principe", "SA": "Saudi Arabia", "SN": "Senegal", "RS": "Serbia", "SC": "Seychelles", "SL": "Sierra Leone", "SG": "Singapore", "SK": "Slovakia", "SI": "Slovenia", "SB": "Solomon Islands", "SO": "Somalia", "ZA": "South Africa", "KR": "South Korea", "SS": "South Sudan", "ES": "Spain", "LK": "Sri Lanka", "SD": "Sudan", "SR": "Suriname", "SE": "Sweden", "CH": "Switzerland", "SY": "Syria", "TW": "Taiwan", "TJ": "Tajikistan", "TZ": "Tanzania", "TH": "Thailand", "TL": "Timor-Leste", "TG": "Togo", "TO": "Tonga", "TT": "Trinidad and Tobago", "TN": "Tunisia", "TR": "Turkey", "TM": "Turkmenistan", "TV": "Tuvalu", "UG": "Uganda", "UA": "Ukraine", "AE": "United Arab Emirates", "GB": "United Kingdom", "US": "United States", "UY": "Uruguay", "UZ": "Uzbekistan", "VU": "Vanuatu", "VE": "Venezuela", "VN": "Vietnam", "YE": "Yemen", "ZM": "Zambia", "ZW": "Zimbabwe"
}

COUNTRY_PREFIX_MAP = {
    "ad": "AD", "ae": "AE", "af": "AF", "ag": "AG", "al": "AL", "am": "AM", "ao": "AO", "ar": "AR", "at": "AT", "au": "AU", "az": "AZ", "ba": "BA", "bb": "BB", "bd": "BD", "be": "BE", "bf": "BF", "bg": "BG", "bh": "BH", "bi": "BI", "bj": "BJ", "bn": "BN", "bo": "BO", "br": "BR", "bs": "BS", "bt": "BT", "bw": "BW", "by": "BY", "bz": "BZ", "ca": "CA", "cd": "CD", "cf": "CF", "cg": "CG", "ch": "CH", "ci": "CI", "ck": "CK", "cl": "CL", "cm": "CM", "cn": "CN", "hk": "HK", "co": "CO", "cr": "CR", "cu": "CU", "cv": "CV", "cy": "CY", "cz": "CZ", "de": "DE", "dj": "DJ", "dk": "DK", "dm": "DM", "do": "DO", "dz": "DZ", "ec": "EC", "ee": "EE", "eg": "EG", "er": "ER", "es": "ES", "et": "ET", "fi": "FI", "fj": "FJ", "fm": "FM", "fr": "FR", "ga": "GA", "gb": "GB", "gd": "GD", "ge": "GE", "gh": "GH", "gm": "GM", "gn": "GN", "gq": "GQ", "gr": "GR", "gt": "GT", "gw": "GW", "gy": "GY", "hn": "HN", "hr": "HR", "ht": "HT", "hu": "HU", "id": "ID", "ie": "IE", "il": "IL", "in": "IN", "iq": "IQ", "ir": "IR", "is": "IS", "it": "IT", "jm": "JM", "jo": "JO", "jp": "JP", "ke": "KE", "kg": "KG", "kh": "KH", "ki": "KI", "km": "KM", "kn": "KN", "kp": "KP", "kr": "KR", "kw": "KW", "kz": "KZ", "la": "LA", "lb": "LB", "lc": "LC", "li": "LI", "lk": "LK", "lr": "LR", "ls": "LS", "lt": "LT", "lu": "LU", "lv": "LV", "ly": "LY", "ma": "MA", "mc": "MC", "md": "MD", "me": "ME", "mg": "MG", "mh": "MH", "mk": "MK", "ml": "ML", "mm": "MM", "mn": "MN", "mr": "MR", "mt": "MT", "mu": "MU", "mv": "MV", "mw": "MW", "mx": "MX", "my": "MY", "mz": "MZ", "na": "NA", "ne": "NE", "ng": "NG", "ni": "NI", "nl": "NL", "no": "NO", "np": "NP", "nr": "NR", "nu": "NU", "nz": "NZ", "om": "OM", "pa": "PA", "pe": "PE", "pg": "PG", "ph": "PH", "pk": "PK", "pl": "PL", "ps": "PS", "pt": "PT", "pw": "PW", "py": "PY", "qa": "QA", "ro": "RO", "rs": "RS", "ru": "RU", "rw": "RW", "sa": "SA", "sb": "SB", "sc": "SC", "sd": "SD", "se": "SE", "sg": "SG", "si": "SI", "sk": "SK", "sl": "SL", "sm": "SM", "sn": "SN", "so": "SO", "sr": "SR", "ss": "SS", "st": "ST", "sv": "SV", "sy": "SY", "sz": "SZ", "td": "TD", "tg": "TG", "th": "TH", "tj": "TJ", "tl": "TL", "tm": "TM", "tn": "TN", "to": "TO", "tr": "TR", "tt": "TT", "tv": "TV", "tw": "TW", "tz": "TZ", "ua": "UA", "ug": "UG", "us": "US", "uy": "UY", "uz": "UZ", "va": "VA", "vc": "VC", "ve": "VE", "vn": "VN", "vu": "VU", "ws": "WS", "xk": "XK", "ye": "YE", "za": "ZA", "zm": "ZM", "zw": "ZW"
}


def infer_proxy_defaults(provider: Optional[str], proxy_host: str, username: str, proxy_kind: Optional[str], proxy_type: Optional[str], country_code: Optional[str]) -> Dict[str, Optional[str]]:
    host = (proxy_host or "").strip().lower()
    user = (username or "").strip()
    provider_value = (provider or "").strip()
    kind_value = normalize_proxy_kind(proxy_kind)
    proxy_type_value = (proxy_type or "").strip().lower() or None
    country_value = (country_code or "").strip().upper() or None
    country_value = {"USA":"US", "UK":"GB", "HONG KONG":"HK"}.get(country_value, country_value)

    if not provider_value:
        if "ipb.cloud" in host or "ipburger" in host:
            provider_value = "IPBurger"
        elif "decodo.com" in host:
            provider_value = "Decodo"

    if not kind_value:
        if "mobile" in host or "mobile" in user.lower() or "-mobile-" in user.lower():
            kind_value = "mobile"
        elif "decodo.com" in host or "residential" in host or "residential" in user.lower():
            kind_value = "residential"

    if not proxy_type_value:
        proxy_type_value = "http"

    if not country_value:
        user_upper = user.upper()
        if "-CC-" in user_upper:
            try:
                country_value = user_upper.split("-CC-", 1)[1][:2]
            except Exception:
                pass
        if not country_value and host:
            prefix = host.split(".", 1)[0].lower()
            country_value = COUNTRY_PREFIX_MAP.get(prefix)

    return {
        "provider": provider_value or None,
        "proxy_kind": kind_value or None,
        "proxy_type": proxy_type_value or None,
        "country_code": country_value or None,
    }


def parse_proxy_line(line: str) -> Dict[str, Optional[str]]:
    raw = str(line or "").strip()
    if not raw:
        raise ValueError("Empty proxy line")
    host = port = username = password = proxy_type = ""
    if " " in raw and raw.split(" ", 1)[0].startswith(("http://", "https://", "socks5://")):
        endpoint, creds = raw.split(None, 1)
        parsed = urlparse(endpoint)
        host = parsed.hostname or ""
        port = str(parsed.port or "")
        proxy_type = (parsed.scheme or "").lower()
        if ":" not in creds:
            raise ValueError("Raw proxy line missing username:password after endpoint")
        username, password = creds.split(":", 1)
    elif raw.startswith(("http://", "https://", "socks5://")):
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        port = str(parsed.port or "")
        proxy_type = (parsed.scheme or "").lower()
        username = parsed.username or ""
        password = parsed.password or ""
    else:
        parts = raw.split(":")
        if len(parts) >= 4:
            host, port, username, password = parts[0], parts[1], parts[2], ":".join(parts[3:])
        elif len(parts) == 2:
            host, port = parts
        else:
            raise ValueError("Unsupported raw proxy line format")
        proxy_type = "http"
    if not host or not port:
        raise ValueError("Raw proxy line missing host or port")
    inferred = infer_proxy_defaults(None, host, username, None, proxy_type, None)
    return {
        "provider": inferred["provider"],
        "country_code": inferred["country_code"],
        "state_name": "All",
        "city_name": "All",
        "proxy_kind": inferred["proxy_kind"],
        "proxy_type": inferred["proxy_type"],
        "proxy_soft": "other",
        "ipchecker": None,
        "proxy_host": host,
        "proxy_port": port,
        "proxy_username": username or None,
        "proxy_password": password or None,
        "raw_proxy": raw,
    }


def parse_proxy_row(row: Dict[str, str]) -> Dict[str, Optional[str]]:
    norm = {str(k).strip().lower(): (str(v).strip() if v is not None else "") for k, v in row.items()}
    proxy_string = norm.get("proxy") or norm.get("proxy_string") or norm.get("raw_proxy") or norm.get("endpoint") or norm.get("server") or norm.get("address") or ""
    host = norm.get("proxy_host") or norm.get("host") or norm.get("server_host") or ""
    port = norm.get("proxy_port") or norm.get("port") or norm.get("server_port") or ""
    username = norm.get("proxy_username") or norm.get("proxy_user") or norm.get("username") or norm.get("user") or ""
    password = norm.get("proxy_password") or norm.get("password") or norm.get("pass") or ""
    proxy_type = (norm.get("proxy_type") or norm.get("type") or norm.get("protocol") or "").lower()
    proxy_soft = norm.get("proxy_soft") or norm.get("software") or ""
    ipchecker = (norm.get("ipchecker") or norm.get("ip_checker") or "").lower()
    proxy_kind = normalize_proxy_kind(norm.get("proxy_kind") or norm.get("proxy_profile_type") or norm.get("connection_type") or norm.get("network_type") or norm.get("proxy_category"))
    if not proxy_kind:
        inference_text = " ".join([
            norm.get("provider") or "",
            norm.get("proxy_provider") or "",
            norm.get("plan") or "",
            norm.get("product") or "",
            norm.get("label") or "",
            proxy_string,
        ]).lower()
        if "mobile" in inference_text or "4g" in inference_text or "5g" in inference_text or "lte" in inference_text:
            proxy_kind = "mobile"
        elif "residential" in inference_text or "resi" in inference_text:
            proxy_kind = "residential"
    if proxy_string and "://" in proxy_string and not host:
        parsed = urlparse(proxy_string)
        host = parsed.hostname or host
        port = str(parsed.port or "") or port
        username = parsed.username or username
        password = parsed.password or password
        if parsed.scheme and not proxy_type:
            proxy_type = parsed.scheme.lower()
    if proxy_string and not host and ":" in proxy_string:
        parts = proxy_string.split(":")
        if len(parts) >= 4:
            host, port, username, password = parts[0], parts[1], parts[2], ":".join(parts[3:])
        elif len(parts) >= 2:
            host, port = parts[0], parts[1]
    if not host or not port:
        raise ValueError("Proxy row missing host or port")
    if proxy_type and proxy_type not in {"http", "https", "socks5"}:
        raise ValueError("proxy_type must be one of: http, https, socks5")
    if ipchecker and ipchecker not in {"ip2location", "ipapi"}:
        raise ValueError("ipchecker must be ip2location or ipapi")
    if proxy_kind and proxy_kind not in {"residential", "mobile"}:
        raise ValueError("proxy_kind must be residential or mobile")
    inferred = infer_proxy_defaults(norm.get("provider") or norm.get("proxy_provider") or None, host, username, proxy_kind, proxy_type, (norm.get("country") or norm.get("country_code") or norm.get("country_c") or "").upper() or None)
    return {
        "provider": inferred["provider"],
        "country_code": inferred["country_code"],
        "state_name": normalize_location_value(norm.get("state") or norm.get("state_name") or norm.get("state_nam") or norm.get("region") or norm.get("province"), "All"),
        "city_name": normalize_location_value(norm.get("city") or norm.get("city_name"), "All"),
        "proxy_kind": inferred["proxy_kind"],
        "proxy_type": inferred["proxy_type"],
        "proxy_soft": proxy_soft or None,
        "ipchecker": ipchecker or None,
        "proxy_host": host,
        "proxy_port": port,
        "proxy_username": username or None,
        "proxy_password": password or None,
        "raw_proxy": proxy_string or None,
    }


def build_review(project: Project, db: Session, sub_project_id: Optional[int] = None):
    current_subproject = resolve_subproject(project, db, sub_project_id)
    analysts_list = db.scalars(select(Analyst).where(Analyst.project_id == project.id, Analyst.sub_project_id == current_subproject.id)).all()
    analysts = {a.id: a for a in analysts_list}
    plans = db.scalars(select(CountryPlan).where(CountryPlan.project_id == project.id, CountryPlan.sub_project_id == current_subproject.id)).all()
    all_proxies = db.scalars(select(ProxyRecord).where(ProxyRecord.project_id == project.id)).all()
    all_jobs = db.scalars(select(ProvisionJob).where(ProvisionJob.project_id == project.id)).all()
    current_jobs = [job for job in all_jobs if getattr(job, "sub_project_id", None) == current_subproject.id]

    def norm_geo(country_code: Optional[str], state_name: Optional[str], city_name: Optional[str]):
        country = str(country_code or "").strip().upper()
        state = normalize_location_value(state_name)
        city = normalize_location_value(city_name)
        if state == "All":
            city = "All"
        return country, state, city

    proxy_by_id = {p.id: p for p in all_proxies}
    identity_groups = defaultdict(list)
    for proxy_obj in all_proxies:
        identity_groups[proxy_identity_key(proxy_obj.proxy_host, proxy_obj.proxy_port, proxy_obj.proxy_username)].append(proxy_obj)

    global_protected_jobs = 0
    current_completed_counts = defaultdict(int)
    current_protected_counts = defaultdict(int)
    current_pending_running_counts = defaultdict(int)
    current_existing_device_counts = defaultdict(int)
    existing_seq_max = defaultdict(int)
    existing_profile_names = set()
    existing_profile_signatures = set()
    identity_locked = set()
    current_pending = current_running = current_completed = current_failed = 0
    current_completed_durations = []

    for job in all_jobs:
        country, state, city = norm_geo(job.country_code, getattr(job, "state_name", None), getattr(job, "city_name", None))
        sequence_value = extract_profile_sequence(job.profile_name)
        seq_key = (project.id, job.analyst_name, country, state, city, job.device_type, job.os_type)
        existing_seq_max[seq_key] = max(existing_seq_max[seq_key], sequence_value)
        existing_profile_names.add(job.profile_name)
        existing_signature = job.profile_signature or build_profile_slot_signature(
            project.id,
            job.analyst_name,
            country,
            state,
            city,
            job.device_type,
            job.os_type,
            sequence_value,
        )
        existing_profile_signatures.add(existing_signature)

        if job.status in {"pending", "running", "completed", "unverified", "cleanup_pending", "manual_review", "location_review", "cancelled"}:
            global_protected_jobs += 1
            if getattr(job, "proxy_record_id", None):
                proxy_obj = proxy_by_id.get(job.proxy_record_id)
                if proxy_obj:
                    identity_locked.add(proxy_identity_key(proxy_obj.proxy_host, proxy_obj.proxy_port, proxy_obj.proxy_username))
            else:
                payload = safe_json_loads(job.payload_json, {})
                proxy_cfg = payload.get("user_proxy_config") if isinstance(payload, dict) else {}
                if isinstance(proxy_cfg, dict) and proxy_cfg.get("proxy_host") and proxy_cfg.get("proxy_port"):
                    identity_locked.add(proxy_identity_key(proxy_cfg.get("proxy_host"), proxy_cfg.get("proxy_port"), proxy_cfg.get("proxy_user")))

        if getattr(job, "sub_project_id", None) != current_subproject.id:
            continue

        row_key = (job.analyst_name, country, state, city)
        device_key = (job.analyst_name, country, state, city, job.device_type, job.os_type)
        if job.status in {"pending", "running", "completed", "unverified", "cleanup_pending", "manual_review", "location_review", "cancelled"}:
            current_protected_counts[row_key] += 1
            current_existing_device_counts[device_key] += 1
            if job.status in {"pending", "running", "unverified", "cleanup_pending", "manual_review", "location_review"}:
                current_pending_running_counts[row_key] += 1
        if job.status == "completed":
            current_completed += 1
            current_completed_counts[row_key] += 1
            try:
                current_completed_durations.append(max((job.updated_at - job.created_at).total_seconds(), 1))
            except Exception:
                current_completed_durations.append(5)
        elif job.status == "failed":
            current_failed += 1
        elif job.status == "running":
            current_running += 1
        else:
            current_pending += 1

    for identity, group in identity_groups.items():
        if any(bool(getattr(proxy_obj, "assigned", False)) or str(getattr(proxy_obj, "assignment_status", "") or "").strip().lower() in {"reserved", "assigned"} for proxy_obj in group):
            identity_locked.add(identity)

    proxies_by_geo_kind = defaultdict(list)
    untagged_by_kind = defaultdict(list)
    duplicate_identity_rows = []
    for identity, group in sorted(identity_groups.items(), key=lambda item: item[0]):
        group_sorted = sorted(group, key=lambda proxy_obj: proxy_obj.id)
        if len(group_sorted) > 1:
            duplicate_identity_rows.append({
                "identity": identity,
                "count": len(group_sorted),
                "example": proxy_to_string(group_sorted[0]),
            })
        if identity in identity_locked:
            continue
        canonical_proxy = group_sorted[0]
        kind = normalize_proxy_kind(canonical_proxy.proxy_kind)
        country, state, city = norm_geo(canonical_proxy.country_code, canonical_proxy.state_name, canonical_proxy.city_name)
        if country:
            proxies_by_geo_kind[(country, state, city, kind)].append(canonical_proxy)
        else:
            untagged_by_kind[kind].append(canonical_proxy)

    for bucket in list(proxies_by_geo_kind.values()) + list(untagged_by_kind.values()):
        bucket.sort(key=lambda proxy_obj: proxy_obj.id)

    avg_duration = round(sum(current_completed_durations) / len(current_completed_durations), 1) if current_completed_durations else 8
    eta_seconds = int((current_pending + current_running) * avg_duration) if (current_pending + current_running) else 0

    proxy_used_identities = set()
    profile_rows = []
    summary_by_row = defaultdict(lambda: {
        "analyst": "",
        "country_code": "",
        "state_name": "All",
        "city_name": "All",
        "total_required": 0,
        "total_created": 0,
        "protected_profiles": 0,
        "pending_running": 0,
        "gap": 0,
        "create_now": 0,
        "desktop": 0,
        "mobile": 0,
        "windows": 0,
        "mac": 0,
        "android": 0,
        "iphone": 0,
        "mapped_proxies": 0,
        "extension_category": normalize_extension_category(project.extension_category),
    })
    seq_map = defaultdict(int, existing_seq_max)

    for plan in sorted(plans, key=lambda x: (x.country_code, normalize_location_value(x.state_name).lower(), normalize_location_value(x.city_name).lower())):
        assigned_ids = [int(x) for x in plan.analyst_ids_csv.split(",") if x.strip() and int(x) in analysts]
        if not assigned_ids:
            continue
        plan_country, plan_state, plan_city = norm_geo(plan.country_code, getattr(plan, "state_name", None), getattr(plan, "city_name", None))
        shares = split_even(plan.total_profiles, [str(x) for x in assigned_ids])

        for analyst_id_str, share_count in shares.items():
            analyst = analysts[int(analyst_id_str)]
            seg = allocate_segments(share_count, project)
            row_key = (analyst.name, plan_country, plan_state, plan_city)
            summary = summary_by_row[row_key]
            summary["analyst"] = analyst.name
            summary["country_code"] = plan_country
            summary["state_name"] = plan_state
            summary["city_name"] = plan_city
            summary["total_required"] += share_count
            summary["desktop"] += seg["desktop"]
            summary["mobile"] += seg["mobile"]
            summary["windows"] += seg["windows"]
            summary["mac"] += seg["mac"]
            summary["android"] += seg["android"]
            summary["iphone"] += seg["iphone"]

            device_chunks = [
                ("desktop", "windows", seg["windows"]),
                ("desktop", "mac", seg["mac"]),
                ("mobile", "android", seg["android"]),
                ("mobile", "iphone", seg["iphone"]),
            ]
            for device_type, os_type, target_count in device_chunks:
                required_proxy_kind = "residential" if device_type == "desktop" else "mobile"
                existing_count = current_existing_device_counts[(analyst.name, plan_country, plan_state, plan_city, device_type, os_type)]
                create_count = max(target_count - existing_count, 0)
                if create_count <= 0:
                    continue
                for _ in range(create_count):
                    seq_key = (project.id, analyst.name, plan_country, plan_state, plan_city, device_type, os_type)
                    proxy_obj = None
                    proxy_reason = ""
                    risk_flags = []
                    match_level = None
                    candidate_levels = []
                    if plan_city != "All":
                        candidate_levels.append(("city", proxies_by_geo_kind.get((plan_country, plan_state, plan_city, required_proxy_kind), [])))
                    if plan_state != "All":
                        candidate_levels.append(("state", proxies_by_geo_kind.get((plan_country, plan_state, "All", required_proxy_kind), [])))
                    candidate_levels.append(("country", proxies_by_geo_kind.get((plan_country, "All", "All", required_proxy_kind), [])))
                    candidate_levels.append(("untagged", untagged_by_kind.get(required_proxy_kind, [])))

                    for level_name, bucket in candidate_levels:
                        available = []
                        for proxy_candidate in bucket:
                            identity = proxy_identity_key(proxy_candidate.proxy_host, proxy_candidate.proxy_port, proxy_candidate.proxy_username)
                            if identity in proxy_used_identities:
                                continue
                            available.append(proxy_candidate)
                        if available:
                            proxy_obj = available[0]
                            match_level = level_name
                            break

                    if proxy_obj:
                        proxy_identity = proxy_identity_key(proxy_obj.proxy_host, proxy_obj.proxy_port, proxy_obj.proxy_username)
                        proxy_used_identities.add(proxy_identity)
                        summary["mapped_proxies"] += 1
                        duplicate_count = len(identity_groups.get(proxy_identity, []))
                        if duplicate_count > 1:
                            risk_flags.append(f"Inventory contains {duplicate_count} copies of this same proxy endpoint; only the first copy is used.")
                        if match_level == "state":
                            risk_flags.append("Exact city proxy was unavailable, so a state-wide proxy was used.")
                        elif match_level == "country":
                            risk_flags.append("Exact state/city proxy was unavailable, so a country-wide proxy was used.")
                        elif match_level == "untagged":
                            risk_flags.append("A geo-untagged proxy was used because no tagged proxy matched this location.")
                    else:
                        proxy_reason = f"No {required_proxy_kind} proxy available for {location_label(plan_country, plan_state, plan_city)}"
                        risk_flags.append(proxy_reason)

                    while True:
                        seq_map[seq_key] += 1
                        sequence_value = seq_map[seq_key]
                        profile_name = build_profile_name(
                            analyst.name,
                            project.name,
                            plan_country,
                            plan_state,
                            plan_city,
                            device_type,
                            os_type,
                            sequence_value,
                        )
                        slot_signature = build_profile_slot_signature(
                            project.id,
                            analyst.name,
                            plan_country,
                            plan_state,
                            plan_city,
                            device_type,
                            os_type,
                            sequence_value,
                        )
                        if profile_name not in existing_profile_names and slot_signature not in existing_profile_signatures:
                            existing_profile_names.add(profile_name)
                            existing_profile_signatures.add(slot_signature)
                            break

                    proxy_type_value = ((proxy_obj.proxy_type if proxy_obj else None) or project.default_proxy_type or "http").strip().lower()
                    if proxy_type_value not in {"http", "https", "socks5"}:
                        proxy_type_value = "http"
                    proxy_soft_value = ((proxy_obj.proxy_soft if proxy_obj else None) or project.default_proxy_soft or "other").strip() or "other"
                    ipchecker_value = (((proxy_obj.ipchecker if proxy_obj else None) or project.default_ipchecker or "").strip().lower())
                    user_proxy_config = {
                        "proxy_soft": proxy_soft_value,
                        "proxy_type": proxy_type_value,
                        "proxy_host": proxy_obj.proxy_host,
                        "proxy_port": proxy_obj.proxy_port,
                        "proxy_user": proxy_obj.proxy_username or "",
                        "proxy_password": proxy_obj.proxy_password or "",
                    } if proxy_obj else {"proxy_soft": "no_proxy"}
                    location_text = location_label(plan_country, plan_state, plan_city)
                    payload = {
                        "name": profile_name,
                        "group_id": project.ads_group or "0",
                        "remark": project.remark_template or f"{project.name} | {current_subproject.name} | {analyst.name} | {location_text} | {os_type}",
                        "user_proxy_config": user_proxy_config,
                        "fingerprint_config": {
                            "automatic_timezone": "1",
                            "random_ua": {
                                "ua_browser": ["chrome"],
                                "ua_system_version": [os_type_to_system(os_type)],
                            },
                        },
                        "country": plan_country,
                    }
                    if ipchecker_value in {"ip2location", "ipapi"}:
                        payload["ipchecker"] = ipchecker_value
                    if project.extension_category:
                        payload["extension_category_name"] = project.extension_category.strip()
                        payload["remark"] = f"{payload['remark']} | extension:{project.extension_category}"

                    summary["create_now"] += 1
                    profile_rows.append({
                        "profile_name": profile_name,
                        "analyst": analyst.name,
                        "country": plan_country,
                        "state_name": plan_state,
                        "city_name": plan_city,
                        "device_type": device_type,
                        "os_type": os_type,
                        "proxy_kind_required": required_proxy_kind,
                        "proxy_kind_actual": normalize_proxy_kind(proxy_obj.proxy_kind) if proxy_obj else None,
                        "proxy_reason": proxy_reason,
                        "proxy": proxy_to_string(proxy_obj) if proxy_obj else "UNMAPPED",
                        "proxy_record_id": proxy_obj.id if proxy_obj else None,
                        "proxy_assignment_status": str(getattr(proxy_obj, "assignment_status", "") or "free") if proxy_obj else "unmapped",
                        "extension_category": normalize_extension_category(project.extension_category),
                        "risk_flags": risk_flags,
                        "profile_signature": slot_signature,
                        "payload": payload,
                    })

    analyst_grid = []
    total_required_sum = 0
    for row_key, summary in sorted(summary_by_row.items(), key=lambda kv: (kv[0][0].lower(), kv[0][1], kv[0][2].lower(), kv[0][3].lower())):
        summary["total_created"] = current_completed_counts[row_key]
        summary["protected_profiles"] = current_protected_counts[row_key]
        summary["pending_running"] = current_pending_running_counts[row_key]
        summary["gap"] = max(summary["total_required"] - summary["protected_profiles"], 0)
        total_required_sum += summary["total_required"]
        analyst_grid.append(summary)

    duplicate_proxy_rows = sum(max(len(group) - 1, 0) for group in identity_groups.values())
    assigned_proxy_rows = sum(1 for proxy_obj in all_proxies if str(getattr(proxy_obj, "assignment_status", "") or "").strip().lower() == "assigned")
    reserved_proxy_rows = sum(1 for proxy_obj in all_proxies if str(getattr(proxy_obj, "assignment_status", "") or "").strip().lower() == "reserved")
    locked_proxy_rows = sum(len(group) for identity, group in identity_groups.items() if identity in identity_locked)
    warnings = [f"Review is scoped to sub-project '{current_subproject.name}', but proxy locks and duplicate checks run across the full parent project."]
    if duplicate_proxy_rows:
        warnings.append(f"{duplicate_proxy_rows} duplicate proxy rows were detected across the parent project. Only the first copy of each endpoint is eligible for assignment.")
    if reserved_proxy_rows:
        warnings.append(f"{reserved_proxy_rows} proxies are currently reserved for pending or running jobs anywhere under the parent project.")
    if assigned_proxy_rows:
        warnings.append(f"{assigned_proxy_rows} proxies are locked to completed profiles across the parent project to prevent accidental reuse.")
    if not profile_rows and total_required_sum and sum(item["gap"] for item in analyst_grid) == 0 and current_protected_counts:
        warnings.append("No new profiles are queued for this sub-project because its current requirement is already fully covered.")

    totals = {
        "profiles_required": total_required_sum,
        "profiles_created": current_completed,
        "profiles_to_create_now": len(profile_rows),
        "proxy_count": len(all_proxies),
        "mapped_proxy_count": sum(1 for row in profile_rows if row["proxy"] != "UNMAPPED"),
        "unmapped_profiles": sum(1 for row in profile_rows if row["proxy"] == "UNMAPPED"),
    }
    job_progress = {
        "total": len(current_jobs),
        "pending": current_pending,
        "running": current_running,
        "completed": current_completed,
        "failed": current_failed,
        "eta_seconds": eta_seconds,
        "average_seconds_per_profile": avg_duration,
    }
    proxy_audit = {
        "unique_proxy_identities": len(identity_groups),
        "duplicate_proxy_rows": duplicate_proxy_rows,
        "duplicate_proxy_identities": len(duplicate_identity_rows),
        "duplicate_examples": duplicate_identity_rows[:10],
        "locked_proxy_rows": locked_proxy_rows,
        "reserved_proxy_rows": reserved_proxy_rows,
        "assigned_proxy_rows": assigned_proxy_rows,
        "eligible_proxy_rows": sum(1 for identity in identity_groups if identity not in identity_locked),
        "protected_job_count": global_protected_jobs,
        "warnings": warnings,
    }
    return {
        "subproject": subproject_to_dict(current_subproject),
        "analyst_grid": analyst_grid,
        "profile_rows": profile_rows,
        "totals": totals,
        "job_progress": job_progress,
        "proxy_audit": proxy_audit,
    }


def proxy_to_string(proxy_obj: Optional[ProxyRecord]) -> str:
    if not proxy_obj:
        return ""
    return f"{proxy_obj.proxy_host}:{proxy_obj.proxy_port}:{proxy_obj.proxy_username or ''}:{proxy_obj.proxy_password or ''}"


def os_type_to_system(os_type: str) -> str:
    mapping = {
        "windows": "Windows 10",
        "mac": "Mac OS X 13",
        "android": "Android 13",
        "iphone": "iOS 15",
    }
    return mapping.get(os_type.lower(), "Windows 10")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"request": request})


@app.post("/login")
async def login(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", "")).strip()
    user = db.scalar(select(User).where(User.username == username))
    if not user or not pwd_context.verify(password, user.password_hash):
        return templates.TemplateResponse(request, "login.html", {"request": request, "error": "Invalid credentials"}, status_code=400)
    response = RedirectResponse(url="/", status_code=303)
    set_session(response, user.id)
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse(url="/login", status_code=303)
    clear_session(response)
    return response


@app.get("/", response_class=HTMLResponse)
def index(request: Request, db: Session = Depends(get_db)):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "app.html", {"request": request, "username": user.username})


@app.get("/api/me")
def api_me(user: User = Depends(get_current_user)):
    return {"username": user.username, "role": user.role}


@app.get("/api/projects")
def list_projects(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    projects = db.scalars(select(Project).options(selectinload(Project.subprojects)).order_by(Project.created_at.desc())).all()
    return [project_to_dict(p) for p in projects]


@app.get("/api/master-projects")
def list_master_projects(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    projects = db.scalars(select(Project).options(selectinload(Project.subprojects)).where(Project.project_kind == "master").order_by(Project.created_at.desc())).all()
    return [project_to_dict(p) for p in projects]


@app.post("/api/projects")
def create_project(data: ProjectCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if not data.name.strip():
        raise HTTPException(status_code=400, detail="Project name is required")
    requested_code = (data.code or "").strip().upper()
    final_code = requested_code or generate_unique_project_code(db, data.name)
    existing = db.scalar(select(Project).where(Project.code == final_code))
    if existing:
        raise HTTPException(status_code=400, detail="Project code already exists")
    project = Project(
        name=data.name.strip(),
        code=final_code,
        project_kind="master",
        ads_group=data.ads_group,
        extension_category=normalize_extension_category(data.extension_category),
        default_proxy_type=data.default_proxy_type,
        default_proxy_soft=data.default_proxy_soft,
        default_ipchecker=data.default_ipchecker,
        naming_pattern=data.naming_pattern or DEFAULT_NAMING_PATTERN,
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    ensure_default_subproject(project, db)
    return project_to_dict(project)


@app.get("/api/project-tree")
def project_tree(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    projects = db.scalars(select(Project).options(selectinload(Project.subprojects)).order_by(Project.created_at.desc())).all()
    return [{**project_to_dict(p), "subprojects": [subproject_to_dict(sub) for sub in sorted(p.subprojects, key=lambda x: x.id)]} for p in projects]


@app.get("/api/projects/{project_id}")
def get_project(project_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subprojects = db.scalars(select(SubProject).where(SubProject.project_id == project.id).order_by(SubProject.created_at.asc(), SubProject.id.asc())).all()
    return {
        "project": project_to_dict(project),
        "subprojects": [subproject_to_dict(s) for s in subprojects],
        "default_subproject_id": subprojects[0].id if subprojects else None,
        "proxies": db.scalar(select(func.count()).select_from(ProxyRecord).where(ProxyRecord.project_id == project.id)),
    }


@app.patch("/api/projects/{project_id}/settings")
def update_project_settings(project_id: int, data: ProjectSettings, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    validate_project_settings(data)
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    for field in ["desktop_pct", "mobile_pct", "windows_pct", "mac_pct", "android_pct", "iphone_pct", "ads_group", "default_proxy_type", "default_proxy_soft", "default_ipchecker", "connector_name", "remark_template"]:
        setattr(project, field, getattr(data, field))
    project.extension_category = normalize_extension_category(data.extension_category)
    project.naming_pattern = project.naming_pattern or DEFAULT_NAMING_PATTERN
    db.commit()
    db.refresh(project)
    return project_to_dict(project)


@app.get("/api/projects/{project_id}/subprojects")
def list_subprojects(project_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_default_subproject(project, db)
    subprojects = db.scalars(select(SubProject).where(SubProject.project_id == project.id).order_by(SubProject.created_at.asc(), SubProject.id.asc())).all()
    return [subproject_to_dict(s) for s in subprojects]


@app.post("/api/projects/{project_id}/subprojects")
def create_subproject(project_id: int, data: SubProjectCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_default_subproject(project, db)
    name = str(data.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Sub-project name is required")
    existing = db.scalar(select(SubProject).where(SubProject.project_id == project.id, SubProject.name == name))
    if existing:
        raise HTTPException(status_code=400, detail="A sub-project with this name already exists in the parent project")
    subproject = SubProject(project_id=project.id, name=name, notes=(str(data.notes or "").strip() or None))
    db.add(subproject)
    db.commit()
    db.refresh(subproject)
    return subproject_to_dict(subproject)


@app.get("/api/projects/{project_id}/analysts")
def list_analysts(project_id: int, sub_project_id: Optional[int] = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    analysts = db.scalars(select(Analyst).where(Analyst.project_id == project.id, Analyst.sub_project_id == subproject.id).order_by(Analyst.name.asc())).all()
    return [analyst_to_dict(a) for a in analysts]


@app.post("/api/projects/{project_id}/analysts")
def add_analysts(project_id: int, names_csv: str = Form(...), sub_project_id: Optional[int] = Form(None), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    created = []
    for raw in names_csv.splitlines():
        name = raw.strip()
        if not name:
            continue
        analyst = Analyst(project_id=project_id, sub_project_id=subproject.id, name=name)
        db.add(analyst)
        created.append(name)
    db.commit()
    return {"created": created, "sub_project_id": subproject.id}


@app.delete("/api/analysts/{analyst_id}")
def delete_analyst(analyst_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    analyst = db.get(Analyst, analyst_id)
    if not analyst:
        raise HTTPException(status_code=404, detail="Analyst not found")
    db.delete(analyst)
    db.commit()
    return {"deleted": analyst_id}


@app.get("/api/projects/{project_id}/countries")
def list_countries(project_id: int, sub_project_id: Optional[int] = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    plans = db.scalars(select(CountryPlan).where(CountryPlan.project_id == project.id, CountryPlan.sub_project_id == subproject.id).order_by(CountryPlan.country_code.asc(), CountryPlan.id.asc())).all()
    return [country_to_dict(c) for c in plans]


@app.post("/api/projects/{project_id}/countries")
def add_country_plan(project_id: int, data: CountryPlanIn, sub_project_id: Optional[int] = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    if data.total_profiles <= 0:
        raise HTTPException(status_code=400, detail="Total profiles must be greater than 0")
    if not str(data.country_code or '').strip():
        raise HTTPException(status_code=400, detail="Country is required")
    analyst_ids_csv = ",".join(str(x) for x in data.analyst_ids)
    country_code = str(data.country_code or '').strip().upper()
    state_name = normalize_location_value(data.state_name)
    city_name = normalize_location_value(data.city_name)
    if state_name == "All":
        city_name = "All"
    existing = db.scalar(select(CountryPlan).where(
        CountryPlan.project_id == project_id,
        CountryPlan.sub_project_id == subproject.id,
        CountryPlan.country_code == country_code,
        CountryPlan.state_name == state_name,
        CountryPlan.city_name == city_name,
    ))
    if existing:
        existing.total_profiles = data.total_profiles
        existing.analyst_ids_csv = analyst_ids_csv
        db.commit()
        return country_to_dict(existing)
    plan = CountryPlan(
        project_id=project_id,
        sub_project_id=subproject.id,
        country_code=country_code,
        state_name=state_name,
        city_name=city_name,
        total_profiles=data.total_profiles,
        analyst_ids_csv=analyst_ids_csv,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return country_to_dict(plan)


@app.delete("/api/countries/{country_plan_id}")
def delete_country_plan(country_plan_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    plan = db.get(CountryPlan, country_plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Country plan not found")
    db.delete(plan)
    db.commit()
    return {"deleted": country_plan_id}


@app.post("/api/projects/{project_id}/proxies/upload")
async def upload_proxies(project_id: int, file: UploadFile = File(...), replace_existing: bool = Form(False), sub_project_id: Optional[int] = Form(None), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    if not file or not file.filename:
        raise HTTPException(status_code=400, detail="No file received")
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File must be UTF-8 CSV text")

    lines = [line.strip() for line in decoded.splitlines() if line.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="No proxy rows found")

    parse_mode = "csv"
    headers = []
    rows = []
    first_line = lines[0]
    if "," not in first_line and ("://" in first_line or first_line.count(":") >= 2):
        parse_mode = "raw_lines"
    else:
        reader = csv.DictReader(io.StringIO(decoded))
        headers = [str(h).strip() for h in (reader.fieldnames or []) if h is not None]
        rows = list(reader)
        if not headers or (len(headers) == 1 and ("://" in headers[0] or headers[0].count(":") >= 2)):
            parse_mode = "raw_lines"
        else:
            required_any = [{"proxy_host", "host", "proxy", "proxy_string", "raw_proxy", "endpoint", "address"}, {"proxy_port", "port"}]
            normalized_headers = {h.lower() for h in headers}
            has_raw_proxy_column = bool({"proxy", "proxy_string", "raw_proxy", "endpoint", "address"} & normalized_headers)
            if not has_raw_proxy_column:
                missing_groups = [sorted(group)[0] for group in required_any if not (group & normalized_headers)]
                if missing_groups:
                    raise HTTPException(status_code=400, detail=f"CSV is missing required columns: {', '.join(missing_groups)}")
            if not rows:
                raise HTTPException(status_code=400, detail="No CSV rows found")
    try:
        if replace_existing:
            for proxy_obj in db.scalars(select(ProxyRecord).where(ProxyRecord.project_id == project.id, ProxyRecord.sub_project_id == subproject.id)).all():
                db.delete(proxy_obj)
            db.flush()
        created = 0
        errors = []
        if parse_mode == "raw_lines":
            for idx, line in enumerate(lines, start=1):
                try:
                    parsed = parse_proxy_line(line)
                    db.add(ProxyRecord(project_id=project_id, sub_project_id=subproject.id, **parsed))
                    created += 1
                except Exception as exc:
                    errors.append({"row": idx, "error": str(exc)})
        else:
            for idx, row in enumerate(rows, start=2):
                try:
                    parsed = parse_proxy_row(row)
                    db.add(ProxyRecord(project_id=project_id, sub_project_id=subproject.id, **parsed))
                    created += 1
                except Exception as exc:
                    errors.append({"row": idx, "error": str(exc)})
        db.commit()
        return {"created": created, "errors": errors, "headers": headers, "filename": file.filename, "parse_mode": parse_mode, "sub_project_id": subproject.id}
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Proxy upload failed on server: {exc}")


@app.get("/api/projects/{project_id}/proxies")
def list_proxies(project_id: int, sub_project_id: Optional[int] = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    proxies = db.scalars(select(ProxyRecord).where(ProxyRecord.project_id == project.id, ProxyRecord.sub_project_id == subproject.id).order_by(ProxyRecord.id.asc())).all()
    return [{
        "id": proxy_obj.id,
        "project_id": proxy_obj.project_id,
        "sub_project_id": proxy_obj.sub_project_id,
        "provider": proxy_obj.provider,
        "country_code": proxy_obj.country_code,
        "state_name": normalize_location_value(proxy_obj.state_name),
        "city_name": normalize_location_value(proxy_obj.city_name),
        "proxy_kind": proxy_obj.proxy_kind,
        "proxy_type": proxy_obj.proxy_type,
        "proxy_soft": proxy_obj.proxy_soft,
        "ipchecker": proxy_obj.ipchecker,
        "proxy_identity": proxy_identity_key(proxy_obj.proxy_host, proxy_obj.proxy_port, proxy_obj.proxy_username),
        "assigned": bool(proxy_obj.assigned),
        "assignment_status": str(getattr(proxy_obj, "assignment_status", "") or "free"),
        "assigned_profile_name": getattr(proxy_obj, "assigned_profile_name", None),
        "assigned_job_id": getattr(proxy_obj, "assigned_job_id", None),
        "assigned_adspower_profile_id": getattr(proxy_obj, "assigned_adspower_profile_id", None),
        "proxy": proxy_to_string(proxy_obj),
    } for proxy_obj in proxies]


@app.get("/api/projects/{project_id}/review")
def get_review(project_id: int, sub_project_id: Optional[int] = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return build_review(project, db, sub_project_id)


@app.post("/api/projects/{project_id}/create-jobs")
def create_jobs(project_id: int, sub_project_id: Optional[int] = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    review = build_review(project, db, subproject.id)
    if not review["profile_rows"]:
        raise HTTPException(status_code=400, detail="No remaining profiles need to be created for this sub-project. Its current requirement is already satisfied.")
    unmapped = [row for row in review["profile_rows"] if row["proxy"] == "UNMAPPED"]
    if unmapped:
        preview = "; ".join(f"{row['profile_name']}: {row['proxy_reason']}" for row in unmapped[:5])
        raise HTTPException(status_code=400, detail=f"Cannot create jobs until every new profile has a matching proxy. {preview}")
    for existing in db.scalars(select(ProvisionJob).where(ProvisionJob.project_id == project.id, ProvisionJob.sub_project_id == subproject.id)).all():
        if existing.status in {"pending", "running", "unverified", "cleanup_pending", "manual_review", "location_review"}:
            raise HTTPException(status_code=400, detail="There are already pending or running jobs for this sub-project")

    created = 0
    for row in review["profile_rows"]:
        proxy_record_id = row.get("proxy_record_id")
        if not proxy_record_id:
            raise HTTPException(status_code=400, detail=f"Profile {row['profile_name']} is missing a proxy lock target")
        proxy_obj = db.get(ProxyRecord, proxy_record_id)
        if not proxy_obj:
            raise HTTPException(status_code=400, detail=f"Proxy record {proxy_record_id} was not found")
        current_status = str(getattr(proxy_obj, "assignment_status", "") or "free").strip().lower()
        if bool(proxy_obj.assigned) or current_status in {"reserved", "assigned"}:
            raise HTTPException(status_code=400, detail=f"Proxy {proxy_to_string(proxy_obj)} is already locked to another profile under this parent project")

        job = ProvisionJob(
            project_id=project.id,
            sub_project_id=subproject.id,
            connector_name=project.connector_name,
            profile_name=row["profile_name"],
            analyst_name=row["analyst"],
            country_code=row["country"],
            state_name=row.get("state_name"),
            city_name=row.get("city_name"),
            device_type=row["device_type"],
            os_type=row["os_type"],
            proxy_record_id=proxy_record_id,
            profile_signature=row.get("profile_signature"),
            duplicate_risk_json=json.dumps(row.get("risk_flags") or []),
            status="pending",
            payload_json=json.dumps(row["payload"]),
            updated_at=utcnow(),
        )
        db.add(job)
        db.flush()

        proxy_obj.assigned = True
        proxy_obj.assignment_status = "reserved"
        proxy_obj.assigned_profile_name = row["profile_name"]
        proxy_obj.assigned_job_id = job.id
        proxy_obj.assigned_at = utcnow()
        proxy_obj.assigned_adspower_profile_id = None
        created += 1

    db.commit()
    return {"created_jobs": created, "locked_proxies": created, "sub_project_id": subproject.id}


@app.post("/api/projects/{project_id}/proxy-locks/release-all")
def release_proxy_locks(project_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if any(job.status in {"pending", "running", "unverified", "cleanup_pending", "manual_review", "location_review"} for job in project.jobs):
        raise HTTPException(status_code=400, detail="Cannot release proxy locks while jobs are pending or running anywhere in the parent project")

    if any(job.status == 'cancelled' for job in project.jobs):
        raise HTTPException(status_code=409, detail='Cancelled profile/proxy reservations require reconciliation; bulk release disabled for this Master')
    released = 0
    for proxy_obj in project.proxies:
        current_status = str(getattr(proxy_obj, "assignment_status", "") or "free").strip().lower()
        if bool(proxy_obj.assigned) or current_status in {"reserved", "assigned"} or getattr(proxy_obj, "assigned_profile_name", None) or getattr(proxy_obj, "assigned_job_id", None) or getattr(proxy_obj, "assigned_adspower_profile_id", None):
            proxy_obj.assigned = False
            proxy_obj.assignment_status = "free"
            proxy_obj.assigned_profile_name = None
            proxy_obj.assigned_job_id = None
            proxy_obj.assigned_at = None
            proxy_obj.assigned_adspower_profile_id = None
            released += 1
    db.commit()
    return {"released_proxies": released}


@app.get("/api/projects/{project_id}/jobs")
def list_jobs(project_id: int, sub_project_id: Optional[int] = None, limit: int = 100, offset: int = 0, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    subproject = resolve_subproject(project, db, sub_project_id)
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    scope = (ProvisionJob.project_id == project.id, ProvisionJob.sub_project_id == subproject.id)
    counts = dict(db.execute(select(ProvisionJob.status, func.count()).where(*scope).group_by(ProvisionJob.status)).all())
    total = sum(counts.values())
    pending, running, completed, failed = (counts.get(k, 0) for k in ['pending','running','completed','failed'])
    held = sum(counts.get(k, 0) for k in ['unverified','manual_review','location_review','cleanup_pending'])
    jobs = db.scalars(select(ProvisionJob).where(*scope).order_by(ProvisionJob.id.desc()).offset(offset).limit(limit)).all()
    recent_completed = db.scalars(select(ProvisionJob).where(*scope, ProvisionJob.status == 'completed').order_by(ProvisionJob.id.desc()).limit(100)).all()
    durations = []
    for j in recent_completed:
        if j.status == "completed":
            try:
                durations.append(max((j.updated_at - j.created_at).total_seconds(), 1))
            except Exception:
                durations.append(5)
    avg_duration = round(sum(durations) / len(durations), 1) if durations else 8
    eta_seconds = int((pending + running) * avg_duration) if (pending + running) else 0
    return {
        "summary": {
            "total": total,
            "pending": pending,
            "running": running,
            "held": held,
            "completed": completed,
            "failed": failed,
            "cancelled": counts.get('cancelled',0),
            "eta_seconds": eta_seconds,
            "average_seconds_per_profile": avg_duration,
        },
        "pagination": {"limit": limit, "offset": offset, "total": total, "has_more": offset + len(jobs) < total},
        "jobs": [{
            "id": j.id,
            "project_id": j.project_id,
            "sub_project_id": j.sub_project_id,
            "profile_name": j.profile_name,
            "analyst_name": j.analyst_name,
            "country_code": j.country_code,
            "state_name": normalize_location_value(getattr(j, 'state_name', None)),
            "city_name": normalize_location_value(getattr(j, 'city_name', None)),
            "device_type": j.device_type,
            "os_type": j.os_type,
            "proxy_record_id": getattr(j, 'proxy_record_id', None),
            "adspower_profile_id": getattr(j, 'adspower_profile_id', None),
            "resolved_public_ip": getattr(j, 'resolved_public_ip', None),
            "resolved_ip_country": getattr(j, 'resolved_ip_country', None),
            "resolved_ip_region": getattr(j, 'resolved_ip_region', None),
            "resolved_ip_city": getattr(j, 'resolved_ip_city', None),
            "outside_ip_checked_at": j.outside_ip_checked_at.isoformat() if getattr(j, 'outside_ip_checked_at', None) else None,
            "ip_uniqueness_status": getattr(j, 'ip_uniqueness_status', None),
            "duplicate_public_ip_job_id": getattr(j, 'duplicate_public_ip_job_id', None),
            "duplicate_public_ip_profile_id": getattr(j, 'duplicate_public_ip_profile_id', None),
            "duplicate_public_ip_profile_name": getattr(j, 'duplicate_public_ip_profile_name', None),
            "duplicate_risk": safe_json_loads(getattr(j, 'duplicate_risk_json', None), []),
            "status": j.status,
            "created_at": j.created_at.isoformat() if j.created_at else None,
            "updated_at": j.updated_at.isoformat() if j.updated_at else None,
            "result_json": json.loads(j.result_json) if j.result_json else None,
        } for j in jobs]
    }


def serialize_connector(c: ConnectorHeartbeat) -> Dict:
    try:
        extension_categories = json.loads(c.extension_categories_json) if c.extension_categories_json else []
    except Exception:
        extension_categories = []
    last_seen = ensure_aware_utc(c.last_seen)
    category_synced_at = ensure_aware_utc(c.category_synced_at)
    age_seconds = None
    if last_seen:
        age_seconds = max(0.0, (utcnow() - last_seen).total_seconds())
    return {
        "name": c.name,
        "host_os": c.host_os,
        "last_seen": last_seen.isoformat() if last_seen else None,
        "category_synced_at": category_synced_at.isoformat() if category_synced_at else None,
        "extension_categories": extension_categories,
        "online": bool(age_seconds is not None and age_seconds <= CONNECTOR_STALE_SECONDS),
        "age_seconds": age_seconds,
        "stale_threshold_seconds": CONNECTOR_STALE_SECONDS,
        "diagnostics": safe_json_loads(c.diagnostics_json, {}),
        "monitor_received_at": ensure_aware_utc(c.monitor_received_at).isoformat() if c.monitor_received_at else None,
    }


@app.get("/api/connectors")
def list_connectors(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    connectors = db.scalars(select(ConnectorHeartbeat).order_by(ConnectorHeartbeat.name.asc())).all()
    return [serialize_connector(c) for c in connectors]


@app.get("/api/connectors/debug")
def debug_connectors(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    connectors = db.scalars(select(ConnectorHeartbeat).order_by(ConnectorHeartbeat.name.asc())).all()
    return {
        "server_time": utcnow().isoformat(),
        "count": len(connectors),
        "connectors": [serialize_connector(c) for c in connectors],
    }


class MonitorIn(BaseModel):
    name: str
    host_os: str
    release: str = "unknown"
    stage: str = "starting"
    stage_started_at: Optional[str] = None
    job_id: Optional[int] = None
    last_fetch_at: Optional[str] = None
    last_fetch_result: str = "not_checked"
    event_code: str = "STARTING"
    event_at: Optional[str] = None
    adsp_check_at: Optional[str] = None
    adsp_state: str = "not_checked"
    failure_code: Optional[str] = None
    failure_step: Optional[str] = None
    retry_count: Optional[int] = None
    last_error_at: Optional[str] = None
    next_retry_at: Optional[str] = None
    last_progress_at: Optional[str] = None


@app.post("/api/connector/monitor")
def connector_monitor(data: MonitorIn, request: Request, db: Session = Depends(get_db)):
    require_connector_token(request)
    if len(data.name) > 255:
        raise HTTPException(status_code=400, detail="Connector name too long")
    c = db.scalar(select(ConnectorHeartbeat).where(ConnectorHeartbeat.name == data.name))
    if not c:
        c = ConnectorHeartbeat(name=data.name, host_os=data.host_os)
        db.add(c)
    now = utcnow()
    c.host_os = data.host_os
    c.last_seen = now
    c.monitor_received_at = now
    # Whitelist and bound non-secret diagnostic values. Never accept arbitrary logs/payloads.
    fields = ["release", "stage", "stage_started_at", "job_id", "last_fetch_at",
              "last_fetch_result", "event_code", "event_at", "adsp_check_at", "adsp_state",
              "failure_code", "failure_step", "retry_count", "last_error_at", "next_retry_at", "last_progress_at"]
    values = {key: getattr(data, key) for key in fields}
    values = {key: (value[:100] if isinstance(value, str) else value) for key, value in values.items()}
    pending_counts = db.execute(select(ProvisionJob.connector_name, func.count()).where(ProvisionJob.status == 'pending').group_by(ProvisionJob.connector_name)).all()
    values['pending_total'] = sum(count for name, count in pending_counts)
    values['eligible_pending'] = sum(count for name, count in pending_counts if name is None or name == data.name)
    values['other_assignments'] = {name:count for name,count in pending_counts if name and name != data.name}
    values['held_jobs'] = db.scalars(select(ProvisionJob.id).where(
        ProvisionJob.connector_name == data.name,
        ProvisionJob.status.in_(['unverified','manual_review','location_review','cleanup_pending'])
    ).order_by(ProvisionJob.id).limit(100)).all()
    # Read safe failure details only from connector-controlled, code-generated fields.
    if data.job_id:
        active = db.get(ProvisionJob, data.job_id)
        if active and active.connector_name == data.name:
            check = extract_outside_ip_check(safe_json_loads(active.result_json, {}))
            for key in ['failure_code','failure_step','retry_count','last_error_at','next_retry_at','last_progress_at']:
                value = check.get(key)
                if isinstance(value, (str,int,float)):
                    if not values.get(key):
                        values[key] = value[:160] if isinstance(value,str) else value
    c.diagnostics_json = json.dumps(values)
    db.commit()
    return {"ok": True, "checked_at": now.isoformat(), "eligible_pending": values["eligible_pending"]}


@app.post("/api/connector/heartbeat")
def connector_heartbeat(data: ConnectorIn, request: Request, db: Session = Depends(get_db)):
    require_connector_token(request)
    connector = db.scalar(select(ConnectorHeartbeat).where(ConnectorHeartbeat.name == data.name))
    if not connector:
        connector = ConnectorHeartbeat(name=data.name, host_os=data.host_os, last_seen=utcnow())
        db.add(connector)
    else:
        connector.host_os = data.host_os
        connector.last_seen = utcnow()
    if data.extension_categories is not None:
        connector.extension_categories_json = json.dumps(data.extension_categories)
        connector.category_synced_at = utcnow()
    db.commit()
    return {"ok": True, "saved_categories": len(data.extension_categories or []), "name": data.name}


def connector_transaction_lock(db: Session, project_id: Optional[int] = None):
    # Serialize claims on SQLite; serialize IP admission per master on PostgreSQL.
    if engine.dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    elif project_id is not None:
        db.execute(select(Project).where(Project.id == project_id).with_for_update()).scalar_one()


def assert_claim(job, token):
    if not job.claim_token or token != job.claim_token:
        raise HTTPException(status_code=409, detail="Connector claim does not match this job")


class ExecutionControl(Base):
    __tablename__ = 'execution_control'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    audit_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
ExecutionControl.__table__.create(bind=engine, checkfirst=True)


def require_admin(user):
    if user.role != 'admin':
        raise HTTPException(status_code=403, detail='Administrator access required')


def execution_paused(db):
    row = db.get(ExecutionControl, 1)
    return bool(row and row.paused)


CANCEL_STATES = {'pending','running','unverified','cleanup_pending','manual_review','location_review'}


@app.get('/admin/cancel-jobs', response_class=HTMLResponse)
def cancel_jobs_page(request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_admin(user)
    counts = dict(db.execute(select(ProvisionJob.status,func.count()).where(ProvisionJob.status.in_(CANCEL_STATES)).group_by(ProvisionJob.status)).all())
    token = serializer.dumps({'action':'cancel_all_unfinished','user':user.id,'issued':utcnow().timestamp(),'counts':counts,'nonce':secrets.token_hex(16)})
    from html import escape
    return HTMLResponse('<h1>Cancel unfinished portal jobs</h1><p>Administrator: '+escape(user.username)+'</p><pre>'+escape(json.dumps(counts,indent=2))+ '</pre><p>AdsPower profiles/browsers will NOT be deleted or closed. All proxy locks are retained conservatively. Completed/failed jobs remain unchanged. Job processing stays paused after cancellation. Stop ALL connectors before proceeding.</p><form method="post"><input type="hidden" name="token" value="'+escape(token,quote=True)+'"><label><input type="checkbox" name="stopped" value="yes" required>All connectors are stopped and the production database is backed up</label><p>Type CANCEL UNFINISHED JOBS</p><input name="confirmation" required><button>Cancel unfinished jobs and pause processing</button></form>')


@app.post('/admin/cancel-jobs', response_class=HTMLResponse)
async def cancel_jobs_apply(request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_admin(user)
    form = await request.form()
    try:
        signed = serializer.loads(str(form.get('token','')))
    except BadSignature:
        raise HTTPException(status_code=400,detail='Invalid confirmation; reload preview')
    if signed.get('action') != 'cancel_all_unfinished' or signed.get('user') != user.id or not 0 <= utcnow().timestamp()-signed.get('issued',0) <= 600:
        raise HTTPException(status_code=400,detail='Confirmation expired; reload preview')
    if form.get('stopped') != 'yes' or form.get('confirmation') != 'CANCEL UNFINISHED JOBS':
        raise HTTPException(status_code=400,detail='Confirm connectors stopped and type exact confirmation')
    if engine.dialect.name == 'sqlite':
        connector_transaction_lock(db)
    else:
        # All operations that can change job ownership must be quiesced by operator.
        db.execute(text('LOCK TABLE provision_jobs IN EXCLUSIVE MODE'))
    current = dict(db.execute(select(ProvisionJob.status,func.count()).where(ProvisionJob.status.in_(CANCEL_STATES)).group_by(ProvisionJob.status)).all())
    if current != signed['counts']:
        raise HTTPException(status_code=409,detail='Queue changed since preview. Stop connectors and reload preview.')
    control=db.get(ExecutionControl,1)
    if not control:
        control=ExecutionControl(id=1,paused=True);db.add(control)
    control.paused=True
    audit=[]
    for job in db.scalars(select(ProvisionJob).where(ProvisionJob.status.in_(CANCEL_STATES))).all():
        old=job.status
        # Preserve original result and claim token for audit and cancellation acknowledgement.
        result=safe_json_loads(job.result_json,{})
        if not isinstance(result,dict):result={'previous_result':result}
        result['cancellation']={'previous_status':old,'at':utcnow().isoformat(),'by_user_id':user.id,'profile_action':'retained','proxy_action':'retained_locked'}
        job.result_json=json.dumps(result)
        job.status='cancelled'
        job.updated_at=utcnow()
        if job.proxy_record_id:
            proxy=db.get(ProxyRecord,job.proxy_record_id)
            if proxy:
                proxy.assigned=True
                proxy.assignment_status='reserved'
        audit.append(job.id)
    control.audit_json=json.dumps({'cancelled_ids':audit,'counts':current,'by_user_id':user.id,'at':utcnow().isoformat()})
    db.commit()
    return HTMLResponse('<h1>Cancellation complete</h1><p>Cancelled '+str(len(audit))+' unfinished jobs. Processing is PAUSED. AdsPower profiles and all proxy locks retained. No browser was closed.</p><p>Update every connector before considering resume. Do not clear connector/state. New test work requires unused proxy inventory.</p><a href="/">Return to portal</a>')


@app.get('/api/connector/jobs/{job_id}/permission')
def connector_job_permission(job_id: int, request: Request, db: Session = Depends(get_db)):
    require_connector_token(request)
    job=db.get(ProvisionJob,job_id)
    if not job:
        raise HTTPException(status_code=404,detail='Job not found; reconcile before proceeding')
    assert_claim(job,request.headers.get('x-job-claim'))
    return {'status':job.status,'paused':execution_paused(db)}


@app.get('/admin/resume-jobs', response_class=HTMLResponse)
def resume_page(request:Request,user:User=Depends(get_current_user)):
    require_admin(user)
    token=serializer.dumps({'action':'resume','user':user.id,'issued':utcnow().timestamp()})
    return HTMLResponse('<h1>Resume NEW job execution</h1><p>This does NOT uncancel jobs or fix AdsPower errors. Confirm every connector is updated to v4.1. Cancelled profiles/proxies remain reserved.</p><form method="post"><input type="hidden" name="token" value="'+token+'"><label><input type="checkbox" name="updated" value="yes" required>Every connector is updated</label><p>Type RESUME NEW JOBS</p><input name="confirmation" required><button>Resume new jobs</button></form>')


@app.post('/admin/resume-jobs',response_class=HTMLResponse)
async def resume_apply(request:Request,db:Session=Depends(get_db),user:User=Depends(get_current_user)):
    require_admin(user)
    form=await request.form()
    try: signed=serializer.loads(str(form.get('token','')))
    except BadSignature: raise HTTPException(status_code=400,detail='Invalid confirmation')
    if signed.get('action')!='resume' or signed.get('user')!=user.id or not 0<=utcnow().timestamp()-signed.get('issued',0)<=600 or form.get('updated')!='yes' or form.get('confirmation')!='RESUME NEW JOBS':
        raise HTTPException(status_code=400,detail='Confirmation required')
    control=db.get(ExecutionControl,1)
    if control: control.paused=False
    db.commit()
    return HTMLResponse('<h1>New job execution enabled</h1><p>Cancelled jobs stay cancelled. Test with one NEW profile and an unused proxy first.</p><a href="/">Portal</a>')


@app.post("/api/connector/fetch-job")
def connector_fetch_job(data: ConnectorIn, request: Request, db: Session = Depends(get_db)):
    require_connector_token(request)
    if data.protocol_version < 2 or not data.claim_token:
        raise HTTPException(status_code=409, detail="Update connector to reliability-v2; old connectors cannot claim jobs")
    connector_transaction_lock(db)
    if execution_paused(db):
        return {"job": None, "paused": True}
    existing = db.scalar(select(ProvisionJob).where(ProvisionJob.claim_token == data.claim_token))
    if existing:
        if existing.status == 'cancelled':
            return {"job": None, "cancelled_job_id": existing.id}
        if existing.connector_name != data.name:
            raise HTTPException(status_code=409, detail="Claim belongs to another connector")
        return {"job": {"id": existing.id, "profile_name": existing.profile_name,
                        "payload": json.loads(existing.payload_json), "status": existing.status}}
    query = select(ProvisionJob).where(ProvisionJob.status == "pending",
        (ProvisionJob.connector_name == data.name) | ProvisionJob.connector_name.is_(None)
    ).order_by(ProvisionJob.created_at.asc(), ProvisionJob.id.asc())
    if engine.dialect.name != "sqlite":
        query = query.with_for_update(skip_locked=True)
    job = db.scalar(query)
    if not job:
        return {"job": None}
    job.status = "running"
    job.claim_token = data.claim_token
    job.connector_name = data.name
    job.updated_at = utcnow()
    db.commit()
    return {"job": {"id": job.id, "profile_name": job.profile_name,
                    "payload": json.loads(job.payload_json), "status": job.status}}


def geo_normalize(value):
    return "".join(c for c in unicodedata.normalize("NFKD", str(value or "")).casefold() if c.isalnum())


def location_assessment(job, country, region, city):
    country_key = geo_normalize(country)
    country_code = next((code for code, name in COUNTRY_NAME_MAP.items()
                         if country_key in {geo_normalize(code), geo_normalize(name)}), None)
    aliases = {"hongkongsar": "HK", "hongkongchina": "HK", "hongkongsarchina": "HK",
               "unitedstatesofamerica": "US", "usa": "US", "uk": "GB"}
    country_code = aliases.get(country_key, country_code)
    expected_code = str(job.country_code or "").upper()
    expected_region = normalize_location_value(job.state_name)
    # Compatibility only at comparison time; no rewriting legacy projects or inventory.
    if expected_code == "CN" and geo_normalize(expected_region) in {"hongkong", "hongkongsar"}:
        expected_code, expected_region = "HK", "All"
    if country_code != expected_code:
        return "country_unknown" if not country_code else "country_mismatch"
    for expected, actual, label in [(expected_region, region, "region"),
                                     (normalize_location_value(job.city_name), city, "city")]:
        if expected != "All" and (not actual or geo_normalize(expected) != geo_normalize(actual)):
            return label + ("_unknown" if not actual else "_mismatch")
    return "match"


@app.post("/api/connector/jobs/{job_id}/validate-outside-ip")
def connector_validate_outside_ip(job_id: int, data: OutsideIpValidationIn, request: Request, db: Session = Depends(get_db)):
    require_connector_token(request)
    if engine.dialect.name == "sqlite":
        connector_transaction_lock(db)
    else:
        master_id = db.scalar(select(ProvisionJob.project_id).where(ProvisionJob.id == job_id))
        if master_id is None:
            raise HTTPException(status_code=404, detail="Job not found")
        connector_transaction_lock(db, master_id)
    job = db.get(ProvisionJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    assert_claim(job, data.claim_token)
    if job.status in {"completed", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail="Job already finalized")

    resolved_public_ip = normalize_public_ip(data.resolved_public_ip)
    if not resolved_public_ip:
        raise HTTPException(status_code=400, detail="Resolved public IP is required")

    proxy_obj = db.get(ProxyRecord, job.proxy_record_id) if getattr(job, "proxy_record_id", None) else None
    if data.profile_id:
        job.adspower_profile_id = str(data.profile_id).strip()

    checked_at = utcnow()
    job.resolved_public_ip = resolved_public_ip
    job.resolved_ip_country = str(data.resolved_country or "").strip() or None
    job.resolved_ip_region = str(data.resolved_region or "").strip() or None
    job.resolved_ip_city = str(data.resolved_city or "").strip() or None
    job.outside_ip_checked_at = checked_at
    job.updated_at = checked_at

    if proxy_obj:
        proxy_obj.resolved_public_ip = resolved_public_ip
        proxy_obj.resolved_ip_country = job.resolved_ip_country
        proxy_obj.resolved_ip_region = job.resolved_ip_region
        proxy_obj.resolved_ip_city = job.resolved_ip_city
        proxy_obj.resolved_ip_checked_at = checked_at

    conflict = find_public_ip_conflict(db, job, resolved_public_ip)
    if conflict:
        job.ip_uniqueness_status = "duplicate"
        job.duplicate_public_ip_job_id = conflict.id
        job.duplicate_public_ip_profile_id = getattr(conflict, "adspower_profile_id", None)
        job.duplicate_public_ip_profile_name = conflict.profile_name
        if proxy_obj:
            proxy_obj.resolved_ip_status = "duplicate"
        db.commit()
        return {
            "ok": True,
            "unique": False,
            "resolved_public_ip": resolved_public_ip,
            "duplicate_of": {
                "job_id": conflict.id,
                "profile_name": conflict.profile_name,
                "adspower_profile_id": getattr(conflict, "adspower_profile_id", None),
                "sub_project_id": getattr(conflict, "sub_project_id", None),
            }
        }

    location_status = location_assessment(job, data.resolved_country, data.resolved_region, data.resolved_city)
    job.ip_uniqueness_status = "accepted" if location_status == "match" else "location_review"
    job.duplicate_public_ip_job_id = None
    job.duplicate_public_ip_profile_id = None
    job.duplicate_public_ip_profile_name = None
    if proxy_obj:
        proxy_obj.resolved_ip_status = "accepted"
    db.commit()
    return {
        "ok": True,
        "unique": True,
        "accepted": location_status == "match",
        "location_status": location_status,
        "resolved_public_ip": resolved_public_ip,
    }


@app.post("/api/connector/jobs/{job_id}/result")
def connector_job_result(job_id: int, data: JobResultIn, request: Request, db: Session = Depends(get_db)):
    require_connector_token(request)
    job = db.scalar(select(ProvisionJob).where(ProvisionJob.id == job_id).with_for_update())
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    assert_claim(job, data.result.get("claim_token"))
    allowed = {"completed", "failed", "unverified", "cleanup_pending", "manual_review", "location_review"}
    if data.status not in allowed:
        raise HTTPException(status_code=400, detail="Invalid job state")
    if job.status in {"completed", "failed", "cancelled"}:
        if job.status == data.status:
            return {"ok": True, "already_finalized": True}
        raise HTTPException(status_code=409, detail="Finalized job cannot change state")
    check = extract_outside_ip_check(data.result)
    if data.status == "completed" and (job.ip_uniqueness_status != "accepted" or not job.resolved_public_ip):
        raise HTTPException(status_code=409, detail="Browser IP and requested location must be accepted first")
    deletion = check.get("delete_result") or {}
    delete_ok = deletion.get("status_code") == 200 and isinstance(deletion.get("body"), dict) and deletion["body"].get("code") == 0
    profile_id = extract_adspower_profile_id(data.result) or job.adspower_profile_id
    if data.status == "failed" and (profile_id or check.get("status") == "duplicate_deleted") and not delete_ok:
        raise HTTPException(status_code=409, detail="Profile deletion not confirmed; keep proxy locked")
    job.status = data.status
    job.result_json = json.dumps(data.result)
    job.updated_at = utcnow()
    if profile_id:
        job.adspower_profile_id = profile_id
    proxy_obj = db.get(ProxyRecord, job.proxy_record_id) if job.proxy_record_id else None
    if data.status == "completed":
        job.ip_uniqueness_status = "confirmed"
    elif data.status == "failed":
        job.ip_uniqueness_status = "deleted_duplicate" if check.get("status") == "duplicate_deleted" else "create_failed"
    elif data.status != "cleanup_pending" or job.ip_uniqueness_status != "duplicate":
        job.ip_uniqueness_status = data.status
    if proxy_obj:
        proxy_obj.assigned = data.status != "failed"
        proxy_obj.assignment_status = "free" if data.status == "failed" else ("assigned" if data.status == "completed" else "reserved")
        proxy_obj.assigned_profile_name = None if data.status == "failed" else job.profile_name
        proxy_obj.assigned_job_id = None if data.status == "failed" else job.id
        proxy_obj.assigned_at = None if data.status == "failed" else utcnow()
        proxy_obj.assigned_adspower_profile_id = None if data.status == "failed" else profile_id
        proxy_obj.resolved_ip_status = job.ip_uniqueness_status
    db.commit()
    return {"ok": True, "status": job.status}

@app.get("/api/proxy-template.csv")
def download_proxy_template(user: User = Depends(get_current_user)):
    sample = "\n".join([
        "provider,country_code,state_name,city_name,proxy_kind,proxy_type,proxy_soft,ipchecker,proxy_host,proxy_port,proxy_username,proxy_password",
        "Decodo,US,Texas,Dallas,residential,https,other,ipapi,res-us.example.com,8000,user1,pass1",
        "IPBurger,IN,All,All,mobile,http,other,ip2location,mob-in.example.com,9000,user2,pass2",
    ])
    headers = {"Content-Disposition": 'attachment; filename="proxy_template_example.csv"'}
    return Response(content=sample + "\n", media_type="text/csv", headers=headers)


@app.get("/health")
def health():
    return {"status": "ok", "release": "stability-v4.2-geo", "time": utcnow().isoformat()}


# Additive cache tables only; existing jobs, profiles and locks are unchanged.
from app.geolocation import install_geolocation
install_geolocation(app, engine, SessionLocal, ProvisionJob, require_connector_token, assert_claim)
