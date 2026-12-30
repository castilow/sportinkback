from dotenv import load_dotenv
from pathlib import Path as _Path
ROOT_DIR = _Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

import asyncio
import io
import logging
import os
import uuid
from datetime import datetime, timezone, timedelta, date
from typing import List, Optional, Literal

import requests  # used only by RFFM scraping (kept local to this module)
from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request, Response, UploadFile, File, Form, Query, Header
from fastapi.responses import StreamingResponse, Response as FastAPIResponse
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field, EmailStr
from players_store import TEMPORADA
# pandas/reportlab se importan lazy en export Excel/PDF para cold start más rápido

# Shared infrastructure lives in deps.py (imported by the feature routers too)
from deps import (
    db, logger, APP_NAME, MAX_UPLOAD_BYTES,
    now_iso, rate_limit_ip,
    init_storage, put_object, get_object,
    set_auth_cookies, clear_auth_cookies, sign_in_with_supabase, sign_out_supabase,
    change_own_password, invalidate_user_cache,
    get_current_user, require_roles, require_club_context,
    resolve_app_user_from_token,
    ensure_supabase_staff_user, delete_supabase_auth_user, sign_up_with_supabase,
    supabase_admin_find_user_by_email,
)

CATEGORIES = ["Debutantes", "Prebenjamín", "Benjamín", "Alevín", "Infantil", "Cadete", "Juvenil", "Senior/Filial", "Femenino"]
ENTITIES = ("club", "fundacion")
ROLES = ("admin", "coordinator", "coach", "office", "physio")
KIT_ITEM_CODES = [
    ("camiseta", "Camiseta entrenamiento"),
    ("equipacion_blanca", "Equipacion blanca"),
    ("equipacion_azul", "Equipacion azul"),
    ("calcetines_blancos", "Calcetines blancos"),
    ("calcetines_azules", "Calcetines azules"),
    ("pantalon_largo", "Pantalon largo"),
    ("pantalon_corto", "Pantalon corto"),
    ("sudadera", "Sudadera"),
    ("abrigo", "Abrigo"),
    ("mochila", "Mochila"),
    ("chubasquero", "Chubasquero"),
]

app = FastAPI(title="Rayo Majadahonda Digital API")
api_router = APIRouter(prefix="")


# ------------------ Models ------------------
class LoginIn(BaseModel):
    email: EmailStr
    password: str


class UserCreate(BaseModel):
    email: EmailStr
    password: str
    name: str
    role: Literal["admin", "coordinator", "coach", "office", "physio"]
    assigned_teams: List[str] = []


class SelfSignupIn(BaseModel):
    """Alta de una persona del club. No crea clubes: entra en el que ya existe."""
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    # 'admin' no se puede pedir: la dirección se asigna a mano.
    requested_role: Literal["coordinator", "coach", "office", "physio"]


class ApproveUserIn(BaseModel):
    role: Literal["admin", "coordinator", "coach", "office", "physio"]
    assigned_teams: List[str] = []


class UserOut(BaseModel):
    id: str
    email: str
    name: str
    role: str
    assigned_teams: List[str] = []
    created_at: Optional[str] = None


class PlayerIn(BaseModel):
    name: str
    dni: str = ""
    birthdate: Optional[str] = None  # ISO date
    category: str
    team: str = ""
    team_id: Optional[str] = None
    entity: Literal["club", "fundacion"] = "club"
    payment_status: bool = True  # True = al día
    insurance_expiry: Optional[str] = None  # ISO date
    dni_expiry: Optional[str] = None
    phone: str = ""
    email: str = ""
    notes: str = ""


class PlayerOut(PlayerIn):
    id: str
    created_at: Optional[str] = None


class AttendanceIn(BaseModel):
    date: str  # ISO date
    team: str
    category: str
    records: List[dict]  # [{player_id, present: bool}]


class MinutesIn(BaseModel):
    date: str
    team: str
    category: str
    opponent: str = ""
    total_match_minutes: int = 60
    records: List[dict]  # [{player_id, minutes}]


class InjuryIn(BaseModel):
    player_id: str
    status: Literal["Disponible", "Duda", "Baja"]
    notes: str = ""
    reason: str = ""
    estimated_return_days: Optional[int] = None
    diagnosis: str = ""
    body_area: str = ""
    treatment_plan: str = ""


class IncidentIn(BaseModel):
    title: str
    description: str
    location: str = ""
    severity: Literal["baja", "media", "alta"] = "media"


class InventoryItemIn(BaseModel):
    item: str
    quantity: int
    assigned_to_team: str = ""
    assigned_to_user_id: str = ""
    status: str = "ok"
    category: str = "material"  # material | ropa
    sku: str = ""  # código de prenda (camiseta, sudadera...)
    size: str = ""


class InventoryConfirmIn(BaseModel):
    status: Literal["ok", "deteriorado", "perdido"]
    notes: str = ""


class InventoryUpdateIn(BaseModel):
    item: Optional[str] = None
    quantity: Optional[int] = None
    assigned_to_team: Optional[str] = None
    status: Optional[str] = None
    category: Optional[str] = None
    sku: Optional[str] = None
    size: Optional[str] = None


class PaymentConceptIn(BaseModel):
    concept: Literal["matricula", "mensualidad", "ropa"]
    amount: float = 0
    status: Literal["pagado", "por_pagar", "becado"] = "por_pagar"
    method: Literal["efectivo", "tarjeta", "transferencia", ""] = ""
    paid_at: Optional[str] = None
    notes: str = ""


class PlayerBillingIn(BaseModel):
    scholarship: bool = False
    scholarship_pct: float = 0
    scholarship_notes: str = ""
    payments: List[PaymentConceptIn] = Field(default_factory=list)


class GuardianIn(BaseModel):
    """Padre/madre o tutor. orden 1 y 2, como en public.guardians."""
    orden: Literal[1, 2]
    nombre: str = ""
    dni: str = ""
    telefono: str = ""
    email: str = ""
    titular_pago: bool = False


class BankAccountIn(BaseModel):
    entidad: str = ""
    titular: str = ""
    iban: str = ""
    paga_en_tienda: bool = False


class OfficePlayerUpdateIn(BaseModel):
    payment_status: Optional[bool] = None
    scholarship: Optional[bool] = None
    scholarship_pct: Optional[float] = None
    scholarship_notes: Optional[str] = None
    billing: Optional[PlayerBillingIn] = None
    guardians: Optional[List[GuardianIn]] = None
    bank: Optional[BankAccountIn] = None
    empadronado: Optional[bool] = None


class PlayerRegistrationIn(BaseModel):
    name: str
    dni: str = ""
    birthdate: Optional[str] = None
    category: str
    team: str = ""
    entity: Literal["club", "fundacion"] = "club"
    phone: str = ""
    email: str = ""
    notes: str = ""
    scholarship: bool = False
    scholarship_pct: float = 0
    scholarship_notes: str = ""
    payments: List[PaymentConceptIn] = Field(default_factory=list)


class PlayerKitItemIn(BaseModel):
    code: str
    label: str
    quantity: int = 1
    size: str = ""
    status: Literal["pendiente", "entregado", "incidencia"] = "pendiente"
    notes: str = ""


class PlayerKitIn(BaseModel):
    season: str = "20" + TEMPORADA.replace("-", "/")
    items: List[PlayerKitItemIn] = Field(default_factory=list)
    notes: str = ""


class InjuryFollowUpIn(BaseModel):
    status: Literal["Disponible", "Duda", "Baja"]
    notes: str = ""
    estimated_return_days: Optional[int] = None
    diagnosis: str = ""
    body_area: str = ""
    treatment_plan: str = ""


class ReminderSendIn(BaseModel):
    player_id: str
    channel: Literal["whatsapp", "email"]
    message: str = ""


# ------------------ Utils ------------------
def semaforo_for_expiry(expiry_iso: Optional[str]) -> str:
    if not expiry_iso:
        return "red"
    try:
        d = datetime.fromisoformat(expiry_iso.replace("Z", "+00:00")).date() if "T" in expiry_iso else date.fromisoformat(expiry_iso)
    except Exception:
        return "red"
    today = date.today()
    days = (d - today).days
    if days < 0:
        return "red"
    if days < 15:
        return "orange"
    if days < 30:
        return "orange"
    return "green"


def enrich_player(p: dict) -> dict:
    p.pop("_id", None)
    p["entity"] = p.get("entity") or "club"
    billing = p.get("billing")
    if not billing:
        billing = default_billing(
            scholarship=bool(p.get("scholarship")),
            scholarship_pct=float(p.get("scholarship_pct") or 0),
            scholarship_notes=p.get("scholarship_notes") or "",
        )
        # Si solo había payment_status histórico, respétalo en matrícula
        if p.get("payment_status") is True:
            for pay in billing["payments"]:
                pay["status"] = "pagado"
            billing["pending_concepts"] = []
            billing["pending_amount"] = 0
            billing["all_paid"] = True
        elif p.get("payment_status") is False:
            billing["all_paid"] = False
    p["billing"] = billing
    p["scholarship"] = bool(billing.get("scholarship"))
    p["scholarship_pct"] = billing.get("scholarship_pct", 0)
    p["scholarship_notes"] = billing.get("scholarship_notes", "")
    p["payment_status"] = bool(billing.get("all_paid", p.get("payment_status")))
    p["payment_semaforo"] = "green" if p.get("payment_status") else "red"
    if "insurance_semaforo" not in p:
        p["insurance_semaforo"] = semaforo_for_expiry(p.get("insurance_expiry"))
    if "dni_semaforo" not in p:
        p["dni_semaforo"] = semaforo_for_expiry(p.get("dni_expiry"))
    p["has_attention"] = player_has_attention(p)
    return p


def scoped(user: dict, query: Optional[dict] = None) -> dict:
    """Añade el club del usuario a una consulta. Sin club, no hay resultados.

    Estas colecciones viven en app_documents y hasta ahora no filtraban por
    club: con más de un club en la base, cada uno veía el inventario, las
    incidencias, la asistencia y los tickets de los demás.
    """
    q = dict(query or {})
    q["club_id"] = require_club_context(user)
    return q


def stamped(user: dict, doc: dict) -> dict:
    """Marca un documento nuevo con el club de quien lo crea."""
    doc["club_id"] = require_club_context(user)
    return doc


# ------------------ Visibilidad de datos sensibles ------------------
# El IBAN y el DNI de los tutores son datos personales de familias con
# menores. Solo dirección y oficina ven el IBAN completo; coordinación lo ve
# enmascarado; entrenadores y fisio no ven datos bancarios en absoluto.
IBAN_FULL_ROLES = ("admin", "office")
BANK_VISIBLE_ROLES = ("admin", "office", "coordinator")
GUARDIAN_DNI_ROLES = ("admin", "office", "coordinator")


def mask_iban(iban: str) -> str:
    clean = (iban or "").replace(" ", "").strip()
    if not clean:
        return ""
    if len(clean) <= 4:
        return "••••"
    return f"•••• {clean[-4:]}"


def mask_player_for_role(player: dict, role: Optional[str]) -> dict:
    """Recorta los campos sensibles según el rol de quien consulta."""
    out = dict(player)
    bank = dict(out.get("bank") or {})
    if role not in BANK_VISIBLE_ROLES:
        out.pop("bank", None)
    elif bank:
        if role not in IBAN_FULL_ROLES:
            bank["iban"] = mask_iban(bank.get("iban"))
            bank["iban_masked"] = True
        out["bank"] = bank
    if role not in GUARDIAN_DNI_ROLES:
        out["guardians"] = [
            {k: v for k, v in g.items() if k != "dni"}
            for g in (out.get("guardians") or [])
        ]
    return out


def player_has_attention(p: dict) -> bool:
    payment_level = "green" if p.get("payment_status") else "red"
    insurance_level = semaforo_for_expiry(p.get("insurance_expiry"))
    dni_level = semaforo_for_expiry(p.get("dni_expiry"))
    return payment_level != "green" or insurance_level != "green" or dni_level != "green"


def summarize_kit_items(items: List[dict]) -> dict:
    total = len(items or [])
    delivered = sum(1 for item in items or [] if item.get("status") == "entregado")
    incidents = sum(1 for item in items or [] if item.get("status") == "incidencia")
    pending = sum(1 for item in items or [] if item.get("status") == "pendiente")
    if total == 0:
        status = "missing"
    elif incidents > 0:
        status = "issue"
    elif delivered == total:
        status = "complete"
    else:
        status = "partial"
    return {
        "status": status,
        "total_items": total,
        "delivered_items": delivered,
        "pending_items": pending,
        "issue_items": incidents,
    }


DEFAULT_BILLING_CONCEPTS = ("matricula", "mensualidad", "ropa")


def default_billing(payments: Optional[List[dict]] = None, scholarship: bool = False, scholarship_pct: float = 0, scholarship_notes: str = "") -> dict:
    by_concept = {p.get("concept"): p for p in (payments or []) if p.get("concept")}
    normalized = []
    for concept in DEFAULT_BILLING_CONCEPTS:
        current = by_concept.get(concept) or {}
        status = current.get("status") or ("becado" if scholarship else "por_pagar")
        method = current.get("method") or ""
        if status != "pagado":
            method = method if status == "becado" else (method or "")
        normalized.append({
            "concept": concept,
            "amount": float(current.get("amount") or 0),
            "status": status,
            "method": method if status == "pagado" else ("" if status != "becado" else method),
            "paid_at": current.get("paid_at"),
            "notes": current.get("notes") or "",
        })
    pending = [p for p in normalized if p["status"] == "por_pagar"]
    return {
        "scholarship": bool(scholarship),
        "scholarship_pct": float(scholarship_pct or 0),
        "scholarship_notes": scholarship_notes or "",
        "payments": normalized,
        "pending_concepts": [p["concept"] for p in pending],
        "pending_amount": round(sum(p["amount"] for p in pending), 2),
        "all_paid": len(pending) == 0,
    }


def apply_billing_to_player(player: dict, billing: dict) -> dict:
    out = dict(player)
    out["billing"] = billing
    out["scholarship"] = billing.get("scholarship", False)
    out["scholarship_pct"] = billing.get("scholarship_pct", 0)
    out["scholarship_notes"] = billing.get("scholarship_notes", "")
    out["payment_status"] = bool(billing.get("all_paid"))
    return out


def stock_priority(quantity: int) -> str:
    """Semáforo de stock ropa: <20 alta, <70 media, >=70 baja (umbrales provisionales)."""
    qty = int(quantity or 0)
    if qty < 20:
        return "high"
    if qty < 70:
        return "medium"
    return "low"


