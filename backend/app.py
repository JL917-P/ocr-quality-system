from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, List, Optional

import cv2
import numpy as np
import pytesseract
try:
    import easyocr
except Exception:  # pragma: no cover - optional dependency
    easyocr = None
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pytesseract import Output
from starlette.middleware.base import BaseHTTPMiddleware

from users_persist import (
    persist_user_deleted,
    persist_user_row,
    restore_users_on_startup,
)
from audit_persist import restore_audit_on_startup
from tenant_env import (
    ENV_OWNER_HEADER,
    clone_catalog,
    ensure_owner_columns,
    ensure_user_environment,
    env_counts,
    get_master_admin_id,
    migrate_existing_rows_to_admin,
    reclaim_operator_constancias_to_admin_once,
    resolve_env_owner_id,
    row_belongs_to_owner,
    trace_visible_owner_ids,
    trasiego_row_visible_to_owner,
    trasiego_visible_owner_ids,
)
from app_config import ADMIN_PATH, ADMIN_URL, app_config_payload
from auth_service import (
    APP_TIMEZONE,
    PERMISSION_KEYS,
    count_pending_notifications,
    create_notification,
    create_session,
    create_user,
    delete_session,
    delete_user,
    ensure_auth_tables,
    extract_bearer_token,
    get_app_tz,
    get_notification,
    get_user_by_id,
    get_user_by_username,
    list_audit,
    list_notifications,
    list_users,
    local_now_iso,
    parse_app_datetime,
    public_user,
    resolve_notification,
    resolve_session,
    update_user,
    update_user_password,
    user_has_permission,
    verify_password,
    write_audit,
)
from constancia_utils import (
    VALID_STATUSES,
    consolidate_constancia_duplicates,
    constancia_header_snapshot,
    is_ajiles_client_name,
    dedupe_constancia_rows,
    sort_constancia_rows_by_issue_date,
    encode_items_json,
    find_items_json_for_constancia,
    normalize_cencosud_dual,
    normalize_constancia_status,
    normalize_items_for_save,
    parse_constancia_extras,
    parse_items_json,
    record_constancia_history,
    restore_items_from_history,
)
from trasiego_utils import (
    repair_all_trasiegos_in_sqlite,
    repair_shifted_trasiego,
    repair_trasiego_in_sqlite,
    replace_trasiegos_for_constancia,
)
from traceability_export import (
    build_traceability_workbook,
    build_traceability_workbook_batch,
    filter_trace_rows,
    load_trace_rows,
    products_for_lot,
    unique_lots,
)
from import_from_sheets import run_import_from_sheets
from google_sheets import (
    HEADERS_CLIENTES,
    HEADERS_CONSTANCIAS,
    HEADERS_PRODUCTOS,
    HEADERS_TRASIEGOS,
    HEADERS_TRANSPORTES,
    TAB_CLIENTES,
    TAB_CONSTANCIAS,
    TAB_PRODUCTOS,
    TAB_TRASIEGOS,
    TAB_TRANSPORTES,
    delete_row_by_id,
    preserve_user_text,
    read_max_constancia_id,
    run_manual_resync,
    run_startup_sheets_backup_check,
    run_sync_after_create,
    run_sync_after_delete,
    sheets_credentials_configured,
    sync_client_created,
    sync_client_upsert,
    sync_constancia_created,
    sync_constancia_upsert,
    sync_product_created,
    sync_product_upsert,
    sync_transport_created,
    sync_transport_upsert,
    sync_trasiego_created,
    sync_trasiego_upsert,
)

APP_ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(APP_ROOT / "data")))
DB_PATH = Path(os.getenv("DATABASE_PATH", str(APP_ROOT / "results.db")))
PRODUCTS_PATH = DATA_DIR / "products.txt"
FUMIGACIONES_DIR = DATA_DIR / "fumigaciones"
FUMIGACION_LIMIT = 50
FUMIGACION_MAX_UPLOAD_BYTES = 12 * 1024 * 1024
FUMIGACION_MAX_EDGE = 1600
FRONTEND_DIR = APP_ROOT.parent / "frontend"

app = FastAPI(title="Control de Calidad OCR")
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


def _inject_panel_config(html: str) -> str:
    """Inyecta URL del panel (producción) sin hardcodear localhost en el frontend."""
    cfg = app_config_payload()
    try:
        cfg["admin_build"] = str(int((FRONTEND_DIR / "admin.html").stat().st_mtime))
    except OSError:
        cfg["admin_build"] = "1"
    snippet = (
        f'<link rel="canonical" href="{ADMIN_URL}" />'
        f'<script>window.QC_APP_CONFIG={json.dumps(cfg, ensure_ascii=True)};</script>'
    )
    marker = "</head>"
    if marker in html:
        return html.replace(marker, f"{snippet}\n  {marker}", 1)
    return html + snippet


def _read_frontend_html(filename: str) -> str:
    return (FRONTEND_DIR / filename).read_text(encoding="utf-8")


