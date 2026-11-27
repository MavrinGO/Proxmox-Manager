import asyncio, json, os, re, time, uuid
import subprocess, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlparse
import httpx
from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordRequestForm
from jose import jwt
from pydantic import BaseModel, Field
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select, inspect, text, func
from sqlalchemy.exc import IntegrityError
from .core import ALGORITHM, SECRET, SessionLocal, current_user, decrypt, encrypt, engine, pwd, require
from .models import ApplicationGroup, ApplicationLink, Base, Job, PermissionGroup, ProxmoxConfig, User, VMReservation, VMSSHCredential
from .worker import redis, run_playbook

Base.metadata.create_all(engine)
with engine.begin() as connection:
    columns = {column["name"] for column in inspect(connection).get_columns("jobs")}
    if "playbook" not in columns:
        connection.execute(text("ALTER TABLE jobs ADD COLUMN playbook TEXT"))
    if "encrypted_vars" not in columns:
        connection.execute(text("ALTER TABLE jobs ADD COLUMN encrypted_vars TEXT"))
    if "encrypted_ssh_key" not in {column["name"] for column in inspect(connection).get_columns("vm_ssh_credentials")}:
        connection.execute(text("ALTER TABLE vm_ssh_credentials ADD COLUMN encrypted_ssh_key TEXT"))
    if "encrypted_sudo_pass" not in {column["name"] for column in inspect(connection).get_columns("proxmox_config")}:
        connection.execute(text("ALTER TABLE proxmox_config ADD COLUMN encrypted_sudo_pass TEXT NOT NULL DEFAULT ''"))
    if "ssh_host" not in {column["name"] for column in inspect(connection).get_columns("proxmox_config")}:
        connection.execute(text("ALTER TABLE proxmox_config ADD COLUMN ssh_host VARCHAR(255) NOT NULL DEFAULT ''"))
    if "permission_group_id" not in {column["name"] for column in inspect(connection).get_columns("users")}:
        connection.execute(text("ALTER TABLE users ADD COLUMN permission_group_id INTEGER"))
    app_columns = {column["name"] for column in inspect(connection).get_columns("application_links")}
    if "open_count" not in app_columns: connection.execute(text("ALTER TABLE application_links ADD COLUMN open_count INTEGER NOT NULL DEFAULT 0"))
    if "last_opened_at" not in app_columns:
        timestamp_type = "TIMESTAMP WITH TIME ZONE" if engine.dialect.name == "postgresql" else "DATETIME"
        connection.execute(text(f"ALTER TABLE application_links ADD COLUMN last_opened_at {timestamp_type}"))
    if "position" not in app_columns:
        connection.execute(text("ALTER TABLE application_links ADD COLUMN position INTEGER NOT NULL DEFAULT 0"))
        existing_apps = connection.execute(text("SELECT id FROM application_links ORDER BY name, id")).all()
        for index, row in enumerate(existing_apps, start=1):
            connection.execute(text("UPDATE application_links SET position = :position WHERE id = :id"), {"position": index, "id": row.id})
    if engine.dialect.name == "postgresql":
        connection.execute(text("ALTER TABLE jobs ALTER COLUMN title TYPE TEXT"))
app = FastAPI(title="Proxmox Ubuntu Manager", version="1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
_release_cache = {"updated": 0.0, "data": None}

PERMISSION_LABELS = {
    "view_overview": "View overview dashboard",
    "view_vms": "View virtual machines",
    "manage_vms": "Start, stop, restart, delete and template VMs",
    "view_create": "Open VM creation",
    "manage_create": "Create virtual machines",
    "view_updates": "View updates",
    "manage_updates": "Run updates and manage guest SSH credentials",
    "view_ansible": "View Ansible playbooks and files",
    "edit_ansible": "Create, edit and manage Ansible and Bash files",
    "run_ansible": "Run Ansible playbooks",
    "view_scripts": "View Bash script runner",
    "run_scripts": "Run Bash scripts on VMs and Proxmox node",
    "view_history": "View task history and logs",
    "manage_history": "Cancel, retry and delete tasks",
    "view_apps": "View application catalog and overview shortcuts",
    "manage_apps": "Manage application catalog",
    "view_settings": "View settings",
    "manage_settings": "Change automation settings",
    "manage_node": "Shut down or reboot the Proxmox node",
}
DEFAULT_GROUP_PERMISSIONS = {
    "Оператор": {key: key not in {"view_settings", "manage_settings"} for key in PERMISSION_LABELS},
    "Просмотр": {key: key in {"view_overview", "view_vms", "view_updates", "view_history", "view_apps"} for key in PERMISSION_LABELS},
}
with SessionLocal() as db:
    default_group_ids = {}
    for group_name, permissions in DEFAULT_GROUP_PERMISSIONS.items():
        group = db.scalar(select(PermissionGroup).where(PermissionGroup.name == group_name))
        if not group:
            group = PermissionGroup(name=group_name, permissions=json.dumps(permissions, ensure_ascii=False))
            db.add(group); db.flush()
        else:
            try: stored_permissions = json.loads(group.permissions or "{}")
            except (TypeError, ValueError): stored_permissions = {}
            merged_permissions = {key: stored_permissions.get(key, value) for key, value in permissions.items()}
            if merged_permissions != stored_permissions:
                group.permissions = json.dumps(merged_permissions, ensure_ascii=False)
        default_group_ids[group_name] = group.id
    for legacy_user in db.scalars(select(User).where(User.role.in_(("viewer", "operator")))):
        if not legacy_user.permission_group_id:
            legacy_user.permission_group_id = default_group_ids["Просмотр" if legacy_user.role == "viewer" else "Оператор"]
    db.commit()

@app.get("/api/releases")
def releases(user=Depends(require("perm:view_updates"))):
    if _release_cache["data"] and time.time() - _release_cache["updated"] < 3600:
        return _release_cache["data"]
    data = {"ubuntu_latest": "26.10", "ubuntu_lts": "26.04.1", "proxmox_latest": "9.2", "debian_latest": "13.8", "checked_at": datetime.now(timezone.utc).isoformat()}
    try:
        response = httpx.get("https://changelogs.ubuntu.com/meta-release", timeout=4, follow_redirects=True)
        response.raise_for_status()
        versions = re.findall(r"(?m)^Version:\s*([0-9]+(?:\.[0-9]+){1,2})\s*$", response.text)
        if versions:
            data["ubuntu_latest"] = versions[-1]
    except httpx.HTTPError: pass
    try:
        response = httpx.get("https://changelogs.ubuntu.com/meta-release-lts", timeout=4, follow_redirects=True)
        response.raise_for_status()
        versions = re.findall(r"(?m)^Version:\s*([0-9]+(?:\.[0-9]+){1,2})\s*$", response.text)
        if versions:
            data["ubuntu_lts"] = versions[-1]
    except httpx.HTTPError: pass
    try:
        response = httpx.get("https://deb.debian.org/debian/README.html", timeout=4, follow_redirects=True)
        response.raise_for_status()
        versions = re.findall(r"Debian\s+([0-9]+\.[0-9]+),\s+or\s+trixie", response.text, re.IGNORECASE)
        if versions: data["debian_latest"] = versions[-1]
    except httpx.HTTPError: pass
    try:
        response = httpx.get("https://www.proxmox.com/en/downloads", timeout=4, follow_redirects=True)
        response.raise_for_status()
        versions = re.findall(r"Proxmox\s+VE\s+([0-9]+\.[0-9]+)(?:\s|<)", response.text, re.IGNORECASE)
        if versions:
            data["proxmox_latest"] = versions[0]
    except httpx.HTTPError: pass
    _release_cache.update(updated=time.time(), data=data)
    return data

APPLICATION_ICONS = {"Globe", "Server", "Network", "Database", "GitBranch", "Code2", "Box", "Cloud", "Monitor", "Shield", "Terminal", "Workflow", "Activity", "Archive", "AtSign", "BriefcaseBusiness", "Cable", "ChartNoAxesCombined", "Cpu", "FileCode2", "Folder", "Gauge", "HardDrive", "House", "KeyRound", "LifeBuoy", "Mail", "MessageCircle", "Package", "Radio", "Router", "Search", "Settings", "ShoppingBag", "Smartphone", "Wrench"}

class ApplicationInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=8, max_length=2048)
    comment: str = Field(default="", max_length=1000)
    icon: str = Field(default="Globe", max_length=350000)
    group_id: Optional[int] = None
    position: Optional[int] = Field(default=None, ge=1)

class ApplicationGroupInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)

class ApplicationPositionInput(BaseModel):
    position: int = Field(ge=1)
    swap: bool = False

def validate_application(body: ApplicationInput):
    parsed = urlparse(body.url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "Application URL must start with http:// or https://")
    if body.icon not in APPLICATION_ICONS and not re.fullmatch(r"data:image/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/=]+", body.icon):
        raise HTTPException(400, "Choose a built-in icon or upload a PNG, JPEG, WEBP or GIF image")

def move_application(db, row: ApplicationLink, requested_position: int):
    max_position = db.scalar(select(func.max(ApplicationLink.position))) or 1
    target = max(1, min(int(requested_position), int(max_position)))
    current = int(row.position or 1)
    if target < current:
        db.query(ApplicationLink).filter(ApplicationLink.id != row.id, ApplicationLink.position >= target, ApplicationLink.position < current).update({ApplicationLink.position: ApplicationLink.position + 1}, synchronize_session=False)
    elif target > current:
        db.query(ApplicationLink).filter(ApplicationLink.id != row.id, ApplicationLink.position > current, ApplicationLink.position <= target).update({ApplicationLink.position: ApplicationLink.position - 1}, synchronize_session=False)
    row.position = target

@app.get("/api/applications")
def list_applications(user=Depends(require("perm:view_apps"))):
    with SessionLocal() as db:
        groups = db.scalars(select(ApplicationGroup).order_by(ApplicationGroup.name)).all()
        apps = db.scalars(select(ApplicationLink).order_by(ApplicationLink.position, ApplicationLink.id)).all()
        return {"groups": [{"id": g.id, "name": g.name} for g in groups], "applications": [{"id": a.id, "name": a.name, "url": a.url, "comment": a.comment, "icon": a.icon, "group_id": a.group_id, "position": a.position, "open_count": a.open_count or 0, "last_opened_at": a.last_opened_at.isoformat() if a.last_opened_at else None} for a in apps]}

