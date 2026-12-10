"""Configuration management endpoints.

Each write endpoint serves three kinds of caller:
- JSON clients get JSON back, as before;
- htmx forms (HX-Request header) get the re-rendered list fragment to swap in;
- plain form posts (no JavaScript) are redirected back to the settings page.
"""
import sqlite3
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, ValidationError, field_validator

from shared.database import get_db_ctx
from api.routers.dashboard import templates

router = APIRouter(prefix="/config", tags=["config"])


class VipIn(BaseModel):
    """VIP sender input model."""

    pattern: str = Field(min_length=1)
    label: str = ""

    @field_validator("pattern")
    @classmethod
    def _normalise(cls, v: str) -> str:
        v = v.strip().lower()
        if not v:
            raise ValueError("pattern must not be blank")
        return v


class KeywordIn(BaseModel):
    """Keyword input model."""

    keyword: str = Field(min_length=1)
    weight: int = Field(default=5, ge=1, le=10)
    match_body: bool = True

    @field_validator("keyword")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("keyword must not be blank")
        return v


def _is_json(request: Request) -> bool:
    return request.headers.get("content-type", "").startswith("application/json")


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


async def _read_input(request: Request, model: type[BaseModel]) -> BaseModel:
    """Parse the body as JSON or form data; raise ValidationError if it is invalid."""
    if _is_json(request):
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        if not isinstance(data, dict):
            raise HTTPException(status_code=422, detail="Body must be a JSON object")
    else:
        data = {k: v for k, v in (await request.form()).items() if v != ""}
    return model.model_validate(data)


def _first_error(exc: ValidationError) -> str:
    err = exc.errors()[0]
    field = ".".join(str(p) for p in err.get("loc", ())) or "input"
    return f"{field}: {err['msg']}"


def _list_fragment(request: Request, kind: str, error: Optional[str] = None) -> HTMLResponse:
    table, template, key = {
        "vip": ("vip_senders", "_vip_list.html", "vip_senders"),
        "keywords": ("keywords", "_kw_list.html", "keywords"),
    }[kind]
    with get_db_ctx() as conn:
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
    return templates.TemplateResponse(
        request, template, {key: [dict(r) for r in rows], "error": error}
    )


def _respond_added(request: Request, kind: str, row: dict) -> Response:
    if _is_htmx(request):
        return _list_fragment(request, kind)
    if not _is_json(request):
        return RedirectResponse("/config", status_code=303)
    return row


def _respond_failed(request: Request, kind: str, status: int, message: str) -> Response:
    # htmx only swaps 2xx responses, so the error goes back inside a 200 fragment
    if _is_htmx(request):
        return _list_fragment(request, kind, error=message)
    if not _is_json(request):
        return RedirectResponse("/config", status_code=303)
    raise HTTPException(status_code=status, detail=message)


async def _add(request: Request, kind: str, model: type[BaseModel], sql: str, dup_msg: str):
    try:
        body = await _read_input(request, model)
    except ValidationError as exc:
        if _is_json(request):
            raise HTTPException(status_code=422, detail=exc.errors(include_url=False))
        return _respond_failed(request, kind, 422, _first_error(exc))

    table = "vip_senders" if kind == "vip" else "keywords"
    with get_db_ctx() as conn:
        try:
            row_id = conn.execute(sql, tuple(body.model_dump().values())).lastrowid
            conn.commit()
        except sqlite3.IntegrityError:
            return _respond_failed(request, kind, 400, dup_msg)
        row = dict(conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())
    return _respond_added(request, kind, row)


def _delete(request: Request, table: str, row_id: int, missing_msg: str) -> Response:
    with get_db_ctx() as conn:
        cursor = conn.execute(f"DELETE FROM {table} WHERE id=?", (row_id,))
        conn.commit()
    if cursor.rowcount == 0 and not _is_htmx(request):
        raise HTTPException(status_code=404, detail=missing_msg)
    if _is_htmx(request):
        # empty body + outerHTML swap removes the row from the page
        return HTMLResponse("")
    return {"deleted": row_id}


@router.get("/vip")
def list_vip():
    """List all VIP senders."""
    with get_db_ctx() as conn:
        rows = conn.execute("SELECT * FROM vip_senders ORDER BY id").fetchall()
        return [dict(r) for r in rows]


@router.post("/vip")
async def add_vip(request: Request):
    """Add a new VIP sender pattern (JSON or form body)."""
    return await _add(
        request, "vip", VipIn,
        "INSERT INTO vip_senders (pattern, label) VALUES (?,?)",
        "Pattern already exists",
    )


@router.delete("/vip/{vip_id}")
def delete_vip(request: Request, vip_id: int):
    """Delete a VIP sender pattern."""
    return _delete(request, "vip_senders", vip_id, "VIP not found")


@router.get("/keywords")
def list_keywords():
    """List all keywords."""
    with get_db_ctx() as conn:
        rows = conn.execute("SELECT * FROM keywords ORDER BY id").fetchall()
        return [dict(r) for r in rows]


@router.post("/keywords")
async def add_keyword(request: Request):
    """Add a new keyword (JSON or form body)."""
    return await _add(
        request, "keywords", KeywordIn,
        "INSERT INTO keywords (keyword, weight, match_body) VALUES (?,?,?)",
        "Keyword already exists",
    )


@router.delete("/keywords/{kw_id}")
def delete_keyword(request: Request, kw_id: int):
    """Delete a keyword."""
    return _delete(request, "keywords", kw_id, "Keyword not found")