def _constancia_builder_version() -> str:
    path = FRONTEND_DIR / "constancia-builder.js"
    try:
        return str(int(path.stat().st_mtime))
    except OSError:
        return "1"


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ocr_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                lines_json TEXT NOT NULL,
                warnings_json TEXT NOT NULL DEFAULT '[]',
                label_text TEXT NOT NULL DEFAULT ''
            )
            """
        )
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(ocr_results)").fetchall()
        }
        if "warnings_json" not in columns:
            conn.execute(
                "ALTER TABLE ocr_results ADD COLUMN warnings_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "label_text" not in columns:
            conn.execute(
                "ALTER TABLE ocr_results ADD COLUMN label_text TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                code TEXT,
                origin TEXT,
                um TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                lot TEXT,
                production_text TEXT,
                expiration_text TEXT,
                humidity REAL,
                broken_grains REAL,
                chalky_1 REAL,
                chalky_2 REAL,
                damaged_grains REAL,
                whiteness REAL,
                created_at TEXT NOT NULL
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(products)").fetchall()}
        if "origin" not in columns:
            conn.execute("ALTER TABLE products ADD COLUMN origin TEXT")
        if "um" not in columns:
            conn.execute("ALTER TABLE products ADD COLUMN um TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS clients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                ruc TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plate TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trasiegos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT,
                mp TEXT,
                f_ingreso TEXT,
                estado TEXT,
                p_final TEXT,
                lote TEXT,
                f_p TEXT,
                f_v TEXT,
                cantidad TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        trasiego_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(trasiegos)").fetchall()
        }
        if "p_final" not in trasiego_columns:
            conn.execute("ALTER TABLE trasiegos ADD COLUMN p_final TEXT")
        if "constancia_id" not in trasiego_columns:
            conn.execute("ALTER TABLE trasiegos ADD COLUMN constancia_id INTEGER")
        for extra_col in ("codigo", "mp_fp", "mp_fv", "ff_fl", "mp_cantidad", "obs"):
            if extra_col not in trasiego_columns:
                conn.execute(f"ALTER TABLE trasiegos ADD COLUMN {extra_col} TEXT")
                trasiego_columns.add(extra_col)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS constancias (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                number TEXT,
                issue_date TEXT,
                client_name TEXT,
                transport_plate TEXT,
                fumigacion INTEGER NOT NULL DEFAULT 1,
                calidad INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                items_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(constancias)").fetchall()}
        if "fumigacion" not in columns:
            conn.execute("ALTER TABLE constancias ADD COLUMN fumigacion INTEGER NOT NULL DEFAULT 1")
        if "calidad" not in columns:
            conn.execute("ALTER TABLE constancias ADD COLUMN calidad INTEGER NOT NULL DEFAULT 1")
        if "personalizado" not in columns:
            conn.execute("ALTER TABLE constancias ADD COLUMN personalizado INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                """
                UPDATE constancias
                SET personalizado = 1, calidad = 0
                WHERE calidad = 1
                  AND lower(client_name) LIKE '%ajiles%'
                  AND lower(client_name) LIKE '%peru%'
                """
            )
        # Ajiles debe emitir Fum. + Cal. (estándar) + Pers. (SKU).
        # Repara el corte anterior que dejó calidad=0 al activar personalizado.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_patches (
                id TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        patch_row = conn.execute(
            "SELECT 1 FROM schema_patches WHERE id = ?",
            ("ajiles_triple_types_v1",),
        ).fetchone()
        if not patch_row:
            conn.execute(
                """
                UPDATE constancias
                SET personalizado = 1,
                    calidad = 1
                WHERE lower(client_name) LIKE '%ajiles%'
                """
            )
            conn.execute(
                "INSERT INTO schema_patches (id, applied_at) VALUES (?, ?)",
                ("ajiles_triple_types_v1", datetime.now(timezone.utc).isoformat()),
            )
        patch_row_v2 = conn.execute(
            "SELECT 1 FROM schema_patches WHERE id = ?",
            ("ajiles_triple_types_v2",),
        ).fetchone()
        if not patch_row_v2:
            conn.execute(
                """
                UPDATE constancias
                SET personalizado = 1,
                    calidad = 1,
                    fumigacion = 1
                WHERE lower(replace(replace(client_name, 'Á', 'A'), 'á', 'a')) LIKE '%ajile%'
                """
            )
            conn.execute(
                "INSERT INTO schema_patches (id, applied_at) VALUES (?, ?)",
                ("ajiles_triple_types_v2", datetime.now(timezone.utc).isoformat()),
            )
        # Todos los owners (admin + operadores): Fum. + Cal. + Pers. en Ajiles.
        patch_row_v3 = conn.execute(
            "SELECT 1 FROM schema_patches WHERE id = ?",
            ("ajiles_triple_types_all_users_v3",),
        ).fetchone()
        if not patch_row_v3:
            conn.execute(
                """
                UPDATE constancias
                SET personalizado = 1,
                    calidad = 1,
                    fumigacion = 1
                WHERE lower(replace(replace(replace(replace(client_name, 'Á', 'A'), 'á', 'a'), 'Í', 'I'), 'í', 'i')) LIKE '%ajile%'
                """
            )
            conn.execute(
                "INSERT INTO schema_patches (id, applied_at) VALUES (?, ?)",
                ("ajiles_triple_types_all_users_v3", datetime.now(timezone.utc).isoformat()),
            )
        if "mobile_number" not in columns:
            conn.execute("ALTER TABLE constancias ADD COLUMN mobile_number TEXT")
        if "pallets" not in columns:
            conn.execute("ALTER TABLE constancias ADD COLUMN pallets TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS constancia_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                constancia_id INTEGER NOT NULL,
                fecha TEXT NOT NULL,
                usuario TEXT NOT NULL,
                campo TEXT NOT NULL,
                valor_anterior TEXT,
                valor_nuevo TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_deletions (
                entity_table TEXT NOT NULL,
                record_id INTEGER NOT NULL,
                deleted_at TEXT NOT NULL,
                PRIMARY KEY (entity_table, record_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fumigaciones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                stored_name TEXT NOT NULL,
                original_name TEXT NOT NULL DEFAULT '',
                uploaded_by TEXT NOT NULL DEFAULT '',
                uploaded_by_id INTEGER,
                size_bytes INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        ensure_auth_tables(conn)
        ensure_owner_columns(conn)
        migrate_existing_rows_to_admin(conn)
        reclaim_operator_constancias_to_admin_once(conn)
        conn.commit()
        repair_all_trasiegos_in_sqlite(conn)
        conn.commit()
        # El catálogo de operadores solo se copia al CREAR el usuario (elección del admin).


def _env_owner_from_request(request: Request, user: dict) -> int:
    cached = getattr(request.state, "env_owner_id", None)
    if isinstance(cached, int) and cached > 0:
        return cached
    with sqlite3.connect(DB_PATH) as conn:
        owner_id = resolve_env_owner_id(
            conn,
            user,
            request.headers.get(ENV_OWNER_HEADER),
        )
        conn.commit()
    request.state.env_owner_id = owner_id
    return owner_id


_constancia_ids_reserved = False
CONSTANCIA_ID_LOOKUP_TIMEOUT_SEC = 8


async def _reserve_constancia_ids() -> None:
    """Evita reutilizar el id de una constancia de otro usuario.

    Tras un reinicio, SQLite solo contiene los entornos ya abiertos, pero Sheets los
    tiene todos. La numeración continúa desde el mayor id de Sheets. Si Sheets no
    responde, continúa desde la hora actual en segundos, que no choca con ids previos.
    """
    global _constancia_ids_reserved
    if _constancia_ids_reserved or not sheets_credentials_configured():
        return
    floor: int | None = None
    try:
        floor = await asyncio.wait_for(
            asyncio.to_thread(read_max_constancia_id), CONSTANCIA_ID_LOOKUP_TIMEOUT_SEC
        )
    except Exception:
        logging.getLogger(__name__).exception("[IDS] No se pudo leer el último id en Sheets")
    if floor is None:
        floor = int(time.time())
        logging.getLogger(__name__).warning("[IDS] Sheets no disponible; ids desde %s", floor)
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT MAX(seq) FROM sqlite_sequence WHERE name = 'constancias'"
        ).fetchone()
        if floor > int(row[0] or 0):
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'constancias'")
            conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES ('constancias', ?)", (floor,)
            )
        conn.commit()
    _constancia_ids_reserved = True


def _require_owned_row(conn: sqlite3.Connection, table: str, record_id: int, owner_id: int) -> None:
    if not row_belongs_to_owner(conn, table, record_id, owner_id):
        raise HTTPException(status_code=404, detail="Registro no encontrado.")


def _actor_label(user: dict | None) -> str:
    if not user:
        return "admin"
    return (user.get("display_name") or user.get("username") or "admin").strip() or "admin"


def _audit(
    user: dict | None,
    action: str,
    entity: str | None = None,
    entity_id: object = None,
    detail: str | None = None,
) -> None:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            write_audit(
                conn,
                user=user,
                action=action,
                entity=entity,
                entity_id=entity_id,
                detail=detail,
            )
            conn.commit()
    except Exception:
        logging.getLogger(__name__).exception("No se pudo escribir auditoría")


def _token_candidates(request: Request) -> list[str]:
    """Bearer y cookie; si el Bearer está viejo, aún se puede validar la cookie."""
    tokens: list[str] = []
    auth = extract_bearer_token(request.headers.get("authorization"), None)
    cookie = (request.cookies.get("qc_session") or "").strip()
    for token in (auth, cookie):
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def _token_from_request(request: Request) -> str | None:
    candidates = _token_candidates(request)
    return candidates[0] if candidates else None


def _resolve_user_from_request(request: Request) -> dict | None:
    cached = getattr(request.state, "user", None)
    if isinstance(cached, dict) and cached.get("id"):
        return cached
    tokens = _token_candidates(request)
    if not tokens:
        return None
    with sqlite3.connect(DB_PATH) as conn:
        for token in tokens:
            user = resolve_session(conn, token)
            if user:
                conn.commit()
                request.state.user = user
                return user
        conn.commit()
    return None


def get_current_user(request: Request) -> dict:
    user = _resolve_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sesión no válida. Inicia sesión.")
    return user


def require_permission(permission: str):
    def _dep(user: dict = Depends(get_current_user)) -> dict:
        if not user_has_permission(user, permission):
            raise HTTPException(status_code=403, detail="No tienes permiso para esta acción.")
        return user

    return _dep


class ApiAuthMiddleware(BaseHTTPMiddleware):
    """Exige sesión en /api/* salvo login y rutas públicas."""

    PUBLIC_PREFIXES = (
        "/static",
        "/health",
        "/api/auth/login",
        "/api/app-config",
    )
    PUBLIC_EXACT = {"/", ADMIN_PATH, "/capture", "/favicon.ico"}

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if (
            path in self.PUBLIC_EXACT
            or any(path.startswith(p) for p in self.PUBLIC_PREFIXES)
            or path.endswith(".html")
            or path.endswith(".js")
            or path.endswith(".css")
            or path.endswith(".png")
            or path.endswith(".svg")
            or path.endswith(".ico")
        ):
            return await call_next(request)
        if path.startswith("/api/"):
            user = _resolve_user_from_request(request)
            if not user:
                return JSONResponse({"detail": "Sesión no válida. Inicia sesión."}, status_code=401)
            request.state.user = user
        return await call_next(request)


app.add_middleware(ApiAuthMiddleware)


def _record_sync_deletions(conn: sqlite3.Connection, entity_table: str, record_ids: list[int]) -> None:
    if not record_ids:
        return
    now = datetime.now(timezone.utc).isoformat()
    for record_id in record_ids:
        conn.execute(
            """
            INSERT OR REPLACE INTO sync_deletions (entity_table, record_id, deleted_at)
            VALUES (?, ?, ?)
            """,
            (entity_table, record_id, now),
        )


def _purge_duplicate_constancias(
    constancia_id: int,
    number: str | None,
    client_name: str | None,
    owner_user_id: int | None = None,
) -> None:
    removed: list[int] = []
    with sqlite3.connect(DB_PATH) as conn:
        removed = consolidate_constancia_duplicates(
            conn,
            constancia_id,
            number or "",
            client_name or "",
            owner_user_id=owner_user_id,
        )
        _record_sync_deletions(conn, "constancias", removed)
        conn.commit()
    for rid in removed:
        run_sync_after_delete(
            TAB_CONSTANCIAS,
            rid,
            lambda rid=rid: delete_row_by_id(TAB_CONSTANCIAS, HEADERS_CONSTANCIAS, rid),
        )


def _delete_with_sheets_sync(
    entity_table: str,
    tab: str,
    headers: tuple[str, ...],
    record_id: int,
    extra_sql: list[tuple[str, tuple]] | None = None,
) -> None:
    """Elimina en SQLite, registra tombstone e intenta borrar la fila en Sheets."""
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        if extra_sql:
            for sql, params in extra_sql:
                conn.execute(sql, params)
        conn.execute(f"DELETE FROM {entity_table} WHERE id = ?", (record_id,))
        conn.execute(
            """
            INSERT OR REPLACE INTO sync_deletions (entity_table, record_id, deleted_at)
            VALUES (?, ?, ?)
            """,
            (entity_table, record_id, now),
        )
        conn.commit()
    run_sync_after_delete(
        tab,
        record_id,
        lambda: delete_row_by_id(tab, headers, record_id),
    )


def load_product_catalog() -> List[str]:
    if not PRODUCTS_PATH.exists():
        return []
    lines = []
    for raw in PRODUCTS_PATH.read_text(encoding="utf-8").splitlines():
        item = raw.strip()
        if not item or item.startswith("#"):
            continue
        lines.append(item.upper())
    return lines


def _resolve_tesseract_cmd() -> str | None:
    env_cmd = (os.getenv("TESSERACT_CMD") or "").strip()
    if env_cmd and os.path.isfile(env_cmd):
        return env_cmd
    win_default = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    win_user = os.path.expandvars(
        r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"
    )
    for candidate in (win_default, win_user):
        if candidate and os.path.isfile(candidate):
            return candidate
    return shutil.which("tesseract")


resolved_cmd = _resolve_tesseract_cmd()
if resolved_cmd:
    pytesseract.pytesseract.tesseract_cmd = resolved_cmd
    tessdata_dir = os.path.join(os.path.dirname(resolved_cmd), "tessdata")
    if os.path.isdir(tessdata_dir):
        os.environ.setdefault("TESSDATA_PREFIX", tessdata_dir)

PRODUCT_CATALOG = load_product_catalog()
EASYOCR_READER = None


def _user_text_or_none(value: object) -> str | None:
    text = preserve_user_text(value)
    return text or None


def order_points(pts: np.ndarray) -> np.ndarray:
    rect = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]
    rect[2] = pts[np.argmax(s)]
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]
    rect[3] = pts[np.argmax(diff)]
    return rect


def warp_perspective(image: np.ndarray, pts: np.ndarray) -> np.ndarray:
    rect = order_points(pts)
    (tl, tr, br, bl) = rect
    width_a = np.linalg.norm(br - bl)
    width_b = np.linalg.norm(tr - tl)
    max_width = int(max(width_a, width_b))
    height_a = np.linalg.norm(tr - br)
    height_b = np.linalg.norm(tl - bl)
    max_height = int(max(height_a, height_b))
    dst = np.array(
        [[0, 0], [max_width - 1, 0], [max_width - 1, max_height - 1], [0, max_height - 1]],
        dtype="float32",
    )
    matrix = cv2.getPerspectiveTransform(rect, dst)
    return cv2.warpPerspective(image, matrix, (max_width, max_height))


def detect_document(image: np.ndarray) -> np.ndarray | None:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    edged = cv2.Canny(blurred, 75, 200)
    contours, _ = cv2.findContours(edged, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    contours = sorted(contours, key=cv2.contourArea, reverse=True)[:5]
    image_area = image.shape[0] * image.shape[1]
    for contour in contours:
        peri = cv2.arcLength(contour, True)
        approx = cv2.approxPolyDP(contour, 0.02 * peri, True)
        if len(approx) == 4:
            area = cv2.contourArea(contour)
            if area < image_area * 0.6:
                continue
            return approx.reshape(4, 2)
    return None


def preprocess_image(
    image_bytes: bytes,
) -> tuple[np.ndarray, list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    img = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)

    warnings = []
    height, width = img.shape[:2]
    if min(height, width) < 1600:
        warnings.append("Resolucion baja: intenta mas cerca o mayor calidad.")
        scale = 2.0
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        height, width = img.shape[:2]
    if min(height, width) < 2400:
        scale = 1.5
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    focus_measure = cv2.Laplacian(gray, cv2.CV_64F).var()
    if focus_measure < 80:
        warnings.append("Imagen borrosa: toma la foto mas estable.")

    doc_pts = detect_document(img)
    if doc_pts is not None:
        img = warp_perspective(img, doc_pts)
    else:
        warnings.append("No se detecto el borde del documento.")

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray = cv2.bilateralFilter(gray, 9, 75, 75)
    gray_base = gray.copy()

    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    gray = clahe.apply(gray)
    sharpen = cv2.addWeighted(gray, 1.6, cv2.GaussianBlur(gray, (0, 0), 3), -0.6, 0)
    enhanced = cv2.normalize(sharpen, None, 0, 255, cv2.NORM_MINMAX)

    thresh = cv2.adaptiveThreshold(
        enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 11
    )
    _, otsu = cv2.threshold(enhanced, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    coords = np.column_stack(np.where(thresh < 255))
    if len(coords) > 0:
        angle = cv2.minAreaRect(coords)[-1]
        if angle < -45:
            angle = -(90 + angle)
        else:
            angle = -angle
        if abs(angle) <= 15:
            (h, w) = thresh.shape[:2]
            center = (w // 2, h // 2)
            matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
            thresh = cv2.warpAffine(
                thresh, matrix, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
            )

    # Limpia líneas horizontales para mejorar el OCR global
    inv = 255 - thresh
    horiz_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (80, 1))
    horiz_lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, horiz_kernel)
    text_only = cv2.subtract(inv, horiz_lines)
    clean_text = 255 - text_only
    clean_text = cv2.morphologyEx(clean_text, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))

    return thresh, warnings, gray_base, otsu, enhanced, clean_text, img


def normalize_line(line: str) -> str:
    text = line.upper()
    text = re.sub(r"[|]", "I", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\bX\s*(\d)", r"X \1", text)
    text = re.sub(r"(\d)\s*KG\b", r"\1 KG", text)
    return text


def catalog_best(line: str) -> tuple[str, float]:
    if not PRODUCT_CATALOG:
        return line, 0.0
    best = line
    best_score = 0.0
    for item in PRODUCT_CATALOG:
        score = SequenceMatcher(a=line, b=item).ratio()
        if score > best_score:
            best_score = score
            best = item
    return best, best_score


def best_catalog_match(line: str) -> str:
    best, score = catalog_best(line)
    if score >= 0.86:
        return best
    return line


def deduplicate_lines(lines: List[str]) -> List[str]:
    seen = set()
    unique: List[str] = []
    for line in lines:
        if line in seen:
            continue
        seen.add(line)
        unique.append(line)
    return unique


def add_to_catalog(lines: List[str]) -> None:
    if not lines:
        return
    normalized = [normalize_line(line) for line in lines if line.strip()]
    if not normalized:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    existing = set(load_product_catalog())
    additions = [line for line in normalized if line not in existing]
    if not additions:
        return
    with PRODUCTS_PATH.open("a", encoding="utf-8") as handle:
        for line in additions:
            handle.write(f"{line}\n")
    existing.update(additions)
    global PRODUCT_CATALOG
    PRODUCT_CATALOG = list(existing)


def extract_lines(image: np.ndarray, lang: str, psm: str) -> List[str]:
    whitelist = "ABCDEFGHIJKLMNOPQRSTUVWXYZÑ0123456789XKG"
    config = (
        f"--oem 1 --psm {psm} -c preserve_interword_spaces=1 "
        f"-c tessedit_char_whitelist={whitelist} "
        "-c load_system_dawg=0 -c load_freq_dawg=0"
    )
    data = pytesseract.image_to_data(image, output_type=Output.DICT, lang=lang, config=config)

    line_map = {}
    for i, text in enumerate(data.get("text", [])):
        word = (text or "").strip()
        if not word:
            continue
        try:
            conf = int(float(data.get("conf", ["-1"])[i]))
        except (ValueError, TypeError, IndexError):
            conf = -1
        if conf >= 0 and conf < 40:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        line_map.setdefault(key, []).append(word)

    lines = []
    for key in sorted(line_map.keys()):
        line = " ".join(line_map[key])
        line = normalize_line(line)
        line = best_catalog_match(line)
        if line:
            lines.append(line)
    return lines


def extract_lines_by_projection(image: np.ndarray, lang: str) -> List[str]:
    if len(image.shape) == 3:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    else:
        gray = image.copy()

    _, bin_img = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    text_mask = (bin_img < 128).astype(np.uint8) * 255

    # Remove horizontal table lines (robust to breaks)
    horiz_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (60, 1))
    horiz_lines = cv2.morphologyEx(text_mask, cv2.MORPH_CLOSE, horiz_kernel)
    horiz_lines = cv2.morphologyEx(horiz_lines, cv2.MORPH_OPEN, horiz_kernel)
    text_mask = cv2.subtract(text_mask, horiz_lines)

    # Prefer row segments between horizontal lines (table rows)
    line_rows = (horiz_lines > 0).sum(axis=1)
    line_threshold = max(2, int(text_mask.shape[1] * 0.1))
    line_indices = np.where(line_rows > line_threshold)[0]
    line_bands = []
    if len(line_indices) > 0:
        band_start = line_indices[0]
        prev = line_indices[0]
        for idx in line_indices[1:]:
            if idx == prev + 1:
                prev = idx
                continue
            line_bands.append((band_start, prev))
            band_start = idx
            prev = idx
        line_bands.append((band_start, prev))

    segments = []
    if len(line_bands) >= 2:
        for i in range(len(line_bands) - 1):
            y1 = line_bands[i][1] + 1
            y2 = line_bands[i + 1][0] - 1
            if y2 - y1 >= 8:
                segments.append((y1, y2))
    else:
        rows_sum = (text_mask > 0).sum(axis=1)
        threshold = max(2, int(text_mask.shape[1] * 0.005))
        in_text = False
        start = 0
        for i, value in enumerate(rows_sum):
            if value > threshold and not in_text:
                in_text = True
                start = i
            elif value <= threshold and in_text:
                end = i
                if end - start >= 8:
                    segments.append((start, end))
                in_text = False
        if in_text:
            end = len(rows_sum) - 1
            if end - start >= 8:
                segments.append((start, end))

    def clean_line_image(crop_gray: np.ndarray) -> np.ndarray:
        # Binariza y elimina líneas horizontales para mejorar el OCR por fila
        crop_blur = cv2.medianBlur(crop_gray, 3)
        _, bin_img = cv2.threshold(crop_blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        inv = 255 - bin_img
        horiz_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (40, 1))
        horiz_lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, horiz_kernel)
        inv = cv2.subtract(inv, horiz_lines)
        clean = 255 - inv
        clean = cv2.morphologyEx(clean, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
        clean = cv2.erode(clean, np.ones((2, 2), np.uint8), iterations=1)
        return clean

    lines = []
    whitelist = "ABCDEFGHIJKLMNOPQRSTUVWXYZÑ0123456789XKG"
    config = (
        "--oem 1 --psm 7 -c preserve_interword_spaces=1 "
        f"-c tessedit_char_whitelist={whitelist} "
        "-c load_system_dawg=0 -c load_freq_dawg=0"
    )
    for start, end in segments:
        pad = 4
        y1 = max(0, start - pad)
        y2 = min(gray.shape[0], end + pad)
        crop = gray[y1:y2, :]
        clean_crop = clean_line_image(crop)
        text = pytesseract.image_to_string(clean_crop, lang=lang, config=config).strip()
        if not text:
            continue
        text = normalize_line(text)
        if PRODUCT_CATALOG:
            best, score = catalog_best(text)
            alpha_count = sum(ch.isalpha() for ch in text)
            if alpha_count >= 4 and score >= 0.78:
                lines.append(best)
            elif alpha_count >= 4:
                # Si no coincide con el catálogo, conserva el texto detectado
                lines.append(text)
        else:
            text = best_catalog_match(text)
            if text:
                lines.append(text)
    return lines


def extract_full_lines(images: List[np.ndarray], lang: str) -> List[str]:
    configs = [
        "--oem 1 --psm 6 -c preserve_interword_spaces=1 -c user_defined_dpi=300",
        "--oem 1 --psm 4 -c preserve_interword_spaces=1 -c user_defined_dpi=300",
        "--oem 1 --psm 11 -c preserve_interword_spaces=1 -c user_defined_dpi=300",
    ]
    best_lines: List[str] = []
    best_score = -1
    for image in images:
        img = image
        if len(img.shape) == 3:
            img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        for config in configs:
            text = pytesseract.image_to_string(img, lang=lang, config=config)
            candidates = []
            for raw in text.splitlines():
                cleaned = normalize_line(raw)
                if not cleaned:
                    continue
                alpha_count = sum(ch.isalpha() for ch in cleaned)
                if alpha_count < 6:
                    continue
                alpha_ratio = alpha_count / max(1, len(cleaned))
                if alpha_ratio < 0.5:
                    continue
                if (
                    "ARROZ" in cleaned
                    or "KG" in cleaned
                    or " X " in cleaned
                    or ("X " in cleaned and "KG" in cleaned)
                ):
                    candidates.append(cleaned)
                elif len(cleaned) >= 12:
                    vowel_count = sum(ch in "AEIOU" for ch in cleaned)
                    if vowel_count >= 3:
                        candidates.append(cleaned)
            candidates = deduplicate_lines(candidates)
            score = len(candidates)
            score += sum(2 for line in candidates if "ARROZ" in line)
            score += sum(1 for line in candidates if "KG" in line)
            if score > best_score:
                best_score = score
                best_lines = candidates
    return best_lines


def is_low_quality(lines: List[str]) -> bool:
    if not lines:
        return True
    keyword_hits = sum(1 for line in lines if ("ARROZ" in line or "KG" in line or " X " in line))
    avg_alpha_ratio = 0.0
    for line in lines:
        if not line:
            continue
        alpha = sum(ch.isalpha() for ch in line)
        avg_alpha_ratio += alpha / max(1, len(line))
    avg_alpha_ratio = avg_alpha_ratio / max(1, len(lines))
    return keyword_hits == 0 and avg_alpha_ratio < 0.5


def extract_lines_from_data(image: np.ndarray, lang: str) -> List[str]:
    config = "--oem 1 --psm 6 -c preserve_interword_spaces=1 -c user_defined_dpi=300"
    data = pytesseract.image_to_data(image, output_type=Output.DICT, lang=lang, config=config)
    line_map: dict[tuple[int, int, int], list[str]] = {}
    for i, text in enumerate(data.get("text", [])):
        word = (text or "").strip()
        if not word:
            continue
        try:
            conf = int(float(data.get("conf", ["-1"])[i]))
        except (ValueError, TypeError, IndexError):
            conf = -1
        if conf >= 0 and conf < 50:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        line_map.setdefault(key, []).append(word)
    lines: List[str] = []
    for key in sorted(line_map.keys()):
        line = normalize_line(" ".join(line_map[key]))
        alpha_count = sum(ch.isalpha() for ch in line)
        if alpha_count < 4:
            continue
        lines.append(line)
    return lines


def crop_text_region(image: np.ndarray, pad: int = 8) -> np.ndarray:
    if len(image.shape) == 3:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    else:
        gray = image.copy()
    _, bin_img = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    mask = bin_img < 200
    coords = np.column_stack(np.where(mask))
    if coords.size == 0:
        return image
    y1, x1 = coords.min(axis=0)
    y2, x2 = coords.max(axis=0)
    y1 = max(0, y1 - pad)
    x1 = max(0, x1 - pad)
    y2 = min(gray.shape[0] - 1, y2 + pad)
    x2 = min(gray.shape[1] - 1, x2 + pad)
    if y2 <= y1 or x2 <= x1:
        return image
    return image[y1 : y2 + 1, x1 : x2 + 1]


def crop_center_regions(image: np.ndarray, margins: tuple[float, ...] = (0.08,)) -> List[np.ndarray]:
    h, w = image.shape[:2]
    crops: List[np.ndarray] = []
    for margin in margins:
        x1 = int(w * margin)
        x2 = int(w * (1 - margin))
        y1 = int(h * 0.02)
        y2 = int(h * 0.98)
        if x2 > x1 and y2 > y1:
            crops.append(image[y1:y2, x1:x2])
    return crops


def get_tessdata_dir() -> str | None:
    prefix = os.environ.get("TESSDATA_PREFIX")
    if prefix:
        if os.path.basename(prefix).lower() == "tessdata":
            return prefix
        return os.path.join(prefix, "tessdata")
    cmd = pytesseract.pytesseract.tesseract_cmd
    if cmd and os.path.exists(cmd):
        return os.path.join(os.path.dirname(cmd), "tessdata")
    return None


def lang_available(lang: str) -> bool | None:
    tessdata_dir = get_tessdata_dir()
    if not tessdata_dir:
        return None
    return os.path.exists(os.path.join(tessdata_dir, f"{lang}.traineddata"))


def get_ocr_lang() -> str:
    spa_ok = lang_available("spa")
    eng_ok = lang_available("eng")
    if spa_ok and eng_ok:
        return "spa+eng"
    if spa_ok:
        return "spa"
    if eng_ok:
        return "eng"
    return "spa"


def get_easyocr_reader():
    global EASYOCR_READER
    if easyocr is None:
        return None
    if EASYOCR_READER is None:
        EASYOCR_READER = easyocr.Reader(["es", "en"], gpu=False)
    return EASYOCR_READER


def easyocr_lines(image: np.ndarray) -> List[str]:
    reader = get_easyocr_reader()
    if reader is None:
        return []
    if len(image.shape) == 3:
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    else:
        rgb = image
    allowlist = "ABCDEFGHIJKLMNOPQRSTUVWXYZÑ0123456789XKG"
    results = reader.readtext(
        rgb,
        detail=1,
        paragraph=False,
        text_threshold=0.5,
        low_text=0.3,
        link_threshold=0.4,
        contrast_ths=0.3,
        adjust_contrast=0.7,
        decoder="beamsearch",
        allowlist=allowlist,
    )
    items = []
    for bbox, text, conf in results:
        if conf is not None and conf < 0.25:
            continue
        cleaned = normalize_line(text)
        if not cleaned:
            continue
        alpha_count = sum(ch.isalpha() for ch in cleaned)
        if alpha_count < 4:
            continue
        alpha_ratio = alpha_count / max(1, len(cleaned))
        if alpha_ratio < 0.45:
            continue
        if PRODUCT_CATALOG:
            best, score = catalog_best(cleaned)
            if score >= 0.72:
                cleaned = best
        y_center = sum(p[1] for p in bbox) / len(bbox)
        items.append((y_center, cleaned))
    items.sort(key=lambda x: x[0])
    lines = [item[1] for item in items]
    return deduplicate_lines(lines)


def score_lines(lines: List[str]) -> int:
    text = "".join(lines)
    return sum(ch.isalnum() for ch in text)


def catalog_score(lines: List[str]) -> tuple[int, float]:
    if not PRODUCT_CATALOG or not lines:
        return (0, 0.0)
    matched = 0
    total_ratio = 0.0
    for line in lines:
        best_ratio = 0.0
        for item in PRODUCT_CATALOG:
            ratio = SequenceMatcher(a=line, b=item).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
        if best_ratio >= 0.75:
            matched += 1
        total_ratio += best_ratio
    return (matched, total_ratio)


def score_key(lines: List[str]) -> tuple[int, float, int, int]:
    matched, total_ratio = catalog_score(lines)
    return (matched, total_ratio, len(lines), score_lines(lines))


def run_ocr_variants(images: List[np.ndarray], lang: str) -> List[str]:
    best_lines: List[str] = []
    best_key = (-1, -1.0, -1, -1)
    for img in images:
        for psm in ("6", "4", "11"):
            lines = deduplicate_lines(extract_lines(img, lang, psm))
            key = score_key(lines)
            if key > best_key:
                best_key = key
                best_lines = lines
        proj_lines = deduplicate_lines(extract_lines_by_projection(img, lang))
        key = score_key(proj_lines)
        if key > best_key:
            best_key = key
            best_lines = proj_lines
    return best_lines


def run_ocr_with_fallback(images: List[np.ndarray]) -> tuple[List[str], List[str]]:
    warnings = []
    spa_ok = lang_available("spa")
    eng_ok = lang_available("eng")
    lang = get_ocr_lang()

    if spa_ok is False and eng_ok:
        warnings.append("No se encontro el idioma spa. Se uso eng como respaldo.")
        return run_ocr_variants(images, "eng"), warnings

    if spa_ok is False and eng_ok is False:
        raise RuntimeError("No hay idiomas instalados (spa/eng) en Tesseract.")

    try:
        # EasyOCR primero: mejor para texto impreso en tablas
        for img in images:
            easy_lines = easyocr_lines(img)
            if easy_lines and not is_low_quality(easy_lines):
                return easy_lines, warnings

        if PRODUCT_CATALOG:
            best_lines: List[str] = []
            best_key = (-1, -1.0, -1, -1)
            for img in images:
                proj_lines = extract_lines_by_projection(img, lang)
                key = score_key(proj_lines)
                if key > best_key:
                    best_key = key
                    best_lines = proj_lines
            if not best_lines:
                best_lines = run_ocr_variants(images, lang)
            if is_low_quality(best_lines):
                fallback = extract_full_lines(images, lang)
                if fallback:
                    return fallback, warnings
                data_lines = []
                for img in images:
                    data_lines = extract_lines_from_data(img, lang)
                    if data_lines and not is_low_quality(data_lines):
                        return data_lines, warnings
            return best_lines, warnings

        lines = run_ocr_variants(images, lang)
        if not lines or is_low_quality(lines):
            fallback = extract_full_lines(images, lang)
            if fallback:
                lines = fallback
            else:
                for img in images:
                    data_lines = extract_lines_from_data(img, lang)
                    if data_lines and not is_low_quality(data_lines):
                        lines = data_lines
                        break
        return lines, warnings
    except pytesseract.pytesseract.TesseractError as exc:
        msg = str(exc)
        if ("Failed loading language 'spa'" in msg or "spa.traineddata" in msg) and eng_ok:
            warnings.append("No se encontro el idioma spa. Se uso eng como respaldo.")
            return run_ocr_variants(images, "eng"), warnings
        raise RuntimeError("Tesseract no pudo cargar idiomas. Instala spa/eng.") from exc


def save_result(lines: List[str], warnings: List[str], label_text: str) -> None:
    payload = json.dumps(lines, ensure_ascii=True)
    warnings_payload = json.dumps(warnings, ensure_ascii=True)
    created_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO ocr_results (created_at, lines_json, warnings_json, label_text) VALUES (?, ?, ?, ?)",
            (created_at, payload, warnings_payload, label_text),
        )
        conn.commit()


@app.on_event("startup")
def on_startup() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    init_db()
    # Restaurar usuarios desde backup local / Google Sheets (no se pierden al redeploy).
    try:
        with sqlite3.connect(DB_PATH) as conn:
            ensure_auth_tables(conn)
            restored = restore_users_on_startup(conn, DATA_DIR)
            audit_restored = restore_audit_on_startup(conn, DATA_DIR)
            conn.commit()
        logging.getLogger(__name__).warning(
            "[STARTUP] Usuarios: file=%s sheets=%s total=%s",
            restored.get("from_file"),
            restored.get("from_sheets"),
            restored.get("total"),
        )
        logging.getLogger(__name__).warning(
            "[STARTUP] Bitácora: before=%s file=%s sheets=%s total=%s",
            audit_restored.get("before"),
            audit_restored.get("from_file"),
            audit_restored.get("from_sheets"),
            audit_restored.get("total"),
        )
    except Exception:
        logging.getLogger(__name__).exception("[STARTUP] No se pudieron restaurar usuarios/bitácora")
    try:
        from fumigacion_persist import restore_fumigaciones_on_startup

        with sqlite3.connect(DB_PATH) as conn:
            photos_restored = restore_fumigaciones_on_startup(conn, DATA_DIR, FUMIGACIONES_DIR)
            conn.commit()
        logging.getLogger(__name__).warning(
            "[STARTUP] Fumigaciones: before=%s file=%s sheets=%s total=%s",
            photos_restored.get("before"),
            photos_restored.get("from_file"),
            photos_restored.get("from_sheets"),
            photos_restored.get("total"),
        )
    except Exception:
        logging.getLogger(__name__).exception("[STARTUP] No se pudieron restaurar fotos de fumigación")
    run_startup_sheets_backup_check(DB_PATH)
    # Tras redeploy a veces la BD queda vacía: restaurar automáticamente desde Sheets.
    try:
        with sqlite3.connect(DB_PATH) as conn:
            count = conn.execute("SELECT COUNT(*) FROM constancias").fetchone()[0]
        if int(count or 0) == 0:
            logging.getLogger(__name__).warning(
                "[STARTUP] Sin constancias en SQLite; importando desde Google Sheets…"
            )
            result = run_import_from_sheets(DB_PATH)
            logging.getLogger(__name__).warning(
                "[STARTUP] Auto-import: ok=%s imported=%s",
                result.get("ok"),
                result.get("imported"),
            )
    except Exception:
        logging.getLogger(__name__).exception(
            "[STARTUP] No se pudo auto-importar desde Google Sheets"
        )


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True, "tesseract": bool(resolved_cmd)})


@app.post("/api/auth/login")
async def auth_login(payload: dict) -> JSONResponse:
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    remember = bool(payload.get("remember"))
    with sqlite3.connect(DB_PATH) as conn:
        ensure_auth_tables(conn)
        user = get_user_by_username(conn, username)
        if not user or not user.get("active") or not verify_password(
            password, user.get("password_hash", ""), user.get("salt", "")
        ):
            conn.commit()
            raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos.")
        token = create_session(conn, int(user["id"]))
        write_audit(
            conn,
            user=user,
            action="login",
            entity="session",
            detail="Inicio de sesión",
        )
        conn.commit()
    response = JSONResponse(
        {
            "ok": True,
            "token": token,
            "user": public_user(user),
            "permission_keys": list(PERMISSION_KEYS),
        }
    )
    max_age = 60 * 60 * 24 * 14
    response.set_cookie(
        key="qc_session",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=max_age,
        path="/",
    )
    return response


@app.post("/api/auth/logout")
def auth_logout(request: Request, user: dict = Depends(get_current_user)) -> JSONResponse:
    tokens = _token_candidates(request)
    with sqlite3.connect(DB_PATH) as conn:
        for token in tokens:
            delete_session(conn, token)
        write_audit(conn, user=user, action="logout", entity="session", detail="Cierre de sesión")
        conn.commit()
    response = JSONResponse({"ok": True})
    response.delete_cookie("qc_session", path="/")
    return response


@app.get("/api/auth/me")
def auth_me(request: Request, user: dict = Depends(get_current_user)) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    env_user = None
    with sqlite3.connect(DB_PATH) as conn:
        target = get_user_by_id(conn, owner_id)
        if target:
            env_user = public_user(target)
        counts = env_counts(conn, owner_id)
    return JSONResponse(
        {
            "user": public_user(user),
            "permission_keys": list(PERMISSION_KEYS),
            "environment": {
                "owner_user_id": owner_id,
                "is_impersonating": int(owner_id) != int(user["id"]),
                "owner": env_user,
                "counts": counts,
            },
        }
    )


@app.post("/api/auth/continue")
def auth_continue(request: Request) -> JSONResponse:
    """Continúa sesión desde cookie (p. ej. nueva pestaña 'Ver entorno') sin pedir login."""
    user = _resolve_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sesión no válida. Inicia sesión.")
    with sqlite3.connect(DB_PATH) as conn:
        token = create_session(conn, int(user["id"]))
        conn.commit()
    response = JSONResponse(
        {
            "ok": True,
            "token": token,
            "user": public_user(user),
            "permission_keys": list(PERMISSION_KEYS),
        }
    )
    max_age = 60 * 60 * 24 * 14
    response.set_cookie(
        key="qc_session",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=max_age,
        path="/",
    )
    return response


@app.get("/api/environment")
def get_environment(request: Request, user: dict = Depends(get_current_user)) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        target = get_user_by_id(conn, owner_id)
        counts = env_counts(conn, owner_id)
    return JSONResponse(
        {
            "owner_user_id": owner_id,
            "is_impersonating": int(owner_id) != int(user["id"]),
            "owner": public_user(target) if target else None,
            "counts": counts,
            "catalog_prepared": None,
        }
    )


@app.post("/api/environment/ensure-catalog")
def ensure_environment_catalog(
    request: Request,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """No copia catálogo: cada entorno es independiente (vacío o propio del owner)."""
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        counts = env_counts(conn, owner_id)
    return JSONResponse(
        {
            "ok": True,
            "skipped": True,
            "message": "Catálogos independientes: no se copia desde admin.",
            "counts": counts,
            "owner_user_id": owner_id,
        }
    )


@app.post("/api/environment/ensure-loaded")
def ensure_environment_loaded(
    request: Request,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """Al entrar a un entorno: si ese owner no tiene constancias, importa SOLO las suyas.

    No mezcla datos entre admin / user01 / user02. Filtra siempre por owner_user_id.
    Si el entorno ya tiene constancias, no vuelve a importar.
    """
    owner_id = _env_owner_from_request(request, user)
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        counts_before = env_counts(conn, owner_id)
        owner_row = get_user_by_id(conn, owner_id)
    owner_username = (owner_row or {}).get("username") or f"id:{owner_id}"
    constancias_before = int(counts_before.get("constancias") or 0)

    if constancias_before > 0:
        return JSONResponse(
            {
                "ok": True,
                "skipped": True,
                "imported": 0,
                "reason": "already_loaded",
                "message": (
                    f"Entorno de {owner_username} ya tiene {constancias_before} constancias; "
                    "no se reimportó."
                ),
                "owner_user_id": owner_id,
                "owner_username": owner_username,
                "counts": counts_before,
                "by_tab": {},
            }
        )

    try:
        result = run_import_from_sheets(DB_PATH, owner_user_id=owner_id)
    except Exception as exc:
        logging.getLogger(__name__).exception(
            "[ENSURE-LOADED] Falló auto-import owner=%s", owner_id
        )
        msg = str(exc)
        if "429" in msg or "Quota" in msg or "quota" in msg:
            msg = (
                "Google Sheets está limitando peticiones (cuota temporal). "
                "Espera 1–2 minutos e intenta de nuevo."
            )
        with sqlite3.connect(DB_PATH) as conn:
            counts_now = env_counts(conn, owner_id)
        return JSONResponse(
            {
                "ok": False,
                "skipped": False,
                "imported": 0,
                "reason": "import_error",
                "message": "No se pudo restaurar el entorno automáticamente.",
                "error": msg,
                "owner_user_id": owner_id,
                "owner_username": owner_username,
                "counts": counts_now,
                "by_tab": {},
            }
        )

    with sqlite3.connect(DB_PATH) as conn:
        counts_after = env_counts(conn, owner_id)
    imported = int(result.get("imported") or result.get("total") or 0)
    logging.getLogger(__name__).warning(
        "[ENSURE-LOADED] owner=%s (%s) imported=%s constancias=%s",
        owner_id,
        owner_username,
        imported,
        counts_after.get("constancias"),
    )
    return JSONResponse(
        {
            "ok": bool(result.get("ok")),
            "skipped": False,
            "imported": imported,
            "reason": "imported" if imported else "empty_source",
            "message": (
                f"Entorno de {owner_username}: se restauraron {imported} registros "
                "solo de este usuario."
                if imported
                else f"Entorno de {owner_username}: no había registros propios en Sheets."
            ),
            "error": result.get("error"),
            "owner_user_id": owner_id,
            "owner_username": owner_username,
            "counts": counts_after,
            "by_tab": result.get("by_tab") or {},
            "in_db": result.get("in_db") or {},
        }
    )


@app.post("/api/users/{user_id}/prepare-environment")
def prepare_user_environment(
    user_id: int,
    payload: dict | None = None,
    user: dict = Depends(require_permission("users_manage")),
) -> JSONResponse:
    """Copia catálogo (clientes/productos/transportes) al entorno del usuario. No copia constancias."""
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Solo el administrador puede preparar entornos.")
    body = payload or {}
    source_raw = body.get("source_owner_id")
    force = bool(body.get("force"))
    with sqlite3.connect(DB_PATH) as conn:
        source_id = int(source_raw) if source_raw not in (None, "") else get_master_admin_id(conn)
        result = ensure_user_environment(
            conn,
            dest_user_id=int(user_id),
            source_owner_id=source_id,
            force=force,
        )
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error") or "No se pudo preparar el entorno.")
        write_audit(
            conn,
            user=user,
            action="env_prepare",
            entity="user",
            entity_id=user_id,
            detail=result.get("message") or "Entorno preparado",
        )
        conn.commit()
    return JSONResponse(result)


@app.post("/api/users/{user_id}/enter-environment")
def enter_user_environment(
    user_id: int,
    payload: dict | None = None,
    user: dict = Depends(require_permission("users_manage")),
) -> JSONResponse:
    """Solo admin: abre el entorno de otro usuario (sin su contraseña).

    No copia catálogo automáticamente: el entorno del operador queda como esté
    (vacío o con sus propios clientes/productos/transportes).
    """
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Solo el administrador puede ver entornos de otros usuarios.")
    with sqlite3.connect(DB_PATH) as conn:
        target = get_user_by_id(conn, int(user_id))
        if not target or not target.get("active"):
            raise HTTPException(status_code=404, detail="Usuario no encontrado o inactivo.")
        counts = env_counts(conn, int(target["id"]))
        write_audit(
            conn,
            user=user,
            action="env_enter",
            entity="user",
            entity_id=int(target["id"]),
            detail=f"Admin abrió entorno de {target.get('username')}",
        )
        conn.commit()
    return JSONResponse(
        {
            "ok": True,
            "env_owner_id": int(target["id"]),
            "owner": public_user(target),
            "counts": counts,
            "catalog_prepared": None,
        }
    )


@app.get("/api/users")
def api_list_users(_user: dict = Depends(require_permission("users_manage"))) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        users = list_users(conn)
    return JSONResponse({"users": users, "permission_keys": list(PERMISSION_KEYS)})


@app.post("/api/users")
async def api_create_user(
    payload: dict,
    user: dict = Depends(require_permission("users_manage")),
) -> JSONResponse:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            created = create_user(
                conn,
                username=(payload.get("username") or "").strip(),
                display_name=(payload.get("display_name") or "").strip(),
                password=payload.get("password") or "",
                is_admin=bool(payload.get("is_admin")),
                permissions=payload.get("permissions") if isinstance(payload.get("permissions"), dict) else None,
                active=payload.get("active", True) is not False,
            )
            if not created.get("is_admin") and payload.get("seed_catalog") is True:
                # Solo si el admin pide explícitamente seed_catalog=true
                source_raw = payload.get("catalog_source_owner_id")
                source_id = int(source_raw) if source_raw not in (None, "") else get_master_admin_id(conn)
                if source_id is None:
                    raise ValueError("No hay un entorno origen para copiar el catálogo.")
                source_user = get_user_by_id(conn, int(source_id))
                if not source_user:
                    raise ValueError("El entorno origen del catálogo no existe.")
                env_result = ensure_user_environment(
                    conn,
                    dest_user_id=int(created["id"]),
                    source_owner_id=int(source_id),
                    force=False,
                )
                if not env_result.get("ok"):
                    raise ValueError(env_result.get("error") or "No se pudo copiar el catálogo.")
            write_audit(
                conn,
                user=user,
                action="user_create",
                entity="user",
                entity_id=created["id"],
                detail=(
                    f"Alta de usuario {created['username']}"
                    + (
                        f" (catálogo desde owner {payload.get('catalog_source_owner_id') or 'admin'})"
                        if (not created.get("is_admin") and payload.get("seed_catalog") is True)
                        else " (catálogo vacío / propio)"
                        if not created.get("is_admin")
                        else ""
                    )
                ),
            )
            conn.commit()
            persist_user_row(conn, DATA_DIR, int(created["id"]))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"user": created})


@app.put("/api/users/{user_id}")
async def api_update_user(
    user_id: int,
    payload: dict,
    user: dict = Depends(require_permission("users_manage")),
) -> JSONResponse:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            updated = update_user(
                conn,
                user_id,
                display_name=payload.get("display_name"),
                password=(payload.get("password") or None) or None,
                active=payload.get("active") if "active" in payload else None,
                is_admin=payload.get("is_admin") if "is_admin" in payload else None,
                permissions=payload.get("permissions") if isinstance(payload.get("permissions"), dict) else None,
            )
            write_audit(
                conn,
                user=user,
                action="user_update",
                entity="user",
                entity_id=user_id,
                detail=f"Actualización de usuario {updated['username']}",
            )
            conn.commit()
            persist_user_row(conn, DATA_DIR, int(user_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"user": updated})


@app.post("/api/users/{user_id}/password")
async def api_update_user_password(
    user_id: int,
    payload: dict,
    user: dict = Depends(require_permission("users_manage")),
) -> JSONResponse:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            updated = update_user_password(
                conn,
                user_id,
                password=(payload.get("password") or "").strip(),
            )
            write_audit(
                conn,
                user=user,
                action="user_password",
                entity="user",
                entity_id=user_id,
                detail=f"Contraseña actualizada de {updated['username']}",
            )
            conn.commit()
            persist_user_row(conn, DATA_DIR, int(user_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True, "user": updated, "message": "Contraseña actualizada."})


@app.delete("/api/users/{user_id}")
def api_delete_user(
    user_id: int,
    user: dict = Depends(require_permission("users_manage")),
) -> JSONResponse:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            delete_user(conn, user_id, actor_id=int(user["id"]))
            write_audit(
                conn,
                user=user,
                action="user_delete",
                entity="user",
                entity_id=user_id,
                detail="Eliminación de usuario",
            )
            conn.commit()
            persist_user_deleted(DATA_DIR, conn, int(user_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True})


@app.get("/api/audit")
def api_list_audit(
    limit: int = 5000,
    username: str | None = None,
    _user: dict = Depends(require_permission("audit_view")),
) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        ensure_auth_tables(conn)
        events = list_audit(conn, limit=limit, username=username)
        conn.commit()
    return JSONResponse(
        {
            "events": events,
            "retention_days": 30,
            "total": len(events),
        }
    )


@app.get("/api/productivity/users")
def api_productivity_users(
    _user: dict = Depends(require_permission("section_home")),
) -> JSONResponse:
    """Productividad por usuario: constancias emitidas/confirmadas hoy y esta semana."""
    tz = get_app_tz()
    now_local = datetime.now(tz)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=today_start.weekday())  # lunes

    with sqlite3.connect(DB_PATH) as conn:
        ensure_auth_tables(conn)
        users_rows = conn.execute(
            """
            SELECT id, username, display_name, active
            FROM app_users
            ORDER BY lower(display_name), lower(username)
            """
        ).fetchall()
        audit_rows = conn.execute(
            """
            SELECT created_at, user_id, username, action
            FROM audit_log
            WHERE action IN ('constancia_create', 'constancia_confirm')
            ORDER BY id DESC
            LIMIT 20000
            """
        ).fetchall()
        conn.commit()

    by_key: dict[str, dict] = {}

    def ensure_bucket(key: str, *, user_id=None, username="", display_name="", active=False) -> dict:
        if key not in by_key:
            by_key[key] = {
                "user_id": user_id,
                "username": username or key,
                "display_name": display_name or username or key,
                "active": bool(active),
                "created_today": 0,
                "created_week": 0,
                "confirmed_today": 0,
                "confirmed_week": 0,
            }
        return by_key[key]

    for row in users_rows:
        uid, uname, dname, active = row[0], row[1] or "", row[2] or "", int(row[3] or 0)
        if not active:
            continue
        key = f"id:{uid}" if uid is not None else f"name:{(uname or '').strip().lower()}"
        ensure_bucket(
            key,
            user_id=uid,
            username=uname,
            display_name=(dname or uname),
            active=True,
        )

    for created_at, user_id, username, action in audit_rows:
        dt = parse_app_datetime(created_at)
        if dt is None:
            continue
        local_dt = dt.astimezone(tz)
        if local_dt < week_start:
            continue
        uname = (username or "").strip()
        key = f"id:{user_id}" if user_id is not None else f"name:{uname.lower()}"
        bucket = ensure_bucket(
            key,
            user_id=user_id,
            username=uname or "usuario",
            display_name=uname or "usuario",
            active=False,
        )
        if not bucket.get("username") and uname:
            bucket["username"] = uname
            if bucket["display_name"] in ("", "usuario"):
                bucket["display_name"] = uname
        in_today = local_dt >= today_start
        if action == "constancia_create":
            bucket["created_week"] += 1
            if in_today:
                bucket["created_today"] += 1
        elif action == "constancia_confirm":
            bucket["confirmed_week"] += 1
            if in_today:
                bucket["confirmed_today"] += 1

    users = list(by_key.values())
    users.sort(
        key=lambda u: (
            -int(u["created_today"]),
            -int(u["created_week"]),
            -int(u["confirmed_today"]),
            -int(u["confirmed_week"]),
            str(u.get("display_name") or "").lower(),
        )
    )
    return JSONResponse(
        {
            "timezone": APP_TIMEZONE,
            "today": today_start.date().isoformat(),
            "week_start": week_start.date().isoformat(),
            "users": users,
        }
    )


@app.get("/api/notifications/count")
def api_notifications_count(user: dict = Depends(get_current_user)) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        ensure_auth_tables(conn)
        count = count_pending_notifications(
            conn,
            user=user,
            for_admin=bool(user.get("is_admin")),
        )
        conn.commit()
    return JSONResponse({"pending": count})


@app.get("/api/notifications")
def api_list_notifications(
    status: str | None = "pending",
    limit: int = 100,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        ensure_auth_tables(conn)
        notes = list_notifications(conn, user=user, limit=limit, status=status or None)
        pending = count_pending_notifications(
            conn,
            user=user,
            for_admin=bool(user.get("is_admin")),
        )
        conn.commit()
    return JSONResponse({"notifications": notes, "pending": pending})


@app.post("/api/notifications/request-delete-constancias")
async def api_request_delete_constancias(
    payload: dict,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """Operadores sin permiso de borrar solicitan eliminación al administrador."""
    if user_has_permission(user, "constancia_delete"):
        raise HTTPException(
            status_code=400,
            detail="Ya tienes permiso para eliminar. Usa la acción Eliminar directamente.",
        )
    raw_ids = payload.get("ids") if isinstance(payload, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="Selecciona al menos una constancia.")
    ids: list[int] = []
    for item in raw_ids:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    ids = sorted(set(ids))
    if not ids:
        raise HTTPException(status_code=400, detail="IDs de constancia inválidos.")

    labels: list[str] = []
    with sqlite3.connect(DB_PATH) as conn:
        ensure_auth_tables(conn)
        for cid in ids:
            row = conn.execute(
                "SELECT number, client_name FROM constancias WHERE id = ?",
                (cid,),
            ).fetchone()
            if row:
                labels.append(f"#{row[0] or cid} ({row[1] or 'sin cliente'})")
            else:
                labels.append(f"#{cid}")
        detail = (
            f"{user.get('display_name') or user.get('username')} solicita eliminar "
            f"{len(ids)} constancia(s): " + ", ".join(labels[:12])
        )
        if len(labels) > 12:
            detail += "…"
        note = create_notification(
            conn,
            user=user,
            type_="delete_constancia_request",
            entity="constancia",
            entity_ids=ids,
            detail=detail,
        )
        write_audit(
            conn,
            user=user,
            action="request_delete_constancias",
            entity="notification",
            entity_id=note["id"],
            detail=detail,
        )
        pending = count_pending_notifications(conn, user=user, for_admin=True)
        conn.commit()
    return JSONResponse(
        {
            "ok": True,
            "notification": note,
            "pending": pending,
            "message": "Solo el administrador puede eliminar constancias emitidas. Se envió la solicitud.",
        }
    )


@app.post("/api/notifications/{notification_id}/resolve")
async def api_resolve_notification(
    notification_id: int,
    payload: dict,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    action = (payload.get("action") or "").strip().lower()
    status_map = {
        "approve": "approved",
        "approved": "approved",
        "reject": "rejected",
        "rejected": "rejected",
        "dismiss": "dismissed",
        "dismissed": "dismissed",
    }
    if action not in status_map:
        raise HTTPException(status_code=400, detail="Acción inválida (approve/reject/dismiss).")
    resolved_status = status_map[action]
    deleted_ids: list[int] = []

    with sqlite3.connect(DB_PATH) as conn:
        ensure_auth_tables(conn)
        note = get_notification(conn, notification_id)
        if not note:
            raise HTTPException(status_code=404, detail="Notificación no encontrada.")

        is_admin = bool(user.get("is_admin") or user_has_permission(user, "users_manage"))
        is_own = note.get("requester_user_id") == user.get("id")
        note_type = note.get("type") or ""

        # Admin atiende solicitudes de borrado; el operador solo puede marcar como leídas sus confirmaciones.
        if note_type == "delete_constancia_request":
            if not is_admin:
                raise HTTPException(status_code=403, detail="Solo el administrador puede atender solicitudes.")
        elif note_type in ("delete_constancia_approved", "delete_constancia_rejected"):
            if not is_own and not is_admin:
                raise HTTPException(status_code=403, detail="No puedes modificar esta notificación.")
            if resolved_status != "dismissed":
                raise HTTPException(status_code=400, detail="Usa 'dismiss' para marcar como leída.")
        elif not is_admin:
            raise HTTPException(status_code=403, detail="No tienes permiso para esta acción.")

        try:
            updated = resolve_notification(
                conn,
                notification_id,
                resolver=user,
                status=resolved_status,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        write_audit(
            conn,
            user=user,
            action=f"notification_{resolved_status}",
            entity="notification",
            entity_id=notification_id,
            detail=updated.get("detail"),
        )
        conn.commit()
        entity_ids = list(updated.get("entity_ids") or [])

    if resolved_status == "approved" and updated.get("type") == "delete_constancia_request":
        for cid in entity_ids:
            try:
                _delete_with_sheets_sync(
                    "constancias",
                    TAB_CONSTANCIAS,
                    HEADERS_CONSTANCIAS,
                    int(cid),
                    extra_sql=[
                        ("DELETE FROM constancia_history WHERE constancia_id = ?", (int(cid),)),
                        ("DELETE FROM trasiegos WHERE constancia_id = ?", (int(cid),)),
                    ],
                )
                deleted_ids.append(int(cid))
            except Exception:
                logging.getLogger(__name__).exception(
                    "No se pudo eliminar constancia %s al aprobar solicitud", cid
                )
        _audit(
            user,
            "constancia_delete_approved",
            "constancia",
            detail=f"Eliminó {len(deleted_ids)} constancia(s) por solicitud #{notification_id}",
        )

    # Aviso al usuario que pidió la eliminación (aprobada o rechazada).
    if updated.get("type") == "delete_constancia_request" and updated.get("requester_user_id"):
        ids_for_msg = deleted_ids or entity_ids
        if resolved_status == "approved":
            result_type = "delete_constancia_approved"
            result_detail = (
                f"Tu solicitud fue ACEPTADA. Se eliminaron {len(deleted_ids)} constancia(s) "
                f"del historial (solicitud #{notification_id})."
            )
        elif resolved_status == "rejected":
            result_type = "delete_constancia_rejected"
            result_detail = (
                f"Tu solicitud de eliminación fue RECHAZADA por el administrador "
                f"(solicitud #{notification_id})."
            )
        else:
            result_type = ""
            result_detail = ""
        if result_type:
            with sqlite3.connect(DB_PATH) as conn:
                create_notification(
                    conn,
                    user=user,
                    type_=result_type,
                    entity="constancia",
                    entity_ids=[int(x) for x in ids_for_msg],
                    detail=result_detail,
                    target_user_id=int(updated["requester_user_id"]),
                    target_name=updated.get("requester_name") or "usuario",
                )
                write_audit(
                    conn,
                    user=user,
                    action="notify_requester",
                    entity="notification",
                    entity_id=notification_id,
                    detail=result_detail,
                )
                conn.commit()

    with sqlite3.connect(DB_PATH) as conn:
        pending = count_pending_notifications(
            conn,
            user=user,
            for_admin=bool(user.get("is_admin")),
        )
    return JSONResponse(
        {
            "ok": True,
            "notification": updated,
            "deleted_ids": deleted_ids,
            "pending": pending,
        }
    )


@app.get("/api/app-config")
def get_app_config() -> JSONResponse:
    """URL base y panel admin (producción: ocr-quality-system.onrender.com/admin)."""
    return JSONResponse(app_config_payload())


@app.post("/api/sync/sheets")
def sync_sheets_manual(
    request: Request,
    user: dict = Depends(require_permission("sheets_sync")),
) -> JSONResponse:
    """Respaldo manual: SQLite → Google Sheets (solo registros del entorno activo)."""
    owner_id = _env_owner_from_request(request, user)
    result = run_manual_resync(DB_PATH, owner_user_id=owner_id)
    _audit(user, "sheets_sync", "sheets", detail=f"Respaldo SQLite → Google Sheets (entorno {owner_id})")
    return JSONResponse(
        {
            "ok": bool(result.get("ok")),
            "message": result.get("message", "Sincronización completada"),
            "synced": result.get("synced", 0),
            "by_tab": result.get("by_tab", {}),
            "metrics": result.get("metrics", {}),
            "owner_user_id": owner_id,
        }
    )


@app.post("/api/admin/import-from-sheets")
def import_from_sheets_admin(
    request: Request,
    user: dict = Depends(require_permission("sheets_sync")),
) -> JSONResponse:
    """Importación manual: Google Sheets → SQLite (solo registros faltantes por id)."""
    owner_id = _env_owner_from_request(request, user)
    init_db()
    try:
        result = run_import_from_sheets(DB_PATH, owner_user_id=owner_id)
    except Exception as exc:
        logging.getLogger(__name__).exception("Error al importar desde Google Sheets")
        msg = str(exc)
        if "429" in msg or "Quota" in msg or "quota" in msg:
            msg = (
                "Google Sheets está limitando peticiones (cuota temporal). "
                "Espera 1–2 minutos e intenta de nuevo."
            )
        return JSONResponse(
            {
                "ok": False,
                "message": "No se pudo importar",
                "imported": 0,
                "total": 0,
                "by_tab": {},
                "in_db": {},
                "error": msg,
                "owner_user_id": owner_id,
            },
            status_code=200,
        )
    try:
        with sqlite3.connect(DB_PATH) as conn:
            ensure_auth_tables(conn)
            restored_users = restore_users_on_startup(conn, DATA_DIR)
            conn.commit()
        result["users_restored"] = restored_users
    except Exception:
        logging.getLogger(__name__).exception("No se pudieron restaurar usuarios en import")
    if result.get("ok"):
        _audit(
            user,
            "sheets_import",
            "sheets",
            detail=f"Importados {result.get('imported', 0)} registros",
        )
    msg = result.get("message", "Importación completada")
    # Recalcular in_db del entorno activo (solo su owner)
    try:
        from google_sheets import (
            TAB_CLIENTES,
            TAB_PRODUCTOS,
            TAB_TRANSPORTES,
            TAB_CONSTANCIAS,
            TAB_TRASIEGOS,
        )

        with sqlite3.connect(DB_PATH) as conn:
            in_db_counts = env_counts(conn, owner_id)
        result["in_db"] = {
            TAB_CLIENTES: in_db_counts.get("clients", 0),
            TAB_PRODUCTOS: in_db_counts.get("products", 0),
            TAB_TRANSPORTES: in_db_counts.get("transports", 0),
            TAB_CONSTANCIAS: in_db_counts.get("constancias", 0),
            TAB_TRASIEGOS: in_db_counts.get("trasiegos", 0),
        }
    except Exception:
        pass
    return JSONResponse(
        {
            "ok": bool(result.get("ok")),
            "message": msg,
            "imported": result.get("imported", 0),
            "total": result.get("total", 0),
            "by_tab": result.get("by_tab", {}),
            "in_db": result.get("in_db", {}),
            "error": result.get("error"),
            "users_restored": result.get("users_restored"),
            "owner_user_id": owner_id,
            "catalog_prepared": None,
        }
    )


@app.get("/", response_class=RedirectResponse)
def root() -> RedirectResponse:
    return RedirectResponse(url=ADMIN_PATH, status_code=302)


@app.get("/capture", response_class=HTMLResponse)
def capture_page() -> HTMLResponse:
    """OCR móvil opcional; el panel principal es /admin."""
    return HTMLResponse(content=_read_frontend_html("capture.html"))


@app.get("/mobile", response_class=HTMLResponse)
def mobile_page() -> HTMLResponse:
    html = _inject_panel_config(_read_frontend_html("mobile.html"))
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/admin", response_class=HTMLResponse)
def admin_page() -> HTMLResponse:
    html = _inject_panel_config(_read_frontend_html("admin.html"))
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/constancia-print", response_class=HTMLResponse)
def constancia_print_page() -> HTMLResponse:
    builder_v = _constancia_builder_version()
    html = re.sub(
        r"/static/constancia-builder\.js\?v=[^\"']+",
        f"/static/constancia-builder.js?v={builder_v}",
        _read_frontend_html("constancia-print.html"),
        count=1,
    )
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/constancia-view")
def constancia_view_page(
    request: Request,
    constancia_id: int = Query(..., alias="id"),
) -> RedirectResponse:
    query = f"mode=saved&id={constancia_id}"
    env = request.query_params.get("env")
    if env:
        query += f"&env={env}"
    return RedirectResponse(
        url=f"/constancia-print?{query}",
        status_code=302,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/ocr_preview")
async def ocr_preview(file: UploadFile = File(...)) -> JSONResponse:
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Invalid image file")
    image_bytes = await file.read()
    if not image_bytes:
        raise HTTPException(status_code=400, detail="Empty file")

    processed, warnings, gray_base, otsu, enhanced, clean_text, original = preprocess_image(image_bytes)
    try:
        base_variants = [clean_text, enhanced, original]
        variants = []
        for img in base_variants:
            variants.append(img)
            cropped = crop_text_region(img)
            if cropped.shape != img.shape:
                variants.append(cropped)
            variants.extend(crop_center_regions(img, margins=(0.08,)))
        lines, ocr_warnings = run_ocr_with_fallback(variants)
    except pytesseract.pytesseract.TesseractNotFoundError as exc:
        raise HTTPException(
            status_code=500,
            detail="Tesseract no esta instalado o no esta en PATH.",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    warnings.extend(ocr_warnings)
    return JSONResponse({"lines": lines, "warnings": warnings})


@app.post("/api/ocr_confirm")
async def ocr_confirm(payload: dict) -> JSONResponse:
    lines = payload.get("lines") or []
    warnings = payload.get("warnings") or []
    if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
        raise HTTPException(status_code=400, detail="Invalid lines payload")
    if not isinstance(warnings, list) or not all(isinstance(x, str) for x in warnings):
        raise HTTPException(status_code=400, detail="Invalid warnings payload")
    label_text = (payload.get("label_text") or "").strip()
    save_result(lines, warnings, label_text)
    add_to_catalog(lines)
    return JSONResponse({"ok": True})


@app.get("/api/results")
def list_results(limit: int = 20) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, lines_json, warnings_json, label_text
            FROM ocr_results
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    results = [
        {
            "id": row[0],
            "created_at": row[1],
            "lines": json.loads(row[2]),
            "warnings": json.loads(row[3]),
            "label_text": row[4] or "",
        }
        for row in rows
    ]
    return JSONResponse({"results": results})


@app.get("/api/products")
def list_products(
    request: Request,
    limit: int = 200,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, name, code, origin, um, active, lot, production_text, expiration_text,
                   humidity, broken_grains, chalky_1, chalky_2, damaged_grains, whiteness, created_at
            FROM products
            WHERE owner_user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (owner_id, limit),
        ).fetchall()
    products = [
        {
            "id": row[0],
            "name": row[1],
            "code": row[2],
            "origin": row[3],
            "um": row[4],
            "active": bool(row[5]),
            "lot": row[6],
            "production_text": row[7],
            "expiration_text": row[8],
            "humidity": row[9],
            "broken_grains": row[10],
            "chalky_1": row[11],
            "chalky_2": row[12],
            "damaged_grains": row[13],
            "whiteness": row[14],
            "created_at": row[15],
        }
        for row in rows
    ]
    return JSONResponse(
        {"products": products},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/products")
async def create_product(
    request: Request,
    payload: dict,
    user: dict = Depends(require_permission("products_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nombre es obligatorio.")
    data = {
        "name": name,
        "code": (payload.get("code") or "").strip() or None,
        "origin": (payload.get("origin") or "").strip() or None,
        "um": (payload.get("um") or "").strip() or None,
        "active": 1 if payload.get("active", True) else 0,
        "lot": _user_text_or_none(payload.get("lot")),
        "production_text": _user_text_or_none(payload.get("production_text")),
        "expiration_text": _user_text_or_none(payload.get("expiration_text")),
        "humidity": payload.get("humidity"),
        "broken_grains": payload.get("broken_grains"),
        "chalky_1": payload.get("chalky_1"),
        "chalky_2": payload.get("chalky_2"),
        "damaged_grains": payload.get("damaged_grains"),
        "whiteness": payload.get("whiteness"),
    }
    created_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """
            INSERT INTO products (
                name, code, origin, um, active, lot, production_text, expiration_text,
                humidity, broken_grains, chalky_1, chalky_2, damaged_grains, whiteness, created_at, owner_user_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["name"],
                data["code"],
                data["origin"],
                data["um"],
                data["active"],
                data["lot"],
                data["production_text"],
                data["expiration_text"],
                data["humidity"],
                data["broken_grains"],
                data["chalky_1"],
                data["chalky_2"],
                data["damaged_grains"],
                data["whiteness"],
                created_at,
                owner_id,
            ),
        )
        conn.commit()
        product_id = cursor.lastrowid
    run_sync_after_create(
        TAB_PRODUCTOS,
        product_id,
        lambda: sync_product_created(product_id, data, created_at, owner_user_id=owner_id),
    )
    _audit(user, "product_create", "product", product_id, f"Creó producto {data['name']}")
    return JSONResponse({"id": product_id})


@app.put("/api/products/{product_id}")
async def update_product(
    request: Request,
    product_id: int,
    payload: dict,
    user: dict = Depends(require_permission("products_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nombre es obligatorio.")
    data = {
        "name": name,
        "code": (payload.get("code") or "").strip() or None,
        "origin": (payload.get("origin") or "").strip() or None,
        "um": (payload.get("um") or "").strip() or None,
        "active": 1 if payload.get("active", True) else 0,
        "lot": _user_text_or_none(payload.get("lot")),
        "production_text": _user_text_or_none(payload.get("production_text")),
        "expiration_text": _user_text_or_none(payload.get("expiration_text")),
        "humidity": payload.get("humidity"),
        "broken_grains": payload.get("broken_grains"),
        "chalky_1": payload.get("chalky_1"),
        "chalky_2": payload.get("chalky_2"),
        "damaged_grains": payload.get("damaged_grains"),
        "whiteness": payload.get("whiteness"),
    }
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "products", product_id, owner_id)
        created_row = conn.execute(
            "SELECT created_at FROM products WHERE id = ? AND owner_user_id = ?",
            (product_id, owner_id),
        ).fetchone()
        if not created_row:
            raise HTTPException(status_code=404, detail="Producto no encontrado.")
        conn.execute(
            """
            UPDATE products
            SET name = ?, code = ?, origin = ?, um = ?, active = ?, lot = ?, production_text = ?, expiration_text = ?,
                humidity = ?, broken_grains = ?, chalky_1 = ?, chalky_2 = ?, damaged_grains = ?, whiteness = ?
            WHERE id = ? AND owner_user_id = ?
            """,
            (
                data["name"],
                data["code"],
                data["origin"],
                data["um"],
                data["active"],
                data["lot"],
                data["production_text"],
                data["expiration_text"],
                data["humidity"],
                data["broken_grains"],
                data["chalky_1"],
                data["chalky_2"],
                data["damaged_grains"],
                data["whiteness"],
                product_id,
                owner_id,
            ),
        )
        conn.commit()
        created_at = created_row[0]
    run_sync_after_create(
        TAB_PRODUCTOS,
        product_id,
        lambda: sync_product_upsert(product_id, data, created_at, owner_user_id=owner_id),
    )
    _audit(user, "product_update", "product", product_id, f"Actualizó producto {data['name']}")
    return JSONResponse({"ok": True})


@app.delete("/api/products/{product_id}")
def delete_product(
    request: Request,
    product_id: int,
    user: dict = Depends(require_permission("products_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "products", product_id, owner_id)
    _audit(user, "product_delete", "product", product_id)
    _delete_with_sheets_sync("products", TAB_PRODUCTOS, HEADERS_PRODUCTOS, product_id)
    return JSONResponse({"ok": True})


@app.get("/api/clients")
def list_clients(
    request: Request,
    limit: int = 200,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, name, ruc, created_at FROM clients WHERE owner_user_id = ? ORDER BY id DESC LIMIT ?",
            (owner_id, limit),
        ).fetchall()
    clients = [
        {"id": row[0], "name": row[1], "ruc": row[2], "created_at": row[3]}
        for row in rows
    ]
    return JSONResponse({"clients": clients})


@app.post("/api/clients")
async def create_client(
    request: Request,
    payload: dict,
    user: dict = Depends(require_permission("clients_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nombre es obligatorio.")
    ruc = (payload.get("ruc") or "").strip() or None
    created_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "INSERT INTO clients (name, ruc, created_at, owner_user_id) VALUES (?, ?, ?, ?)",
            (name, ruc, created_at, owner_id),
        )
        conn.commit()
        client_id = cursor.lastrowid
    run_sync_after_create(
        TAB_CLIENTES,
        client_id,
        lambda: sync_client_created(client_id, name, ruc, created_at, owner_user_id=owner_id),
    )
    _audit(user, "client_create", "client", client_id, f"Creó cliente {name}")
    return JSONResponse({"id": client_id})


@app.put("/api/clients/{client_id}")
async def update_client(
    request: Request,
    client_id: int,
    payload: dict,
    user: dict = Depends(require_permission("clients_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nombre es obligatorio.")
    ruc = (payload.get("ruc") or "").strip() or None
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "clients", client_id, owner_id)
        created_row = conn.execute(
            "SELECT created_at FROM clients WHERE id = ? AND owner_user_id = ?",
            (client_id, owner_id),
        ).fetchone()
        if not created_row:
            raise HTTPException(status_code=404, detail="Cliente no encontrado.")
        conn.execute(
            "UPDATE clients SET name = ?, ruc = ? WHERE id = ? AND owner_user_id = ?",
            (name, ruc, client_id, owner_id),
        )
        conn.commit()
        created_at = created_row[0]
    run_sync_after_create(
        TAB_CLIENTES,
        client_id,
        lambda: sync_client_upsert(client_id, name, ruc, created_at, owner_user_id=owner_id),
    )
    _audit(user, "client_update", "client", client_id, f"Actualizó cliente {name}")
    return JSONResponse({"ok": True})


@app.delete("/api/clients/{client_id}")
def delete_client(
    request: Request,
    client_id: int,
    user: dict = Depends(require_permission("clients_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "clients", client_id, owner_id)
    _audit(user, "client_delete", "client", client_id)
    _delete_with_sheets_sync("clients", TAB_CLIENTES, HEADERS_CLIENTES, client_id)
    return JSONResponse({"ok": True})


@app.get("/api/transports")
def list_transports(
    request: Request,
    limit: int = 200,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, plate, created_at FROM transports WHERE owner_user_id = ? ORDER BY id DESC LIMIT ?",
            (owner_id, limit),
        ).fetchall()
    transports = [{"id": row[0], "plate": row[1], "created_at": row[2]} for row in rows]
    return JSONResponse({"transports": transports})


@app.post("/api/transports")
async def create_transport(
    request: Request,
    payload: dict,
    user: dict = Depends(require_permission("transports_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    plate = (payload.get("plate") or "").strip()
    if not plate:
        raise HTTPException(status_code=400, detail="Matrícula es obligatoria.")
    created_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "INSERT INTO transports (plate, created_at, owner_user_id) VALUES (?, ?, ?)",
            (plate, created_at, owner_id),
        )
        conn.commit()
        transport_id = cursor.lastrowid
    run_sync_after_create(
        TAB_TRANSPORTES,
        transport_id,
        lambda: sync_transport_created(transport_id, plate, created_at, owner_user_id=owner_id),
    )
    _audit(user, "transport_create", "transport", transport_id, f"Creó matrícula {plate}")
    return JSONResponse({"id": transport_id})


@app.put("/api/transports/{transport_id}")
async def update_transport(
    request: Request,
    transport_id: int,
    payload: dict,
    user: dict = Depends(require_permission("transports_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    plate = (payload.get("plate") or "").strip()
    if not plate:
        raise HTTPException(status_code=400, detail="Matrícula es obligatoria.")
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "transports", transport_id, owner_id)
        created_row = conn.execute(
            "SELECT created_at FROM transports WHERE id = ? AND owner_user_id = ?",
            (transport_id, owner_id),
        ).fetchone()
        if not created_row:
            raise HTTPException(status_code=404, detail="Matrícula no encontrada.")
        conn.execute(
            "UPDATE transports SET plate = ? WHERE id = ? AND owner_user_id = ?",
            (plate, transport_id, owner_id),
        )
        conn.commit()
        created_at = created_row[0]
    run_sync_after_create(
        TAB_TRANSPORTES,
        transport_id,
        lambda: sync_transport_upsert(transport_id, plate, created_at, owner_user_id=owner_id),
    )
    _audit(user, "transport_update", "transport", transport_id, f"Actualizó matrícula {plate}")
    return JSONResponse({"ok": True})


@app.delete("/api/transports/{transport_id}")
def delete_transport(
    transport_id: int,
    user: dict = Depends(require_permission("transports_write")),
) -> JSONResponse:
    _audit(user, "transport_delete", "transport", transport_id)
    _delete_with_sheets_sync("transports", TAB_TRANSPORTES, HEADERS_TRANSPORTES, transport_id)
    return JSONResponse({"ok": True})


def _trasiego_row_to_dict(row: tuple) -> dict:
    rec = {
        "id": row[0],
        "fecha": row[1] or "",
        "mp": row[2] or "",
        "f_ingreso": row[3] or "",
        "estado": row[4] or "",
        "p_final": row[5] or "",
        "lote": row[6] or "",
        "f_p": row[7] or "",
        "f_v": row[8] or "",
        "cantidad": row[9] or "",
        "created_at": row[10],
        "updated_at": row[11],
    }
    if len(row) > 12:
        rec["constancia_id"] = row[12]
    rec["codigo"] = ((row[13] or rec["mp"] or "") if len(row) > 13 else rec["mp"])
    rec["mp_fp"] = (row[14] or "") if len(row) > 14 else ""
    rec["mp_fv"] = (row[15] or "") if len(row) > 15 else ""
    rec["ff_fl"] = (row[16] or "") if len(row) > 16 else ""
    rec["mp_cantidad"] = (row[17] or "") if len(row) > 17 else ""
    rec["obs"] = (row[18] or "") if len(row) > 18 else ""
    return rec


def _trasiego_payload_values(payload: dict) -> dict[str, str | None]:
    def _txt(key: str) -> str | None:
        return (payload.get(key) or "").strip() or None

    codigo = _txt("codigo")
    mp = _txt("mp") or codigo
    return {
        "fecha": _txt("fecha"),
        "mp": mp,
        "f_ingreso": _txt("f_ingreso"),
        "estado": _txt("estado"),
        "p_final": _txt("p_final"),
        "lote": _txt("lote"),
        "f_p": _txt("f_p"),
        "f_v": _txt("f_v"),
        "cantidad": _txt("cantidad"),
        "codigo": codigo or mp,
        "mp_fp": _txt("mp_fp"),
        "mp_fv": _txt("mp_fv"),
        "ff_fl": _txt("ff_fl"),
        "mp_cantidad": _txt("mp_cantidad"),
        "obs": _txt("obs"),
    }


def _apply_constancia_trasiegos(
    conn: sqlite3.Connection,
    constancia_id: int,
    issue_date: str | None,
    items: list,
    payload: dict,
    *,
    now: str,
    owner_user_id: int | None = None,
) -> tuple[list[int], list[int]]:
    if "trasiego_extra" not in payload:
        return [], []
    extra = payload.get("trasiego_extra")
    return replace_trasiegos_for_constancia(
        conn,
        constancia_id,
        issue_date,
        items,
        extra if isinstance(extra, dict) else None,
        now=now,
        owner_user_id=owner_user_id,
    )


def _queue_trasiego_sheet_sync(new_ids: list[int], deleted_ids: list[int]) -> None:
    for trasiego_id in deleted_ids:
        run_sync_after_delete(
            TAB_TRASIEGOS,
            trasiego_id,
            lambda tid=trasiego_id: delete_row_by_id(TAB_TRASIEGOS, HEADERS_TRASIEGOS, tid),
        )
    if not new_ids:
        return
    with sqlite3.connect(DB_PATH) as conn:
        for trasiego_id in new_ids:
            row = conn.execute(
                """
                SELECT id, fecha, mp, f_ingreso, estado, p_final, lote, f_p, f_v, cantidad,
                       created_at, updated_at, owner_user_id
                FROM trasiegos WHERE id = ?
                """,
                (trasiego_id,),
            ).fetchone()
            if not row:
                continue
            run_sync_after_create(
                TAB_TRASIEGOS,
                trasiego_id,
                lambda row=row: sync_trasiego_created(
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                    row[11],
                    owner_user_id=row[12],
                ),
            )


@app.get("/api/trasiegos")
def list_trasiegos(
    request: Request,
    limit: int = 5000,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        visible_ids = trasiego_visible_owner_ids(conn, owner_id)
        placeholders = ",".join("?" * len(visible_ids))
        rows = conn.execute(
            f"""
            SELECT id, fecha, mp, f_ingreso, estado, p_final, lote, f_p, f_v, cantidad, created_at, updated_at, constancia_id,
                   codigo, mp_fp, mp_fv, ff_fl, mp_cantidad, obs
            FROM trasiegos
            WHERE owner_user_id IN ({placeholders})
            ORDER BY id ASC
            LIMIT ?
            """,
            (*visible_ids, limit),
        ).fetchall()
        out: list[dict] = []
        for row in rows:
            row_id = row[0]
            if repair_trasiego_in_sqlite(conn, row_id):
                row = conn.execute(
                    """
                    SELECT id, fecha, mp, f_ingreso, estado, p_final, lote, f_p, f_v, cantidad, created_at, updated_at, constancia_id,
                           codigo, mp_fp, mp_fv, ff_fl, mp_cantidad, obs
                    FROM trasiegos WHERE id = ?
                    """,
                    (row_id,),
                ).fetchone()
            out.append(_trasiego_row_to_dict(row))
        conn.commit()
    return JSONResponse({"trasiegos": out})


@app.post("/api/trasiegos")
async def create_trasiego(
    request: Request,
    payload: dict,
    user: dict = Depends(require_permission("trasiegos_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    now = datetime.now(timezone.utc).isoformat()
    fields = _trasiego_payload_values(payload)
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """
            INSERT INTO trasiegos (
                fecha, mp, f_ingreso, estado, p_final, lote, f_p, f_v, cantidad, created_at, updated_at, owner_user_id,
                codigo, mp_fp, mp_fv, ff_fl, mp_cantidad, obs
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fields["fecha"], fields["mp"], fields["f_ingreso"], fields["estado"], fields["p_final"],
                fields["lote"], fields["f_p"], fields["f_v"], fields["cantidad"], now, now, owner_id,
                fields["codigo"], fields["mp_fp"], fields["mp_fv"], fields["ff_fl"], fields["mp_cantidad"], fields["obs"],
            ),
        )
        conn.commit()
        row_id = cursor.lastrowid
    run_sync_after_create(
        TAB_TRASIEGOS,
        row_id,
        lambda: sync_trasiego_created(
            row_id, fields["fecha"], fields["mp"], fields["f_ingreso"], fields["estado"], fields["p_final"],
            fields["lote"], fields["f_p"], fields["f_v"], fields["cantidad"], now, now,
            owner_user_id=owner_id,
            codigo=fields["codigo"], mp_fp=fields["mp_fp"], mp_fv=fields["mp_fv"],
            ff_fl=fields["ff_fl"], mp_cantidad=fields["mp_cantidad"], obs=fields["obs"],
        ),
    )
    return JSONResponse({"id": row_id})


@app.put("/api/trasiegos/{trasiego_id}")
async def update_trasiego(
    request: Request,
    trasiego_id: int,
    payload: dict,
    user: dict = Depends(require_permission("trasiegos_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    now = datetime.now(timezone.utc).isoformat()
    fields = _trasiego_payload_values(payload)
    with sqlite3.connect(DB_PATH) as conn:
        if not trasiego_row_visible_to_owner(conn, trasiego_id, owner_id):
            raise HTTPException(status_code=404, detail="Trasiego no encontrado.")
        created_row = conn.execute(
            "SELECT created_at, owner_user_id FROM trasiegos WHERE id = ?",
            (trasiego_id,),
        ).fetchone()
        if not created_row:
            raise HTTPException(status_code=404, detail="Trasiego no encontrado.")
        conn.execute(
            """
            UPDATE trasiegos
            SET fecha = ?, mp = ?, f_ingreso = ?, estado = ?, p_final = ?, lote = ?, f_p = ?, f_v = ?, cantidad = ?, updated_at = ?,
                codigo = ?, mp_fp = ?, mp_fv = ?, ff_fl = ?, mp_cantidad = ?, obs = ?
            WHERE id = ?
            """,
            (
                fields["fecha"],
                fields["mp"],
                fields["f_ingreso"],
                fields["estado"],
                fields["p_final"],
                fields["lote"],
                fields["f_p"],
                fields["f_v"],
                fields["cantidad"],
                now,
                fields["codigo"],
                fields["mp_fp"],
                fields["mp_fv"],
                fields["ff_fl"],
                fields["mp_cantidad"],
                fields["obs"],
                trasiego_id,
            ),
        )
        conn.commit()
        created_at = created_row[0]
        owner_for_sync = created_row[1]
    run_sync_after_create(
        TAB_TRASIEGOS,
        trasiego_id,
        lambda: sync_trasiego_upsert(
            trasiego_id,
            fields["fecha"],
            fields["mp"],
            fields["f_ingreso"],
            fields["estado"],
            fields["p_final"],
            fields["lote"],
            fields["f_p"],
            fields["f_v"],
            fields["cantidad"],
            created_at,
            now,
            owner_user_id=owner_for_sync,
            codigo=fields["codigo"],
            mp_fp=fields["mp_fp"],
            mp_fv=fields["mp_fv"],
            ff_fl=fields["ff_fl"],
            mp_cantidad=fields["mp_cantidad"],
            obs=fields["obs"],
        ),
    )
    return JSONResponse({"ok": True, "id": trasiego_id, "updated_at": now})


@app.delete("/api/trasiegos/{trasiego_id}")
def delete_trasiego(
    request: Request,
    trasiego_id: int,
    user: dict = Depends(require_permission("trasiegos_write")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        if not trasiego_row_visible_to_owner(conn, trasiego_id, owner_id):
            raise HTTPException(status_code=404, detail="Trasiego no encontrado.")
    _audit(user, "trasiego_delete", "trasiego", trasiego_id)
    _delete_with_sheets_sync("trasiegos", TAB_TRASIEGOS, HEADERS_TRASIEGOS, trasiego_id)
    return JSONResponse({"ok": True})


@app.post("/api/constancias")
async def create_constancia(
    request: Request,
    payload: dict,
    user: dict = Depends(require_permission("constancia_create")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    items = payload.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="Items invalidos.")
    status = payload.get("status") or "confirmada"
    if status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail="Estado invalido.")
    if status == "confirmada" and not user_has_permission(user, "constancia_confirm"):
        raise HTTPException(
            status_code=403,
            detail="No tienes permiso para confirmar constancias. Usa Reserva o pide el permiso al administrador.",
        )
    header = constancia_header_snapshot(payload)
    if header["fumigacion"] == 0 and header["calidad"] == 0 and header["personalizado"] == 0:
        raise HTTPException(status_code=400, detail="Selecciona al menos una constancia.")
    cencosud_dual = normalize_cencosud_dual(payload.get("cencosud_dual"))
    actor = _actor_label(user)
    await _reserve_constancia_ids()
    created_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        items_snap = normalize_items_for_save(conn, items, owner_user_id=owner_id)
        items_json = encode_items_json(
            items_snap,
            mobile_number=header.get("mobile_number"),
            pallets=header.get("pallets"),
            cencosud_dual=cencosud_dual,
            capture_source=payload.get("capture_source"),
        )
        cursor = conn.execute(
            """
            INSERT INTO constancias (
                number, issue_date, client_name, transport_plate, fumigacion, calidad, personalizado,
                mobile_number, pallets, status, items_json, created_at, owner_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                header["number"],
                header["issue_date"],
                header["client_name"],
                header["transport_plate"],
                header["fumigacion"],
                header["calidad"],
                header["personalizado"],
                header.get("mobile_number"),
                header.get("pallets"),
                header["status"],
                items_json,
                created_at,
                owner_id,
            ),
        )
        constancia_id = cursor.lastrowid
        record_constancia_history(
            conn,
            constancia_id,
            {},
            header,
            [],
            items_snap,
            actor,
        )
        trasiego_new_ids, trasiego_deleted_ids = _apply_constancia_trasiegos(
            conn,
            constancia_id,
            header["issue_date"],
            items_snap,
            payload,
            now=created_at,
            owner_user_id=owner_id,
        )
        write_audit(
            conn,
            user=user,
            action="constancia_create",
            entity="constancia",
            entity_id=constancia_id,
            detail=f"Nueva constancia {header.get('number') or constancia_id} ({header.get('client_name') or ''})",
        )
        conn.commit()
    _purge_duplicate_constancias(
        constancia_id, header["number"], header["client_name"], owner_user_id=owner_id
    )
    _queue_trasiego_sheet_sync(trasiego_new_ids, trasiego_deleted_ids)
    run_sync_after_create(
        TAB_CONSTANCIAS,
        constancia_id,
        lambda: sync_constancia_created(
            constancia_id,
            header["number"],
            header["issue_date"],
            header["client_name"],
            header["transport_plate"],
            header["fumigacion"],
            header["calidad"],
            header["status"],
            items_json,
            created_at,
            owner_user_id=owner_id,
        ),
    )
    return JSONResponse(
        {
            "id": constancia_id,
            "owner_user_id": owner_id,
            "trasiegos_created": len(trasiego_new_ids),
            "mobile_number": header.get("mobile_number") or "",
            "pallets": header.get("pallets") or "",
        }
    )


@app.get("/api/constancias")
def list_constancias(
    request: Request,
    limit: int | None = None,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """Lista constancias del entorno activo. El parámetro limit es opcional."""
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, number, issue_date, client_name, transport_plate, fumigacion, calidad, status, items_json, created_at
            FROM constancias
            WHERE owner_user_id = ?
            """,
            (owner_id,),
        ).fetchall()
        total_in_db = len(rows)
        rows = sort_constancia_rows_by_issue_date(dedupe_constancia_rows(list(rows)))
        total = len(rows)
        if limit is not None and limit > 0:
            rows = rows[:limit]
        constancias = []
        for row in rows:
            items = parse_items_json(row[8])
            if not items:
                alt_json = find_items_json_for_constancia(
                    conn, row[1] or "", row[3] or "", exclude_id=row[0], owner_user_id=owner_id
                )
                if alt_json:
                    items = parse_items_json(alt_json)
            constancias.append(
                {
                    "id": row[0],
                    "number": row[1],
                    "issue_date": row[2],
                    "client_name": row[3],
                    "transport_plate": row[4],
                    "fumigacion": bool(row[5]),
                    "calidad": bool(row[6]),
                    "status": normalize_constancia_status(row[7]),
                    "items": items,
                    "created_at": row[9],
                    "capture_source": parse_constancia_extras(row[8] or "").get("capture_source") or "",
                }
            )
    return JSONResponse(
        {
            "constancias": constancias,
            "total": total,
            "total_in_db": total_in_db,
        }
    )


def _trace_rows_for_request(request: Request, user: dict) -> list[dict]:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        visible_ids = trace_visible_owner_ids(conn, owner_id)
        return load_trace_rows(conn, visible_ids)


@app.get("/api/trazabilidad/filas")
def list_trace_rows(
    request: Request,
    user: dict = Depends(require_permission("section_trazabilidad")),
) -> JSONResponse:
    """Filas de trazabilidad: admin y user02 ven ambos entornos; el resto, solo el suyo."""
    return JSONResponse({"rows": _trace_rows_for_request(request, user)})


@app.get("/api/trazabilidad/lotes")
def list_trace_lots(
    request: Request,
    user: dict = Depends(require_permission("section_trazabilidad")),
) -> JSONResponse:
    lots = unique_lots(_trace_rows_for_request(request, user))
    return JSONResponse({"lotes": lots})


@app.get("/api/trazabilidad/productos")
def list_trace_products_for_lot(
    request: Request,
    lote: str = Query(..., min_length=1),
    user: dict = Depends(require_permission("section_trazabilidad")),
) -> JSONResponse:
    products = products_for_lot(_trace_rows_for_request(request, user), lote)
    return JSONResponse({"lote": lote.strip(), "productos": products})


@app.get("/api/trazabilidad/export")
def export_traceability_excel(
    request: Request,
    lote: str = Query(..., min_length=1),
    producto: str = Query(""),
    user: dict = Depends(require_permission("trace_export")),
) -> StreamingResponse:
    with sqlite3.connect(DB_PATH) as conn:
        visible_ids = trace_visible_owner_ids(conn, _env_owner_from_request(request, user))
        trace_rows = load_trace_rows(conn, visible_ids)
        producto_value = producto.strip() or None
        try:
            content = build_traceability_workbook(trace_rows, lote, producto_value)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        available = products_for_lot(trace_rows, lote)
        if not producto_value and len(available) > 1:
            filename = f"trazabilidad_{lote.strip()}_todos.xlsx"
        elif producto_value:
            safe_product = re.sub(r"[^\w\-]+", "_", producto_value)[:40]
            filename = f"trazabilidad_{lote.strip()}_{safe_product}.xlsx"
        else:
            filename = f"trazabilidad_{lote.strip()}.xlsx"
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/trazabilidad/export-batch")
async def export_traceability_batch(
    request: Request,
    payload: dict,
    user: dict = Depends(require_permission("trace_export")),
) -> StreamingResponse:
    selections = payload.get("selections") if isinstance(payload, dict) else None
    if not isinstance(selections, list) or not selections:
        raise HTTPException(status_code=400, detail="Indique al menos un lote y producto.")
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in selections:
        if not isinstance(item, dict):
            continue
        lote = str(item.get("lote") or "").strip()
        producto = str(item.get("producto") or "").strip()
        if not lote or not producto:
            continue
        key = f"{lote.lower()}|{producto.lower()}"
        if key in seen:
            continue
        seen.add(key)
        cleaned.append({"lote": lote, "producto": producto})
    if not cleaned:
        raise HTTPException(status_code=400, detail="Selecciones inválidas.")
    with sqlite3.connect(DB_PATH) as conn:
        visible_ids = trace_visible_owner_ids(conn, _env_owner_from_request(request, user))
        trace_rows = load_trace_rows(conn, visible_ids)
        try:
            content = build_traceability_workbook_batch(trace_rows, cleaned)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    count = len(cleaned)
    filename = f"trazabilidad_{count}_lotes.xlsx" if count > 1 else f"trazabilidad_{cleaned[0]['lote']}.xlsx"
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/constancias/{constancia_id}/restore-items-from-history")
def restore_constancia_items_from_history(constancia_id: int) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT items_json, created_at, number, client_name, owner_user_id FROM constancias WHERE id = ?",
            (constancia_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Constancia no encontrada.")
        owner_for_sync = row[4]
        if parse_items_json(row[0]):
            return JSONResponse({"ok": True, "restored": 0, "message": "La constancia ya tiene productos."})
        restored = restore_items_from_history(conn, constancia_id)
        source = "historial"
        if not restored:
            alt_json = find_items_json_for_constancia(
                conn, row[2] or "", row[3] or "", exclude_id=constancia_id, owner_user_id=owner_for_sync
            )
            if alt_json:
                restored = parse_items_json(alt_json)
                source = "duplicado"
        if not restored:
            return JSONResponse({"ok": False, "restored": 0, "message": "No hay historial de productos para restaurar."})
        items_snap = normalize_items_for_save(conn, restored)
        extras = parse_constancia_extras(row[0] or "")
        items_json = encode_items_json(
            items_snap,
            mobile_number=extras.get("mobile_number"),
            pallets=extras.get("pallets"),
            cencosud_dual=extras.get("cencosud_dual"),
        )
        conn.execute(
            "UPDATE constancias SET items_json = ? WHERE id = ?",
            (items_json, constancia_id),
        )
        conn.commit()
        created_at = row[1]
    header_row = None
    with sqlite3.connect(DB_PATH) as conn:
        header_row = conn.execute(
            """
            SELECT number, issue_date, client_name, transport_plate, fumigacion, calidad, status
            FROM constancias WHERE id = ?
            """,
            (constancia_id,),
        ).fetchone()
    if header_row:
        run_sync_after_create(
            TAB_CONSTANCIAS,
            constancia_id,
            lambda: sync_constancia_upsert(
                constancia_id,
                header_row[0],
                header_row[1],
                header_row[2],
                header_row[3],
                header_row[4],
                header_row[5],
                normalize_constancia_status(header_row[6]),
                items_json,
                created_at,
                owner_user_id=owner_for_sync,
            ),
        )
    return JSONResponse(
        {
            "ok": True,
            "restored": len(items_snap),
            "items": items_snap,
            "message": (
                f"Se restauraron {len(items_snap)} producto(s) desde el historial."
                if source == "historial"
                else f"Se copiaron {len(items_snap)} producto(s) de otra entrada con el mismo número y cliente."
            ),
        }
    )


@app.post("/api/constancias/{constancia_id}/confirm")
def confirm_constancia(
    constancia_id: int,
    user: dict = Depends(require_permission("constancia_confirm")),
) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT number, issue_date, client_name, transport_plate, fumigacion, calidad,
                   items_json, created_at, owner_user_id
            FROM constancias WHERE id = ?
            """,
            (constancia_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Constancia no encontrada.")
        conn.execute(
            "UPDATE constancias SET status = 'confirmada' WHERE id = ?",
            (constancia_id,),
        )
        write_audit(
            conn,
            user=user,
            action="constancia_confirm",
            entity="constancia",
            entity_id=constancia_id,
            detail=f"Confirmó constancia {row[0] or constancia_id}",
        )
        conn.commit()
    items_json = row[6] or "[]"
    created_at = row[7]
    owner_for_sync = row[8]
    run_sync_after_create(
        TAB_CONSTANCIAS,
        constancia_id,
        lambda: sync_constancia_upsert(
            constancia_id,
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            row[5],
            "confirmada",
            items_json,
            created_at,
            owner_user_id=owner_for_sync,
        ),
    )
    return JSONResponse({"ok": True})


@app.delete("/api/constancias/{constancia_id}")
def delete_constancia(
    request: Request,
    constancia_id: int,
    user: dict = Depends(require_permission("constancia_delete")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "constancias", constancia_id, owner_id)
    _audit(user, "constancia_delete", "constancia", constancia_id, "Eliminó constancia")
    _delete_with_sheets_sync(
        "constancias",
        TAB_CONSTANCIAS,
        HEADERS_CONSTANCIAS,
        constancia_id,
        extra_sql=[
            ("DELETE FROM constancia_history WHERE constancia_id = ?", (constancia_id,)),
        ],
    )
    return JSONResponse({"ok": True})


@app.get("/api/constancias/{constancia_id}/history")
def get_constancia_history(constancia_id: int) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, fecha, usuario, campo, valor_anterior, valor_nuevo
            FROM constancia_history
            WHERE constancia_id = ?
            ORDER BY fecha DESC, id DESC
            """,
            (constancia_id,),
        ).fetchall()
    history = [
        {
            "id": r[0],
            "fecha": r[1],
            "usuario": r[2],
            "campo": r[3],
            "valor_anterior": r[4],
            "valor_nuevo": r[5],
        }
        for r in rows
    ]
    return JSONResponse({"history": history})


@app.get("/api/constancias/{constancia_id}")
def get_constancia(
    request: Request,
    constancia_id: int,
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    repaired = False
    items_json_for_sync: Optional[str] = None
    created_at_for_sync: Optional[str] = None
    header_for_sync: Optional[tuple] = None
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "constancias", constancia_id, owner_id)
        row = conn.execute(
            """
            SELECT id, number, issue_date, client_name, transport_plate, fumigacion, calidad, status, items_json, created_at,
                   mobile_number, pallets, personalizado
            FROM constancias
            WHERE id = ? AND owner_user_id = ?
            """,
            (constancia_id, owner_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Constancia no encontrada.")
        items = parse_items_json(row[8])
        if not items:
            alt_json = find_items_json_for_constancia(
                conn, row[1] or "", row[3] or "", exclude_id=constancia_id, owner_user_id=owner_id
            )
            if alt_json:
                items = parse_items_json(alt_json)
                conn.execute(
                    "UPDATE constancias SET items_json = ? WHERE id = ?",
                    (alt_json, constancia_id),
                )
                conn.commit()
                repaired = True
                items_json_for_sync = alt_json
                created_at_for_sync = row[9]
                header_for_sync = row[1:8]
        extras = parse_constancia_extras(row[8] or "")
        mobile_number = (row[10] or extras.get("mobile_number") or "").strip()
        pallets = (row[11] or extras.get("pallets") or "").strip()
        cencosud_dual = extras.get("cencosud_dual")
        owner_user = get_user_by_id(conn, owner_id)
        owner_username = (owner_user or {}).get("username")
    if repaired and items_json_for_sync and header_for_sync is not None and created_at_for_sync:
        run_sync_after_create(
            TAB_CONSTANCIAS,
            constancia_id,
            lambda: sync_constancia_upsert(
                constancia_id,
                header_for_sync[0],
                header_for_sync[1],
                header_for_sync[2],
                header_for_sync[3],
                header_for_sync[4],
                header_for_sync[5],
                normalize_constancia_status(header_for_sync[6]),
                items_json_for_sync,
                created_at_for_sync,
                owner_user_id=owner_id,
            ),
        )
    ajiles_client = is_ajiles_client_name(row[3])
    response_body: dict[str, Any] = {
        "id": row[0],
        "number": row[1],
        "issue_date": row[2],
        "client_name": row[3],
        "transport_plate": row[4],
        "fumigacion": True if ajiles_client else bool(row[5]),
        "calidad": True if ajiles_client else bool(row[6]),
        "personalizado": True if ajiles_client else (bool(row[12]) if len(row) > 12 else False),
        "status": normalize_constancia_status(row[7]),
        "items": items,
        "created_at": row[9],
        "mobile_number": mobile_number,
        "pallets": pallets,
        "repaired_from_duplicate": repaired,
        "capture_source": extras.get("capture_source") or "",
    }
    if cencosud_dual:
        response_body["cencosud_dual"] = cencosud_dual
    if owner_username:
        response_body["owner_username"] = owner_username
    return JSONResponse(response_body)


@app.put("/api/constancias/{constancia_id}")
async def update_constancia(
    request: Request,
    constancia_id: int,
    payload: dict,
    user: dict = Depends(require_permission("constancia_edit")),
) -> JSONResponse:
    owner_id = _env_owner_from_request(request, user)
    items = payload.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="Items invalidos.")
    status = payload.get("status") or "confirmada"
    if status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail="Estado invalido.")
    if status == "confirmada" and not user_has_permission(user, "constancia_confirm"):
        # Permitir re-guardar una ya confirmada; bloquear promoción a confirmada sin permiso.
        with sqlite3.connect(DB_PATH) as conn:
            _require_owned_row(conn, "constancias", constancia_id, owner_id)
            prev = conn.execute(
                "SELECT status FROM constancias WHERE id = ? AND owner_user_id = ?",
                (constancia_id, owner_id),
            ).fetchone()
        if not prev:
            raise HTTPException(status_code=404, detail="Constancia no encontrada.")
        prev_status = normalize_constancia_status(prev[0])
        if prev_status != "confirmada":
            raise HTTPException(
                status_code=403,
                detail="No tienes permiso para confirmar constancias.",
            )
    header = constancia_header_snapshot(payload)
    if header["fumigacion"] == 0 and header["calidad"] == 0 and header["personalizado"] == 0:
        raise HTTPException(status_code=400, detail="Selecciona al menos una constancia.")
    usuario = _actor_label(user)
    with sqlite3.connect(DB_PATH) as conn:
        _require_owned_row(conn, "constancias", constancia_id, owner_id)
        row = conn.execute(
            """
            SELECT number, issue_date, client_name, transport_plate, fumigacion, calidad, status, items_json,
                   mobile_number, pallets, personalizado
            FROM constancias WHERE id = ? AND owner_user_id = ?
            """,
            (constancia_id, owner_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Constancia no encontrada.")
        old_header = {
            "number": row[0],
            "issue_date": row[1],
            "client_name": row[2],
            "transport_plate": row[3],
            "fumigacion": row[4],
            "calidad": row[5],
            "personalizado": row[10] if len(row) > 10 else 0,
            "status": row[6],
            "mobile_number": row[8],
            "pallets": row[9],
        }
        old_items = parse_items_json(row[7])
        old_extras = parse_constancia_extras(row[7] or "")
        items_snap = normalize_items_for_save(conn, items, old_items, owner_user_id=owner_id)
        # Evitar borrar móvil/palets si el front envió vacío por un refresh de layout
        mobile_to_save = header.get("mobile_number") or None
        pallets_to_save = header.get("pallets") or None
        if not mobile_to_save:
            mobile_to_save = old_header.get("mobile_number") or old_extras.get("mobile_number") or None
        if not pallets_to_save:
            pallets_to_save = old_header.get("pallets") or old_extras.get("pallets") or None
        # Si el cliente ya no es Tottus, permitir limpiar
        client_key = str(header.get("client_name") or "").strip().lower()
        is_tottus_style = (
            ("tottus" in client_key and "hipermercado" in client_key)
            or ("cencosud" in client_key and "cd" in client_key and "principal" in client_key)
        )
        if not is_tottus_style:
            mobile_to_save = header.get("mobile_number")
            pallets_to_save = header.get("pallets")
        header["mobile_number"] = mobile_to_save
        header["pallets"] = pallets_to_save
        cencosud_dual = normalize_cencosud_dual(payload.get("cencosud_dual"))
        if cencosud_dual is None and "cencosud" in client_key and "cd" in client_key and "principal" in client_key:
            cencosud_dual = old_extras.get("cencosud_dual")
        if not ("cencosud" in client_key and "cd" in client_key and "principal" in client_key):
            cencosud_dual = None
        items_json = encode_items_json(
            items_snap,
            mobile_number=mobile_to_save,
            pallets=pallets_to_save,
            cencosud_dual=cencosud_dual,
            capture_source=payload.get("capture_source") or old_extras.get("capture_source"),
        )
        conn.execute(
            """
            UPDATE constancias
            SET number = ?, issue_date = ?, client_name = ?, transport_plate = ?,
                fumigacion = ?, calidad = ?, personalizado = ?, status = ?, items_json = ?,
                mobile_number = ?, pallets = ?
            WHERE id = ? AND owner_user_id = ?
            """,
            (
                header["number"],
                header["issue_date"],
                header["client_name"],
                header["transport_plate"],
                header["fumigacion"],
                header["calidad"],
                header["personalizado"],
                header["status"],
                items_json,
                mobile_to_save,
                pallets_to_save,
                constancia_id,
                owner_id,
            ),
        )
        record_constancia_history(
            conn,
            constancia_id,
            old_header,
            header,
            old_items,
            items_snap,
            usuario,
        )
        trasiego_new_ids, trasiego_deleted_ids = _apply_constancia_trasiegos(
            conn,
            constancia_id,
            header["issue_date"],
            items_snap,
            payload,
            now=datetime.now(timezone.utc).isoformat(),
            owner_user_id=owner_id,
        )
        created_at_row = conn.execute(
            "SELECT created_at FROM constancias WHERE id = ?",
            (constancia_id,),
        ).fetchone()
        write_audit(
            conn,
            user=user,
            action="constancia_update",
            entity="constancia",
            entity_id=constancia_id,
            detail=f"Editó constancia {header.get('number') or constancia_id}",
        )
        conn.commit()
    _purge_duplicate_constancias(
        constancia_id, header["number"], header["client_name"], owner_user_id=owner_id
    )
    _queue_trasiego_sheet_sync(trasiego_new_ids, trasiego_deleted_ids)
    created_at = created_at_row[0] if created_at_row else datetime.now(timezone.utc).isoformat()
    run_sync_after_create(
        TAB_CONSTANCIAS,
        constancia_id,
        lambda: sync_constancia_upsert(
            constancia_id,
            header["number"],
            header["issue_date"],
            header["client_name"],
            header["transport_plate"],
            header["fumigacion"],
            header["calidad"],
            header["status"],
            items_json,
            created_at,
            owner_user_id=owner_id,
        ),
    )
    return JSONResponse({
        "ok": True,
        "trasiegos_created": len(trasiego_new_ids),
        "mobile_number": header.get("mobile_number") or "",
        "pallets": header.get("pallets") or "",
    })


def _jpeg_resample():
    resampling = getattr(Image, "Resampling", None)
    if resampling is not None:
        return resampling.LANCZOS
    return Image.LANCZOS


def _prepare_fumigacion_jpeg(data: bytes) -> bytes:
    if not data:
        raise HTTPException(status_code=400, detail="La foto está vacía.")
    if len(data) > FUMIGACION_MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="La foto supera 12 MB. Toma otra más liviana.",
        )
    if not data.startswith(b"\xff\xd8"):
        raise HTTPException(status_code=400, detail="Solo se aceptan imágenes JPG.")
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((FUMIGACION_MAX_EDGE, FUMIGACION_MAX_EDGE), _jpeg_resample())
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=75, optimize=True)
            prepared = out.getvalue()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="No se pudo leer la imagen JPG.")
    if not prepared.startswith(b"\xff\xd8"):
        raise HTTPException(status_code=400, detail="No se pudo guardar la imagen JPG.")
    return prepared


def _fumigacion_file_path(stored_name: str) -> Path:
    name = Path(str(stored_name or "")).name
    if not name or name != stored_name or not name.endswith(".jpg"):
        raise HTTPException(status_code=404, detail="Foto no encontrada.")
    root = FUMIGACIONES_DIR.resolve()
    path = (root / name).resolve()
    if root != path.parent:
        raise HTTPException(status_code=404, detail="Foto no encontrada.")
    return path


def _prune_fumigaciones(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    rows = conn.execute(
        "SELECT id, stored_name FROM fumigaciones ORDER BY created_at ASC, id ASC"
    ).fetchall()
    overflow = len(rows) - FUMIGACION_LIMIT
    if overflow <= 0:
        return []
    removed: list[tuple[int, str]] = []
    for row in rows[:overflow]:
        conn.execute("DELETE FROM fumigaciones WHERE id = ?", (int(row[0]),))
        removed.append((int(row[0]), str(row[1] or "")))
    return removed


def _backup_fumigaciones(drop_ids: list[int] | None = None, push_id: int | None = None) -> None:
    """Copia las fotos al respaldo. Un reinicio del servidor no debe borrarlas."""
    try:
        from fumigacion_persist import sync_fumigacion_backup

        with sqlite3.connect(DB_PATH) as conn:
            sync_fumigacion_backup(
                conn,
                DATA_DIR,
                FUMIGACIONES_DIR,
                drop_ids=drop_ids or [],
                push_id=push_id,
            )
    except Exception:
        logging.getLogger(__name__).exception("No se pudo respaldar fotos de fumigación")


def _delete_fumigacion_files(names: list[str]) -> None:
    for name in names:
        try:
            path = _fumigacion_file_path(name)
        except HTTPException:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).exception("No se pudo borrar foto %s", name)


def _fumigacion_public_row(row: sqlite3.Row | tuple) -> dict[str, Any]:
    return {
        "id": int(row[0]),
        "created_at": row[1],
        "uploaded_by": row[2] or "",
        "size_bytes": int(row[3] or 0),
    }


@app.get("/api/fumigaciones")
def api_list_fumigaciones(
    _user: dict = Depends(require_permission("section_fumigaciones")),
) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, uploaded_by, size_bytes
            FROM fumigaciones
            ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
    return JSONResponse(
        {
            "items": [_fumigacion_public_row(row) for row in rows],
            "total": len(rows),
            "limit": FUMIGACION_LIMIT,
        }
    )


@app.get("/api/fumigaciones/{fumigacion_id}/imagen")
def api_fumigacion_image(
    fumigacion_id: int,
    _user: dict = Depends(require_permission("section_fumigaciones")),
) -> FileResponse:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT stored_name FROM fumigaciones WHERE id = ?",
            (fumigacion_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Foto no encontrada.")
    path = _fumigacion_file_path(str(row[0]))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Foto no encontrada.")
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Content-Disposition": f'inline; filename="fumigacion-{fumigacion_id}.jpg"'},
    )


@app.delete("/api/fumigaciones/{fumigacion_id}")
def api_delete_fumigacion(
    fumigacion_id: int,
    user: dict = Depends(require_permission("fumigaciones_write")),
) -> JSONResponse:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT stored_name, created_at FROM fumigaciones WHERE id = ?",
            (fumigacion_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Foto no encontrada.")
        stored_name = str(row[0] or "")
        created_at = row[1] or ""
        conn.execute("DELETE FROM fumigaciones WHERE id = ?", (fumigacion_id,))
        write_audit(
            conn,
            user=user,
            action="fumigacion_delete",
            entity="fumigacion",
            entity_id=fumigacion_id,
            detail=f"Eliminó foto de fumigación del {created_at}",
        )
        conn.commit()
        total = int(conn.execute("SELECT COUNT(*) FROM fumigaciones").fetchone()[0])
    if stored_name:
        _delete_fumigacion_files([stored_name])
    _backup_fumigaciones(drop_ids=[fumigacion_id])
    return JSONResponse({"ok": True, "total": total, "limit": FUMIGACION_LIMIT})


@app.post("/api/fumigaciones")
async def api_upload_fumigacion(
    file: UploadFile = File(...),
    user: dict = Depends(require_permission("fumigaciones_write")),
) -> JSONResponse:
    original_name = Path(file.filename or "foto.jpg").name
    lower_name = original_name.lower()
    content_type = (file.content_type or "").lower()
    if not (lower_name.endswith(".jpg") or lower_name.endswith(".jpeg") or content_type in {"image/jpeg", "image/jpg", "image/pjpeg"}):
        raise HTTPException(status_code=400, detail="Solo se aceptan imágenes JPG.")
    data = await file.read()
    prepared = _prepare_fumigacion_jpeg(data)
    FUMIGACIONES_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{secrets.token_hex(12)}.jpg"
    path = FUMIGACIONES_DIR / stored_name
    path.write_bytes(prepared)
    created_at = local_now_iso()
    uploaded_by = _actor_label(user)
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                """
                INSERT INTO fumigaciones (
                    created_at, stored_name, original_name, uploaded_by, uploaded_by_id, size_bytes
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    stored_name,
                    original_name[:180],
                    uploaded_by,
                    int(user["id"]),
                    len(prepared),
                ),
            )
            new_id = int(cur.lastrowid)
            removed = _prune_fumigaciones(conn)
            detail = "Subió foto de fumigación"
            if removed:
                detail += ". Se depuró la foto más antigua para mantener 50."
            write_audit(
                conn,
                user=user,
                action="fumigacion_upload",
                entity="fumigacion",
                entity_id=new_id,
                detail=detail,
            )
            conn.commit()
            total = int(conn.execute("SELECT COUNT(*) FROM fumigaciones").fetchone()[0])
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _delete_fumigacion_files([name for _rid, name in removed if name])
    _backup_fumigaciones(drop_ids=[rid for rid, _name in removed], push_id=new_id)
    return JSONResponse(
        {
            "ok": True,
            "item": {
                "id": new_id,
                "created_at": created_at,
                "uploaded_by": uploaded_by,
                "size_bytes": len(prepared),
            },
            "purged": len(removed),
            "total": total,
            "limit": FUMIGACION_LIMIT,
        }
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)