@app.post("/api/applications/{application_id}/open")
def record_application_open(application_id: int, user=Depends(require("perm:view_apps"))):
    with SessionLocal() as db:
        row = db.get(ApplicationLink, application_id)
        if not row: raise HTTPException(404, "Application not found")
        row.open_count = (row.open_count or 0) + 1
        row.last_opened_at = datetime.now(timezone.utc)
        db.commit()
    return {"ok": True}

@app.post("/api/applications/groups")
def create_application_group(body: ApplicationGroupInput, user=Depends(require("perm:manage_apps"))):
    name = body.name.strip()
    if not name: raise HTTPException(400, "Group name cannot be empty")
    with SessionLocal() as db:
        row = ApplicationGroup(name=name)
        db.add(row)
        try: db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "A group with this name already exists")
        db.refresh(row)
        return {"id": row.id, "name": row.name}

@app.delete("/api/applications/groups/{group_id}")
def delete_application_group(group_id: int, user=Depends(require("perm:manage_apps"))):
    with SessionLocal() as db:
        row = db.get(ApplicationGroup, group_id)
        if not row: raise HTTPException(404, "Group not found")
        db.query(ApplicationLink).filter(ApplicationLink.group_id == group_id).update({ApplicationLink.group_id: None})
        db.delete(row)
        db.commit()
    return {"ok": True}

@app.post("/api/applications")
def create_application(body: ApplicationInput, user=Depends(require("perm:manage_apps"))):
    validate_application(body)
    with SessionLocal() as db:
        if body.group_id is not None and not db.get(ApplicationGroup, body.group_id): raise HTTPException(404, "Group not found")
        max_position = db.scalar(select(func.max(ApplicationLink.position))) or 0
        position = min(body.position or int(max_position) + 1, int(max_position) + 1)
        db.query(ApplicationLink).filter(ApplicationLink.position >= position).update({ApplicationLink.position: ApplicationLink.position + 1}, synchronize_session=False)
        row = ApplicationLink(name=body.name.strip(), url=body.url.strip(), comment=body.comment.strip(), icon=body.icon, group_id=body.group_id, position=position)
        db.add(row); db.commit(); db.refresh(row)
        return {"id": row.id}

@app.put("/api/applications/{application_id}")
def update_application(application_id: int, body: ApplicationInput, user=Depends(require("perm:manage_apps"))):
    validate_application(body)
    with SessionLocal() as db:
        row = db.get(ApplicationLink, application_id)
        if not row: raise HTTPException(404, "Application not found")
        if body.group_id is not None and not db.get(ApplicationGroup, body.group_id): raise HTTPException(404, "Group not found")
        row.name, row.url, row.comment, row.icon, row.group_id = body.name.strip(), body.url.strip(), body.comment.strip(), body.icon, body.group_id
        if body.position is not None and body.position != row.position:
            move_application(db, row, body.position)
        db.commit()
    return {"ok": True}

@app.patch("/api/applications/{application_id}/position")
def set_application_position(application_id: int, body: ApplicationPositionInput, user=Depends(require("perm:manage_apps"))):
    with SessionLocal() as db:
        row = db.get(ApplicationLink, application_id)
        if not row: raise HTTPException(404, "Application not found")
        if body.swap:
            target = db.scalar(select(ApplicationLink).where(ApplicationLink.position == body.position, ApplicationLink.id != row.id))
            if target:
                target.position, row.position = row.position, target.position
            else:
                row.position = body.position
        else:
            move_application(db, row, body.position)
        db.commit()
    return {"ok": True}

@app.delete("/api/applications/{application_id}")
def delete_application(application_id: int, user=Depends(require("perm:manage_apps"))):
    with SessionLocal() as db:
        row = db.get(ApplicationLink, application_id)
        if not row: raise HTTPException(404, "Application not found")
        position = row.position
        db.delete(row)
        db.query(ApplicationLink).filter(ApplicationLink.position > position).update({ApplicationLink.position: ApplicationLink.position - 1}, synchronize_session=False)
        db.commit()
    return {"ok": True}

@app.on_event("startup")
def bootstrap():
    with SessionLocal() as db:
        username = os.getenv("ADMIN_USERNAME", "admin")
        if not db.scalar(select(User).where(User.username == username)):
            db.add(User(username=username, password_hash=pwd.hash(os.getenv("ADMIN_PASSWORD", "admin")), role="admin"))
            db.commit()

def api_client(db):
    cfg = db.scalar(select(ProxmoxConfig).limit(1))
    if not cfg: raise HTTPException(409, "Сначала настройте подключение Proxmox")
    client = httpx.Client(base_url=cfg.host.rstrip("/") + "/api2/json", verify=cfg.verify_ssl, timeout=5,
        headers={"Authorization": f"PVEAPIToken={cfg.user}!{cfg.token_id}={decrypt(cfg.token_secret)}"})
    return cfg, client

def proxmox(path, params=None, method="GET"):
    with SessionLocal() as db:
        cfg, client = api_client(db)
        try:
            response = client.request(method, path, params=params)
            response.raise_for_status()
            return response.json().get("data")
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Proxmox API: {exc}")
        finally: client.close()

def token_for(user):
    return jwt.encode({"sub": user.username, "exp": datetime.now(timezone.utc)+timedelta(hours=12), "role": user.role}, SECRET, algorithm=ALGORITHM)

def public_key_from_private(private_key: str) -> str:
    key_bytes = private_key.encode("utf-8")
    try:
        key = serialization.load_ssh_private_key(key_bytes, password=None)
    except (ValueError, TypeError):
        try:
            key = serialization.load_pem_private_key(key_bytes, password=None)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, "Не удалось прочитать SSH приватный ключ. Используйте непарольный PEM/OpenSSH ключ.") from exc
    return key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode("ascii")

@app.get("/api/health")
def health(): return {"status": "ok"}

@app.get("/api/packages")
def packages(user=Depends(require("perm:view_create"))):
    return json.loads((Path(__file__).parent / "package_catalog.json").read_text(encoding="utf-8"))

@app.post("/api/auth/login")
def login(form: OAuth2PasswordRequestForm = Depends()):
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == form.username, User.active.is_(True)))
        if not user or not pwd.verify(form.password, user.password_hash): raise HTTPException(401, "Неверный логин или пароль")
        return {"access_token": token_for(user), "token_type": "bearer", "user": {"username": user.username, "role": user.role}}

@app.get("/api/auth/me")
def me(user=Depends(current_user)): return {"username": user.username, "role": user.role, "permission_group": user.permission_group, "permissions": user.permissions}

class PasswordChange(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)

@app.post("/api/auth/password")
def change_password(body: PasswordChange, user=Depends(current_user)):
    with SessionLocal() as db:
        row = db.get(User, user.id)
        if not pwd.verify(body.current_password, row.password_hash): raise HTTPException(400, "Текущий пароль не совпадает")
        row.password_hash = pwd.hash(body.new_password); db.commit()
    return {"ok": True}

@app.get("/api/permission-groups")
def permission_groups(user=Depends(require("admin"))):
    with SessionLocal() as db:
        return [{"id": row.id, "name": row.name, "permissions": json.loads(row.permissions or "{}"), "builtin": row.name in DEFAULT_GROUP_PERMISSIONS} for row in db.scalars(select(PermissionGroup).order_by(PermissionGroup.id))]

class PermissionGroupInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    permissions: dict[str, bool]

@app.post("/api/permission-groups")
def create_permission_group(body: PermissionGroupInput, user=Depends(require("admin"))):
    unknown = set(body.permissions) - set(PERMISSION_LABELS)
    if unknown: raise HTTPException(400, "Unknown permission key")
    permissions = {key: bool(body.permissions.get(key, False)) for key in PERMISSION_LABELS}
    with SessionLocal() as db:
        row = PermissionGroup(name=body.name.strip(), permissions=json.dumps(permissions, ensure_ascii=False))
        if not row.name: raise HTTPException(400, "Group name cannot be empty")
        db.add(row)
        try: db.commit()
        except IntegrityError:
            db.rollback(); raise HTTPException(409, "A group with this name already exists")
        db.refresh(row)
        return {"id": row.id, "name": row.name, "permissions": permissions}

@app.patch("/api/permission-groups/{group_id}")
def update_permission_group(group_id: int, body: PermissionGroupInput, user=Depends(require("admin"))):
    if set(body.permissions) - set(PERMISSION_LABELS): raise HTTPException(400, "Unknown permission key")
    permissions = {key: bool(body.permissions.get(key, False)) for key in PERMISSION_LABELS}
    with SessionLocal() as db:
        row = db.get(PermissionGroup, group_id)
        if not row: raise HTTPException(404, "Permission group not found")
        if row.name in DEFAULT_GROUP_PERMISSIONS and body.name.strip() != row.name:
            raise HTTPException(409, "Built-in group names cannot be changed")
        row.name = body.name.strip()
        row.permissions = json.dumps(permissions, ensure_ascii=False)
        try: db.commit()
        except IntegrityError:
            db.rollback(); raise HTTPException(409, "A group with this name already exists")
    return {"ok": True}

@app.delete("/api/permission-groups/{group_id}")
def delete_permission_group(group_id: int, user=Depends(require("admin"))):
    with SessionLocal() as db:
        row = db.get(PermissionGroup, group_id)
        if not row: raise HTTPException(404, "Permission group not found")
        if row.name in DEFAULT_GROUP_PERMISSIONS: raise HTTPException(409, "Built-in Operator and Viewer groups cannot be deleted")
        if db.scalar(select(User.id).where(User.permission_group_id == group_id).limit(1)): raise HTTPException(409, "Move users to another group before deleting this group")
        db.delete(row); db.commit()
    return {"ok": True}

@app.get("/api/users")
def users(user=Depends(require("admin"))):
    with SessionLocal() as db:
        groups = {g.id: g.name for g in db.scalars(select(PermissionGroup))}
        return [{"id": u.id, "username": u.username, "role": u.role, "active": u.active, "permission_group_id": u.permission_group_id, "permission_group": groups.get(u.permission_group_id)} for u in db.scalars(select(User).order_by(User.id))]

class UserInput(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=8)
    role: str = "operator"
    permission_group_id: Optional[int] = None

