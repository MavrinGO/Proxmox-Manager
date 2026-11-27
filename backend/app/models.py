from datetime import datetime, timezone
from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase): pass

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default="operator")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    permission_group_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

class PermissionGroup(Base):
    __tablename__ = "permission_groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    permissions: Mapped[str] = mapped_column(Text, default="{}")

class ProxmoxConfig(Base):
    __tablename__ = "proxmox_config"
    id: Mapped[int] = mapped_column(primary_key=True)
    host: Mapped[str] = mapped_column(String(255))
    ssh_host: Mapped[str] = mapped_column(String(255), default="")
    node: Mapped[str] = mapped_column(String(100))
    user: Mapped[str] = mapped_column(String(255))
    ssh_user: Mapped[str] = mapped_column(String(100), default="mavrin")
    token_id: Mapped[str] = mapped_column(String(255))
    token_secret: Mapped[str] = mapped_column(Text)
    ssh_private_key: Mapped[str] = mapped_column(Text, default="")
    encrypted_sudo_pass: Mapped[str] = mapped_column(Text, default="")
    verify_ssl: Mapped[bool] = mapped_column(Boolean, default=True)

class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(30), default="queued")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    log: Mapped[str] = mapped_column(Text, default="")
    playbook: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_vars: Mapped[str | None] = mapped_column(Text, nullable=True)

class VMReservation(Base):
    __tablename__ = "vm_reservations"
    __table_args__ = (UniqueConstraint("vmid"), UniqueConstraint("ip"), UniqueConstraint("name"))
    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    vmid: Mapped[int] = mapped_column(Integer)
    ip: Mapped[str] = mapped_column(String(45))
    name: Mapped[str] = mapped_column(String(100))

class VMSSHCredential(Base):
    __tablename__ = "vm_ssh_credentials"
    vmid: Mapped[int] = mapped_column(Integer, primary_key=True)
    ip: Mapped[str] = mapped_column(String(45), unique=True)
    username: Mapped[str] = mapped_column(String(100))
    encrypted_password: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_ssh_key: Mapped[str | None] = mapped_column(Text, nullable=True)

class ApplicationGroup(Base):
    __tablename__ = "application_groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)

class ApplicationLink(Base):
    __tablename__ = "application_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    url: Mapped[str] = mapped_column(String(2048))
    comment: Mapped[str] = mapped_column(Text, default="")
    icon: Mapped[str] = mapped_column(Text, default="Globe")
    group_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    open_count: Mapped[int] = mapped_column(Integer, default=0)
    last_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
