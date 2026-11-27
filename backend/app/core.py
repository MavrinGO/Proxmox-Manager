import os
from cryptography.fernet import Fernet
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./proxmox.db")
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
pwd = CryptContext(schemes=["argon2"], deprecated="auto")
SECRET = os.getenv("SECRET_KEY", "local-development-secret-change-me")
ALGORITHM = "HS256"
oauth = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
key = os.getenv("ENCRYPTION_KEY", "")

def encrypt(value: str) -> str:
    if not key:
        raise HTTPException(503, "ENCRYPTION_KEY is not configured")
    return Fernet(key.encode()).encrypt(value.encode()).decode()

def decrypt(value: str) -> str:
    return Fernet(key.encode()).decrypt(value.encode()).decode()

def current_user(token: str = Depends(oauth)):
    from .models import PermissionGroup, User
    import json
    from sqlalchemy import select
    try:
        uid = jwt.decode(token, SECRET, algorithms=[ALGORITHM]).get("sub")
    except JWTError:
        raise HTTPException(401, "Invalid or expired session")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == uid, User.active.is_(True)))
        if not user:
            raise HTTPException(401, "User not found")
        group = db.get(PermissionGroup, user.permission_group_id) if user.permission_group_id else None
        try:
            user.permissions = json.loads(group.permissions) if group else {}
        except (TypeError, ValueError):
            user.permissions = {}
        user.permission_group = group.name if group else None
        db.expunge(user)
        return user

def require(*roles):
    def check(user=Depends(current_user)):
        allowed = user.role == "admin"
        for role in roles:
            if role.startswith("perm:") and user.permissions.get(role[5:], False):
                allowed = True
            elif role == user.role:
                allowed = True
        if not allowed:
            raise HTTPException(403, "Insufficient permissions")
        return user
    return check