@app.post("/api/users")
def add_user(body: UserInput, user=Depends(require("admin"))):
    if body.role not in ("viewer", "operator", "admin"): raise HTTPException(400, "Недопустимая роль")
    with SessionLocal() as db:
        if db.scalar(select(User).where(User.username == body.username)): raise HTTPException(409, "Такой пользователь уже существует")
        group_id = body.permission_group_id
        if group_id is None and body.role != "admin":
            group_name = "Просмотр" if body.role == "viewer" else "Оператор"
            group_id = db.scalar(select(PermissionGroup.id).where(PermissionGroup.name == group_name))
        if group_id is not None and not db.get(PermissionGroup, group_id): raise HTTPException(404, "Permission group not found")
        row = User(username=body.username, password_hash=pwd.hash(body.password), role=body.role, permission_group_id=group_id)
        db.add(row); db.commit(); db.refresh(row)
        return {"id": row.id, "username": row.username, "role": row.role}

class UserPatch(BaseModel):
    role: Optional[str] = None
    password: Optional[str] = None
    active: Optional[bool] = None
    permission_group_id: Optional[int] = None

@app.patch("/api/users/{uid}")
def update_user(uid: int, body: UserPatch, user=Depends(require("admin"))):
    with SessionLocal() as db:
        row = db.get(User, uid)
        if not row: raise HTTPException(404, "Пользователь не найден")
        if body.role:
            if body.role not in ("viewer", "operator", "admin"): raise HTTPException(400, "Недопустимая роль")
            row.role = body.role
        if body.password: row.password_hash = pwd.hash(body.password)
        if body.active is not None: row.active = body.active
        if body.permission_group_id is not None:
            if not db.get(PermissionGroup, body.permission_group_id): raise HTTPException(404, "Permission group not found")
            row.permission_group_id = body.permission_group_id
        db.commit()
    return {"ok": True}

@app.get("/api/proxmox/config")
def get_config(user=Depends(require("perm:view_settings"))):
    with SessionLocal() as db:
        c = db.scalar(select(ProxmoxConfig).limit(1))
        return {"configured": bool(c), "ssh_key_configured": bool(c and c.ssh_private_key), "sudo_password_configured": bool(c and c.encrypted_sudo_pass), "host": c.host if c else "", "ssh_host": (c.ssh_host or urlparse(c.host).hostname or "") if c else "", "node": c.node if c else "", "user": c.user if c else "", "ssh_user": c.ssh_user if c else "mavrin", "token_id": c.token_id if c else "", "verify_ssl": c.verify_ssl if c else True}

class HostConfig(BaseModel):
    host: str
    ssh_host: str = Field(default="", max_length=255, pattern=r"^[A-Za-z0-9_.:-]*$")
    node: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    user: str
    ssh_user: str = Field(default="mavrin", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    token_id: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_.-]+$")
    token_secret: str
    ssh_private_key: str = ""
    sudo_password: str = ""
    verify_ssl: bool = True

@app.put("/api/proxmox/config")
def save_config(body: HostConfig, user=Depends(require("admin"))):
    if not body.host.startswith("https://") and not body.host.startswith("http://"): raise HTTPException(400, "Укажите URL с http:// или https://")
    if not urlparse(body.host).hostname: raise HTTPException(400, "Не удалось прочитать имя узла Proxmox из URL")
    ssh_host = body.ssh_host.strip() or urlparse(body.host).hostname
    if not ssh_host: raise HTTPException(400, "SSH node address is required")
    with SessionLocal() as db:
        c = db.scalar(select(ProxmoxConfig).limit(1))
        if not c:
            c = ProxmoxConfig(host=body.host, ssh_host=ssh_host, node=body.node, user=body.user, ssh_user=body.ssh_user, token_id=body.token_id, token_secret=encrypt(body.token_secret), ssh_private_key=encrypt(body.ssh_private_key) if body.ssh_private_key else "", encrypted_sudo_pass=encrypt(body.sudo_password) if body.sudo_password else "", verify_ssl=body.verify_ssl)
            db.add(c)
        else:
            c.host, c.ssh_host, c.node, c.user, c.ssh_user, c.token_id, c.verify_ssl = body.host, ssh_host, body.node, body.user, body.ssh_user, body.token_id, body.verify_ssl
            if body.token_secret: c.token_secret = encrypt(body.token_secret)
            if body.ssh_private_key: c.ssh_private_key = encrypt(body.ssh_private_key)
            if body.sudo_password: c.encrypted_sudo_pass = encrypt(body.sudo_password)
        db.commit()
    return {"ok": True}

@app.post("/api/proxmox/test")
def test_config(user=Depends(require("admin"))):
    data = proxmox("/version")
    return {"ok": True, "version": data}

@app.get("/api/cluster")
def cluster(user=Depends(require("perm:view_overview", "perm:view_vms", "perm:view_updates", "perm:view_create", "perm:view_scripts"))):
    resources = proxmox("/cluster/resources")
    nodes = proxmox("/nodes")
    for node in nodes:
        node_name = node.get("node")
        try:
            status = proxmox(f"/nodes/{node_name}/status")
            node["rootfs"] = status.get("rootfs") or {}
            memory = status.get("memory") or {}
            node["mem"] = memory.get("used", node.get("mem", 0))
            node["maxmem"] = memory.get("total", node.get("maxmem", 0))
            node["cpu"] = status.get("cpu", node.get("cpu", 0))
            pve_version = status.get("pveversion", "")
            pve_release = pve_version.split("/")[1] if "/" in pve_version else pve_version
            node["pve_version"] = pve_release or None
            kernel_parts = status.get("kversion", "").split()
            node["kernel_version"] = kernel_parts[1] if len(kernel_parts) > 1 else None
            node["debian_version"] = None
            try:
                repositories = proxmox(f"/nodes/{node_name}/apt/repositories")
                codenames = {"bullseye": "11", "bookworm": "12", "trixie": "13", "forky": "14"}
                for file_info in repositories.get("files") or []:
                    for repo in file_info.get("repositories") or []:
                        uris = repo.get("URIs") or []
                        if repo.get("Enabled", True) and any("debian.org" in uri for uri in uris):
                            for suite in repo.get("Suites") or []:
                                codename = suite.split("-", 1)[0].lower()
                                if codename in codenames:
                                    node["debian_version"] = f"{codenames[codename]} ({codename})"
                                    break
                        if node["debian_version"]: break
                    if node["debian_version"]: break
            except HTTPException: pass
            if not node["debian_version"]:
                pve_major = pve_release.split(".", 1)[0] if pve_release else ""
                node["debian_version"] = {"9": "13 (trixie)", "8": "12 (bookworm)", "7": "11 (bullseye)"}.get(pve_major)
        except HTTPException:
            node["pve_version"] = node["debian_version"] = node["kernel_version"] = None
    storage_resources = [r for r in resources if r.get("type") == "storage"]
    vms = [dict(x) for x in resources if x.get("type") == "qemu"]
    total_cpu = sum(n.get("maxcpu", 0) for n in nodes)
    total_mem = sum(n.get("maxmem", 0) for n in nodes)
    used_cpu = sum(n.get("cpu", 0) * n.get("maxcpu", 0) for n in nodes)
    used_mem = sum(n.get("mem", 0) for n in nodes)
    unique_storages = {}
    for storage in storage_resources:
        key = storage.get("storage") if storage.get("shared") else f"{storage.get('node')}:{storage.get('storage')}"
        unique_storages[key] = storage
    disk_total = sum(s.get("maxdisk", 0) for s in unique_storages.values())
    disk_used = sum(s.get("disk", 0) for s in unique_storages.values())
    for vm in vms:
        vm["ip"] = None
        vm["vcpus"] = vm.get("maxcpu", 0)
        vm["os_version"] = None
        vm["guest_agent"] = False
        try:
            config = proxmox(f"/nodes/{vm['node']}/qemu/{vm['vmid']}/config")
            for key in ("ipconfig0", "ipconfig1", "ipconfig2"):
                value = config.get(key, "")
                if "ip=" in value:
                    address = value.split("ip=", 1)[1].split("/", 1)[0].split(",", 1)[0]
                    if address and address != "dhcp":
                        vm["ip"] = address
                        break
        except HTTPException: pass
        if vm.get("status") == "running":
            try:
                addresses = proxmox(f"/nodes/{vm['node']}/qemu/{vm['vmid']}/agent/network-get-interfaces")
                vm["guest_agent"] = True
                ips = [a["ip-address"] for iface in (addresses.get("result") or []) for a in iface.get("ip-addresses", []) if a.get("ip-address-type") == "ipv4" and not a["ip-address"].startswith("127.")]
                vm["ip"] = next((ip for ip in ips if not ip.startswith("169.254.")), None) or vm["ip"]
            except HTTPException: pass
            try:
                osinfo = proxmox(f"/nodes/{vm['node']}/qemu/{vm['vmid']}/agent/get-osinfo")
                osinfo = osinfo.get("result", osinfo)
                vm["guest_agent"] = True
                vm["os_version"] = osinfo.get("pretty-name") or osinfo.get("name") or osinfo.get("version")
            except HTTPException: pass
    with SessionLocal() as db:
        cfg = db.scalar(select(ProxmoxConfig).limit(1))
        proxmox_url = (cfg.host.rstrip("/") + "/") if cfg else None
    return {"vms": vms, "nodes": nodes, "proxmox_url": proxmox_url, "stats": {"vm_total": len(vms), "vm_online": sum(v.get("status")=="running" for v in vms), "cpu_used": round(used_cpu / total_cpu * 100) if total_cpu else 0, "ram_used": round(used_mem / total_mem * 100) if total_mem else 0, "disk_used_percent": round(disk_used / disk_total * 100) if disk_total else 0, "cpu_total": total_cpu, "ram_total": total_mem, "ram_free": total_mem-used_mem, "disk_total": disk_total, "disk_used": disk_used, "disk_free": disk_total-disk_used}}