async def deduct_inventory_for_kit_delivery(previous_items: List[dict], next_items: List[dict], club_id: str):
    """Descuenta stock de ropa al pasar prendas a 'entregado'."""
    prev_map = {item.get("code"): item for item in (previous_items or [])}
    for item in next_items or []:
        code = item.get("code")
        if not code or item.get("status") != "entregado":
            continue
        prev = prev_map.get(code) or {}
        if prev.get("status") == "entregado":
            continue
        qty = max(1, int(item.get("quantity") or 1))
        size = (item.get("size") or "").strip()
        candidates = await db.inventory.find(
            {"category": "ropa", "sku": code, "club_id": club_id},
            {"_id": 0},
        ).to_list(50)
        if size:
            sized = [c for c in candidates if (c.get("size") or "").strip().lower() == size.lower()]
            if sized:
                candidates = sized
        if not candidates:
            # Fallback: match by item name containing label
            label = (item.get("label") or code).lower()
            candidates = [
                c for c in await db.inventory.find({"category": "ropa", "club_id": club_id}, {"_id": 0}).to_list(200)
                if label in (c.get("item") or "").lower() or code in (c.get("item") or "").lower()
            ]
        if not candidates:
            continue
        target = sorted(candidates, key=lambda c: int(c.get("quantity") or 0), reverse=True)[0]
        new_qty = max(0, int(target.get("quantity") or 0) - qty)
        await db.inventory.update_one(
            {"id": target["id"], "club_id": club_id},
            {"$set": {"quantity": new_qty, "updated_at": now_iso()}},
        )


# ------------------ Auth endpoints ------------------
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_MINUTES = 15
# Lockout en memoria: evita 4–6 round-trips a BD en cada login (antes por JSONB).
_LOGIN_ATTEMPTS: dict[str, dict] = {}


async def _get_login_attempts(identifier: str) -> dict:
    return _LOGIN_ATTEMPTS.get(identifier) or {"identifier": identifier, "count": 0, "locked_until": None}


async def _register_failed_login(identifier: str):
    record = await _get_login_attempts(identifier)
    count = record.get("count", 0) + 1
    update = {"identifier": identifier, "count": count, "last_attempt": now_iso()}
    if count >= LOGIN_MAX_ATTEMPTS:
        update["locked_until"] = (datetime.now(timezone.utc) + timedelta(minutes=LOGIN_LOCKOUT_MINUTES)).isoformat()
    _LOGIN_ATTEMPTS[identifier] = update


async def _clear_login_attempts(identifier: str):
    _LOGIN_ATTEMPTS.pop(identifier, None)


async def _check_login_lockout(identifier: str):
    record = _LOGIN_ATTEMPTS.get(identifier)
    if not record:
        return
    locked_until = record.get("locked_until")
    if not locked_until:
        return
    try:
        until = datetime.fromisoformat(locked_until)
    except Exception:
        return
    if datetime.now(timezone.utc) < until:
        remaining = int((until - datetime.now(timezone.utc)).total_seconds() / 60) + 1
        raise HTTPException(
            status_code=429,
            detail=f"Demasiados intentos fallidos. Vuelve a intentarlo en {remaining} minuto(s).",
        )
    # Lockout expired: reset
    await _clear_login_attempts(identifier)


@api_router.post("/auth/login")
async def login(data: LoginIn, request: Request, response: Response):
    email = data.email.lower()
    # Prefer client-provided real IP from ingress; fallback to direct client host.
    xff = request.headers.get("x-forwarded-for", "")
    ip = xff.split(",")[0].strip() if xff else (request.client.host if request.client else "unknown")
    identifier = f"{ip}:{email}"
    # Also lock purely by email to prevent IP-rotation brute force.
    email_identifier = f"email:{email}"

    await _check_login_lockout(identifier)
    await _check_login_lockout(email_identifier)

    session = None
    try:
        session = sign_in_with_supabase(email, data.password)
    except HTTPException:
        await _register_failed_login(identifier)
        await _register_failed_login(email_identifier)
        raise HTTPException(status_code=401, detail="Credenciales inválidas")

    auth_user = session.get("user") or {}
    set_auth_cookies(response, session["access_token"], session["refresh_token"])

    # Resolver identidad (profiles SQL o app_documents). Permite altas públicas
    # que solo existen en public.profiles, y cuentas pending de onboarding.
    try:
        enriched = await resolve_app_user_from_token(session["access_token"])
    except HTTPException:
        await _register_failed_login(identifier)
        await _register_failed_login(email_identifier)
        clear_auth_cookies(response)
        raise

    if not enriched or not enriched.get("role"):
        await _register_failed_login(identifier)
        await _register_failed_login(email_identifier)
        clear_auth_cookies(response)
        raise HTTPException(status_code=401, detail="Usuario no autorizado en esta aplicación")

    # Sincronizar documento legacy users para compatibilidad
    if enriched.get("role") != "pending":
        existing = await db.users.find_one({"email": email}, {"_id": 0})
        if not existing:
            await db.users.insert_one({
                "id": enriched.get("id") or auth_user.get("id"),
                "auth_user_id": auth_user.get("id"),
                "email": email,
                "name": enriched.get("name") or email,
                "role": enriched.get("role"),
                "assigned_teams": enriched.get("assigned_teams") or [],
                "club_id": enriched.get("club_id"),
                "created_at": now_iso(),
            })
        elif existing.get("auth_user_id") != auth_user.get("id"):
            await db.users.update_one(
                {"id": existing["id"]},
                {"$set": {"auth_user_id": auth_user.get("id"), "club_id": enriched.get("club_id")}},
            )

    await _clear_login_attempts(identifier)
    await _clear_login_attempts(email_identifier)
    return enriched


@api_router.post("/auth/signup", status_code=202)
async def self_signup(data: SelfSignupIn, request: Request):
    """Alta pública de una persona DEL CLUB.

    Crea la cuenta en Supabase Auth y un usuario con rol "pending": no ve
    nada hasta que dirección o coordinación lo aprueba desde Usuarios.
    """
    await rate_limit_ip(request, "self_signup", max_hits=5, window_s=3600)
    email = data.email.lower()

    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Ya existe una cuenta con ese correo. Inicia sesión.")

    club_id = await _fetch_default_club_id()
    if not club_id:
        raise HTTPException(status_code=503, detail="El club no está configurado. Avisa a dirección.")

    signup = await asyncio.to_thread(
        sign_up_with_supabase, email, data.password, name=data.name.strip()
    )
    auth_user = signup.get("user") or {}

    await db.users.insert_one({
        "id": str(uuid.uuid4()),
        "auth_user_id": auth_user.get("id"),
        "email": email,
        "name": data.name.strip(),
        "role": "pending",
        "requested_role": data.requested_role,
        "assigned_teams": [],
        "club_id": club_id,
        "created_at": now_iso(),
    })
    return {
        "status": "pending_approval",
        "email": email,
        "message": "Cuenta creada. Verifica tu correo; dirección debe aprobar tu acceso.",
    }


