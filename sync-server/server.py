"""
TimeTo Sync Server — MVP (last-write-wins)

Endpoints:
  POST /backup?filename=<name>   — Upload a backup (JSON body)
  GET  /backup/latest            — Download the latest backup
  GET  /backup/list              — List all stored backups
  GET  /health                   — Health check

Storage: local filesystem (./backups/)
Auth: Bearer token (SYNC_TOKEN env var)
"""

import os
import json
import time
from pathlib import Path
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

app = FastAPI(title="TimeTo Sync Server", version="1.0.0")
security = HTTPBearer(auto_error=False)

BACKUP_DIR = Path(os.getenv("BACKUP_DIR", "./backups"))
SYNC_TOKEN = os.getenv("SYNC_TOKEN", "")
MAX_BACKUPS = int(os.getenv("MAX_BACKUPS", "50"))

BACKUP_DIR.mkdir(parents=True, exist_ok=True)


def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Verify Bearer token if SYNC_TOKEN is configured."""
    if not SYNC_TOKEN:
        return  # No auth configured
    if not credentials or credentials.credentials != SYNC_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing token")


@app.get("/health")
async def health():
    backups = sorted(BACKUP_DIR.glob("*.json"))
    return {
        "status": "ok",
        "backups_count": len(backups),
        "latest": backups[-1].name if backups else None,
        "server_time": int(time.time()),
    }


@app.post("/backup")
async def upload_backup(
    request: Request,
    filename: str = None,
    _: None = Depends(verify_token),
):
    """Accept a full backup JSON from TimeTo app."""
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Empty body")

    # Validate JSON
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    # Use provided filename or generate one
    if not filename:
        filename = f"backup_{int(time.time())}.json"

    # Sanitize filename
    safe_name = "".join(c for c in filename if c.isalnum() or c in "._-")
    if not safe_name.endswith(".json"):
        safe_name += ".json"

    # Save backup
    backup_path = BACKUP_DIR / safe_name
    backup_path.write_text(json.dumps(data, ensure_ascii=False))

    # Cleanup old backups (keep MAX_BACKUPS most recent)
    _cleanup_old_backups()

    # Extract metadata
    meta = {
        "filename": safe_name,
        "size_bytes": backup_path.stat().st_size,
        "backup_time": data.get("time"),
        "backup_type": data.get("type"),
        "device": data.get("system", {}).get("device", "unknown"),
        "tables": {k: len(v) for k, v in data.items() if isinstance(v, list)},
    }

    return JSONResponse(content={"status": "saved", **meta}, status_code=200)


@app.get("/backup/latest")
async def get_latest_backup(_: None = Depends(verify_token)):
    """Return the most recent backup."""
    backups = sorted(BACKUP_DIR.glob("*.json"))
    if not backups:
        raise HTTPException(status_code=404, detail="No backups found")

    # Find the latest by file mtime
    latest = max(backups, key=lambda p: p.stat().st_mtime)
    content = latest.read_text()

    return PlainTextResponse(
        content=content,
        media_type="application/json",
        headers={"X-Backup-Filename": latest.name},
    )


@app.get("/backup/list")
async def list_backups(_: None = Depends(verify_token)):
    """List all stored backups with metadata."""
    backups = sorted(BACKUP_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    items = []
    for b in backups:
        try:
            data = json.loads(b.read_text())
            items.append({
                "filename": b.name,
                "size_bytes": b.stat().st_size,
                "backup_time": data.get("time"),
                "device": data.get("system", {}).get("device", "unknown"),
                "type": data.get("type"),
            })
        except Exception:
            items.append({"filename": b.name, "size_bytes": b.stat().st_size, "error": "parse_failed"})

    return {"count": len(items), "backups": items}


def _cleanup_old_backups():
    """Keep only MAX_BACKUPS most recent backups."""
    backups = sorted(BACKUP_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
    while len(backups) > MAX_BACKUPS:
        oldest = backups.pop(0)
        oldest.unlink()


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8420"))
    uvicorn.run(app, host="0.0.0.0", port=port)