@app.post("/api/node/power")
def node_power(body: dict, user=Depends(require("perm:manage_node"))):
    command = body.get("command")
    if command not in ("shutdown", "reboot"):
        raise HTTPException(400, "Command must be shutdown or reboot")
    with SessionLocal() as db:
        cfg, client = api_client(db)
        try:
            guests = client.get("/cluster/resources", params={"type": "vm"})
            guests.raise_for_status()
            running = [g for g in guests.json().get("data", []) if g.get("node") == cfg.node and g.get("status") == "running" and g.get("type") in ("qemu", "lxc")]
            manager_host = str(body.get("manager_host") or "").strip().lower()
            running_vmids = {int(g["vmid"]) for g in running}
            manager_vmids = {int(value) for value in re.findall(r"\d+", os.getenv("MANAGER_VM_VMID", ""))}
            requested_manager_vmids = body.get("manager_vmids", [])
            if isinstance(requested_manager_vmids, list):
                manager_vmids.update(int(value) for value in requested_manager_vmids if str(value).isdigit())
            manager_vmids.intersection_update(running_vmids)
            if manager_host:
                for guest in running:
                    guest_type, vmid = guest["type"], int(guest["vmid"])
                    try:
                        config_path = f"/nodes/{cfg.node}/{guest_type}/{vmid}/config"
                        guest_config = client.get(config_path); guest_config.raise_for_status()
                        config_data = guest_config.json().get("data", {})
                        configured_ips = []
                        if guest_type == "qemu":
                            configured_ips = [value.split("ip=", 1)[1].split("/", 1)[0].split(",", 1)[0]
                                for key, value in config_data.items() if key.startswith("ipconfig") and "ip=" in str(value)]
                        else:
                            configured_ips = re.findall(r"(?:^|,)(?:ip|ipv4)=([^/,]+)", " ".join(
                                str(value) for key, value in config_data.items() if key.startswith("net")))
                        matched = manager_host in {ip.lower() for ip in configured_ips}
                        if not matched and guest_type == "qemu":
                            try:
                                agent = client.get(f"/nodes/{cfg.node}/qemu/{vmid}/agent/network-get-interfaces")
                                agent.raise_for_status()
                                runtime_ips = {address.get("ip-address", "").lower()
                                    for interface in agent.json().get("data", {}).get("result", [])
                                    for address in interface.get("ip-addresses", [])
                                    if address.get("ip-address-type") == "ipv4"}
                                matched = manager_host in runtime_ips
                            except httpx.HTTPError:
                                pass
                        if matched:
                            manager_vmids.add(vmid)
                    except httpx.HTTPError:
                        continue
            if not manager_vmids:
                raise HTTPException(409, "Could not identify the Proxmox Manager VM. Power action canceled to keep the panel reachable.")
            # The web/API container can live inside one of these VMs. Leave that VM
            # running until the node shutdown task has been accepted by Proxmox.
            guests_to_stop = [g for g in running if int(g["vmid"]) not in manager_vmids]
            by_key = {(g["type"], int(g["vmid"])): g for g in guests_to_stop}
            for guest in guests_to_stop:
                guest_type, vmid = guest["type"], int(guest["vmid"])
                try:
                    response = client.post(f"/nodes/{cfg.node}/{guest_type}/{vmid}/status/shutdown", params={"timeout": 180})
                    response.raise_for_status()
                except httpx.HTTPError:
                    # If graceful shutdown is unavailable for one guest, force-stop it below.
                    continue
            pending = set(by_key)
            graceful_deadline = time.monotonic() + 180
            while pending and time.monotonic() < graceful_deadline:
                for guest_type, vmid in tuple(pending):
                    try:
                        status = client.get(f"/nodes/{cfg.node}/{guest_type}/{vmid}/status/current")
                        status.raise_for_status()
                        if status.json().get("data", {}).get("status") != "running":
                            pending.discard((guest_type, vmid))
                    except httpx.HTTPError:
                        # The VM may be stopping or its agent may be unavailable; verify again,
                        # then issue a force-stop if it remains in the pending set.
                        continue
                if pending:
                    time.sleep(3)
            forced = []
            force_stop_errors = []
            for guest_type, vmid in sorted(pending):
                try:
                    response = client.post(f"/nodes/{cfg.node}/{guest_type}/{vmid}/status/stop")
                    response.raise_for_status()
                    forced.append(vmid)
                except httpx.HTTPError:
                    force_stop_errors.append(vmid)
            force_deadline = time.monotonic() + 60
            while pending and time.monotonic() < force_deadline:
                for guest_type, vmid in tuple(pending):
                    try:
                        status = client.get(f"/nodes/{cfg.node}/{guest_type}/{vmid}/status/current")
                        status.raise_for_status()
                        if status.json().get("data", {}).get("status") != "running":
                            pending.discard((guest_type, vmid))
                    except httpx.HTTPError:
                        continue
                if pending:
                    time.sleep(2)
            still_running = sorted(vmid for _, vmid in pending)
            response = client.post(f"/nodes/{cfg.node}/status", params={"command": command})
            response.raise_for_status()
            return {"ok": True, "command": command, "task": response.json().get("data"), "manager_vmids_skipped": sorted(manager_vmids), "force_stopped_vmids": forced, "force_stop_errors": force_stop_errors, "still_running_vmids": still_running}
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Proxmox API: {exc}")
        finally:
            client.close()

@app.post("/api/vms/{vmid}/template")
def save_vm_as_template(vmid: int, user=Depends(require("perm:manage_vms"))):
    with SessionLocal() as db:
        cfg, client = api_client(db)
        try:
            response = client.get("/cluster/resources", params={"type": "vm"})
            response.raise_for_status()
            vm = next((item for item in response.json().get("data", []) if int(item.get("vmid", -1)) == vmid and item.get("type") == "qemu"), None)
            if not vm: raise HTTPException(404, "Виртуальная машина не найдена")
            if vm.get("template"): raise HTTPException(409, "Эта VM уже является шаблоном")
            if vm.get("status") == "running": raise HTTPException(409, "Сначала остановите VM для преобразования в шаблон")
            response = client.post(f"/nodes/{vm['node']}/qemu/{vmid}/template")
            response.raise_for_status()
            return {"upid": response.json().get("data"), "status": "accepted", "vmid": vmid, "message": "Преобразование VM в шаблон запущено"}
        except httpx.HTTPError as exc: raise HTTPException(502, f"Proxmox API: {exc}")
        finally: client.close()

@app.post("/api/vms/{vmid}/{action}")
def vm_action(vmid: int, action: str, user=Depends(require("perm:manage_vms"))):
    if action not in ("start", "stop", "restart"): raise HTTPException(400, "Действие должно быть start, stop или restart")
    with SessionLocal() as db:
        cfg, client = api_client(db)
        try:
            resources = client.get("/cluster/resources", params={"type": "vm"})
            resources.raise_for_status()
            vm = next((v for v in resources.json().get("data", []) if int(v.get("vmid", -1)) == vmid), None)
            if not vm: raise HTTPException(404, "VM не найдена")
            if action == "restart" and vm.get("status") != "running": raise HTTPException(409, "Перезапуск доступен только для работающей VM")
            path = f"/nodes/{vm['node']}/{vm['type']}/{vmid}/status/{ {'start':'start','stop':'stop','restart':'reboot'}[action] }"
            response = client.post(path); response.raise_for_status()
            return response.json().get("data")
        except httpx.HTTPError as exc: raise HTTPException(502, f"Proxmox API: {exc}")
        finally: client.close()

@app.delete("/api/vms/{vmid}")
def delete_vm(vmid: int, user=Depends(require("perm:manage_vms"))):
    with SessionLocal() as db:
        _, client = api_client(db)
        try:
            resources = client.get("/cluster/resources", params={"type": "vm"})
            resources.raise_for_status()
            vm = next((v for v in resources.json().get("data", []) if int(v.get("vmid", -1)) == vmid), None)
            if not vm: raise HTTPException(404, "VM не найдена")
            if vm.get("status") != "stopped": raise HTTPException(409, "Удаление разрешено только для остановленной виртуальной машины")
            path = f"/nodes/{vm['node']}/{vm['type']}/{vmid}"
            response = client.delete(path, params={"purge": 1, "destroy-unreferenced-disks": 1})
            response.raise_for_status()
            snippet_deleted = False
            snippet_name = f"{vmid}-user.yml"
            try:
                storage_response = client.get("/storage")
                storage_response.raise_for_status()
                for storage in storage_response.json().get("data", []):
                    if "snippets" not in str(storage.get("content", "")).split(","): continue
                    if storage.get("disable") or storage.get("enabled") is False: continue
                    content_response = client.get(f"/nodes/{vm['node']}/storage/{storage['storage']}/content")
                    if content_response.is_error: continue
                    volid = f"{storage['storage']}:snippets/{snippet_name}"
                    if not any(item.get("volid") == volid for item in content_response.json().get("data", [])): continue
                    snippet_volume = quote("snippets/" + snippet_name, safe="")
                    delete_response = client.delete(f"/nodes/{vm['node']}/storage/{storage['storage']}/content/{snippet_volume}")
                    delete_response.raise_for_status()
                    snippet_deleted = True
                    break
            except httpx.HTTPError:
                pass
            credential = db.get(VMSSHCredential, vmid)
            if credential: db.delete(credential); db.commit()
            return {"upid": response.json().get("data"), "status": "deleting", "snippet_deleted": snippet_deleted}
        except httpx.HTTPError as exc: raise HTTPException(502, f"Proxmox API: {exc}")
        finally: client.close()

@app.get("/api/jobs")
def jobs(user=Depends(require("perm:view_history", "perm:view_overview"))):
    with SessionLocal() as db:
        return [{"id": j.id, "title": j.title, "kind": j.kind, "status": j.status, "progress": j.progress, "created_at": j.created_at.isoformat()} for j in db.scalars(select(Job).order_by(Job.created_at.desc()).limit(100))]

def remove_jobs(db, ids):
    rows = [db.get(Job, job_id) for job_id in ids]
    rows = [row for row in rows if row]
    if any(row.status in ("queued", "running") for row in rows):
        raise HTTPException(409, "Сначала отмените выполняющиеся задачи — их нельзя удалить из истории")
    for row in rows:
        reservation = db.get(VMReservation, row.id)
        if reservation: db.delete(reservation)
        db.delete(row)
    db.commit()
    return {"deleted": len(rows)}

@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str, user=Depends(require("perm:manage_history"))):
    with SessionLocal() as db:
        if not db.get(Job, job_id): raise HTTPException(404, "Задача не найдена")
        return remove_jobs(db, [job_id])

@app.delete("/api/jobs")
def delete_jobs(body: dict, user=Depends(require("perm:manage_history"))):
    ids = list(dict.fromkeys(str(job_id) for job_id in body.get("ids", []) if job_id))
    if not ids: raise HTTPException(400, "Выберите задачи для удаления")
    if len(ids) > 100: raise HTTPException(400, "За один раз можно удалить не более 100 задач")
    with SessionLocal() as db:
        return remove_jobs(db, ids)