@api_router.post("/auth/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get("access_token")
    if token:
        invalidate_user_cache(token)
        sign_out_supabase(token)
    clear_auth_cookies(response)
    return {"ok": True}


@api_router.get("/auth/me")
async def me(user: dict = Depends(get_current_user)):
    # platform_admin: dueños de Sportink (entran directos al Panel de Sportink).
    from routes import billing as _billing
    try:
        platform = await _billing.is_platform_admin(user)
    except Exception:
        platform = False
    return {**user, "platform_admin": platform}


class ChangePasswordIn(BaseModel):
    new_password: str = Field(min_length=8, max_length=200)


@api_router.post("/auth/change-password")
async def change_password(data: ChangePasswordIn, request: Request, user: dict = Depends(get_current_user)):
    """Ajustes de cuenta: el propio usuario cambia SU contraseña (no la de otros)."""
    token = request.cookies.get("access_token")
    if not token:
        raise HTTPException(status_code=401, detail="No autenticado")
    change_own_password(token, data.new_password)
    return {"ok": True}


# ------------------ User management (admin) ------------------
# Roles que cada rol puede crear/gestionar. Coordinación no puede crear
# dirección: si pudiera, cualquier coordinador se autoascendería a admin.
ASSIGNABLE_ROLES = {
    "admin": ("admin", "coordinator", "coach", "office", "physio"),
    "coordinator": ("coordinator", "coach", "office", "physio"),
}


@api_router.get("/users")
async def list_users(user=Depends(require_roles("admin", "coordinator"))):
    club_id = require_club_context(user)
    users = await db.users.find({"club_id": club_id}, {"_id": 0, "password_hash": 0}).to_list(500)
    users = [u for u in users if u.get("club_id") == club_id]
    return users


@api_router.get("/users/assignable-roles")
async def assignable_roles(user=Depends(require_roles("admin", "coordinator"))):
    """Roles que el usuario autenticado puede asignar al crear una cuenta."""
    return {"roles": list(ASSIGNABLE_ROLES.get(user.get("role"), ()))}


@api_router.post("/users")
async def create_user(data: UserCreate, user=Depends(require_roles("admin", "coordinator"))):
    club_id = require_club_context(user)
    allowed_roles = ASSIGNABLE_ROLES.get(user.get("role"), ())
    if data.role not in allowed_roles:
        raise HTTPException(
            status_code=403,
            detail=f"No puedes crear usuarios con el rol «{data.role}».",
        )
    email = data.email.lower()
    existing = await db.users.find_one({"email": email})
    if existing:
        raise HTTPException(status_code=400, detail="El email ya existe")
    # Un correo que ya tiene cuenta en Sportink (de este u otro club) no se reutiliza:
    # ensure_supabase_staff_user reescribiría sus metadatos de rol.
    try:
        if supabase_admin_find_user_by_email(email):
            raise HTTPException(status_code=409, detail="Ya existe una cuenta con ese correo. Usa otro correo.")
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("No se pudo comprobar el correo en Auth: %s", exc)
    new_id = str(uuid.uuid4())
    auth_user = ensure_supabase_staff_user(
        email,
        data.password,
        name=data.name,
        role=data.role,
        assigned_teams=data.assigned_teams,
        app_user_id=new_id,
    )
    new_user = {
        "id": new_id,
        "auth_user_id": auth_user["id"],
        "email": email,
        "name": data.name,
        "role": data.role,
        "assigned_teams": data.assigned_teams,
        "club_id": club_id,
        "created_at": now_iso(),
    }
    await db.users.insert_one(new_user)
    new_user.pop("_id", None)
    new_user.pop("password_hash", None)
    return new_user


@api_router.post("/users/{user_id}/approve")
async def approve_user(user_id: str, data: ApproveUserIn, user=Depends(require_roles("admin", "coordinator"))):
    """Da el alta a una cuenta pendiente con el rol que decida quien aprueba."""
    club_id = require_club_context(user)
    allowed = ASSIGNABLE_ROLES.get(user.get("role"), ())
    if data.role not in allowed:
        raise HTTPException(status_code=403, detail=f"No puedes asignar el rol «{data.role}».")

    target = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if target.get("club_id") != club_id:
        raise HTTPException(status_code=403, detail="Ese usuario es de otro club")
    if target.get("role") != "pending":
        raise HTTPException(status_code=400, detail="Esa cuenta ya está aprobada")

    await db.users.update_one({"id": user_id}, {"$set": {
        "role": data.role,
        "assigned_teams": data.assigned_teams,
        "approved_by": user["id"],
        "approved_at": now_iso(),
    }})
    # La sesión del aprobado está cacheada hasta 3 min con rol "pending".
    invalidate_user_cache()
    return await db.users.find_one({"id": user_id}, {"_id": 0})


@api_router.delete("/users/{user_id}")
async def delete_user(user_id: str, user=Depends(require_roles("admin", "coordinator"))):
    club_id = require_club_context(user)
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="No puedes eliminarte a ti mismo")
    target = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not target:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if target.get("club_id") != club_id:
        raise HTTPException(status_code=403, detail="Ese usuario es de otro club")
    # "pending" siempre se puede rechazar: aún no tiene acceso a nada.
    if target.get("role") not in tuple(ASSIGNABLE_ROLES.get(user.get("role"), ())) + ("pending",):
        raise HTTPException(
            status_code=403,
            detail="No puedes eliminar usuarios con ese rol.",
        )
    if target.get("auth_user_id"):
        delete_supabase_auth_user(target["auth_user_id"])
    result = await db.users.delete_one({"id": user_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    return {"ok": True}


# ------------------ Players CRUD ------------------
async def _resolve_team_name(club_id: str, team_id: Optional[str], team_name: str) -> tuple[Optional[str], str]:
    """Devuelve (team_id, team_name) validado dentro del club."""
    if not hasattr(db, "fetch_json_rows"):
        return team_id, team_name
    from postgres_compat import _sql_literal

    if team_id:
        rows = await db.fetch_json_rows(
            f"""
            select id::text as id, nombre
            from public.teams
            where id = {_sql_literal(team_id)}::uuid
              and club_id = {_sql_literal(club_id)}::uuid
              and temporada = {_sql_literal(TEMPORADA)}
              and activo = true
            limit 1;
            """
        )
        if not rows:
            raise HTTPException(status_code=400, detail="Equipo no válido para tu club")
        return rows[0]["id"], rows[0]["nombre"]
    if team_name:
        rows = await db.fetch_json_rows(
            f"""
            select id::text as id, nombre
            from public.teams
            where club_id = {_sql_literal(club_id)}::uuid
              and lower(nombre) = lower({_sql_literal(team_name.strip())})
              and temporada = {_sql_literal(TEMPORADA)}
              and activo = true
            limit 1;
            """
        )
        if rows:
            return rows[0]["id"], rows[0]["nombre"]
    return None, team_name


@api_router.get("/players/categories")
async def players_categories(user=Depends(get_current_user)):
    club_id = require_club_context(user)
    from postgres_compat import _sql_literal
    cats = set()
    try:
        rows = await db.fetch_json_rows(
            f"select json_build_object('categoria', categoria)::text from (select distinct categoria from public.teams where club_id = {_sql_literal(club_id)}::uuid and temporada = {_sql_literal(TEMPORADA)} and activo = true and categoria is not null) t;"
        )
        cats.update(r["categoria"] for r in rows if r.get("categoria"))
    except Exception:
        pass
    pl = await db.players.find({"club_id": club_id}, {"_id": 0, "category": 1}).to_list(5000)
    cats.update(p.get("category") for p in pl if p.get("category"))
    return {"categories": sorted(cats)}


@api_router.get("/players")
async def list_players(
    category: Optional[str] = None,
    team: Optional[str] = None,
    team_id: Optional[str] = None,
    search: Optional[str] = None,
    entity: Optional[str] = None,
    attention: Optional[bool] = None,
    user=Depends(get_current_user),
):
    if user.get("role") == "pending":
        return []
    club_id = user.get("club_id")
    query = {}
    if club_id:
        query["club_id"] = club_id
    if category:
        query["category"] = category
    if team:
        query["team"] = team
    if team_id:
        query["team_id"] = team_id
    # Coaches only see their assigned teams (equipo o categoría del SQL)
    coach_allowed: Optional[set] = None
    if user.get("role") == "coach":
        allowed = user.get("assigned_teams") or []
        if not allowed:
            return []
        coach_allowed = set(allowed)
        if team and team not in coach_allowed:
            return []
    players = await db.players.find(query, {"_id": 0}).sort("name", 1).to_list(2000)
    if club_id:
        # Estricto: un jugador sin club_id ya no es visible para todos los clubes.
        # El backfill de arranque asigna club a los documentos antiguos.
        players = [p for p in players if p.get("club_id") == club_id]
    if coach_allowed is not None:
        players = [
            p for p in players
            if p.get("team") in coach_allowed or p.get("category") in coach_allowed
        ]
    role = user.get("role")
    players = [mask_player_for_role(enrich_player(p), role) for p in players]
    if search:
        q = search.strip().lower()
        players = [
            p for p in players
            if q in (p.get("name", "").lower())
            or q in (p.get("dni", "").lower())
            or q in (p.get("team", "").lower())
            or q in (p.get("email", "").lower())
            or q in ("fundacion" if p.get("entity") == "fundacion" else "club")
        ]
    if entity:
        players = [p for p in players if p.get("entity", "club") == entity]
    if attention:
        players = [p for p in players if p.get("has_attention")]
    return players


@api_router.post("/players")
async def create_player(data: PlayerIn, user=Depends(require_roles("admin", "coordinator", "office"))):
    club_id = require_club_context(user)
    doc = data.model_dump()
    resolved_team_id, resolved_team = await _resolve_team_name(club_id, doc.get("team_id"), doc.get("team") or "")
    doc["team_id"] = resolved_team_id
    doc["team"] = resolved_team
    doc["club_id"] = club_id
    doc["id"] = str(uuid.uuid4())
    doc["created_at"] = now_iso()
    await db.players.insert_one(doc)
    doc.pop("_id", None)
    return mask_player_for_role(enrich_player(doc), user.get("role"))


@api_router.put("/players/{player_id}")
async def update_player(player_id: str, data: PlayerIn, user=Depends(require_roles("admin", "coordinator", "office"))):
    club_id = require_club_context(user)
    existing = await db.players.find_one({"id": player_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")
    if existing.get("club_id") != club_id:
        raise HTTPException(status_code=403, detail="No puedes modificar jugadores de otro club")
    doc = data.model_dump()
    resolved_team_id, resolved_team = await _resolve_team_name(club_id, doc.get("team_id"), doc.get("team") or "")
    doc["team_id"] = resolved_team_id
    doc["team"] = resolved_team
    doc["club_id"] = club_id
    result = await db.players.update_one({"id": player_id}, {"$set": doc})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")
    updated = await db.players.find_one({"id": player_id}, {"_id": 0})
    return mask_player_for_role(enrich_player(updated), user.get("role"))


@api_router.delete("/players/{player_id}")
async def delete_player(player_id: str, user=Depends(require_roles("admin"))):
    club_id = require_club_context(user)
    existing = await db.players.find_one({"id": player_id}, {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")
    if existing.get("club_id") != club_id:
        raise HTTPException(status_code=403, detail="No puedes borrar jugadores de otro club")
    await db.players.delete_one({"id": player_id})
    return {"ok": True}


@api_router.post("/players/{player_id}/office")
async def update_player_office(player_id: str, data: OfficePlayerUpdateIn, user=Depends(require_roles("admin", "office"))):
    """Editar la ficha de oficina. Coordinación la ve, pero no la modifica."""
    club_id = require_club_context(user)
    player = await db.players.find_one({"id": player_id}, {"_id": 0})
    if not player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")
    if player.get("club_id") != club_id:
        raise HTTPException(status_code=403, detail="Ese jugador es de otro club")
    update = {}
    if data.billing is not None:
        billing = default_billing(
            payments=[p.model_dump() for p in data.billing.payments],
            scholarship=data.billing.scholarship,
            scholarship_pct=data.billing.scholarship_pct,
            scholarship_notes=data.billing.scholarship_notes,
        )
        update.update({
            "billing": billing,
            "scholarship": billing["scholarship"],
            "scholarship_pct": billing["scholarship_pct"],
            "scholarship_notes": billing["scholarship_notes"],
            "payment_status": billing["all_paid"],
        })
    else:
        if data.payment_status is not None:
            update["payment_status"] = data.payment_status
        if data.scholarship is not None:
            update["scholarship"] = data.scholarship
        if data.scholarship_pct is not None:
            update["scholarship_pct"] = data.scholarship_pct
        if data.scholarship_notes is not None:
            update["scholarship_notes"] = data.scholarship_notes
        if any(k in update for k in ("scholarship", "scholarship_pct", "scholarship_notes", "payment_status")):
            current = player.get("billing") or default_billing(
                scholarship=bool(player.get("scholarship")),
                scholarship_pct=float(player.get("scholarship_pct") or 0),
                scholarship_notes=player.get("scholarship_notes") or "",
            )
            if data.payment_status is True:
                for pay in current["payments"]:
                    pay["status"] = "pagado"
            elif data.payment_status is False:
                for pay in current["payments"]:
                    if pay["status"] == "pagado":
                        pay["status"] = "por_pagar"
            billing = default_billing(
                payments=current["payments"],
                scholarship=update.get("scholarship", current.get("scholarship")),
                scholarship_pct=update.get("scholarship_pct", current.get("scholarship_pct")),
                scholarship_notes=update.get("scholarship_notes", current.get("scholarship_notes")),
            )
            update.update({
                "billing": billing,
                "scholarship": billing["scholarship"],
                "scholarship_pct": billing["scholarship_pct"],
                "scholarship_notes": billing["scholarship_notes"],
                "payment_status": billing["all_paid"],
            })
    # Tutores, cuenta bancaria y empadronamiento viven en tablas SQL propias
    # (public.guardians / public.bank_accounts / players.empadronado).
    office_details = {
        "guardians": [g.model_dump() for g in data.guardians] if data.guardians is not None else None,
        "bank": data.bank.model_dump() if data.bank is not None else None,
        "empadronado": data.empadronado,
    }
    has_details = any(v is not None for v in office_details.values())

    if has_details:
        from players_store import relational_players_enabled, save_office_details

        if await relational_players_enabled(db):
            await save_office_details(db, player_id, **office_details)
            if hasattr(db.players, "_invalidate"):
                db.players._invalidate()
        else:
            # Sin plantilla SQL, se guardan en el propio documento.
            for key, value in office_details.items():
                if value is not None:
                    update[key] = value

    if not update and not has_details:
        raise HTTPException(status_code=400, detail="No hay cambios para aplicar")
    if update:
        await db.players.update_one({"id": player_id}, {"$set": update})
    updated = await db.players.find_one({"id": player_id}, {"_id": 0})
    return mask_player_for_role(enrich_player(updated), user.get("role"))


@api_router.post("/players/register")
async def register_player_office(data: PlayerRegistrationIn, user=Depends(require_roles("admin", "office"))):
    """Alta de jugador desde Oficina con cobros de matrícula, mensualidad y ropa."""
    billing = default_billing(
        payments=[p.model_dump() for p in data.payments],
        scholarship=data.scholarship,
        scholarship_pct=data.scholarship_pct,
        scholarship_notes=data.scholarship_notes,
    )
    doc = {
        "id": str(uuid.uuid4()),
        "name": data.name.strip(),
        "dni": data.dni.strip(),
        "birthdate": data.birthdate,
        "category": data.category,
        "team": data.team,
        "entity": data.entity,
        "phone": data.phone,
        "email": data.email,
        "notes": data.notes,
        "billing": billing,
        "scholarship": billing["scholarship"],
        "scholarship_pct": billing["scholarship_pct"],
        "scholarship_notes": billing["scholarship_notes"],
        "payment_status": billing["all_paid"],
        "insurance_expiry": None,
        "dni_expiry": None,
        "created_at": now_iso(),
        "created_by": user["id"],
        "created_by_role": user.get("role"),
    }
    doc["club_id"] = require_club_context(user)
    await db.players.insert_one(doc)
    return mask_player_for_role(enrich_player(doc), user.get("role"))


# ------------------ Import Excel/CSV ------------------
COLUMN_ALIASES = {
    "name": ["nombre", "nombre del jugador", "jugador", "name", "player", "nom", "nom del jugador", "jugador/a", "full name", "player name"],
    "dni": ["dni", "nif", "documento", "document", "id", "nie"],
    "birthdate": ["fecha de nacimiento", "nacimiento", "birthdate", "fecha_nacimiento", "fecha nacimiento", "data de naixement", "naixement", "date of birth", "birth date", "dob"],
    "category": ["categoría", "categoria", "category", "cat", "categoria/edat"],
    "team": ["equipo", "team", "equip"],
    "entity": ["entidad", "entity", "club", "fundacion", "fundación"],
    "payment_status": ["estado de pago", "estado pago", "pago", "payment", "pagament", "estat de pagament", "paid"],
    "insurance_expiry": ["fecha de vencimiento de seguro", "vencimiento seguro", "seguro", "insurance", "seguro_vence", "assegurança", "asseguranca", "venciment assegurança", "insurance expiry"],
    "dni_expiry": ["vencimiento dni", "dni vencimiento", "caducidad dni", "venciment dni", "dni expiry"],
}


def parse_payment(val) -> bool:
    if val is None:
        return True
    s = str(val).strip().lower()
    return s in ("sí", "si", "yes", "y", "true", "1", "ok", "pagado")


def parse_entity(val) -> str:
    s = (str(val or "")).strip().lower()
    if not s:
        return "club"
    if "fund" in s:
        return "fundacion"
    return "club"


def parse_date_val(val) -> Optional[str]:
    import pandas as pd
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    if isinstance(val, (datetime, pd.Timestamp)):
        return val.date().isoformat()
    s = str(val).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except Exception:
            continue
    return None


def map_columns(columns) -> dict:
    mapping = {}
    for col in columns:
        key = str(col).strip().lower()
        for target, aliases in COLUMN_ALIASES.items():
            if key in aliases:
                mapping[target] = col
                break
    return mapping


def _clean_cell(val) -> str:
    s = "" if val is None else str(val).strip()
    return "" if s.lower() in ("nan", "none", "nat") else s


async def _club_sport_id(club_id: str) -> Optional[str]:
    from postgres_compat import _sql_literal
    rows = await db.fetch_json_rows(
        f"""
        select json_build_object('id', s.id::text)::text
        from public.club_sports cs join public.sports s on s.id = cs.sport_id
        where cs.club_id = {_sql_literal(club_id)}::uuid
        order by s.nombre limit 1;
        """
    )
    if rows:
        return rows[0]["id"]
    rows = await db.fetch_json_rows("select json_build_object('id', id::text)::text from public.sports order by (slug='futbol') desc, nombre limit 1;")
    return rows[0]["id"] if rows else None


async def _existing_team_map(club_id: str) -> dict:
    from postgres_compat import _sql_literal
    rows = await db.fetch_json_rows(
        f"""
        select id::text as id, nombre from public.teams
        where club_id = {_sql_literal(club_id)}::uuid and activo = true
          and temporada = {_sql_literal(TEMPORADA)};
        """
    )
    return {r["nombre"].strip().lower(): r for r in rows}


async def _ensure_team(club_id: str, sport_id: Optional[str], name: str, category: str) -> tuple:
    """Devuelve (team_id, team_name), creando el equipo si no existe."""
    from postgres_compat import _sql_literal
    rows = await db.fetch_json_rows(
        f"""
        select id::text as id, nombre from public.teams
        where club_id = {_sql_literal(club_id)}::uuid and lower(nombre) = lower({_sql_literal(name)})
          and temporada = {_sql_literal(TEMPORADA)}
        order by activo desc limit 1;
        """
    )
    if rows:
        return rows[0]["id"], rows[0]["nombre"]
    if not sport_id:
        return None, name
    rows = await db.fetch_json_rows(
        f"""
        insert into public.teams (club_id, sport_id, nombre, categoria, genero, temporada, entidad, activo)
        values ({_sql_literal(club_id)}::uuid, {_sql_literal(sport_id)}::uuid, {_sql_literal(name)},
                {_sql_literal(category)}, 'MIXTO', {_sql_literal(TEMPORADA)}, 'club', true)
        on conflict (club_id, sport_id, nombre, temporada) do update set activo = true
        returning id::text as id, nombre;
        """
    )
    if rows:
        return rows[0]["id"], rows[0]["nombre"]
    return None, name


@api_router.get("/players/import/template.xlsx")
async def import_template(user=Depends(require_roles("admin", "coordinator"))):
    import pandas as pd
    df = pd.DataFrame([
        {"Nombre del Jugador": "Pablo García", "DNI": "12345678X", "Fecha de Nacimiento": "2014-05-12",
         "Categoría": "Alevín", "Equipo": "Alevín A", "Estado de Pago (Sí/No)": "Sí",
         "Fecha de Vencimiento de Seguro": "2027-08-26", "Vencimiento DNI": "2030-07-06"},
        {"Nombre del Jugador": "Lucía Romero", "DNI": "", "Fecha de Nacimiento": "2010-03-22",
         "Categoría": "Cadete", "Equipo": "Cadete Femenino", "Estado de Pago (Sí/No)": "No",
         "Fecha de Vencimiento de Seguro": "", "Vencimiento DNI": ""},
    ])
    notes = pd.DataFrame({"Instrucciones": [
        "Obligatorias: Nombre del Jugador y Categoría. El resto es opcional.",
        "Categoría y Equipo son texto libre: usa los nombres de TU club (Sub-12, Benjamín, Senior, Mini...).",
        "Si el Equipo no existe todavía se crea automáticamente. Si lo dejas vacío, se usa la categoría como equipo.",
        "Fechas: AAAA-MM-DD o DD/MM/AAAA. Estado de pago: Sí / No.",
        "Borra las dos filas de ejemplo antes de subir tu listado.",
    ]})
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        df.to_excel(w, index=False, sheet_name="Jugadores")
        notes.to_excel(w, index=False, sheet_name="Instrucciones")
        for ws in w.book.worksheets:
            for col in ws.columns:
                ws.column_dimensions[col[0].column_letter].width = max(14, min(60, max(len(str(c.value or "")) for c in col) + 2))
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="plantilla_jugadores.xlsx"'},
    )


@api_router.post("/players/import/preview")
async def import_preview(file: UploadFile = File(...), user=Depends(require_roles("admin"))):
    import pandas as pd
    content = await file.read()
    name = (file.filename or "").lower()
    try:
        if name.endswith(".csv"):
            df = pd.read_csv(io.BytesIO(content))
        else:
            df = pd.read_excel(io.BytesIO(content))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"No se pudo leer el archivo: {e}")

    mapping = map_columns(df.columns)
    required = ["name", "category"]
    missing = [r for r in required if r not in mapping]
    if missing:
        raise HTTPException(status_code=400, detail=f"Faltan columnas obligatorias: {', '.join(missing)}")

    rows, errors = [], []
    insurance_expired = 0
    payment_due = 0
    today = date.today()
    for idx, row in df.iterrows():
        try:
            name_val = str(row[mapping["name"]]).strip() if mapping.get("name") else ""
            if not name_val or name_val.lower() == "nan":
                errors.append({"row": int(idx) + 2, "error": "Nombre vacío"})
                continue
            cat = str(row[mapping["category"]]).strip() if mapping.get("category") else ""
            if not cat or cat.lower() == "nan":
                errors.append({"row": int(idx) + 2, "error": "Categoría vacía"})
                continue
            cat = cat[:80]
            p = {
                "name": name_val,
                "dni": _clean_cell(row[mapping["dni"]]) if mapping.get("dni") else "",
                "birthdate": parse_date_val(row[mapping["birthdate"]]) if mapping.get("birthdate") else None,
                "category": cat,
                "team": _clean_cell(row[mapping["team"]]) if mapping.get("team") else "",
                "entity": parse_entity(row[mapping["entity"]]) if mapping.get("entity") else "club",
                "payment_status": parse_payment(row[mapping["payment_status"]]) if mapping.get("payment_status") else True,
                "insurance_expiry": parse_date_val(row[mapping["insurance_expiry"]]) if mapping.get("insurance_expiry") else None,
                "dni_expiry": parse_date_val(row[mapping["dni_expiry"]]) if mapping.get("dni_expiry") else None,
                "phone": "", "email": "", "notes": "",
            }
            if not p["team"]:
                p["team"] = cat
            if not p["payment_status"]:
                payment_due += 1
            if p["insurance_expiry"]:
                try:
                    if date.fromisoformat(p["insurance_expiry"]) < today:
                        insurance_expired += 1
                except Exception:
                    pass
            rows.append(p)
        except Exception as e:
            errors.append({"row": int(idx) + 2, "error": str(e)})

    club_id_pv = require_club_context(user)
    try:
        existing_teams = await _existing_team_map(club_id_pv)
    except Exception:
        existing_teams = {}
    new_teams = sorted({r["team"] for r in rows if r["team"].strip().lower() not in existing_teams})
    categories = sorted({r["category"] for r in rows})
    # Límites del plan: se avisa YA en la vista previa, antes de confirmar.
    from routes import billing as _billing
    limite_plan = await _billing.capacity_info(club_id_pv, "jugadores", len(rows))
    if not (limite_plan and not limite_plan["permitido"]):
        limite_plan = await _billing.capacity_info(club_id_pv, "equipos", len(new_teams)) or limite_plan

    batch_id = str(uuid.uuid4())
    await db.import_batches.insert_one({
        "id": batch_id, "rows": rows, "errors": errors, "club_id": user.get("club_id"),
        "created_at": now_iso(), "created_by": user["id"], "committed": False,
    })
    return {
        "batch_id": batch_id,
        "total": len(rows),
        "errors": errors,
        "insurance_expired": insurance_expired,
        "payment_due": payment_due,
        "sample": rows[:8],
        "categories": categories,
        "new_teams": new_teams,
        "limite_plan": limite_plan,
        "mapping": {k: str(v) for k, v in mapping.items()},
    }


@api_router.post("/players/import/commit/{batch_id}")
async def import_commit(batch_id: str, user=Depends(require_roles("admin"))):
    club_id = require_club_context(user)
    batch = await db.import_batches.find_one({"id": batch_id}, {"_id": 0})
    if not batch:
        raise HTTPException(status_code=404, detail="Lote no encontrado")
    if batch.get("committed"):
        raise HTTPException(status_code=400, detail="Lote ya importado")
    if batch.get("club_id") and batch.get("club_id") != club_id:
        raise HTTPException(status_code=403, detail="Ese lote pertenece a otro club")
    # Límites del plan: cuenta lo que añade ESTE archivo, no solo lo que ya hay.
    from routes import billing as _billing
    await _billing.ensure_capacity(user, "jugadores", len(batch.get("rows") or []))
    try:
        _known = set((await _existing_team_map(club_id)).keys())
        _new = {((r.get("team") or r.get("category") or "").strip().lower()) for r in batch.get("rows") or []} - _known - {""}
        await _billing.ensure_capacity(user, "equipos", len(_new))
    except HTTPException:
        raise
    except Exception:
        pass
    import logging
    log = logging.getLogger("sportink.import")
    try:
        sport_id = await _club_sport_id(club_id)
    except Exception as e:
        log.exception("import: no se pudo resolver el deporte del club")
        sport_id = None
    team_cache: dict = {}
    created_teams = 0
    try:
        known_before = set((await _existing_team_map(club_id)).keys())
    except Exception:
        log.exception("import: no se pudieron leer los equipos existentes")
        known_before = set()
    imported = 0
    failures: list = []
    for i, r in enumerate(batch["rows"]):
        try:
            tname = (r.get("team") or r.get("category") or "").strip()
            key = tname.lower()
            if tname and key not in team_cache:
                try:
                    team_cache[key] = await _ensure_team(club_id, sport_id, tname, r.get("category") or tname)
                    if key not in known_before and team_cache[key][0]:
                        created_teams += 1
                except Exception:
                    log.exception("import: no se pudo crear el equipo %s", tname)
                    team_cache[key] = (None, tname)
            if tname:
                r["team_id"], r["team"] = team_cache[key]
            r["id"] = str(uuid.uuid4())
            r["club_id"] = club_id
            r["created_at"] = now_iso()
            await db.players.insert_one(r)
            imported += 1
        except Exception as e:
            log.exception("import: fallo en la fila %s", i + 2)
            failures.append({"row": i + 2, "name": r.get("name"), "error": f"{type(e).__name__}: {e}"[:300]})
    if imported == 0 and failures:
        raise HTTPException(status_code=500, detail=f"No se pudo importar ningún jugador. Primer error (fila {failures[0]['row']}): {failures[0]['error']}")
    if imported:
        await db.import_batches.update_one({"id": batch_id}, {"$set": {"committed": True}})
    return {"imported": imported, "teams_created": created_teams, "failed": len(failures), "errors": failures[:10]}


# ------------------ Export Excel ------------------
@api_router.get("/players/export.xlsx")
async def export_players(category: Optional[str] = None, team: Optional[str] = None,
                          user=Depends(require_roles("admin", "coordinator", "office"))):
    import pandas as pd
    club_id = require_club_context(user)
    query = {"club_id": club_id}
    if category: query["category"] = category
    if team: query["team"] = team
    players = await db.players.find(query, {"_id": 0}).to_list(5000)
    # Defensa en profundidad: nunca exportar jugadores de otro club.
    players = [p for p in players if p.get("club_id") == club_id]
    df = pd.DataFrame([enrich_player(p) for p in players])
    if df.empty:
        df = pd.DataFrame(columns=["name", "dni", "category", "team", "payment_status", "insurance_expiry"])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        df.to_excel(w, index=False, sheet_name="Jugadores")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="jugadores_{date.today().isoformat()}.xlsx"'},
    )


# ------------------ PDF Monthly report ------------------
@api_router.get("/reports/monthly.pdf")
async def monthly_report(user=Depends(require_roles("admin", "coordinator"))):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    players = await db.players.find(scoped(user), {"_id": 0}).to_list(5000)
    morosos = [p for p in players if not p.get("payment_status")]
    today = date.today()
    month_start = today.replace(day=1)
    attendance = await db.attendance.find(scoped(user, {"date": {"$gte": month_start.isoformat()}}), {"_id": 0}).to_list(2000)

    attendance_counts = {}
    for a in attendance:
        for r in a.get("records", []):
            pid = r.get("player_id")
            if not pid:
                continue
            c = attendance_counts.setdefault(pid, {"total": 0, "present": 0})
            c["total"] += 1
            if r.get("present"):
                c["present"] += 1

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=1.5*cm, rightMargin=1.5*cm, topMargin=1.5*cm, bottomMargin=1.5*cm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("T", parent=styles["Heading1"], textColor=colors.HexColor("#003366"))
    story = [
        Paragraph(f"Informe mensual ({today.strftime('%B %Y')})", title),
        Spacer(1, 0.4*cm),
        Paragraph(f"Total jugadores: <b>{len(players)}</b> · Morosos: <b style='color:#ED1C24'>{len(morosos)}</b>", styles["Normal"]),
        Spacer(1, 0.6*cm),
        Paragraph("<b>Morosidad</b>", styles["Heading2"]),
    ]
    if morosos:
        tdata = [["Jugador", "Categoría", "Equipo", "DNI"]]
        for p in morosos[:200]:
            tdata.append([p.get("name", ""), p.get("category", ""), p.get("team", ""), p.get("dni", "")])
        t = Table(tdata, colWidths=[6*cm, 4*cm, 4*cm, 3.5*cm])
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#003366")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ]))
        story.append(t)
    else:
        story.append(Paragraph("Sin morosidad registrada.", styles["Normal"]))

    story += [Spacer(1, 0.8*cm), Paragraph("<b>Asistencia (mes)</b>", styles["Heading2"])]
    if attendance_counts:
        tdata = [["Jugador", "Presentes", "Sesiones", "%"]]
        id_to_name = {p["id"]: p["name"] for p in players}
        for pid, c in list(attendance_counts.items())[:200]:
            pct = int(100 * c["present"] / c["total"]) if c["total"] else 0
            tdata.append([id_to_name.get(pid, pid), str(c["present"]), str(c["total"]), f"{pct}%"])
        t = Table(tdata, colWidths=[7*cm, 3*cm, 3*cm, 3*cm])
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#003366")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ]))
        story.append(t)
    else:
        story.append(Paragraph("Sin datos de asistencia registrados este mes.", styles["Normal"]))

    doc.build(story)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/pdf",
                              headers={"Content-Disposition": f'attachment; filename="informe_{today.isoformat()}.pdf"'})


# ------------------ Reminders (MOCK) ------------------
@api_router.post("/reminders/send")
async def send_reminder(data: ReminderSendIn, user=Depends(require_roles("admin", "coordinator", "office"))):
    player = await db.players.find_one(scoped(user, {"id": data.player_id}), {"_id": 0})
    if not player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")
    log = {
        "id": str(uuid.uuid4()),
        "player_id": data.player_id,
        "player_name": player["name"],
        "channel": data.channel,
        "message": data.message or f"Hola {player['name']}, te recordamos que tu pago del club está pendiente.",
        "sent_by": user["id"],
        "sent_at": now_iso(),
        "status": "enviado (MOCK)",
    }
    await db.reminders.insert_one(stamped(user, log))
    log.pop("_id", None)
    return log


@api_router.get("/reminders")
async def list_reminders(user=Depends(require_roles("admin", "coordinator"))):
    return await db.reminders.find(scoped(user), {"_id": 0}).sort("sent_at", -1).to_list(200)


# ------------------ Attendance (coach) ------------------
@api_router.post("/attendance")
async def save_attendance(data: AttendanceIn, user=Depends(require_roles("coach", "coordinator", "admin"))):
    doc = data.model_dump()
    doc["id"] = str(uuid.uuid4())
    doc["coach_id"] = user["id"]
    doc["created_at"] = now_iso()
    await db.attendance.insert_one(stamped(user, doc))
    doc.pop("_id", None)
    return doc


@api_router.get("/attendance")
async def list_attendance(team: Optional[str] = None, user=Depends(get_current_user)):
    q = scoped(user)
    if team:
        q["team"] = team
    return await db.attendance.find(q, {"_id": 0}).sort("date", -1).to_list(500)


@api_router.get("/attendance/report")
async def attendance_report(
    period: Literal["week", "month"] = "week",
    team: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user=Depends(require_roles("admin", "coordinator")),
):
    """Informe semanal/mensual de asistencia por equipo."""
    today = date.today()
    if from_date and to_date:
        start = date.fromisoformat(from_date)
        end = date.fromisoformat(to_date)
    elif period == "month":
        start = today.replace(day=1)
        end = today
    else:
        start = today - timedelta(days=today.weekday())
        end = today

    sessions = await db.attendance.find(scoped(user), {"_id": 0}).sort("date", -1).to_list(2000)
    filtered = []
    for session in sessions:
        try:
            session_date = date.fromisoformat(str(session.get("date"))[:10])
        except Exception:
            continue
        if session_date < start or session_date > end:
            continue
        if team and session.get("team") != team:
            continue
        filtered.append(session)

    players = await db.players.find(scoped(user), {"_id": 0, "id": 1, "name": 1}).to_list(5000)
    names = {p["id"]: p.get("name", p["id"]) for p in players}

    by_team: dict = {}
    for session in filtered:
        team_name = session.get("team") or "Sin equipo"
        bucket = by_team.setdefault(team_name, {
            "team": team_name,
            "sessions": 0,
            "present_total": 0,
            "records_total": 0,
            "players": {},
        })
        bucket["sessions"] += 1
        for record in session.get("records") or []:
            pid = record.get("player_id")
            if not pid:
                continue
            present = bool(record.get("present"))
            bucket["records_total"] += 1
            if present:
                bucket["present_total"] += 1
            player_row = bucket["players"].setdefault(pid, {
                "player_id": pid,
                "name": names.get(pid, pid),
                "present": 0,
                "total": 0,
            })
            player_row["total"] += 1
            if present:
                player_row["present"] += 1

    teams_out = []
    for team_name, bucket in sorted(by_team.items(), key=lambda x: x[0]):
        players_out = []
        for player_row in bucket["players"].values():
            total = player_row["total"] or 1
            players_out.append({
                **player_row,
                "pct": round((player_row["present"] / total) * 100),
            })
        players_out.sort(key=lambda x: (-x["pct"], x["name"]))
        avg_pct = round((bucket["present_total"] / bucket["records_total"]) * 100) if bucket["records_total"] else 0
        teams_out.append({
            "team": team_name,
            "sessions": bucket["sessions"],
            "avg_pct": avg_pct,
            "players": players_out,
        })

    return {
        "period": {"type": period, "from": start.isoformat(), "to": end.isoformat()},
        "teams": teams_out,
    }


# ------------------ Minutes (coach) ------------------
@api_router.post("/minutes")
async def save_minutes(data: MinutesIn, user=Depends(require_roles("coach", "coordinator", "admin"))):
    doc = data.model_dump()
    doc["id"] = str(uuid.uuid4())
    doc["coach_id"] = user["id"]
    club_id = require_club_context(user)
    doc["club_id"] = club_id
    doc["created_at"] = now_iso()
    # La hoja de partido ya registra los minutos en el servidor. Si un navegador
    # con la versión anterior manda además /minutes, no se duplica.
    existing = await db.minutes.find_one(
        {"club_id": club_id, "date": doc["date"], "team": doc["team"], "opponent": doc.get("opponent", "")},
        {"_id": 0},
    )
    if existing and existing.get("match_sheet_id"):
        return existing
    # low-minutes alert
    alerts = []
    for r in doc["records"]:
        pct = (r.get("minutes", 0) / max(1, doc["total_match_minutes"])) * 100
        if pct < 30:
            alerts.append({"player_id": r["player_id"], "pct": round(pct, 1)})
    doc["alerts"] = alerts
    await db.minutes.insert_one(doc)
    if alerts:
        for a in alerts:
            await db.coordinator_alerts.insert_one({
                "id": str(uuid.uuid4()),
                "type": "low_minutes",
                "player_id": a["player_id"],
                "pct": a["pct"],
                "match_date": doc["date"],
                "team": doc["team"],
                "opponent": doc.get("opponent", ""),
                "club_id": club_id,
                "created_at": now_iso(),
                "read": False,
            })
    doc.pop("_id", None)
    return doc


@api_router.get("/minutes")
async def list_minutes(user=Depends(get_current_user)):
    return await db.minutes.find(scoped(user), {"_id": 0}).sort("date", -1).to_list(500)


@api_router.get("/coordinator/alerts")
async def coord_alerts(user=Depends(require_roles("coordinator", "admin"))):
    alerts = await db.coordinator_alerts.find(scoped(user), {"_id": 0}).sort("created_at", -1).to_list(200)
    players = await db.players.find({"club_id": require_club_context(user)}, {"_id": 0, "id": 1, "name": 1}).to_list(5000)
    id_to_name = {p["id"]: p["name"] for p in players}
    for a in alerts:
        a["player_name"] = id_to_name.get(a.get("player_id")) or a.get("player_name") or a.get("player_id")
    return alerts


# ------------------ Injuries / physio ------------------
def _injury_follow_up_payload(data: InjuryFollowUpIn, user: dict) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "status": data.status,
        "notes": data.notes,
        "estimated_return_days": data.estimated_return_days,
        "diagnosis": data.diagnosis,
        "body_area": data.body_area,
        "treatment_plan": data.treatment_plan,
        "created_at": now_iso(),
        "created_by": user["id"],
        "created_by_name": user.get("name", ""),
        "created_by_role": user.get("role", ""),
    }


def _open_injury_case(case: dict) -> bool:
    return not case.get("closed_at") and case.get("status") != "Disponible"


async def _load_injury_cases() -> List[dict]:
    return await db.injuries.find({}, {"_id": 0}).sort("updated_at", -1).to_list(500)


def _normalize_injury_case(case: dict, player_lookup: dict) -> dict:
    case = dict(case)
    player = player_lookup.get(case.get("player_id"), {})
    case["player_name"] = player.get("name", case.get("player_name", case.get("player_id")))
    case["team"] = player.get("team", case.get("team"))
    case["category"] = player.get("category", case.get("category"))
    case["entity"] = player.get("entity", case.get("entity", "club"))
    case["follow_ups"] = case.get("follow_ups") or []
    case["follow_up_count"] = len(case["follow_ups"])
    return case


@api_router.post("/injuries")
async def set_injury(data: InjuryIn, user=Depends(require_roles("coach", "coordinator", "admin", "physio"))):
    player = await db.players.find_one(scoped(user, {"id": data.player_id}), {"_id": 0})
    if not player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")
    follow_up_data = InjuryFollowUpIn(
        status=data.status,
        notes=data.notes,
        estimated_return_days=data.estimated_return_days,
        diagnosis=data.diagnosis or data.reason,
        body_area=data.body_area,
        treatment_plan=data.treatment_plan,
    )
    follow_up = _injury_follow_up_payload(follow_up_data, user)
    existing_cases = await db.injuries.find({"player_id": data.player_id}, {"_id": 0}).sort("updated_at", -1).to_list(50)
    current = next((case for case in existing_cases if _open_injury_case(case)), None)
    if current:
        await db.injuries.update_one({"id": current["id"]}, {"$set": {
            "status": data.status,
            "notes": data.notes,
            "reason": data.reason,
            "diagnosis": data.diagnosis or data.reason,
            "body_area": data.body_area,
            "treatment_plan": data.treatment_plan,
            "estimated_return_days": data.estimated_return_days,
            "updated_at": now_iso(),
            "closed_at": now_iso() if data.status == "Disponible" else None,
        }, "$push": {"follow_ups": follow_up}})
        saved = await db.injuries.find_one({"id": current["id"]}, {"_id": 0})
    else:
        saved = {
            "id": str(uuid.uuid4()),
            "club_id": require_club_context(user),
            "player_id": data.player_id,
            "status": data.status,
            "notes": data.notes,
            "reason": data.reason,
            "diagnosis": data.diagnosis or data.reason,
            "body_area": data.body_area,
            "treatment_plan": data.treatment_plan,
            "estimated_return_days": data.estimated_return_days,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "closed_at": now_iso() if data.status == "Disponible" else None,
            "reported_by": user["id"],
            "reported_by_name": user.get("name", ""),
            "reported_by_role": user.get("role", ""),
            "follow_ups": [follow_up],
        }
        await db.injuries.insert_one(saved)
    saved["player_name"] = player.get("name")
    saved["team"] = player.get("team")
    saved["category"] = player.get("category")
    saved["entity"] = player.get("entity", "club")
    saved["follow_up_count"] = len(saved.get("follow_ups") or [])
    return saved


@api_router.get("/injuries")
async def list_injuries(team: Optional[str] = None, status: Optional[str] = None, user=Depends(get_current_user)):
    club_id = require_club_context(user)
    items = await _load_injury_cases()
    players = await db.players.find({"club_id": club_id}, {"_id": 0}).to_list(5000)
    player_lookup = {p["id"]: p for p in players}
    # Solo lesiones de jugadores de este club.
    enriched = [
        _normalize_injury_case(item, player_lookup) for item in items
        if item.get("player_id") in player_lookup
    ]
    if user.get("role") in {"coach", "physio"} and user.get("assigned_teams"):
        allowed = set(user.get("assigned_teams") or [])
        enriched = [
            item for item in enriched
            if item.get("team") in allowed or item.get("category") in allowed
        ]
    if team:
        enriched = [item for item in enriched if item.get("team") == team]
    if status:
        enriched = [item for item in enriched if item.get("status") == status]
    return enriched


@api_router.post("/injuries/{injury_id}/follow-ups")
async def add_injury_follow_up(injury_id: str, data: InjuryFollowUpIn, user=Depends(require_roles("admin", "coordinator", "physio"))):
    injury = await db.injuries.find_one(scoped(user, {"id": injury_id}), {"_id": 0})
    if not injury:
        raise HTTPException(status_code=404, detail="Caso de lesion no encontrado")
    follow_up = _injury_follow_up_payload(data, user)
    await db.injuries.update_one(scoped(user, {"id": injury_id}), {"$set": {
        "status": data.status,
        "notes": data.notes,
        "diagnosis": data.diagnosis or injury.get("diagnosis", ""),
        "body_area": data.body_area or injury.get("body_area", ""),
        "treatment_plan": data.treatment_plan or injury.get("treatment_plan", ""),
        "estimated_return_days": data.estimated_return_days,
        "updated_at": now_iso(),
        "closed_at": now_iso() if data.status == "Disponible" else None,
    }, "$push": {"follow_ups": follow_up}})
    updated = await db.injuries.find_one({"id": injury_id}, {"_id": 0})
    player = await db.players.find_one({"id": updated.get("player_id")}, {"_id": 0})
    return _normalize_injury_case(updated, {player["id"]: player} if player else {})


@api_router.post("/injuries/{injury_id}/close")
async def close_injury_case(injury_id: str, user=Depends(require_roles("admin", "coordinator", "physio"))):
    injury = await db.injuries.find_one(scoped(user, {"id": injury_id}), {"_id": 0})
    if not injury:
        raise HTTPException(status_code=404, detail="Caso de lesion no encontrado")
    follow_up = _injury_follow_up_payload(InjuryFollowUpIn(status="Disponible", notes="Alta medica"), user)
    await db.injuries.update_one({"id": injury_id}, {"$set": {
        "status": "Disponible",
        "updated_at": now_iso(),
        "closed_at": now_iso(),
    }, "$push": {"follow_ups": follow_up}})
    return {"ok": True}


# ------------------ Stats (coach) ------------------
@api_router.get("/stats/players")
async def player_stats(team: Optional[str] = None, category: Optional[str] = None,
                        user=Depends(get_current_user)):
    """Aggregated per-player stats for the coach dashboard:
    - training sessions attended / total
    - matches called up (convocatorias) / played / total minutes / avg
    - injuries history this season
    """
    player_query = {"club_id": require_club_context(user)}
    if team:
        player_query["team"] = team
    if category:
        player_query["category"] = category
    coach_allowed: Optional[set] = None
    if user.get("role") == "coach":
        assigned = user.get("assigned_teams") or []
        if not assigned:
            return []
        coach_allowed = set(assigned)
        if team and team not in coach_allowed:
            return []
        player_query["team"] = {"$in": list(coach_allowed)}
    players = await db.players.find(player_query, {"_id": 0}).to_list(2000)
    if coach_allowed is not None:
        players = [
            p for p in players
            if p.get("team") in coach_allowed or p.get("category") in coach_allowed
        ]

    attendance_records = await db.attendance.find(scoped(user), {"_id": 0}).to_list(5000)
    minutes_records = await db.minutes.find(scoped(user), {"_id": 0}).to_list(5000)
    injury_records = await db.injuries.find(scoped(user), {"_id": 0}).to_list(2000)

    # Las hojas de partido y de entreno son la fuente principal. Si una hoja no
    # tiene su registro de minutos / asistencia (porque la segunda petición del
    # navegador falló, o la hoja es anterior a este cambio), se deriva de la
    # propia hoja para que las estadísticas no se queden a cero.
    try:
        from routes.sheets import _match_sheet_minutes, default_match_minutes
        match_sheets = await db.match_sheets.find(scoped(user), {"_id": 0}).to_list(5000)
        seen_matches = {
            (m.get("match_sheet_id") or "") for m in minutes_records if m.get("match_sheet_id")
        }
        seen_keys = {
            (str(m.get("date", "")), str(m.get("team", "")).strip().lower(), str(m.get("opponent", "")).strip().lower())
            for m in minutes_records
        }
        for sh in match_sheets:
            key = (str(sh.get("match_date", "")), str(sh.get("team", "")).strip().lower(),
                   str(sh.get("opponent", "")).strip().lower())
            if sh.get("id") in seen_matches or key in seen_keys:
                continue
            total = int(sh.get("total_match_minutes") or 0) or default_match_minutes(sh.get("category", ""))
            rows = _match_sheet_minutes(dict(sh), total)
            if rows:
                minutes_records.append({
                    "date": sh.get("match_date", ""), "team": sh.get("team", ""),
                    "opponent": sh.get("opponent", ""), "total_match_minutes": total,
                    "records": rows, "match_sheet_id": sh.get("id"),
                })
    except Exception:
        logging.getLogger(__name__).exception("stats: no se pudieron leer las hojas de partido")

    try:
        training_sheets = await db.training_sheets.find(scoped(user), {"_id": 0}).to_list(5000)
        seen_att = {(str(a.get("date", "")), str(a.get("team", "")).strip().lower()) for a in attendance_records}
        roster_by_team: dict = {}
        for p in players:
            roster_by_team.setdefault(str(p.get("team", "")).strip().lower(), []).append(p["id"])
        for ts in training_sheets:
            key = (str(ts.get("date", "")), str(ts.get("team", "")).strip().lower())
            if key in seen_att:
                continue
            present = {
                r.get("player_id") for r in (ts.get("players_petos") or [])
                if r.get("peto_color") or r.get("uniform_ok") or r.get("injured")
            }
            roster = roster_by_team.get(key[1], [])
            if not roster:
                continue
            attendance_records.append({
                "date": key[0], "team": ts.get("team", ""),
                "records": [{"player_id": pid, "present": pid in present} for pid in roster],
            })
    except Exception:
        logging.getLogger(__name__).exception("stats: no se pudieron leer las hojas de entreno")

    # Init per-player buckets
    stats = {
        p["id"]: {
            "player_id": p["id"],
            "name": p["name"],
            "team": p.get("team", ""),
            "category": p.get("category", ""),
            "training_total": 0,
            "training_attended": 0,
            "training_pct": 0,
            "matches_called": 0,
            "matches_played": 0,
            "total_minutes": 0,
            "avg_minutes": 0,
            "injuries": [],
        }
        for p in players
    }

    # Aggregate training attendance
    for att in attendance_records:
        records = att.get("records") or []
        for r in records:
            pid = r.get("player_id")
            if pid not in stats:
                continue
            stats[pid]["training_total"] += 1
            if r.get("present"):
                stats[pid]["training_attended"] += 1

    # Aggregate match minutes
    for m in minutes_records:
        total_match = m.get("total_match_minutes", 60) or 60
        opponent = m.get("opponent", "")
        match_date = m.get("date", "")
        for r in m.get("records") or []:
            pid = r.get("player_id")
            if pid not in stats:
                continue
            mins = int(r.get("minutes") or 0)
            stats[pid]["matches_called"] += 1
            if mins > 0:
                stats[pid]["matches_played"] += 1
            stats[pid]["total_minutes"] += mins
            stats[pid].setdefault("match_log", []).append({
                "date": match_date, "opponent": opponent, "minutes": mins, "total_match": total_match,
            })

    # Aggregate injuries (keep status !== "Disponible" as historical entries)
    for inj in injury_records:
        pid = inj.get("player_id")
        if pid not in stats:
            continue
        if inj.get("status") == "Disponible":
            continue
        stats[pid]["injuries"].append({
            "status": inj.get("status"),
            "notes": inj.get("notes", ""),
            "date": inj.get("created_at", ""),
        })

    # Finalize derived fields
    result = []
    for s in stats.values():
        if s["training_total"] > 0:
            s["training_pct"] = round(100 * s["training_attended"] / s["training_total"], 1)
        if s["matches_played"] > 0:
            s["avg_minutes"] = round(s["total_minutes"] / s["matches_played"], 1)
        # Sort internal logs most-recent first
        if "match_log" in s:
            s["match_log"].sort(key=lambda x: x.get("date", ""), reverse=True)
        s["injuries"].sort(key=lambda x: x.get("date", ""), reverse=True)
        result.append(s)

    result.sort(key=lambda x: (x["team"], x["name"]))
    return result


# ------------------ RFFM scraping (calendars + scorers) ------------------
import json
import re as _re
from urllib.parse import urlparse, parse_qs

RAYO_CLUB_NAME = "RAYO MAJADAHONDA"  # case-insensitive marker
RFFM_BASE = "https://www.rffm.es"
VENUE_CERRO = "Cerro del Espino"
VENUE_OLIVA = "Instalación Municipal La Oliva (Majadahonda)"


def _parse_rffm_url(url: str) -> dict:
    """Extract temporada / competicion / grupo / tipojuego query params."""
    parsed = urlparse(url)
    q = parse_qs(parsed.query)
    required = ("temporada", "competicion", "grupo")
    missing = [k for k in required if k not in q]
    if missing:
        raise HTTPException(status_code=400,
                            detail=f"URL RFFM inválida. Faltan parámetros: {', '.join(missing)}")
    return {
        "temporada": q["temporada"][0],
        "competicion": q["competicion"][0],
        "grupo": q["grupo"][0],
        "tipojuego": q.get("tipojuego", ["1"])[0],
    }


def _build_rffm_url(path: str, params: dict) -> str:
    q = (f"temporada={params['temporada']}&competicion={params['competicion']}"
         f"&grupo={params['grupo']}&tipojuego={params['tipojuego']}")
    return f"{RFFM_BASE}/{path}?{q}"


def _is_rayo_text(text: str) -> bool:
    if not text:
        return False
    t = text.upper()
    # Must match "RAYO MAJADAHONDA" but never "RAYO VALLECANO"
    return "RAYO MAJADAHONDA" in t


def _fetch_next_data(url: str) -> dict:
    """RFFM uses Next.js SSR — full data is embedded in <script id="__NEXT_DATA__">."""
    try:
        resp = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0 (RayoDigital/1.0)"})
        resp.raise_for_status()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo contactar RFFM: {e}")
    m = _re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, _re.DOTALL)
    if not m:
        raise HTTPException(status_code=502, detail="La RFFM no devolvió datos JSON (formato cambiado)")
    try:
        return json.loads(m.group(1))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"JSON RFFM inválido: {e}")


