import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, require_admin, require_csrf
from app.models.models import JobSource, User
from app.services.discovery.connectors import CONNECTOR_TYPES, FUTURE_CONNECTORS, _extract_slug
from app.services.discovery.runner import run_source

router = APIRouter(prefix="/sources", tags=["discovery"])


DEFAULT_PUBLIC_SOURCES = [
    {
        "name": "Remotive Remote Jobs",
        "base_url": "https://remotive.com",
        "connector_type": "remotive",
        "config": {"automation_permitted": False, "rate_limit_seconds": 2},
    },
    {
        "name": "We Work Remotely RSS",
        "base_url": "https://weworkremotely.com",
        "connector_type": "rss",
        "config": {
            "feed_url": "https://weworkremotely.com/remote-jobs.rss",
            "company": "We Work Remotely",
            "automation_permitted": False,
            "rate_limit_seconds": 2,
        },
    },
]


class SourceInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=512)
    connector_type: str
    config: dict = {}


def _serialize_source(source: JobSource) -> dict:
    try:
        config = json.loads(source.config_json or "{}")
    except json.JSONDecodeError:
        config = {}
    return {
        "id": source.id,
        "name": source.name,
        "base_url": source.base_url,
        "connector_type": source.connector_type,
        "is_active": source.is_active,
        "reliability_score": source.reliability_score,
        "last_success_at": source.last_success_at,
        "automation_permitted": bool(config.get("automation_permitted", False)),
    }


def _normalize_source_config(connector_type: str, base_url: str, config: dict) -> dict:
    normalized = dict(config or {})
    if connector_type == "greenhouse" and normalized.get("board_token"):
        normalized["board_token"] = _extract_slug(str(normalized["board_token"]))
    elif connector_type == "lever" and normalized.get("site"):
        normalized["site"] = _extract_slug(str(normalized["site"]))
    elif connector_type == "rss":
        normalized.setdefault("feed_url", base_url)
    elif connector_type == "authorized_career_page":
        normalized.setdefault("url", base_url)
    return normalized


@router.get("")
def list_sources(_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[dict]:
    return [_serialize_source(source) for source in db.scalars(select(JobSource).order_by(JobSource.name))]


@router.post("")
def create_source(payload: SourceInput, _admin: User = Depends(require_admin), _csrf=Depends(require_csrf), db: Session = Depends(get_db)) -> dict[str, str]:
    if payload.connector_type not in CONNECTOR_TYPES:
        raise HTTPException(status_code=422, detail=f"Unsupported connector; future connectors reserved: {sorted(FUTURE_CONNECTORS)}")
    existing = db.scalar(select(JobSource).where((JobSource.name == payload.name) | (JobSource.base_url == payload.base_url)))
    if existing is not None:
        raise HTTPException(status_code=409, detail="A job source with this name or base URL already exists")
    config = _normalize_source_config(payload.connector_type, payload.base_url, payload.config)
    source = JobSource(name=payload.name, base_url=payload.base_url, connector_type=payload.connector_type, config_json=json.dumps(config))
    db.add(source)
    db.commit()
    return {"id": source.id}


@router.post("/seed-defaults")
def seed_default_sources(_admin: User = Depends(require_admin), _csrf=Depends(require_csrf), db: Session = Depends(get_db)) -> dict:
    created = 0
    for item in DEFAULT_PUBLIC_SOURCES:
        exists = db.scalar(
            select(JobSource).where(
                (JobSource.name == item["name"]) | (JobSource.base_url == item["base_url"])
            )
        )
        if exists is None:
            db.add(
                JobSource(
                    name=item["name"],
                    base_url=item["base_url"],
                    connector_type=item["connector_type"],
                    config_json=json.dumps(item["config"]),
                )
            )
            created += 1
    db.commit()
    sources = [_serialize_source(s) for s in db.scalars(select(JobSource).order_by(JobSource.name))]
    return {"created": created, "sources": sources}


@router.post("/{source_id}/toggle")
def toggle_source(source_id: str, _admin: User = Depends(require_admin), _csrf=Depends(require_csrf), db: Session = Depends(get_db)) -> dict[str, bool]:
    source = db.get(JobSource, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    source.is_active = not source.is_active
    db.commit()
    return {"is_active": source.is_active}


@router.post("/{source_id}/toggle-automation")
def toggle_source_automation(source_id: str, _admin: User = Depends(require_admin), _csrf=Depends(require_csrf), db: Session = Depends(get_db)) -> dict[str, bool]:
    source = db.get(JobSource, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    try:
        config = json.loads(source.config_json or "{}")
    except json.JSONDecodeError:
        config = {}
    config["automation_permitted"] = not bool(config.get("automation_permitted", False))
    source.config_json = json.dumps(config)
    db.commit()
    return {"automation_permitted": bool(config["automation_permitted"])}


@router.delete("/{source_id}")
def delete_source(source_id: str, _admin: User = Depends(require_admin), _csrf=Depends(require_csrf), db: Session = Depends(get_db)) -> dict[str, str]:
    source = db.get(JobSource, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    db.delete(source)
    db.commit()
    return {"status": "deleted"}


@router.post("/{source_id}/run")
def run_single_source(source_id: str, _admin: User = Depends(require_admin), _csrf=Depends(require_csrf), db: Session = Depends(get_db)) -> dict:
    source = db.get(JobSource, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    history = run_source(db, source)
    return {
        "status": history.status,
        "fetched_count": history.fetched_count,
        "created_count": history.created_count,
        "updated_count": history.updated_count,
        "error_message": history.error_message,
    }