@app.get("/api/jobs/{job_id}")
def job(job_id: str, user=Depends(require("perm:view_history", "perm:view_overview"))):
    with SessionLocal() as db:
        j = db.get(Job, job_id)
        if not j: raise HTTPException(404, "Задача не найдена")
        return {"id": j.id, "title": j.title, "status": j.status, "progress": j.progress, "log": j.log}

@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, user=Depends(require("perm:manage_history"))):
    with SessionLocal() as db:
        row = db.get(Job, job_id)
        if not row: raise HTTPException(404, "Задача не найдена")
        if row.status not in ("queued", "running"): raise HTTPException(409, "Задача уже завершена")
        redis.setex(f"job:{job_id}:cancel", 3600, "1")
        run_playbook.app.control.revoke(job_id, terminate=False)
        if row.status == "queued":
            row.status = "cancelled"
            reservation = db.get(VMReservation, job_id)
            if reservation: db.delete(reservation)
            db.commit()
            redis.publish(f"job:{job_id}", json.dumps({"status": "cancelled", "progress": row.progress}))
    return {"ok": True}

@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str, user=Depends(require("perm:manage_history"))):
    with SessionLocal() as db:
        original = db.get(Job, job_id)
        if not original: raise HTTPException(404, "Задача не найдена")
        if original.status in ("queued", "running"): raise HTTPException(409, "Дождитесь завершения текущей задачи")
        if not original.playbook: raise HTTPException(409, "У старой задачи нет сохранённых параметров запуска")
        jid = str(uuid.uuid4())
        playbook, variables = original.playbook, original.encrypted_vars or encrypt(json.dumps({}))
        db.add(Job(id=jid, title=original.title, kind=original.kind, playbook=playbook, encrypted_vars=variables))
        db.commit()
    try: run_playbook.apply_async(args=[jid, playbook, variables], task_id=jid)
    except Exception as exc:
        with SessionLocal() as db:
            row = db.get(Job, jid)
            if row: db.delete(row); db.commit()
        raise HTTPException(503, "Не удалось повторно поставить задачу в очередь") from exc
    return {"id": jid, "status": "queued"}

def enqueue(title, kind, playbook, variables=None):
    jid = str(uuid.uuid4())
    from .core import encrypt
    encrypted = encrypt(json.dumps(variables or {}))
    with SessionLocal() as db: db.add(Job(id=jid, title=title, kind=kind, playbook=str(playbook), encrypted_vars=encrypted)); db.commit()
    try: run_playbook.apply_async(args=[jid, str(playbook), encrypted], task_id=jid)
    except Exception:
        with SessionLocal() as db:
            db.delete(db.get(Job, jid)); db.commit()
        raise HTTPException(503, "Не удалось поставить Ansible задачу в очередь")
    return {"id": jid, "status": "queued"}

def enqueue_vm(name, vmid, ip, playbook, variables):
    jid = str(uuid.uuid4())
    from .core import encrypt
    encrypted = encrypt(json.dumps(variables))
    with SessionLocal() as db:
        db.add(Job(id=jid, title=f"Создание VM {name}", kind="create", playbook=str(playbook), encrypted_vars=encrypted))
        db.add(VMReservation(job_id=jid, vmid=vmid, ip=ip, name=name.lower()))
        try: db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "VMID, IP или имя уже заняты активной задачей создания")
    try:
        run_playbook.apply_async(args=[jid, str(playbook), encrypted], task_id=jid)
    except Exception:
        with SessionLocal() as db:
            db.delete(db.get(Job, jid))
            db.delete(db.get(VMReservation, jid))
            db.commit()
        raise HTTPException(503, "Не удалось поставить Ansible задачу в очередь")
    return {"id": jid, "status": "queued"}

class CreateVM(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9.-]{1,50}$")
    vm_type: str = "vm"
    template_id: Optional[int] = None
    username: str = "mavrin"
    password: str = ""
    domain_name: str = Field(default=".mavrin.lan", max_length=253)
    ip: Optional[str] = None
    vmid: Optional[int] = Field(default=None, ge=100)
    cores: int = Field(default=2, ge=1, le=128)
    memory: int = Field(default=2048, ge=512, le=1048576)
    disk: int = Field(default=20, ge=1, le=65536)
    clean_disk: bool = False
    cdrom_iso: Optional[str] = None
    swap: bool = False
    swap_size: int = Field(default=2, ge=1, le=128)
    packages: list[str] = Field(default_factory=list)
    docker: bool = False
    python: bool = False