def _scrape_rffm_calendar(url: str) -> list:
    """Parse RFFM calendar JSON and return Rayo Majadahonda matches."""
    data = _fetch_next_data(url)
    cal = (data.get("props") or {}).get("pageProps", {}).get("calendar", {}) or {}
    rounds = cal.get("rounds") or []

    matches = []
    for rnd in rounds:
        try:
            jornada = int(rnd.get("jornada") or rnd.get("codjornada") or 0) or None
        except Exception:
            jornada = None
        for eq in rnd.get("equipos") or []:
            home = eq.get("equipo_local") or ""
            away = eq.get("equipo_visitante") or ""
            is_home = _is_rayo_text(home)
            is_away = _is_rayo_text(away)
            if not (is_home or is_away):
                continue
            try:
                home_goals = int(eq.get("goles_casa")) if eq.get("goles_casa") not in (None, "") else None
                away_goals = int(eq.get("goles_visitante")) if eq.get("goles_visitante") not in (None, "") else None
            except (TypeError, ValueError):
                home_goals = away_goals = None
            played = home_goals is not None and away_goals is not None
            score = f"{home_goals} - {away_goals}" if played else None
            matches.append({
                "jornada": jornada,
                "home": home,
                "away": away,
                "score": score,
                "home_goals": home_goals,
                "away_goals": away_goals,
                "played": played,
                "is_rayo_home": is_home,
                "opponent": away if is_home else home,
                "match_date": eq.get("fecha"),
                "match_time": eq.get("hora"),
                "official_field": eq.get("campo"),
                "home_logo": _absolute_logo(eq.get("escudo_equipo_local")),
                "away_logo": _absolute_logo(eq.get("escudo_equipo_visitante")),
                "act_code": eq.get("codacta"),
            })
    return matches


