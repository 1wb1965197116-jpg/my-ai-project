import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/my-ai-project"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "app.sqlite3"
MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_URL = "https://api.openai.com/v1/chat/completions"

app = FastAPI(title="My AI Project API", version="2.0.0")
origins = [x.strip() for x in os.getenv("CORS_ORIGIN", "*").split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

class InputData(BaseModel):
    text: str = Field(min_length=1, max_length=12000)
    api_key: str = Field(min_length=20, max_length=128)

rate_buckets = {}

@contextmanager
def db():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

def init_db():
    with db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_hash TEXT UNIQUE NOT NULL,
                usage INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                input TEXT NOT NULL,
                output TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

@app.on_event("startup")
def startup():
    init_db()

def check_rate_limit(key: str, maximum: int = 20):
    now = time.time()
    bucket = rate_buckets.get(key)
    if not bucket or now >= bucket["reset"]:
        bucket = {"count": 0, "reset": now + 900}
    bucket["count"] += 1
    rate_buckets[key] = bucket
    if bucket["count"] > maximum:
        raise HTTPException(status_code=429, detail="Request limit reached. Wait 15 minutes and try again.")

@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "my-ai-project",
        "database": "sqlite",
        "ai_configured": bool(os.getenv("OPENAI_API_KEY")),
        "data_directory": str(DATA_DIR)
    }

@app.post("/signup")
def signup(request: Request):
    check_rate_limit("signup:" + (request.client.host if request.client else "unknown"), maximum=5)
    api_key = secrets.token_urlsafe(32)
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    try:
        with db() as connection:
            connection.execute("INSERT INTO users(api_key_hash) VALUES(?)", (digest,))
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Account storage is unavailable.")
    return {"api_key": api_key, "message": "Save this key securely; it cannot be recovered later."}

@app.post("/predict")
def predict(data: InputData, request: Request):
    api_key_hash = hashlib.sha256(data.api_key.encode("utf-8")).hexdigest()
    with db() as connection:
        user = connection.execute("SELECT id, usage FROM users WHERE api_key_hash=?", (api_key_hash,)).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key.")
    check_rate_limit("user:" + api_key_hash, maximum=20)

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY is not configured on the server.")

    payload = {
        "model": MODEL,
        "max_tokens": 1800,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant. Give clear, practical answers."},
            {"role": "user", "content": data.text}
        ]
    }
    req = urllib.request.Request(
        OPENAI_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            result = json.loads(response.read().decode("utf-8"))
        answer = result.get("choices", [{}])[0].get("message", {}).get("content")
        if not isinstance(answer, str):
            raise HTTPException(status_code=502, detail="AI provider returned an unexpected response.")
    except urllib.error.HTTPError as error:
        raise HTTPException(status_code=502, detail="AI provider request failed with HTTP " + str(error.code))
    except (urllib.error.URLError, TimeoutError):
        raise HTTPException(status_code=502, detail="AI provider is temporarily unavailable.")
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="AI provider returned invalid data.")

    with db() as connection:
        connection.execute("UPDATE users SET usage=usage+1 WHERE id=?", (user["id"],))
        connection.execute(
            "INSERT INTO memory(user_id,input,output) VALUES(?,?,?)",
            (user["id"], data.text, answer)
        )
        usage = connection.execute("SELECT usage FROM users WHERE id=?", (user["id"],)).fetchone()["usage"]
    return {"response": answer, "usage": usage}