class GuestSSHCredentialInput(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    mode: str = "password"
    password: Optional[str] = None
    private_key: Optional[str] = None

class SSHCredentialCreate(BaseModel):
    vmid: int = Field(ge=1, le=999999999)
    ip: str = Field(min_length=3, max_length=45)
    username: str = Field(min_length=1, max_length=100)
    password: Optional[str] = Field(default=None, max_length=20000)
    private_key: Optional[str] = Field(default=None, max_length=20000)

class SSHCredentialUpdate(BaseModel):
    username: Optional[str] = Field(default=None, min_length=1, max_length=100)
    password: Optional[str] = Field(default=None, max_length=20000)
    private_key: Optional[str] = Field(default=None, max_length=20000)
    clear_password: bool = False
    clear_private_key: bool = False

class SSHCredentialBulkDelete(BaseModel):
    vmids: list[int] = Field(min_length=1, max_length=500)

class SSHCredentialClearSelected(BaseModel):
    vmids: list[int] = Field(min_length=1, max_length=500)

def _ansible_owner(root: Path) -> tuple[int, int]:
    """Use the bind-mounted workspace's owner for files created by the API."""
    stat = root.stat()
    uid, gid = stat.st_uid, stat.st_gid
    with SessionLocal() as db:
        config = db.scalar(select(ProxmoxConfig).limit(1))
        ssh_user = config.ssh_user if config else ""
    if uid == 0 and ssh_user:
        try:
            import pwd
            account = pwd.getpwnam(ssh_user)
            uid, gid = account.pw_uid, account.pw_gid
        except (ImportError, KeyError):
            pass
    return uid, gid

def _set_ansible_owner(path: Path, root: Path, *, directory: bool) -> None:
    uid, gid = _ansible_owner(root)
    os.chown(path, uid, gid)
    os.chmod(path, 0o775 if directory else 0o664)

@app.get("/api/ssh-credentials")
def list_ssh_credentials(user=Depends(require("admin"))):
    vm_names = {}
    try:
        vm_names = {int(vm["vmid"]): (vm.get("name") or "").split(".", 1)[0]
                    for vm in proxmox("/cluster/resources", {"type": "vm"}) if vm.get("vmid") is not None}
    except HTTPException:
        pass
    with SessionLocal() as db:
        rows = db.scalars(select(VMSSHCredential).order_by(VMSSHCredential.vmid)).all()
        return {"credentials": [{"vmid": row.vmid, "vm_name": vm_names.get(row.vmid, ""), "ip": row.ip, "username": row.username,
            "has_password": bool(row.encrypted_password), "has_private_key": bool(row.encrypted_ssh_key)} for row in rows]}

@app.post("/api/ssh-credentials")
def create_ssh_credential(body: SSHCredentialCreate, user=Depends(require("admin"))):
    import ipaddress
    try: address = str(ipaddress.ip_address(body.ip.strip()))
    except ValueError: raise HTTPException(400, "Укажите корректный IP-адрес")
    password = body.password.strip() if body.password else None
    private_key = body.private_key.strip() if body.private_key else None
    if not password and not private_key: raise HTTPException(400, "Укажите пароль или закрытый SSH-ключ")
    if private_key: public_key_from_private(private_key)
    with SessionLocal() as db:
        if db.get(VMSSHCredential, body.vmid): raise HTTPException(409, "Для этого VMID уже есть запись")
        row = VMSSHCredential(vmid=body.vmid, ip=address, username=body.username.strip(),
            encrypted_password=encrypt(password) if password else "", encrypted_ssh_key=encrypt(private_key) if private_key else None)
        db.add(row)
        try: db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Этот IP-адрес уже привязан к другой записи")
    return {"ok": True, "vmid": body.vmid}

@app.patch("/api/ssh-credentials/{vmid}")
def update_ssh_credential(vmid: int, body: SSHCredentialUpdate, user=Depends(require("admin"))):
    with SessionLocal() as db:
        row = db.get(VMSSHCredential, vmid)
        if not row: raise HTTPException(404, "SSH-запись не найдена")
        if body.username is not None: row.username = body.username.strip()
        if body.clear_password: row.encrypted_password = ""
        elif body.password is not None: row.encrypted_password = encrypt(body.password) if body.password else ""
        if body.clear_private_key: row.encrypted_ssh_key = None
        elif body.private_key is not None:
            if body.private_key:
                public_key_from_private(body.private_key)
                row.encrypted_ssh_key = encrypt(body.private_key)
            else: row.encrypted_ssh_key = None
        db.commit()
    return {"ok": True, "vmid": vmid}

@app.delete("/api/ssh-credentials/{vmid}")
def delete_ssh_credential(vmid: int, user=Depends(require("admin"))):
    with SessionLocal() as db:
        row = db.get(VMSSHCredential, vmid)
        if not row: raise HTTPException(404, "SSH-запись не найдена")
        db.delete(row); db.commit()
    return {"ok": True}

@app.post("/api/ssh-credentials/delete")
def delete_ssh_credentials(body: SSHCredentialBulkDelete, user=Depends(require("admin"))):
    with SessionLocal() as db:
        rows = db.scalars(select(VMSSHCredential).where(VMSSHCredential.vmid.in_(body.vmids))).all()
        for row in rows: db.delete(row)
        db.commit()
    return {"ok": True, "deleted": len(rows)}

@app.post("/api/vms/ssh-credentials/delete")
def clear_vm_ssh_credentials(body: SSHCredentialClearSelected, user=Depends(require("perm:manage_updates", "perm:run_scripts"))):
    with SessionLocal() as db:
        rows = db.scalars(select(VMSSHCredential).where(VMSSHCredential.vmid.in_(body.vmids))).all()
        for row in rows: db.delete(row)
        db.commit()
    return {"ok": True, "deleted": len(rows)}

@app.get("/api/vms/next-values")
def next_values(user=Depends(require("perm:view_create"))):
    guests = proxmox("/cluster/resources", {"type": "vm"})
    vms = [vm for vm in guests if vm.get("type") in ("qemu", "lxc")]
    ids = [int(v["vmid"]) for v in vms]
    addresses = set()
    names = [v.get("name") for v in vms]
    with SessionLocal() as db:
        reservations = list(db.scalars(select(VMReservation)))
    ids.extend(r.vmid for r in reservations)
    addresses.update(r.ip for r in reservations)
    names.extend(r.name for r in reservations)
    template_ids = {int(v["vmid"]) for v in vms if 9000 <= int(v.get("vmid", -1)) <= 9999}
    template_ids.update(r.vmid for r in reservations if 9000 <= r.vmid <= 9999)
    for vm in vms:
        guest_type = vm.get("type", "qemu")
        try:
            cfg = proxmox(f"/nodes/{vm['node']}/{guest_type}/{vm['vmid']}/config")
            for key in ("ipconfig0", "ipconfig1", "ipconfig2"):
                value = cfg.get(key, "")
                if "ip=" in value:
                    address = value.split("ip=", 1)[1].split("/", 1)[0].split(",", 1)[0]
                    if address and address != "dhcp": addresses.add(address)
        except HTTPException: pass
        if vm.get("status") == "running":
            try:
                if guest_type == "qemu":
                    a = proxmox(f"/nodes/{vm['node']}/qemu/{vm['vmid']}/agent/network-get-interfaces")
                    addresses.update(i.get("ip-address") for n in (a.get("result") or []) for i in n.get("ip-addresses", []) if i.get("ip-address-type")=="ipv4" and i.get("ip-address"))
                else:
                    interfaces = proxmox(f"/nodes/{vm['node']}/lxc/{vm['vmid']}/interfaces")
                    addresses.update(i.get("inet", "").split("/", 1)[0] for i in interfaces if i.get("inet"))
            except HTTPException: pass
    ip = next((f"192.168.0.{n}" for n in range(10, 255) if f"192.168.0.{n}" not in addresses), None)
    allocatable_ids = [vmid for vmid in ids if not str(vmid).startswith("9")]
    template_vmid = next((vmid for vmid in range(9000, 10000) if vmid not in template_ids), None)
    templates = [{"vmid": int(v["vmid"]), "name": v.get("name") or f"Template {v['vmid']}"} for v in vms if v.get("type") == "qemu" and str(v.get("vmid", "")).startswith("9")]
    return {"vmid": max(allocatable_ids, default=100)+1, "template_vmid": template_vmid, "templates": templates, "ip": ip, "names": names, "used_ips": sorted(addresses), "used_vmids": ids}

@app.get("/api/proxmox/isos")
def proxmox_isos(user=Depends(require("perm:view_create"))):
    with SessionLocal() as db:
        cfg, client = api_client(db)
        try:
            rows = client.get(f"/nodes/{cfg.node}/storage"); rows.raise_for_status()
            storages = []
            for storage in rows.json().get("data", []):
                if "iso" not in str(storage.get("content", "")).split(","): continue
                if storage.get("active") in (False, 0, "0") or storage.get("enabled") in (False, 0, "0") or storage.get("disable") in (True, 1, "1"): continue
                response = client.get(f"/nodes/{cfg.node}/storage/{storage['storage']}/content", params={"content": "iso"})
                if response.is_error: continue
                isos = [{"volid": item.get("volid"), "name": item.get("volid", "").split("/", 1)[-1]} for item in response.json().get("data", []) if item.get("volid")]
                storages.append({"id": storage["storage"], "isos": isos})
            return {"storages": storages}
        except httpx.HTTPError as exc: raise HTTPException(502, f"Proxmox API: {exc}")
        finally: client.close()

@app.put("/api/vms/{vmid}/ssh-credentials")
def save_vm_ssh_credentials(vmid: int, body: GuestSSHCredentialInput, user=Depends(require("perm:manage_updates", "perm:run_scripts"))):
    if body.mode not in ("password", "private_key"): raise HTTPException(400, "SSH mode must be password or private_key")
    secret = body.password if body.mode == "password" else body.private_key
    if not secret: raise HTTPException(400, "Укажите пароль или приватный SSH-ключ")
    if body.mode == "private_key": public_key_from_private(secret)
    with SessionLocal() as db:
        credential = db.get(VMSSHCredential, vmid)
        if not credential:
            credential = VMSSHCredential(vmid=vmid, ip=f"vmid:{vmid}", username=body.username, encrypted_password=None, encrypted_ssh_key=None)
        else:
            credential.username = body.username
        # Keep compatibility with existing databases where this column was NOT NULL.
        credential.encrypted_password = encrypt(secret) if body.mode == "password" else ""
        credential.encrypted_ssh_key = encrypt(secret) if body.mode == "private_key" else None
        db.add(credential)
        db.commit()
    return {"vmid": vmid, "saved": True}

@app.post("/api/vms")
def create_vm(body: CreateVM, user=Depends(require("perm:manage_create"))):
    if body.vm_type not in ("vm", "template"): raise HTTPException(400, "Тип должен быть vm или template")
    if len(body.password) < 5: raise HTTPException(400, "Пароль пользователя должен содержать минимум 5 символов")
    domain_name = body.domain_name.strip()
    if domain_name and not re.fullmatch(r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+", domain_name):
        raise HTTPException(400, "Доменное имя должно быть суффиксом вида .example.com")
    catalog = json.loads((Path(__file__).parent / "package_catalog.json").read_text(encoding="utf-8"))
    allowed_packages = {item["id"] for item in catalog}
    selected = set(body.packages)
    if not selected <= allowed_packages: raise HTTPException(400, "Выбран неизвестный пакет")
    selected.update(key for key, enabled in (("docker", body.docker), ("python", body.python)) if enabled)
    values = next_values(user)
    with SessionLocal() as db:
        config, client = api_client(db)
        try:
            vms = client.get("/cluster/resources", params={"type": "vm"}).json().get("data", [])
            if any((v.get("name") or "").lower() == body.name.lower() or (v.get("name") or "").split(".")[0].lower() == body.name.lower() for v in vms): raise HTTPException(409, "Имя VM уже используется")
            vmid = body.vmid or (values["template_vmid"] if body.vm_type == "template" else values["vmid"])
            if vmid is None: raise HTTPException(409, "Нет свободного VMID для выбранного типа")
            if vmid in values.get("used_vmids", []): raise HTTPException(409, "VMID уже используется или зарезервирован")
            if body.template_id and not any(v.get("type") == "qemu" and int(v.get("vmid", -1)) == body.template_id and str(v.get("vmid", "")).startswith("9") for v in vms):
                raise HTTPException(400, "Выберите существующий шаблон с VMID 9***")
            if body.vm_type == "template":
                if not 9000 <= vmid <= 9999: raise HTTPException(400, "Шаблону нужен свободный VMID от 9000 до 9999")
                if not body.template_id:
                    raise HTTPException(400, "Выберите существующий шаблон с VMID 9***")
            elif str(vmid).startswith("9"):
                raise HTTPException(400, "Диапазон VMID 9*** зарезервирован для шаблонов")
            ip = body.ip or values["ip"]
            if not ip: raise HTTPException(409, "Не удалось подобрать IP автоматически")
            if ip in values.get("used_ips", []): raise HTTPException(409, "IP уже используется")
        finally: client.close()
    if ip:
        import ipaddress
        try: parsed_ip = ipaddress.IPv4Address(ip)
        except ValueError: raise HTTPException(400, "Некорректный IPv4 адрес")
        if parsed_ip not in ipaddress.IPv4Network("192.168.0.0/24") or parsed_ip in (ipaddress.IPv4Address("192.168.0.0"), ipaddress.IPv4Address("192.168.0.1"), ipaddress.IPv4Address("192.168.0.255")):
            raise HTTPException(400, "Укажите свободный адрес хоста из сети 192.168.0.0/24")
    if body.clean_disk and body.vm_type != "template": raise HTTPException(400, "Чистый диск доступен только для VM на основе шаблона")
    if body.cdrom_iso:
        storage_rows = proxmox(f"/nodes/{config.node}/storage")
        iso_found = False
        for storage in storage_rows:
            if "iso" not in str(storage.get("content", "")).split(","): continue
            if storage.get("active") in (False, 0, "0") or storage.get("enabled") in (False, 0, "0") or storage.get("disable") in (True, 1, "1"): continue
            content = proxmox(f"/nodes/{config.node}/storage/{storage['storage']}/content", {"content": "iso"})
            if any(item.get("volid") == body.cdrom_iso for item in content): iso_found = True; break
        if not iso_found: raise HTTPException(400, "Выбранный ISO-образ отсутствует в хранилищах Proxmox")
    vm = {"name": body.name, "ipaddress": ip, "vmid": vmid, "cores": body.cores, "sockets": 1, "memory": body.memory, "size": f"{body.disk}G"}
    parsed_host = urlparse(config.host)
    variables = {"api_host": parsed_host.hostname, "api_port": parsed_host.port or 8006, "api_validate_certs": config.verify_ssl, "api_user": config.user, "api_token_id": config.token_id, "api_token_secret": decrypt(config.token_secret), "node": config.node, "__inventory": {"all": {"children": {"proxmox": {"hosts": {config.ssh_host or parsed_host.hostname: {"ansible_user": config.ssh_user, "ansible_python_interpreter": "/usr/bin/python3"}}}}}}, "ciuser": body.username, "cipassword": body.password, "domain_name": domain_name, "vms": {body.name: vm}, "swap": body.swap, "swap_size": body.swap_size, "docker": "docker" in selected, "python": "python" in selected, "clean_disk": body.clean_disk, "cdrom_iso": body.cdrom_iso or ""}
    if config.encrypted_sudo_pass: variables["ansible_sudo_pass"] = decrypt(config.encrypted_sudo_pass)
    if body.template_id: variables["clone_vm"] = body.template_id
    if config.ssh_private_key:
        private_key = decrypt(config.ssh_private_key)
        variables["__ssh_key"] = private_key
        variables["ssh_public_key"] = public_key_from_private(private_key)
    return enqueue_vm(body.name, vmid, ip, Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible")) / "proxmox" / "create_vm.yml", variables)

@app.post("/api/updates")
def update_systems(body: dict, user=Depends(require("perm:manage_updates"))):
    target = body.get("target", "guests")
    if target not in ("guests", "proxmox"): raise HTTPException(400, "Недопустимый тип обновления")
    operation = body.get("operation", "packages")
    if operation not in ("packages", "os"): raise HTTPException(400, "Недопустимый тип обновления гостевой системы")
    playbook_name = "upgrade_ubuntu.yml" if target == "guests" and operation == "os" else ("update_guests.yml" if target == "guests" else "update_proxmox.yml")
    playbook = Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible")) / playbook_name
    if not playbook.is_file(): raise HTTPException(404, f"Не найден playbook: {playbook.name}")
    variables = {}
    with SessionLocal() as db:
        cfg = db.scalar(select(ProxmoxConfig).limit(1))
        if not cfg: raise HTTPException(409, "Сначала настройте подключение Proxmox")
        ssh_user = cfg.ssh_user
        if cfg.ssh_private_key: variables["__ssh_key"] = decrypt(cfg.ssh_private_key)
        if cfg.encrypted_sudo_pass: variables["ansible_sudo_pass"] = decrypt(cfg.encrypted_sudo_pass)
        inventory = f"[proxmox]\n{cfg.ssh_host or urlparse(cfg.host).hostname} ansible_user={ssh_user}\n" if target == "proxmox" else ""
    if target == "guests":
        variables["update_batch"] = int(redis.get("max_parallel_jobs") or os.getenv("MAX_PARALLEL_JOBS", "2"))
    if target == "guests":
        resources = proxmox("/cluster/resources", {"type": "vm"})
        hosts = []
        selected_vmids = {int(vmid) for vmid in body.get("vmids", [])}
        frontend_ips = body.get("ips") or {}
        for vm in resources:
            if vm.get("type") != "qemu" or vm.get("status") != "running": continue
            if selected_vmids and int(vm.get("vmid", -1)) not in selected_vmids: continue
            ip = frontend_ips.get(str(vm["vmid"])) or frontend_ips.get(vm["vmid"])
            if ip:
                import ipaddress
                try:
                    address = ipaddress.IPv4Address(ip)
                    if address not in ipaddress.IPv4Network("192.168.0.0/24") or address in (ipaddress.IPv4Address("192.168.0.0"), ipaddress.IPv4Address("192.168.0.1"), ipaddress.IPv4Address("192.168.0.255")):
                        ip = None
                except ValueError:
                    ip = None
            if not ip:
                try:
                    config = proxmox(f"/nodes/{vm['node']}/qemu/{vm['vmid']}/config")
                    for key in ("ipconfig0", "ipconfig1", "ipconfig2"):
                        value = config.get(key, "")
                        if "ip=" in value:
                            candidate = value.split("ip=", 1)[1].split("/", 1)[0].split(",", 1)[0]
                            if candidate and candidate != "dhcp":
                                ip = candidate
                                break
                except HTTPException: pass
            if not ip:
                try:
                    net = proxmox(f"/nodes/{vm['node']}/qemu/{vm['vmid']}/agent/network-get-interfaces")
                    ips = [a["ip-address"] for i in (net.get("result") or []) for a in i.get("ip-addresses", []) if a.get("ip-address-type")=="ipv4" and not a["ip-address"].startswith(("127.", "169.254."))]
                    ip = ips[0] if ips else None
                except HTTPException: pass
            if ip: hosts.append((int(vm["vmid"]), ip, (vm.get("name") or str(vm["vmid"])).split(".", 1)[0]))
        if not hosts: raise HTTPException(409, "Не удалось определить IP работающих VM")
        credential_by_vmid = {}
        with SessionLocal() as db:
            for credential in db.scalars(select(VMSSHCredential)):
                credential_by_vmid[credential.vmid] = {"username": credential.username, "password": decrypt(credential.encrypted_password) if credential.encrypted_password else None, "ssh_key": decrypt(credential.encrypted_ssh_key) if credential.encrypted_ssh_key else None}
            # Recover credentials from successful VM creation jobs made before credential storage was added.
            for job in db.scalars(select(Job).where(Job.kind == "create", Job.status == "success")):
                if not job.encrypted_vars: continue
                try:
                    saved = json.loads(decrypt(job.encrypted_vars))
                    for vm_data in (saved.get("vms") or {}).values():
                        if vm_data.get("ipaddress") and saved.get("cipassword"):
                            credential_by_vmid.setdefault(int(vm_data["vmid"]), {"username": saved.get("ciuser", "mavrin"), "password": saved["cipassword"], "ssh_key": None})
                except Exception: continue
        host_vars = {}
        for vmid, ip, _name in hosts:
            credential = credential_by_vmid.get(vmid)
            host_vars[ip] = {"ansible_user": credential["username"] if credential else "mavrin", "ansible_python_interpreter": "/usr/bin/python3"}
            if credential and credential.get("password"):
                host_vars[ip]["ansible_password"] = credential["password"]
            elif credential and credential.get("ssh_key"):
                variables.setdefault("__host_keys", {})[ip] = credential["ssh_key"]
        inventory = {"all": {"children": {"guests": {"hosts": host_vars}}}}
    variables["__inventory"] = inventory
    title = "Обновление виртуальных машин"
    if target == "guests" and hosts:
        vm_summary = "; ".join(f"{name} - {ip}" for _vmid, ip, name in hosts)
        title = f"{title} ({vm_summary})"
    return enqueue(title if target == "guests" else "Обновление Proxmox", "update", playbook, variables)

@app.get("/api/raid")
def raid_status(user=Depends(require("perm:view_overview"))):
    with SessionLocal() as db:
        cfg = db.scalar(select(ProxmoxConfig).limit(1))
        if not cfg or not cfg.ssh_private_key:
            return {"available": False, "message": "SSH-ключ узла Proxmox не настроен"}
        host, ssh_user = cfg.ssh_host or urlparse(cfg.host).hostname, cfg.ssh_user
        private_key = decrypt(cfg.ssh_private_key)
    key_path = None
    try:
        fd, key_path = tempfile.mkstemp(prefix="proxmox-raid-", suffix=".key")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle: handle.write(private_key)
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-o", "StrictHostKeyChecking=accept-new", "-i", key_path, f"{ssh_user}@{host}", "cat /proc/mdstat"], capture_output=True, text=True, timeout=7)
        if result.returncode: return {"available": False, "message": (result.stderr.strip() or "Не удалось прочитать /proc/mdstat")[:300]}
        lines = result.stdout.splitlines(); arrays = []
        for index, line in enumerate(lines):
            match = re.match(r"^(md\d+)\s*:\s*(\w+)\s+(\w+)\s+(.*)$", line.strip())
            if not match: continue
            name, state, level, _detail = match.groups()
            members = lines[index + 1].strip() if index + 1 < len(lines) else ""
            sync = next((re.search(r"(\d+(?:\.\d+)?)%", x) for x in lines[index + 1:index + 4] if "%" in x), None)
            arrays.append({"name": name, "state": state, "level": level, "members": members, "progress": float(sync.group(1)) if sync else None, "healthy": state == "active" and not re.search(r"\[U_*_+\]", members)})
        return {"available": True, "arrays": arrays, "message": "Linux MD RAID не обнаружен" if not arrays else None}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "message": f"Ошибка подключения к узлу: {exc}"}
    finally:
        if key_path:
            try: os.unlink(key_path)
            except OSError: pass

@app.get("/api/ansible/files")
def ansible_files(user=Depends(require("perm:view_ansible", "perm:view_scripts"))):
    root = Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible"))
    (root / "Bash").mkdir(parents=True, exist_ok=True)
    allowed = {".yml", ".yaml", ".vars", ".ini", ".sh"}
    files = [f for f in root.rglob("*") if f.is_file() and (f.suffix.lower() in allowed or f.name in {"hosts", "vars"})]
    directories = [f for f in root.rglob("*") if f.is_dir() and not any(part in {".git", "__pycache__"} for part in f.relative_to(root).parts)]
    def metadata(path: Path):
        info = path.stat()
        created = getattr(info, "st_birthtime", info.st_ctime)
        return {"created_at": datetime.fromtimestamp(created, timezone.utc).isoformat(), "modified_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()}
    return ([{"name": f.relative_to(root).as_posix(), "path": f.relative_to(root).as_posix(), "custom": "custom" in f.relative_to(root).parts, "folder": f.parent.relative_to(root).as_posix(), "type": "file", **metadata(f)} for f in sorted(files)] +
            [{"name": f.relative_to(root).as_posix(), "path": f.relative_to(root).as_posix(), "custom": "custom" in f.relative_to(root).parts, "folder": f.parent.relative_to(root).as_posix(), "type": "folder", **metadata(f)} for f in sorted(directories)])

class ScriptInput(BaseModel):
    name: str = Field(min_length=1, max_length=240)
    content: str = Field(min_length=1, max_length=200000)

def ansible_file_path(name: str, allow_new_custom=False):
    root = Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible"))
    candidate = (root / name).resolve()
    try: candidate.relative_to(root.resolve())
    except ValueError: raise HTTPException(400, "Путь должен находиться внутри каталога Ansible")
    if candidate.suffix.lower() not in {".yml", ".yaml", ".vars", ".ini", ".sh"} and candidate.name not in {"hosts", "vars"}:
        raise HTTPException(400, "Разрешены playbook, inventory и vars файлы")
    if not candidate.exists() and not (allow_new_custom and ("custom" in candidate.relative_to(root.resolve()).parts or "Bash" in candidate.relative_to(root.resolve()).parts)):
        raise HTTPException(404, "Файл Ansible не найден")
    return root, candidate

@app.get("/api/ansible/files/{name:path}")
def read_script(name: str, user=Depends(require("perm:view_ansible", "perm:view_scripts"))):
    _, path = ansible_file_path(name)
    if not path.is_file(): raise HTTPException(404, "Файл Ansible не найден")
    return {"name": name, "content": path.read_text(encoding="utf-8")}

@app.put("/api/ansible/files")
def save_script(body: ScriptInput, user=Depends(require("perm:edit_ansible"))):
    root, path = ansible_file_path(body.name, allow_new_custom=True)
    if path.suffix.lower() in {".yml", ".yaml", ".vars"} or path.name == "vars":
        import yaml
        try: yaml.safe_load(body.content)
        except yaml.YAMLError as exc: raise HTTPException(400, f"Некорректный YAML: {exc}")
    missing_dirs = []
    cursor = path.parent
    while cursor != root and not cursor.exists():
        missing_dirs.append(cursor)
        cursor = cursor.parent
    path.parent.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing_dirs): _set_ansible_owner(directory, root, directory=True)
    path.write_text(body.content, encoding="utf-8")
    _set_ansible_owner(path, root, directory=False)
    return {"ok": True, "name": path.relative_to(root).as_posix()}

class AnsibleFolderInput(BaseModel):
    path: str = Field(min_length=1, max_length=200)

@app.post("/api/ansible/folders")
def create_ansible_folder(body: AnsibleFolderInput, user=Depends(require("perm:edit_ansible"))):
    root = Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible")).resolve()
    folder = (root / body.path).resolve()
    try: relative = folder.relative_to(root)
    except ValueError: raise HTTPException(400, "Folder path must remain inside the Ansible workspace")
    if folder == root or any(part.startswith(".") for part in relative.parts):
        raise HTTPException(400, "Choose a visible folder inside the Ansible workspace")
    missing_dirs = []
    cursor = folder
    while cursor != root and not cursor.exists():
        missing_dirs.append(cursor)
        cursor = cursor.parent
    folder.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing_dirs): _set_ansible_owner(directory, root, directory=True)
    return {"ok": True, "path": relative.as_posix()}

class FileOperation(BaseModel):
    path: str = Field(min_length=1, max_length=240)
    destination: Optional[str] = None

@app.post("/api/ansible/files/operation/{operation}")
def ansible_file_operation(operation: str, body: FileOperation, user=Depends(require("perm:edit_ansible"))):
    root = Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible")).resolve()
    if operation not in {"rename", "move", "delete"}: raise HTTPException(404, "Unknown operation")
    source = (root / body.path).resolve()
    try: source.relative_to(root)
    except ValueError: raise HTTPException(400, "Path escapes workspace")
    if source == root or not source.exists(): raise HTTPException(404, "File or folder not found")
    if source.is_dir() and source.parent == root and source.name in {"Bash", "custom"} and operation != "delete":
        raise HTTPException(409, "Workspace root folders cannot be renamed or moved")
    if operation == "delete":
        if source.is_dir():
            if source.name in {"Bash", "custom"}: raise HTTPException(409, "Cannot delete a root folder")
            import shutil
            shutil.rmtree(source)
        else: source.unlink()
        return {"ok": True}
    if not body.destination: raise HTTPException(400, "Destination is required")
    destination = (root / body.destination).resolve()
    try: destination.relative_to(root)
    except ValueError: raise HTTPException(400, "Destination escapes workspace")
    if destination.exists(): raise HTTPException(409, "Destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.rename(destination)
    return {"ok": True, "path": destination.relative_to(root).as_posix()}

class RunScript(BaseModel):
    variables: dict = {}

@app.post("/api/ansible/run/{name:path}")
def run_script(name: str, body: RunScript, user=Depends(require("perm:run_ansible"))):
    root, path = ansible_file_path(name)
    if path.suffix.lower() not in {".yml", ".yaml"}: raise HTTPException(400, "Запускать можно только YAML playbook")
    variables = dict(body.variables)
    with SessionLocal() as db:
        cfg = db.scalar(select(ProxmoxConfig).limit(1))
        if cfg and cfg.encrypted_sudo_pass: variables["ansible_sudo_pass"] = decrypt(cfg.encrypted_sudo_pass)
    return enqueue(f"Ansible: {name}", "ansible", path, variables)

class BashRunInput(BaseModel):
    target: str = "guests"
    vmids: list[int] = Field(default_factory=list)
    ips: dict[str, str] = Field(default_factory=dict)

@app.post("/api/scripts/run")
def run_bash_script(body: BashRunInput, script: str, user=Depends(require("perm:run_scripts"))):
    root = Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible")).resolve()
    path = (root / "Bash" / script).resolve()
    try: path.relative_to((root / "Bash").resolve())
    except ValueError: raise HTTPException(400, "Script path must remain inside Bash/")
    if not path.is_file() or path.suffix.lower() != ".sh": raise HTTPException(404, "Bash script not found")
    playbook = root / "run_bash.yml"
    if not playbook.is_file(): raise HTTPException(404, "run_bash.yml is missing")
    variables = {"bash_script": str(path)}
    hosts = {}
    title = f"Bash: {path.relative_to(root).as_posix()}"
    with SessionLocal() as db:
        cfg = db.scalar(select(ProxmoxConfig).limit(1))
        if not cfg: raise HTTPException(409, "Configure Proxmox connection first")
        if cfg.encrypted_sudo_pass: variables["ansible_sudo_pass"] = decrypt(cfg.encrypted_sudo_pass)
        credentials = {c.vmid: c for c in db.scalars(select(VMSSHCredential))}
        if body.target == "proxmox":
            host = cfg.ssh_host or urlparse(cfg.host).hostname
            hosts[host] = {"ansible_user": cfg.ssh_user, "ansible_python_interpreter": "/usr/bin/python3"}
            if cfg.ssh_private_key: variables["__ssh_key"] = decrypt(cfg.ssh_private_key)
        elif body.target == "guests":
            if not body.vmids: raise HTTPException(400, "Select at least one running VM")
            resources = proxmox("/cluster/resources", {"type": "vm"})
            by_id = {int(vm["vmid"]): vm for vm in resources if vm.get("type") == "qemu" and vm.get("status") == "running"}
            for job in db.scalars(select(Job).where(Job.kind == "create", Job.status == "success")):
                if not job.encrypted_vars: continue
                try:
                    saved = json.loads(decrypt(job.encrypted_vars))
                    for vm_data in (saved.get("vms") or {}).values():
                        vmid_saved = int(vm_data["vmid"])
                        if vm_data.get("ipaddress") and saved.get("cipassword") and vmid_saved not in credentials:
                            credentials[vmid_saved] = VMSSHCredential(vmid=vmid_saved, ip=vm_data["ipaddress"], username=saved.get("ciuser", "mavrin"), encrypted_password=encrypt(saved["cipassword"]))
                except Exception: continue
            labels = []
            for vmid in body.vmids:
                vm = by_id.get(int(vmid))
                if not vm: raise HTTPException(409, f"VMID {vmid} is not running")
                ip = body.ips.get(str(vmid))
                if ip:
                    import ipaddress
                    try:
                        address = ipaddress.IPv4Address(ip)
                        if address not in ipaddress.IPv4Network("192.168.0.0/24") or address in (ipaddress.IPv4Address("192.168.0.0"), ipaddress.IPv4Address("192.168.0.1"), ipaddress.IPv4Address("192.168.0.255")):
                            ip = None
                    except ValueError:
                        ip = None
                if not ip:
                    cfg_vm = proxmox(f"/nodes/{vm['node']}/qemu/{vmid}/config")
                    for value in (cfg_vm.get("ipconfig0", ""), cfg_vm.get("ipconfig1", "")):
                        found = re.search(r"(?:^|,)ip=([^/,]+)", value)
                        if found and found.group(1) != "dhcp": ip = found.group(1); break
                if not ip:
                    try:
                        net = proxmox(f"/nodes/{vm['node']}/qemu/{vmid}/agent/network-get-interfaces")
                        guest_ips = [entry["ip-address"] for interface in (net.get("result") or []) for entry in interface.get("ip-addresses", []) if entry.get("ip-address-type") == "ipv4" and not entry["ip-address"].startswith(("127.", "169.254."))]
                        ip = guest_ips[0] if guest_ips else None
                    except HTTPException: pass
                if not ip: raise HTTPException(409, f"IP address for VMID {vmid} is unknown")
                credential = credentials.get(vmid)
                host_vars = {"ansible_user": credential.username if credential else "mavrin", "ansible_python_interpreter": "/usr/bin/python3"}
                if credential and credential.encrypted_password: host_vars["ansible_password"] = decrypt(credential.encrypted_password)
                elif credential and credential.encrypted_ssh_key: variables.setdefault("__host_keys", {})[ip] = decrypt(credential.encrypted_ssh_key)
                elif cfg.ssh_private_key: variables.setdefault("__ssh_key", decrypt(cfg.ssh_private_key))
                hosts[ip] = host_vars
                labels.append(f"{vm.get('name', vmid).split('.')[0]} - {ip}")
            if len(labels) == 1: title += f" ({labels[0]})"
            elif labels: title += " (" + "; ".join(labels) + ")"
        else: raise HTTPException(400, "Target must be guests or proxmox")
    group = "proxmox" if body.target == "proxmox" else "guests"
    variables["__inventory"] = {"all": {"children": {group: {"hosts": hosts}}}}
    return enqueue(title, "script", playbook, variables)

@app.get("/api/settings")
def settings(user=Depends(require("perm:view_settings"))):
    return {"max_parallel_jobs": int(redis.get("max_parallel_jobs") or os.getenv("MAX_PARALLEL_JOBS", "2"))}

class SettingsInput(BaseModel):
    max_parallel_jobs: int = Field(ge=1, le=32)

@app.put("/api/settings")
def set_settings(body: SettingsInput, user=Depends(require("perm:manage_settings"))):
    redis.set("max_parallel_jobs", body.max_parallel_jobs)
    return {"ok": True, "max_parallel_jobs": body.max_parallel_jobs}

@app.websocket("/api/ws/jobs/{job_id}")
async def job_stream(websocket: WebSocket, job_id: str, token: str = ""):
    permitted = False
    try:
        payload = jwt.decode(token, SECRET, algorithms=[ALGORITHM])
        with SessionLocal() as db:
            user = db.scalar(select(User).where(User.username == payload.get("sub"), User.active.is_(True)))
            if not user: raise ValueError()
            if user.role == "admin":
                permitted = True
            else:
                group = db.get(PermissionGroup, user.permission_group_id) if user.permission_group_id else None
                permissions = json.loads(group.permissions or "{}") if group else {}
                permitted = bool(permissions.get("view_history") or permissions.get("view_overview") or permissions.get("view_scripts") or permissions.get("view_updates"))
        if not permitted: await websocket.close(code=4403); return
    except Exception:
        await websocket.close(code=4401); return
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if not job:
            await websocket.close(code=4404); return
        initial = job.log
    await websocket.accept()
    if initial: await websocket.send_json({"snapshot": initial, "progress": job.progress})
    pubsub = redis.pubsub()
    pubsub.subscribe(f"job:{job_id}")
    try:
        while True:
            item = await asyncio.to_thread(pubsub.get_message, ignore_subscribe_messages=True, timeout=1.0)
            if item:
                await websocket.send_text(item["data"])
            else:
                with SessionLocal() as db:
                    row = db.get(Job, job_id)
                    await websocket.send_json({"status": row.status if row else "unknown", "progress": row.progress if row else 0})
    except WebSocketDisconnect: pass
    finally: pubsub.close()