def _absolute_logo(path):
    if not path:
        return None
    if path.startswith("http"):
        return path
    return f"https://www.rffm.es{path}" if path.startswith("/") else f"https://www.rffm.es/{path}"


def _scrape_rffm_scorers(url: str) -> list:
    """Parse RFFM scorers JSON, returning only Rayo Majadahonda players."""
    data = _fetch_next_data(url)
    pp = (data.get("props") or {}).get("pageProps", {})
    raw = ((pp.get("scorers") or {}).get("goles")
           or pp.get("scorers")
           or [])
    if not isinstance(raw, list):
        return []

    scorers = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        team = s.get("nombre_equipo") or s.get("equipo") or ""
        if not _is_rayo_text(team):
            continue
        try:
            goals = int(s.get("goles") or 0)
        except (TypeError, ValueError):
            goals = 0
        try:
            matches_played = int(s.get("partidos_jugados") or 0)
        except (TypeError, ValueError):
            matches_played = 0
        scorers.append({
            "player": s.get("jugador") or "Sin nombre",
            "team_name": team,
            "goals": goals,
            "matches_played": matches_played,
            "goals_per_match": s.get("goles_por_partidos"),
            "penalty_goals": s.get("goles_penalti"),
            "player_code": s.get("codigo_jugador"),
            "player_photo": _absolute_logo(s.get("foto")),
            "team_logo": _absolute_logo(s.get("escudo_equipo")),
        })

    scorers.sort(key=lambda x: -x["goals"])
    return scorers


