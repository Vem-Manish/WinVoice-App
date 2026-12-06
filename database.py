#
import os
from sqlalchemy import create_engine, Column, Integer, String, ForeignKey, text
try:
    from sqlalchemy.orm import declarative_base
except ImportError:
    from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
import bcrypt
from app_paths import DATA_DIR, load_app_env

load_app_env()

# --- CONNECT TO CLOUD DATABASE WITH SQLITE FALLBACK ---
DATABASE_URL = os.getenv("DATABASE_URL")

_LOCAL_DB = os.path.join(DATA_DIR, "winvoice.db")
_SQLITE_URL = f"sqlite:///{_LOCAL_DB}"

def _try_cloud(url: str):
    """Try to connect to cloud DB; return engine if successful, None otherwise."""
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    try:
        eng = create_engine(
            url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": 5}
        )
        # Test the connection immediately
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        print("Connected to Cloud Database (Supabase)")
        return eng
    except Exception as e:
        print(f"[DB] Supabase unavailable ({type(e).__name__}: {e}). Falling back to local SQLite.")
        return None

if DATABASE_URL:
    engine = _try_cloud(DATABASE_URL)
    if engine is None:
        engine = create_engine(_SQLITE_URL, connect_args={"check_same_thread": False})
        print(f"[DB] Using local SQLite: {_LOCAL_DB}")
else:
    print("[DB] No DATABASE_URL found. Using local SQLite.")
    engine = create_engine(_SQLITE_URL, connect_args={"check_same_thread": False})

_using_sqlite = engine.url.drivername.startswith("sqlite")
_local_engine = engine if _using_sqlite else create_engine(_SQLITE_URL, connect_args={"check_same_thread": False})
LocalSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_local_engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, index=True)
    email = Column(String, unique=True, index=True)
    hashed_password = Column(String)
    shortcuts = relationship("Shortcut", back_populates="owner")


class Shortcut(Base):
    __tablename__ = "shortcuts"
    id = Column(Integer, primary_key=True, index=True)
    trigger = Column(String)
    action = Column(String)
    owner_email = Column(String, ForeignKey("users.email"))
    owner = relationship("User", back_populates="shortcuts")


def init_db():
    # This creates the tables in the Cloud DB automatically!
    Base.metadata.create_all(bind=engine)
    if _local_engine is not engine:
        Base.metadata.create_all(bind=_local_engine)


def sync_local_user_cache(username: str, email: str, hashed_password: str) -> None:
    """Cache verified cloud credentials in local SQLite for temporary offline login fallback."""
    if not email or not (hashed_password or "").strip():
        return
    clean_email = email.strip().lower()
    s = LocalSessionLocal()
    try:
        Base.metadata.create_all(bind=_local_engine)
        u = s.query(User).filter(User.email == clean_email).first()
        if u:
            u.username = username
            u.hashed_password = hashed_password
        else:
            s.add(User(username=username, email=clean_email, hashed_password=hashed_password))
        s.commit()
    except Exception:
        s.rollback()
    finally:
        s.close()


def get_local_cached_user(email: str):
    """Look up a previously synced local user record; returns detached (username, email, hashed_password) or None."""
    if not email:
        return None
    clean_email = email.strip().lower()
    s = LocalSessionLocal()
    try:
        u = s.query(User).filter(User.email == clean_email).first()
        if u and (u.hashed_password or "").strip():
            return {"username": u.username, "email": u.email, "hashed_password": u.hashed_password}
        return None
    except Exception:
        return None
    finally:
        s.close()


def _pw_bytes(password: str) -> bytes:
    """Truncate UTF-8 password bytes to bcrypt's 72-byte hard limit."""
    return (password or "").encode("utf-8")[:72]


def verify_password(plain_password, hashed_password):
    if not plain_password or not hashed_password:
        return False
    try:
        return bcrypt.checkpw(_pw_bytes(plain_password), hashed_password.encode("utf-8"))
    except Exception:
        return False


def get_password_hash(password):
    return bcrypt.hashpw(_pw_bytes(password), bcrypt.gensalt()).decode("utf-8")