def _scrape_rffm_standings(url: str) -> list:
    """Parse RFFM classification JSON. Returns the FULL group table."""
    data = _fetch_next_data(url)
    pp = (data.get("props") or {}).get("pageProps", {})
    rows = ((pp.get("standings") or {}).get("clasificacion")
            or pp.get("standings")
            or [])
    if not isinstance(rows, list):
        return []

    def _i(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = r.get("nombre") or r.get("equipo") or ""
        played = _i(r.get("jugados"))
        won = _i(r.get("ganados"))
        drawn = _i(r.get("empatados"))
        lost = _i(r.get("perdidos"))
        gf = _i(r.get("goles_a_favor"))
        ga = _i(r.get("goles_en_contra"))
        points = won * 3 + drawn
        out.append({
            "position": _i(r.get("posicion")),
            "team_name": name,
            "team_logo": _absolute_logo(r.get("url_img")),
            "played": played,
            "won": won,
            "drawn": drawn,
            "lost": lost,
            "goals_for": gf,
            "goals_against": ga,
            "goals_diff": gf - ga,
            "points": points,
            "is_rayo": _is_rayo_text(name),
        })
    out.sort(key=lambda x: x["position"] or 99)
    return out


def _default_venue(team_name: str) -> str:
    t = (team_name or "").lower()
    # Primer equipo masculino: Cerro del Espino. Heuristic: contains "primer equipo", "senior a", "senior masculino"
    if any(k in t for k in ("primer equipo", "senior a", "senior masculino", "primer eq")):
        return VENUE_CERRO
    return VENUE_OLIVA


class RffmTeamIn(BaseModel):
    team_name: str
    calendar_url: str
    standings_url: Optional[str] = None
    scorers_url: Optional[str] = None


def _derive_url(base: str, new_path: str) -> str:
    parsed = urlparse(base)
    return f"{parsed.scheme}://{parsed.netloc}/{new_path}?{parsed.query}"


@api_router.post("/rffm/teams")
async def add_rffm_team(data: RffmTeamIn, user=Depends(require_roles("admin", "coordinator"))):
    params = _parse_rffm_url(data.calendar_url)
    standings_url = data.standings_url or _derive_url(data.calendar_url, "competicion/clasificaciones")
    scorers_url = data.scorers_url or _derive_url(data.calendar_url, "competicion/goleadores")
    if data.standings_url:
        _parse_rffm_url(data.standings_url)
    if data.scorers_url:
        _parse_rffm_url(data.scorers_url)

    existing = await db.rffm_teams.find_one(scoped(user, {"team_name": data.team_name}))
    doc = {
        "club_id": require_club_context(user),
        "team_name": data.team_name,
        "calendar_url": data.calendar_url,
        "standings_url": standings_url,
        "scorers_url": scorers_url,
        "rffm_url": data.calendar_url,
        "venue": _default_venue(data.team_name),
        "created_at": now_iso(),
        "last_synced_at": None,
        "matches_count": 0,
        "scorers_count": 0,
        "standings_count": 0,
        **params,
    }
    if existing:
        doc["id"] = existing["id"]
        await db.rffm_teams.update_one({"id": existing["id"]}, {"$set": doc})
    else:
        doc["id"] = str(uuid.uuid4())
        await db.rffm_teams.insert_one(doc)
    doc.pop("_id", None)
    return doc


@api_router.get("/rffm/teams")
async def list_rffm_teams(user=Depends(get_current_user)):
    teams = await db.rffm_teams.find(scoped(user), {"_id": 0}).sort("team_name", 1).to_list(500)
    latest = None
    for t in teams:
        ts = t.get("last_synced_at")
        if ts and (not latest or ts > latest):
            latest = ts
    return {"teams": teams, "last_global_sync": latest}


@api_router.delete("/rffm/teams/{team_id}")
async def delete_rffm_team(team_id: str, user=Depends(require_roles("admin", "coordinator"))):
    own = await db.rffm_teams.find_one(scoped(user, {"id": team_id}), {"_id": 0})
    if not own:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")
    await db.rffm_teams.delete_one({"id": team_id})
    await db.rffm_matches.delete_many({"rffm_team_id": team_id})
    await db.rffm_scorers.delete_many({"rffm_team_id": team_id})
    await db.rffm_standings.delete_many({"rffm_team_id": team_id})
    return {"ok": True}


RFFM_TEAM_CONCURRENCY = int(os.environ.get("RFFM_SYNC_CONCURRENCY", "3"))


async def _rffm_replace(collection: str, team_id: str, docs: list) -> None:
    """Borra los documentos de un equipo RFFM y mete los nuevos, en 2 consultas (antes: 1 por fila)."""
    from postgres_compat import _sql_literal
    await db.execute(
        f"delete from public.app_documents where collection = {_sql_literal(collection)} "
        f"and doc->>'rffm_team_id' = {_sql_literal(team_id)}"
    )
    if docs:
        await getattr(db, collection).insert_many(docs)


async def _do_sync(team: dict) -> dict:
    team_id = team["id"]
    calendar_url = team.get("calendar_url") or team.get("rffm_url")
    standings_url = team.get("standings_url") or _derive_url(calendar_url, "competicion/clasificaciones")
    scorers_url = team.get("scorers_url") or _derive_url(calendar_url, "competicion/goleadores")

    # Las 3 páginas de la RFFM a la vez y fuera del bucle de eventos: así la app no se queda
    # congelada para el resto de usuarios mientras se sincroniza.
    matches, scorers, standings = await asyncio.gather(
        asyncio.to_thread(_scrape_rffm_calendar, calendar_url),
        asyncio.to_thread(_scrape_rffm_scorers, scorers_url),
        asyncio.to_thread(_scrape_rffm_standings, standings_url),
    )
    now = now_iso()
    await _rffm_replace("rffm_matches", team_id, [{
        **m, "id": str(uuid.uuid4()), "rffm_team_id": team_id, "club_id": team.get("club_id"),
        "team_name": team["team_name"],
        "venue": team.get("venue") if m["is_rayo_home"] else None,
        "synced_at": now,
    } for m in matches])
    await _rffm_replace("rffm_scorers", team_id, [{
        **sc, "id": str(uuid.uuid4()), "rffm_team_id": team_id, "club_id": team.get("club_id"),
        "parent_team_name": team["team_name"], "synced_at": now,
    } for sc in scorers])
    await _rffm_replace("rffm_standings", team_id, [{
        **st, "id": str(uuid.uuid4()), "rffm_team_id": team_id, "club_id": team.get("club_id"),
        "parent_team_name": team["team_name"], "synced_at": now,
    } for st in standings])

    await db.rffm_teams.update_one({"id": team_id}, {"$set": {
        "last_synced_at": now,
        "matches_count": len(matches),
        "scorers_count": len(scorers),
        "standings_count": len(standings),
        "last_error": None,
    }})
    return {"matches": len(matches), "scorers": len(scorers), "standings": len(standings)}


@api_router.post("/rffm/teams/{team_id}/sync")
async def sync_rffm_team(team_id: str, user=Depends(require_roles("admin", "coordinator"))):
    team = await db.rffm_teams.find_one(scoped(user, {"id": team_id}), {"_id": 0})
    if not team:
        raise HTTPException(status_code=404, detail="Equipo RFFM no encontrado")
    return await _do_sync(team)


# «Sincronizar todos» va en segundo plano: con 25 equipos son ~75 páginas de la RFFM y la
# petición caducaba antes de terminar. El navegador consulta el progreso en /rffm/sync-status.
_RFFM_JOBS: dict = {}


def _rffm_job_public(job: Optional[dict]) -> dict:
    if not job:
        return {"running": False, "total": 0, "done": 0, "results": []}
    return {k: v for k, v in job.items() if not k.startswith("_")}


async def _run_rffm_job(club_id: str, teams: list) -> None:
    job = _RFFM_JOBS[club_id]
    sem = asyncio.Semaphore(max(1, RFFM_TEAM_CONCURRENCY))

    async def one(t):
        async with sem:
            job["current"] = sorted(set(job.get("current", [])) | {t["team_name"]})
            try:
                r = await _do_sync(t)
                res = {"team": t["team_name"], **r, "ok": True}
            except Exception as e:  # un equipo que falla no para a los demás
                msg = getattr(e, "detail", None) or str(e)
                res = {"team": t["team_name"], "ok": False, "error": str(msg)[:300]}
                try:
                    await db.rffm_teams.update_one({"id": t["id"]}, {"$set": {"last_error": res["error"], "last_error_at": now_iso()}})
                except Exception:
                    pass
            job["results"].append(res)
            job["done"] += 1
            job["current"] = [n for n in job.get("current", []) if n != t["team_name"]]

    try:
        await asyncio.gather(*(one(t) for t in teams))
    finally:
        job["running"] = False
        job["current"] = []
        job["finished_at"] = now_iso()
        job["ok"] = sum(1 for r in job["results"] if r.get("ok"))
        job["failed"] = sum(1 for r in job["results"] if not r.get("ok"))


@api_router.post("/rffm/sync-all")
async def sync_all_rffm(user=Depends(require_roles("admin", "coordinator"))):
    club_id = require_club_context(user)
    job = _RFFM_JOBS.get(club_id)
    if job and job.get("running"):
        return _rffm_job_public(job)  # ya hay una en marcha: no se lanza otra
    teams = await db.rffm_teams.find(scoped(user), {"_id": 0}).to_list(500)
    job = {"running": bool(teams), "total": len(teams), "done": 0, "results": [], "current": [],
           "started_at": now_iso(), "finished_at": None if teams else now_iso(), "by": user.get("name") or ""}
    _RFFM_JOBS[club_id] = job
    if teams:
        job["_task"] = asyncio.create_task(_run_rffm_job(club_id, teams))
    return _rffm_job_public(job)


@api_router.get("/rffm/sync-status")
async def sync_status_rffm(user=Depends(require_roles("admin", "coordinator"))):
    return _rffm_job_public(_RFFM_JOBS.get(require_club_context(user)))


@api_router.get("/rffm/matches")
async def list_rffm_matches(team_id: Optional[str] = None, user=Depends(get_current_user)):
    q = scoped(user)
    if team_id:
        q["rffm_team_id"] = team_id
    return await db.rffm_matches.find(q, {"_id": 0}).sort([("team_name", 1), ("jornada", 1)]).to_list(10000)


@api_router.get("/rffm/scorers")
async def list_rffm_scorers(team_id: Optional[str] = None, user=Depends(get_current_user)):
    q = scoped(user)
    if team_id:
        q["rffm_team_id"] = team_id
    return await db.rffm_scorers.find(q, {"_id": 0}).sort("goals", -1).to_list(10000)


@api_router.get("/rffm/standings")
async def list_rffm_standings(team_id: Optional[str] = None, user=Depends(get_current_user)):
    q = scoped(user)
    if team_id:
        q["rffm_team_id"] = team_id
    return await db.rffm_standings.find(q, {"_id": 0}).sort([("parent_team_name", 1), ("position", 1)]).to_list(10000)


# ------------------ Feature routers (modularised) ------------------
from routes import chat as _chat_routes  # noqa: E402
from routes import sheets as _sheets_routes  # noqa: E402
from routes import tickets as _tickets_routes  # noqa: E402
from routes import branding as _branding_routes  # noqa: E402
from routes import registration as _registration_routes  # noqa: E402
from routes import clubs as _clubs_routes  # noqa: E402
from routes import users as _users_routes  # noqa: E402
from routes import stock as _stock_routes  # noqa: E402
from routes import caja as _caja_routes  # noqa: E402
from routes import billing as _billing_routes  # noqa: E402
from routes import verifactu as _verifactu_routes  # noqa: E402
# Chat interno retirado (Klink lo sustituirá): sin filtro de club, no se monta.
# api_router.include_router(_chat_routes.router)
api_router.include_router(_sheets_routes.router)
api_router.include_router(_tickets_routes.router)
api_router.include_router(_branding_routes.router)
api_router.include_router(_registration_routes.router)
api_router.include_router(_clubs_routes.router)
api_router.include_router(_users_routes.router)
api_router.include_router(_stock_routes.router)
api_router.include_router(_caja_routes.router)
api_router.include_router(_billing_routes.router)
api_router.include_router(_verifactu_routes.router)



# ------------------ Inventory ------------------
@api_router.get("/inventory")
async def list_inventory(user=Depends(get_current_user)):
    q = scoped(user)
    if user["role"] == "coach":
        q["$or"] = [{"assigned_to_user_id": user["id"]}, {"assigned_to_team": {"$in": user.get("assigned_teams", [])}}]
    items = await db.inventory.find(q, {"_id": 0}).sort("item", 1).to_list(500)
    for item in items:
        item["stock_priority"] = stock_priority(item.get("quantity") or 0)
    return items


@api_router.post("/inventory")
async def create_inventory(data: InventoryItemIn, user=Depends(require_roles("admin", "office"))):
    doc = data.model_dump()
    doc["id"] = str(uuid.uuid4())
    doc["created_at"] = now_iso()
    doc["updated_at"] = now_iso()
    doc["confirmations"] = []
    doc["stock_priority"] = stock_priority(doc.get("quantity") or 0)
    await db.inventory.insert_one(stamped(user, doc))
    doc.pop("_id", None)
    return doc


@api_router.put("/inventory/{item_id}")
async def update_inventory(item_id: str, data: InventoryUpdateIn, user=Depends(require_roles("admin", "office"))):
    existing = await db.inventory.find_one(scoped(user, {"id": item_id}), {"_id": 0})
    if not existing:
        raise HTTPException(status_code=404, detail="Item no encontrado")
    update = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update:
        raise HTTPException(status_code=400, detail="No hay cambios")
    update["updated_at"] = now_iso()
    if "quantity" in update:
        update["stock_priority"] = stock_priority(update["quantity"])
    await db.inventory.update_one({"id": item_id}, {"$set": update})
    saved = await db.inventory.find_one({"id": item_id}, {"_id": 0})
    saved["stock_priority"] = stock_priority(saved.get("quantity") or 0)
    return saved


@api_router.post("/inventory/{item_id}/confirm")
async def confirm_inventory(item_id: str, data: InventoryConfirmIn, user=Depends(get_current_user)):
    entry = {
        "by_user_id": user["id"], "by_name": user.get("name", ""),
        "status": data.status, "notes": data.notes, "at": now_iso(),
    }
    result = await db.inventory.update_one(scoped(user, {"id": item_id}), {"$push": {"confirmations": entry}, "$set": {"status": data.status}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Item no encontrado")
    return entry


# ------------------ Player kits (ropa) ------------------
@api_router.get("/player-kits")
async def list_player_kits(
    season: Optional[str] = None,
    team: Optional[str] = None,
    entity: Optional[str] = None,
    search: Optional[str] = None,
    user=Depends(get_current_user),
):
    q = scoped(user)
    if season:
        q["season"] = season
    if team:
        q["team_snapshot"] = team
    if entity:
        q["entity_snapshot"] = entity
    if user["role"] == "coach":
        allowed = user.get("assigned_teams") or []
        if team and team not in allowed:
            return []
        q["team_snapshot"] = {"$in": allowed}
    kits = await db.player_kits.find(q, {"_id": 0}).sort("player_name_snapshot", 1).to_list(5000)
    if search:
        needle = search.strip().lower()
        kits = [
            kit for kit in kits
            if needle in (kit.get("player_name_snapshot", "").lower())
            or needle in (kit.get("team_snapshot", "").lower())
        ]
    for kit in kits:
        kit["summary"] = summarize_kit_items(kit.get("items") or [])
    return kits


@api_router.put("/player-kits/{player_id}")
async def upsert_player_kit(player_id: str, data: PlayerKitIn, user=Depends(require_roles("admin", "office"))):
    player = await db.players.find_one(scoped(user, {"id": player_id}), {"_id": 0})
    if not player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")
    existing = await db.player_kits.find_one(scoped(user, {"player_id": player_id, "season": data.season}), {"_id": 0})
    items = [item.model_dump() for item in data.items]
    previous_items = (existing or {}).get("items") or []
    await deduct_inventory_for_kit_delivery(previous_items, items, require_club_context(user))
    summary = summarize_kit_items(items)
    doc = {
        "club_id": require_club_context(user),
        "player_id": player_id,
        "season": data.season,
        "items": items,
        "notes": data.notes,
        "player_name_snapshot": player.get("name", ""),
        "team_snapshot": player.get("team", ""),
        "category_snapshot": player.get("category", ""),
        "entity_snapshot": player.get("entity", "club"),
        "status": summary["status"],
        "updated_at": now_iso(),
        "updated_by": user["id"],
    }
    if existing:
        await db.player_kits.update_one({"id": existing["id"]}, {"$set": doc})
        saved = await db.player_kits.find_one({"id": existing["id"]}, {"_id": 0})
    else:
        doc["id"] = str(uuid.uuid4())
        doc["created_at"] = now_iso()
        await db.player_kits.insert_one(doc)
        saved = doc
    saved["summary"] = summary
    return saved


# ------------------ Incidents ------------------
@api_router.post("/incidents")
async def create_incident(data: IncidentIn, user=Depends(get_current_user)):
    doc = data.model_dump()
    doc["id"] = str(uuid.uuid4())
    doc["reporter_id"] = user["id"]
    doc["reporter_name"] = user.get("name", "")
    doc["status"] = "abierta"
    doc["created_at"] = now_iso()
    await db.incidents.insert_one(stamped(user, doc))
    doc.pop("_id", None)
    return doc


@api_router.get("/incidents")
async def list_incidents(user=Depends(get_current_user)):
    return await db.incidents.find(scoped(user), {"_id": 0}).sort("created_at", -1).to_list(500)


@api_router.post("/incidents/{incident_id}/resolve")
async def resolve_incident(incident_id: str, user=Depends(require_roles("admin"))):
    result = await db.incidents.update_one(scoped(user, {"id": incident_id}), {"$set": {"status": "resuelta", "resolved_at": now_iso()}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Incidencia no encontrada")
    return {"ok": True}


# ------------------ Dashboard stats ------------------
@api_router.get("/dashboard/stats")
async def dashboard_stats(user=Depends(get_current_user)):
    query = scoped(user)

    # Consultas en paralelo (antes secuenciales → suma de latencias BD).
    players, incidents_open, tickets_pending, injury_cases, matches = await asyncio.gather(
        db.players.find(query, {"_id": 0}).to_list(5000),
        db.incidents.count_documents(scoped(user, {"status": "abierta"})),
        db.tickets.count_documents(scoped(user, {"status": "pendiente"})),
        db.injuries.find(scoped(user), {"_id": 0, "status": 1, "closed_at": 1}).to_list(5000),
        db.rffm_matches.find(scoped(user), {"_id": 0}).to_list(10000),
    )

    total = len(players)
    morosos = sum(1 for p in players if not p.get("payment_status"))
    attention_count = sum(1 for p in players if player_has_attention(p))
    today = date.today()
    ins_expired = ins_soon = ins_ok = 0
    by_category = {}
    by_entity = {"club": 0, "fundacion": 0}
    for p in players:
        exp = p.get("insurance_expiry")
        if not exp:
            ins_expired += 1
        else:
            try:
                d = date.fromisoformat(exp)
                delta = (d - today).days
                if delta < 0:
                    ins_expired += 1
                elif delta < 30:
                    ins_soon += 1
                else:
                    ins_ok += 1
            except Exception:
                ins_expired += 1
        cat = p.get("category", "Sin categoría")
        by_category[cat] = by_category.get(cat, 0) + 1
        by_entity[p.get("entity", "club")] = by_entity.get(p.get("entity", "club"), 0) + 1

    injuries_baja = sum(1 for c in injury_cases if c.get("status") == "Baja" and not c.get("closed_at"))
    injuries_duda = sum(1 for c in injury_cases if c.get("status") == "Duda" and not c.get("closed_at"))
    injuries_open = injuries_baja + injuries_duda

    # Estimación de horas administrativas (~0.12h/jugador/semana).
    hours_saved = round(total * 0.12 * 4, 1)

    next_match = None
    _best_date = None
    today_iso = today.isoformat()
    for m in matches:
        if m.get("played"):
            continue
        iso = parse_date_val(m.get("match_date"))
        if not iso or iso < today_iso:
            continue
        if _best_date is None or iso < _best_date:
            _best_date = iso
            next_match = {
                "opponent": m.get("opponent") or "Rival por confirmar",
                "date": iso,
                "time": m.get("match_time") or "",
                "venue": m.get("official_field") or m.get("venue") or "",
                "category": m.get("team_name") or "",
            }

    return {
        "total_players": total,
        "morosos": morosos,
        "al_dia": total - morosos,
        "insurance_expired": ins_expired,
        "insurance_soon": ins_soon,
        "insurance_ok": ins_ok,
        "by_category": by_category,
        "by_entity": by_entity,
        "attention_count": attention_count,
        "incidents_open": incidents_open,
        "tickets_pending": tickets_pending,
        "injuries_baja": injuries_baja,
        "injuries_duda": injuries_duda,
        "injuries_open": injuries_open,
        "hours_saved": hours_saved,
        "hours_saved_estimated": True,
        "next_match": next_match,
    }


@api_router.get("/health")
async def health():
    """Ping ligero (sin BD) para keep-alive y monitores."""
    return {"ok": True, "ts": now_iso()}


@api_router.get("/")
async def root():
    return {"message": "Rayo Majadahonda Digital API", "ok": True}


# ------------------ Startup: seed admin + demo data ------------------
async def seed_admin():
    admin_email = os.environ.get("ADMIN_EMAIL", "admin@sportink.app").lower()
    admin_password = (os.environ.get("ADMIN_PASSWORD") or "").strip()

    # Solo la cuenta de dirección, y solo con contraseña de entorno.
    # No hay cuentas demo: se dan de alta desde Usuarios como cualquier otra.
    accounts: list[tuple] = []
    if admin_password:
        accounts.append((admin_email, "Dirección", "admin", admin_password, []))
    else:
        logger.warning(
            "ADMIN_PASSWORD no definida: se omite el alta de la cuenta de dirección."
        )

    for email, name, role, password, assigned_teams in accounts:
        existing_user = await db.users.find_one({"email": email})
        user_id = existing_user["id"] if existing_user else str(uuid.uuid4())
        auth_user = ensure_supabase_staff_user(
            email,
            password,
            name=name,
            role=role,
            assigned_teams=assigned_teams,
            app_user_id=user_id,
        )
        if not existing_user:
            await db.users.insert_one({
                "id": user_id,
                "auth_user_id": auth_user["id"],
                "email": email,
                "name": name,
                "role": role,
                "assigned_teams": assigned_teams,
                "created_at": now_iso(),
            })
        else:
            await db.users.update_one(
                {"id": existing_user["id"]},
                {"$set": {
                    "auth_user_id": auth_user["id"],
                    "name": name,
                    "role": role,
                    "assigned_teams": assigned_teams,
                }},
            )


async def seed_demo_players():
    """
    Crea jugadores demo. Idempotente: si un jugador con el mismo nombre
    ya existe, no se vuelve a insertar. Esto permite ampliar la lista de
    demo sin tener que borrar la colección.
    """
    from players_store import relational_players_enabled

    if await relational_players_enabled(db):
        logger.info(
            "Tabla SQL de jugadores detectada: omitiendo jugadores demo JSON."
        )
        return
    today = date.today()
    demo = [
        ("Pablo García", "Alevín", "Alevín A", True, today + timedelta(days=60), today + timedelta(days=400)),
        ("Diego Fernández", "Alevín", "Alevín A", False, today + timedelta(days=10), today + timedelta(days=200)),
        ("Mario López", "Alevín", "Alevín A", True, today - timedelta(days=5), today + timedelta(days=300)),
        ("Hugo Martín", "Benjamín", "Benjamín A", True, today + timedelta(days=90), today + timedelta(days=500)),
        ("Lucas Sánchez", "Benjamín", "Benjamín A", False, today + timedelta(days=45), today + timedelta(days=600)),
        ("Álvaro Jiménez", "Infantil", "Infantil B", True, today + timedelta(days=12), today + timedelta(days=700)),
        ("Adrián Ruiz", "Infantil", "Infantil B", True, today + timedelta(days=120), today + timedelta(days=800)),
        ("Martín Moreno", "Infantil", "Infantil B", False, today - timedelta(days=30), today + timedelta(days=150)),
        ("Iván Torres", "Cadete", "Cadete A", True, today + timedelta(days=200), today + timedelta(days=900)),
        ("Sergio Ramírez", "Cadete", "Cadete A", True, today + timedelta(days=14), today + timedelta(days=365)),
        ("Daniel Gil", "Juvenil", "Juvenil A", True, today + timedelta(days=60), today + timedelta(days=1000)),
        ("Javier Vega", "Juvenil", "Juvenil A", False, today + timedelta(days=100), today + timedelta(days=50)),
        ("Nicolás Serrano", "Prebenjamín", "Prebenjamín A", True, today + timedelta(days=300), today + timedelta(days=1200)),
        ("Marcos Castro", "Prebenjamín", "Prebenjamín A", True, today - timedelta(days=2), today + timedelta(days=500)),
        ("Raúl Ortega", "Senior/Filial", "Senior B", True, today + timedelta(days=60), today + timedelta(days=400)),
        ("Víctor Delgado", "Senior/Filial", "Senior B", False, today + timedelta(days=22), today + timedelta(days=700)),
        ("Lucía Romero", "Femenino", "Cadete Femenino", True, today + timedelta(days=80), today + timedelta(days=900)),
        ("Elena Prieto", "Femenino", "Cadete Femenino", True, today + timedelta(days=10), today + timedelta(days=600)),
        ("Noa Vidal", "Femenino", "Juvenil Femenino", False, today + timedelta(days=200), today + timedelta(days=800)),
        ("Alba Campos", "Femenino", "Juvenil Femenino", True, today + timedelta(days=50), today + timedelta(days=700)),

        # ----- 30 jugadores adicionales repartidos por todas las categorías -----
        # Prebenjamín A (+4)
        ("Aitor Reyes", "Prebenjamín", "Prebenjamín A", True, today + timedelta(days=180), today + timedelta(days=1100)),
        ("Daniel Cano", "Prebenjamín", "Prebenjamín A", False, today + timedelta(days=20), today + timedelta(days=900)),
        ("Eric Vargas", "Prebenjamín", "Prebenjamín A", True, today + timedelta(days=400), today + timedelta(days=1300)),
        ("Marco Soler", "Prebenjamín", "Prebenjamín A", True, today - timedelta(days=10), today + timedelta(days=600)),
        # Benjamín A (+4)
        ("Bruno Aguilar", "Benjamín", "Benjamín A", True, today + timedelta(days=150), today + timedelta(days=850)),
        ("Joel Lara", "Benjamín", "Benjamín A", True, today + timedelta(days=8), today + timedelta(days=550)),
        ("Pau Cordero", "Benjamín", "Benjamín A", False, today + timedelta(days=70), today + timedelta(days=320)),
        ("Carlos Mendoza", "Benjamín", "Benjamín A", True, today + timedelta(days=240), today + timedelta(days=1050)),
        # Alevín A (+5)
        ("Antonio Pinto", "Alevín", "Alevín A", True, today + timedelta(days=110), today + timedelta(days=480)),
        ("Cristian Ferrer", "Alevín", "Alevín A", False, today + timedelta(days=18), today + timedelta(days=720)),
        ("Gabriel Crespo", "Alevín", "Alevín A", True, today + timedelta(days=260), today + timedelta(days=950)),
        ("Hugo Robles", "Alevín", "Alevín A", True, today - timedelta(days=15), today + timedelta(days=180)),
        ("Lucas Iglesias", "Alevín", "Alevín A", True, today + timedelta(days=55), today + timedelta(days=410)),
        # Infantil B (+4)
        ("Alejandro Bravo", "Infantil", "Infantil B", True, today + timedelta(days=320), today + timedelta(days=1150)),
        ("Eric Hidalgo", "Infantil", "Infantil B", False, today + timedelta(days=25), today + timedelta(days=440)),
        ("Jorge Suárez", "Infantil", "Infantil B", True, today + timedelta(days=85), today + timedelta(days=830)),
        ("Saúl Pardo", "Infantil", "Infantil B", True, today + timedelta(days=170), today + timedelta(days=620)),
        # Cadete A (+4)
        ("Andrés Quintana", "Cadete", "Cadete A", True, today + timedelta(days=130), today + timedelta(days=520)),
        ("David Fuentes", "Cadete", "Cadete A", False, today - timedelta(days=8), today + timedelta(days=750)),
        ("Pablo Ibáñez", "Cadete", "Cadete A", True, today + timedelta(days=290), today + timedelta(days=1080)),
        ("Roberto Marín", "Cadete", "Cadete A", True, today + timedelta(days=42), today + timedelta(days=380)),
        # Juvenil A (+4)
        ("Christian Bermúdez", "Juvenil", "Juvenil A", True, today + timedelta(days=210), today + timedelta(days=970)),
        ("Fernando Cabrera", "Juvenil", "Juvenil A", True, today + timedelta(days=33), today + timedelta(days=540)),
        ("Gonzalo Pascual", "Juvenil", "Juvenil A", False, today + timedelta(days=14), today + timedelta(days=290)),
        ("Tomás Acosta", "Juvenil", "Juvenil A", True, today + timedelta(days=160), today + timedelta(days=860)),
        # Senior/Filial B (+3)
        ("Luis Carmona", "Senior/Filial", "Senior B", True, today + timedelta(days=95), today + timedelta(days=470)),
        ("Miguel Lozano", "Senior/Filial", "Senior B", False, today + timedelta(days=42), today + timedelta(days=640)),
        ("Rubén Salgado", "Senior/Filial", "Senior B", True, today + timedelta(days=275), today + timedelta(days=1190)),
        # Femenino (+2)
        ("Inés Bermejo", "Femenino", "Cadete Femenino", True, today + timedelta(days=190), today + timedelta(days=820)),
        ("Carla Mendoza", "Femenino", "Juvenil Femenino", True, today + timedelta(days=65), today + timedelta(days=510)),
    ]
    # Construir docs solo para jugadores que aún no existan (idempotente)
    existing_names = {p["name"] async for p in db.players.find({}, {"_id": 0, "name": 1})}
    docs = []
    for (name, cat, team, paid, ins, dni_exp) in demo:
        if name in existing_names:
            continue
        docs.append({
            "id": str(uuid.uuid4()),
            "name": name, "dni": f"{str(uuid.uuid4().int)[:8]}X",
            "birthdate": (today - timedelta(days=365*12)).isoformat(),
            "category": cat, "team": team,
            "entity": "club",
            "payment_status": paid,
            "insurance_expiry": ins.isoformat(),
            "dni_expiry": dni_exp.isoformat(),
            "phone": "600" + str(uuid.uuid4().int)[:6],
            "email": (name.lower()
                      .replace(" ", ".")
                      .replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
                      .replace("ñ", "n").replace("ü", "u")
                      + "@mail.com"),
            "notes": "",
            "created_at": now_iso(),
        })
    if docs:
        await db.players.insert_many(docs)
        logger.info(f"Seed demo: insertados {len(docs)} jugadores nuevos")
    foundation_count = await db.players.count_documents({"entity": "fundacion"})
    if foundation_count == 0:
        foundation_docs = [
            {
                "id": str(uuid.uuid4()),
                "name": "Sofía Fundación",
                "dni": f"{str(uuid.uuid4().int)[:8]}X",
                "birthdate": (today - timedelta(days=365 * 11)).isoformat(),
                "category": "Benjamín",
                "team": "Fundación Benjamín",
                "entity": "fundacion",
                "payment_status": True,
                "insurance_expiry": (today + timedelta(days=180)).isoformat(),
                "dni_expiry": (today + timedelta(days=600)).isoformat(),
                "phone": "600" + str(uuid.uuid4().int)[:6],
                "email": "sofia.fundacion@mail.com",
                "notes": "",
                "created_at": now_iso(),
            },
            {
                "id": str(uuid.uuid4()),
                "name": "Lucas Fundación",
                "dni": f"{str(uuid.uuid4().int)[:8]}X",
                "birthdate": (today - timedelta(days=365 * 12)).isoformat(),
                "category": "Alevín",
                "team": "Fundación Alevín",
                "entity": "fundacion",
                "payment_status": False,
                "insurance_expiry": (today + timedelta(days=20)).isoformat(),
                "dni_expiry": (today + timedelta(days=340)).isoformat(),
                "phone": "600" + str(uuid.uuid4().int)[:6],
                "email": "lucas.fundacion@mail.com",
                "notes": "",
                "created_at": now_iso(),
            },
        ]
        await db.players.insert_many(foundation_docs)


async def seed_demo_inventory():
    if await db.inventory.count_documents({}) > 0:
        return
    kit_catalog = [
        ("camiseta", "Camiseta entrenamiento", 85),
        ("equipacion_blanca", "Equipacion blanca", 72),
        ("equipacion_azul", "Equipacion azul", 68),
        ("calcetines_blancos", "Calcetines blancos", 120),
        ("calcetines_azules", "Calcetines azules", 95),
        ("pantalon_largo", "Pantalon largo", 55),
        ("pantalon_corto", "Pantalon corto", 80),
        ("sudadera", "Sudadera", 45),
        ("abrigo", "Abrigo", 18),
        ("mochila", "Mochila", 60),
        ("chubasquero", "Chubasquero", 22),
    ]
    items = [
        {"item": "Balones talla 4", "quantity": 20, "assigned_to_team": "Alevín A", "status": "ok", "category": "material", "sku": "", "size": ""},
        {"item": "Conos entrenamiento", "quantity": 40, "assigned_to_team": "Juvenil A", "status": "ok", "category": "material", "sku": "", "size": ""},
        {"item": "Botiquín reglamentario", "quantity": 1, "assigned_to_team": "Cadete A", "status": "ok", "category": "material", "sku": "", "size": ""},
    ]
    for sku, label, qty in kit_catalog:
        items.append({
            "item": label,
            "quantity": qty,
            "assigned_to_team": "",
            "status": "ok",
            "category": "ropa",
            "sku": sku,
            "size": "",
        })
    for i in items:
        i["id"] = str(uuid.uuid4())
        i["created_at"] = now_iso()
        i["confirmations"] = []
        i["assigned_to_user_id"] = ""
        i["stock_priority"] = stock_priority(i["quantity"])
    await db.inventory.insert_many(items)


async def ensure_ropa_inventory_skus():
    """Asegura filas de inventario de ropa alineadas al catálogo del pack."""
    kit_catalog = [
        ("camiseta", "Camiseta entrenamiento"),
        ("equipacion_blanca", "Equipacion blanca"),
        ("equipacion_azul", "Equipacion azul"),
        ("calcetines_blancos", "Calcetines blancos"),
        ("calcetines_azules", "Calcetines azules"),
        ("pantalon_largo", "Pantalon largo"),
        ("pantalon_corto", "Pantalon corto"),
        ("sudadera", "Sudadera"),
        ("abrigo", "Abrigo"),
        ("mochila", "Mochila"),
        ("chubasquero", "Chubasquero"),
    ]
    for sku, label in kit_catalog:
        existing = await db.inventory.find_one({"category": "ropa", "sku": sku}, {"_id": 0})
        if existing:
            continue
        qty = 75
        await db.inventory.insert_one({
            "id": str(uuid.uuid4()),
            "item": label,
            "quantity": qty,
            "assigned_to_team": "",
            "assigned_to_user_id": "",
            "status": "ok",
            "category": "ropa",
            "sku": sku,
            "size": "",
            "confirmations": [],
            "created_at": now_iso(),
            "stock_priority": stock_priority(qty),
        })


async def backfill_player_entities():
    from players_store import relational_players_enabled

    try:
        if await relational_players_enabled(db):
            return
    except Exception as exc:
        logger.warning("backfill_player_entities omitido (SQL): %s", exc)
        return
    try:
        players = await db.players.find({}, {"_id": 0}).to_list(5000)
        for player in players:
            if not player.get("entity"):
                await db.players.update_one(
                    {"id": player["id"]}, {"$set": {"entity": "club"}}
                )
    except Exception as exc:
        logger.warning("backfill_player_entities omitido: %s", exc)


async def backfill_user_club_ids():
    """Asigna el club por defecto a usuarios antiguos sin club_id.

    /users pasó a filtrar por club de forma estricta; sin esto, la pantalla
    de Usuarios aparecería vacía para todo el mundo.
    """
    from deps import _fetch_default_club_id

    try:
        default_club = await _fetch_default_club_id()
        if not default_club:
            return
        users = await db.users.find({}, {"_id": 0}).to_list(1000)
        pending = [u for u in users if not u.get("club_id")]
        for u in pending:
            await db.users.update_one({"id": u["id"]}, {"$set": {"club_id": default_club}})
        if pending:
            logger.info("backfill_user_club_ids: %d usuarios asignados al club por defecto", len(pending))
    except Exception as exc:
        logger.warning("backfill_user_club_ids omitido: %s", exc)


async def backfill_player_club_ids():
    """Asigna club al club por defecto a jugadores antiguos sin club_id.

    Necesario porque el filtro de /players pasó a ser estricto: antes, un
    jugador sin club_id era visible para TODOS los clubes (fail-open).
    """
    from deps import _fetch_default_club_id
    from players_store import relational_players_enabled

    try:
        if await relational_players_enabled(db):
            return
    except Exception as exc:
        logger.warning("backfill_player_club_ids omitido (SQL): %s", exc)
        return
    try:
        default_club = await _fetch_default_club_id()
        if not default_club:
            logger.warning("backfill_player_club_ids: no hay club por defecto")
            return
        players = await db.players.find({}, {"_id": 0}).to_list(5000)
        pending = [p for p in players if not p.get("club_id")]
        for player in pending:
            await db.players.update_one(
                {"id": player["id"]}, {"$set": {"club_id": default_club}}
            )
        if pending:
            logger.info("backfill_player_club_ids: %d jugadores asignados al club por defecto", len(pending))
    except Exception as exc:
        logger.warning("backfill_player_club_ids omitido: %s", exc)


@app.on_event("startup")
async def _startup():
    await db.users.create_index("email", unique=True)
    await db.players.create_index("id", unique=True)
    await db.login_attempts.create_index("identifier", unique=True)
    await db.poll_votes.create_index([("poll_id", 1), ("voter_name", 1)])
    await db.chat_messages.create_index([("room_id", 1), ("created_at", 1)])
    init_storage()
    try:
        _billing_routes.start_background_tasks()  # emails de prueba/pago (si hay SMTP)
        _verifactu_routes.start_background_tasks()  # reintentos de envíos a la AEAT
    except Exception as exc:
        logger.warning("Tareas de facturación no arrancadas: %s", exc)
    await backfill_player_entities()
    await backfill_player_club_ids()
    await backfill_user_club_ids()
    from players_store import relational_players_enabled

    try:
        if await relational_players_enabled(db):
            logger.info("Datos de jugadores: tabla SQL public.players (temporada %s)", TEMPORADA)
    except Exception as exc:
        logger.warning("No se pudo comprobar jugadores SQL: %s", exc)

    # En producción omitir seeds demo (ralentizan el cold start).
    skip_demo = (os.environ.get("SKIP_SEED") or "").strip().lower() in ("1", "true", "yes", "on")
    seed_jobs = [
        ("seed_admin", seed_admin()),
        ("ensure_ropa_inventory_skus", ensure_ropa_inventory_skus()),
    ]
    if not skip_demo:
        seed_jobs[1:1] = [
            ("seed_demo_players", seed_demo_players()),
            ("seed_demo_inventory", seed_demo_inventory()),
        ]
    else:
        logger.info("SKIP_SEED activo: se omiten datos demo en el arranque")

    for label, coro in seed_jobs:
        try:
            await coro
        except Exception as exc:
            logger.warning("%s omitido: %s", label, exc)
    logger.info("Rayo Majadahonda Digital — backend listo")


@app.on_event("shutdown")
async def _shutdown():
    # Motor/FastAPI shutdown: cerrar el cliente Mongo si está disponible.
    # Evita NameError si el cliente no está definido (dev/reload).
    try:
        db.client.close()
    except Exception:
        pass


# billing_guard: modo solo lectura, módulos por plan y límites (solo con BILLING_ENFORCE=1).
app.include_router(api_router, prefix="/api", dependencies=[Depends(_billing_routes.billing_guard)])

# CORS: explicit origins required when allow_credentials=True.
# Browsers drop credentials if allow_origins contains "*".
_cors_raw = os.environ.get('CORS_ORIGINS', '').strip()
_cors_origins = ["http://localhost:3000", "http://127.0.0.1:3000"]
if _cors_raw and _cors_raw != '*':
    _cors_origins = list(dict.fromkeys(
        _cors_origins + [o.strip().rstrip('/') for o in _cors_raw.split(',') if o.strip()]
    ))
# Previews de Vercel: ancladas AL PROYECTO, no a todo vercel.app.
# El regex anterior (`([a-z0-9-]+\.)*vercel\.app`) aceptaba credenciales desde
# CUALQUIER despliegue de Vercel — que cualquiera puede crear gratis —, lo que
# permitía leer y escribir la API en nombre de un usuario con sesión abierta.
_vercel_project = os.environ.get("VERCEL_PROJECT_SLUG", "sportinksoft").strip()
_allow_origin_regex = rf"^https://{_vercel_project}(-[a-z0-9-]+)?\.vercel\.app$"

# Comprime las respuestas JSON grandes (p. ej. /players): 5-10x menos tráfico.
# Se añade ANTES que CORS para que CORS quede como capa exterior.
app.add_middleware(GZipMiddleware, minimum_size=1024)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=_cors_origins,
    allow_origin_regex=_allow_origin_regex,
    allow_methods=["*"],
    allow_headers=["*"],
)
